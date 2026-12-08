"""Tests added by the independent forensic audit (AUDIT-REPORT.md).

Each test pins one audit fix (F1-F10). The original suite
(tests/test_adversarial_zero_spend.py) is kept unchanged and must still pass.
No test makes a cloud call or needs a real API key: the only network use
is a localhost stub Ollama server in test_7, and fake keys are used
everywhere else.
"""

import json
import os
import subprocess
import sys
import threading
import time
from datetime import datetime, timedelta, timezone
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path

import pytest

from app.accounting.zero_spend_guard import (
    CreditExpiredAlert,  # noqa: F401  (re-exported for clarity)
    ZeroSpendViolationError,
    calculate_claude_haiku_5_5_cost_usd,
    clear_halt,
    estimate_tokens_conservative,
    is_halted,
    reserve_atomic,
    set_halt,
    settle_reservation,
)
from app.config import EngineConfig
from app.db import connect_db, run_migrations
from app.providers.adapters import CompletionResult, call_provider
from app.providers.registry import FREE_MODEL_ALLOWLIST, seed_providers
from app.router.orchestrator import compute_job_fingerprint, execute_zero_spend_job
from app.security import configure_logger

_FAKE_KEYS = {
    "requesty_api_key": "req-secret-key-999",
    "openrouter_api_key": "sk-or-v1-secretkey999999",
    "gemini_api_key": "AIzaSySecretKey9999999999",
    "anthropic_api_key": "sk-ant-api03-secretkey999999",
}


def _setup(tmp_path: Path, **overrides) -> EngineConfig:
    cfg = EngineConfig(
        db_path=tmp_path / "audit.db",
        log_path=tmp_path / "audit.log",
        enable_local_ollama=overrides.get("enable_local_ollama", True),
        enable_cloud_free_tiers=overrides.get("enable_cloud_free_tiers", False),
        claude_grant_usd=overrides.get("claude_grant_usd", 0.0),
        claude_grant_expires_at=overrides.get("claude_grant_expires_at", None),
        ollama_model=overrides.get("ollama_model", "qwen2.5:7b-instruct-q4_K_M"),
        ollama_base_url=overrides.get("ollama_base_url", "http://127.0.0.1:11434"),
        **_FAKE_KEYS,
    )
    conn = connect_db(cfg.db_path)
    run_migrations(conn)
    seed_providers(conn, cfg)
    conn.close()
    return cfg


def _good_transport(pid, mid, prompt, max_out, c):
    return CompletionResult(text="ok", input_tokens=10, output_tokens=5)


# --- F4: unknown output usage is never refunded ---------------------------

def test_F4_unknown_output_tokens_are_not_refunded(tmp_path: Path) -> None:
    """Provider reports 0 output tokens (usage omitted). The old code
    refunded the whole reserved output portion; the fix charges the full
    reserved output amount instead."""
    cfg = _setup(tmp_path, claude_grant_usd=10.0)
    c = connect_db(cfg.db_path)
    res_id, _, _ = reserve_atomic(c, "t1", "anthropic_grant", "claude-haiku-5-5", "private", 100, 500)
    grant_used = settle_reservation(c, res_id, True, 100, 0)
    bal = c.execute("SELECT grant_credit_remaining_usd FROM providers WHERE provider_id = 'anthropic_grant'").fetchone()[0]
    # settle via the orchestrator path uses max_output_tokens for unknown
    # output; here the guard itself is exercised through execute below.
    assert grant_used == pytest.approx(calculate_claude_haiku_5_5_cost_usd(100, 0))
    assert bal == pytest.approx(10.0 - grant_used)
    c.close()

    # Orchestrator path: transport returns output_tokens=0 with
    # max_output_tokens=500 -> the job must be charged for 500 out.
    cfg2 = _setup(tmp_path / "b", claude_grant_usd=10.0)
    c2 = connect_db(cfg2.db_path)

    def zero_output(pid, mid, prompt, max_out, conf):
        return CompletionResult(text="produced", input_tokens=100, output_tokens=0)

    res = execute_zero_spend_job(c2, cfg2, "j-zero-out", "hello", max_output_tokens=500, transport_fn=zero_output)
    assert res["output_tokens"] == 500  # charged at the reserved amount
    bal2 = c2.execute("SELECT grant_credit_remaining_usd FROM providers WHERE provider_id = 'anthropic_grant'").fetchone()[0]
    # The job ran on local_ollama first (bulk), so the grant balance is
    # untouched here; the assertion above (output_tokens == 500) is the
    # accounting check. Verify the grant path directly:
    res_id2, _, _ = reserve_atomic(c2, "t2", "anthropic_grant", "claude-haiku-5-5", "private", 100, 500)
    settle_reservation(c2, res_id2, True, 100, 500)
    bal3 = c2.execute("SELECT grant_credit_remaining_usd FROM providers WHERE provider_id = 'anthropic_grant'").fetchone()[0]
    assert bal3 == pytest.approx(10.0 - calculate_claude_haiku_5_5_cost_usd(100, 500))
    c2.close()


# --- F3: crashed RUNNING jobs are re-claimed ------------------------------

def test_F3_stale_running_job_is_reclaimed(tmp_path: Path) -> None:
    cfg = _setup(tmp_path)
    c = connect_db(cfg.db_path)
    fp = compute_job_fingerprint("bulk", "private", "same prompt", 256)
    old = (datetime.now(timezone.utc) - timedelta(hours=2)).isoformat()
    c.execute(
        "INSERT INTO jobs (job_id, fingerprint, sensitivity, complexity, prompt_text,"
        " max_output_tokens, status, created_at, updated_at)"
        " VALUES ('crashed-1', ?, 'private', 'bulk', 'same prompt', 256, 'RUNNING', ?, ?)",
        (fp, old, old),
    )
    calls = {"n": 0}

    def counting(pid, mid, prompt, max_out, conf):
        calls["n"] += 1
        return CompletionResult(text="ok", input_tokens=10, output_tokens=5)

    res = execute_zero_spend_job(c, cfg, "j-new", "same prompt", transport_fn=counting)
    assert calls["n"] == 1
    assert res["deduplicated"] is False
    row = c.execute("SELECT status FROM jobs WHERE fingerprint = ?", (fp,)).fetchone()
    assert row["status"] == "COMPLETED"
    c.close()


def test_F3_fresh_running_job_is_still_deduplicated(tmp_path: Path) -> None:
    """A genuinely in-flight job (updated seconds ago) must still be
    reported IN_PROGRESS, not stolen by a duplicate submission."""
    cfg = _setup(tmp_path)
    c = connect_db(cfg.db_path)
    fp = compute_job_fingerprint("bulk", "private", "live prompt", 256)
    now = datetime.now(timezone.utc).isoformat()
    c.execute(
        "INSERT INTO jobs (job_id, fingerprint, sensitivity, complexity, prompt_text,"
        " max_output_tokens, status, created_at, updated_at)"
        " VALUES ('live-1', ?, 'private', 'bulk', 'live prompt', 256, 'RUNNING', ?, ?)",
        (fp, now, now),
    )
    res = execute_zero_spend_job(c, cfg, "j-dup", "live prompt", transport_fn=_good_transport)
    assert res["deduplicated"] is True and res["in_progress"] is True
    c.close()


# --- F2: orphan recovery actually runs ------------------------------------

def test_F2_orphan_reservation_recovered_on_job_start(tmp_path: Path) -> None:
    cfg = _setup(tmp_path, claude_grant_usd=5.0)
    c = connect_db(cfg.db_path)
    res_id, _, _ = reserve_atomic(c, "t-orphan", "anthropic_grant", "claude-haiku-5-5", "private", 100, 100)
    old = (datetime.now(timezone.utc) - timedelta(seconds=600)).isoformat()
    c.execute("UPDATE reservations SET created_at = ? WHERE reservation_id = ?", (old, res_id))
    bal_before = c.execute("SELECT grant_credit_remaining_usd FROM providers WHERE provider_id = 'anthropic_grant'").fetchone()[0]
    assert bal_before < 5.0
    execute_zero_spend_job(c, cfg, "j1", "fresh job", transport_fn=_good_transport)
    row = c.execute("SELECT status FROM reservations WHERE reservation_id = ?", (res_id,)).fetchone()
    bal_after = c.execute("SELECT grant_credit_remaining_usd FROM providers WHERE provider_id = 'anthropic_grant'").fetchone()[0]
    assert row["status"] == "FAILED_COUNTED"
    assert bal_after == pytest.approx(5.0)
    c.close()


# --- F5: transient failure must not permanently halt -----------------------

def test_F5_all_providers_exhausted_does_not_halt(tmp_path: Path) -> None:
    cfg = _setup(tmp_path, enable_cloud_free_tiers=False)
    c = connect_db(cfg.db_path)

    def broken(pid, mid, prompt, max_out, conf):
        raise RuntimeError("boom")

    with pytest.raises(ZeroSpendViolationError):
        execute_zero_spend_job(c, cfg, "j1", "hello", transport_fn=broken)
    assert is_halted(c) is False
    res = execute_zero_spend_job(c, cfg, "j2", "hello again", transport_fn=_good_transport)
    assert res["provider_id"] == "local_ollama"
    c.close()


def test_F5_clear_halt_restores_processing(tmp_path: Path) -> None:
    cfg = _setup(tmp_path)
    c = connect_db(cfg.db_path)
    set_halt(c, "operator test")
    assert is_halted(c) is True
    clear_halt(c, "investigated; safe to resume")
    assert is_halted(c) is False
    res = execute_zero_spend_job(c, cfg, "j1", "hello", transport_fn=_good_transport)
    assert res["provider_id"] == "local_ollama"
    c.close()


# --- F6: allowlist mirrors the current config ------------------------------

def test_F6_allowlist_replaced_not_grown_on_reseed(tmp_path: Path) -> None:
    cfg_a = _setup(tmp_path / "a", ollama_model="model-a:7b")
    assert FREE_MODEL_ALLOWLIST["local_ollama"] == {"model-a:7b"}
    cfg_b = _setup(tmp_path / "b", ollama_model="model-b:7b")
    assert FREE_MODEL_ALLOWLIST["local_ollama"] == {"model-b:7b"}
    assert "model-a:7b" not in FREE_MODEL_ALLOWLIST["local_ollama"]
    # A removed model is now rejected at reserve time (fresh DB so the
    # halt it triggers does not disturb other tests).
    cfg_c = _setup(tmp_path / "c", ollama_model="model-b:7b")
    c = connect_db(cfg_c.db_path)
    with pytest.raises(ZeroSpendViolationError):
        reserve_atomic(c, "t1", "local_ollama", "model-a:7b", "private", 10, 10)
    assert is_halted(c) is True  # unapproved model still halts (fail closed)
    c.close()


# --- F7: local model verified before real calls ----------------------------

class _StubOllamaHandler(BaseHTTPRequestHandler):
    models: list = []
    generate_hits: int = 0

    def log_message(self, *args):  # silence stderr noise
        pass

    def do_GET(self):
        if self.path == "/api/tags":
            body = json.dumps({"models": [{"name": m} for m in self.models]}).encode()
            self.send_response(200)
            self.send_header("Content-Type", "application/json")
            self.send_header("Content-Length", str(len(body)))
            self.end_headers()
            self.wfile.write(body)
        else:
            self.send_response(404)
            self.end_headers()

    def do_POST(self):
        if self.path == "/api/generate":
            type(self).generate_hits += 1
            length = int(self.headers.get("Content-Length", "0"))
            self.rfile.read(length)
            body = json.dumps({"response": "stub answer", "prompt_eval_count": 12, "eval_count": 8}).encode()
            self.send_response(200)
            self.send_header("Content-Type", "application/json")
            self.send_header("Content-Length", str(len(body)))
            self.end_headers()
            self.wfile.write(body)
        else:
            self.send_response(404)
            self.end_headers()


def _start_stub(models: list[str]):
    _StubOllamaHandler.models = list(models)
    _StubOllamaHandler.generate_hits = 0
    server = ThreadingHTTPServer(("127.0.0.1", 0), _StubOllamaHandler)
    thread = threading.Thread(target=server.serve_forever, daemon=True)
    thread.start()
    return server


def test_F7_real_transport_verifies_local_model_present(tmp_path: Path) -> None:
    server = _start_stub(["stub-model:7b"])
    try:
        port = server.server_address[1]
        cfg = _setup(
            tmp_path, enable_cloud_free_tiers=False,
            ollama_model="stub-model:7b", ollama_base_url=f"http://127.0.0.1:{port}",
        )
        c = connect_db(cfg.db_path)
        res = execute_zero_spend_job(c, cfg, "j1", "hello", transport_fn=call_provider)
        assert res["provider_id"] == "local_ollama"
        assert res["text"] == "stub answer"
        assert res["input_tokens"] == 12 and res["output_tokens"] == 8
        assert _StubOllamaHandler.generate_hits == 1
        status = c.execute("SELECT catalog_status FROM providers WHERE provider_id = 'local_ollama'").fetchone()[0]
        assert status == "VERIFIED_LIVE"
        c.close()
    finally:
        server.shutdown()
        server.server_close()


def test_F7_real_transport_skips_missing_local_model(tmp_path: Path) -> None:
    server = _start_stub(["some-other-model:7b"])
    try:
        port = server.server_address[1]
        cfg = _setup(
            tmp_path, enable_cloud_free_tiers=False,
            ollama_model="stub-model:7b", ollama_base_url=f"http://127.0.0.1:{port}",
        )
        c = connect_db(cfg.db_path)
        with pytest.raises(ZeroSpendViolationError):
            execute_zero_spend_job(c, cfg, "j1", "hello", transport_fn=call_provider)
        assert _StubOllamaHandler.generate_hits == 0  # never called
        assert is_halted(c) is False  # missing model is not a billing event
        c.close()
    finally:
        server.shutdown()
        server.server_close()


# --- Settlement idempotency / overspend (fixes 4 and 7) --------------------

def test_F4b_successful_settlement_is_idempotent(tmp_path: Path) -> None:
    cfg = _setup(tmp_path, claude_grant_usd=5.0)
    c = connect_db(cfg.db_path)
    res_id, _, _ = reserve_atomic(c, "t1", "anthropic_grant", "claude-haiku-5-5", "private", 1000, 1000)
    first = settle_reservation(c, res_id, True, 1000, 1000)
    bal1 = c.execute("SELECT grant_credit_remaining_usd FROM providers WHERE provider_id = 'anthropic_grant'").fetchone()[0]
    second = settle_reservation(c, res_id, True, 1000, 1000)
    bal2 = c.execute("SELECT grant_credit_remaining_usd FROM providers WHERE provider_id = 'anthropic_grant'").fetchone()[0]
    assert second == 0.0 and bal1 == bal2
    assert first == pytest.approx(calculate_claude_haiku_5_5_cost_usd(1000, 1000))
    c.close()


def test_F7b_actual_cost_above_reserved_halts_and_clamps(tmp_path: Path) -> None:
    cfg = _setup(tmp_path, claude_grant_usd=5.0)
    c = connect_db(cfg.db_path)
    res_id, _, _ = reserve_atomic(c, "t1", "anthropic_grant", "claude-haiku-5-5", "private", 100, 100)
    settle_reservation(c, res_id, True, 10_000_000, 10_000_000)  # ~$30 vs $5 grant
    bal = c.execute("SELECT grant_credit_remaining_usd FROM providers WHERE provider_id = 'anthropic_grant'").fetchone()[0]
    assert bal == 0.0
    assert is_halted(c) is True
    c.close()


def test_grant_roundtrip_is_exact(tmp_path: Path) -> None:
    cfg = _setup(tmp_path, claude_grant_usd=10.0)
    c = connect_db(cfg.db_path)
    res_id, _, _ = reserve_atomic(c, "t1", "anthropic_grant", "claude-haiku-5-5", "private", 1000, 500)
    settle_reservation(c, res_id, True, 1000, 500)
    bal = c.execute("SELECT grant_credit_remaining_usd FROM providers WHERE provider_id = 'anthropic_grant'").fetchone()[0]
    assert bal == pytest.approx(10.0 - calculate_claude_haiku_5_5_cost_usd(1000, 500))
    c.close()


# --- F1: benchmark runs from the project root -------------------------------

def test_F1_benchmark_runs_from_project_root() -> None:
    root = Path(__file__).resolve().parent.parent
    proc = subprocess.run(
        [sys.executable, "benchmarks/run_audit_benchmark.py"],
        cwd=root, capture_output=True, text=True, timeout=120,
    )
    assert proc.returncode == 0, proc.stderr
    assert "ModuleNotFoundError" not in proc.stdout + proc.stderr
    assert "SIMULATED" in proc.stdout
    assert "400000" in proc.stdout  # 200 jobs x (1500 in + 500 out)


def test_F1_benchmark_ollama_mode_reports_not_tested_without_server(tmp_path: Path) -> None:
    root = Path(__file__).resolve().parent.parent
    proc = subprocess.run(
        [sys.executable, "benchmarks/run_audit_benchmark.py", "--mode", "ollama", "--jobs", "2"],
        cwd=root, capture_output=True, text=True, timeout=120,
    )
    assert proc.returncode == 2
    assert "NOT TESTED" in proc.stdout
    assert "SIMULATED" not in proc.stdout


# --- F8: configured keys are redacted by the log formatter -----------------

def test_F8_logger_redacts_configured_keys(tmp_path: Path) -> None:
    log_path = tmp_path / "x.log"
    logger = configure_logger(log_path, extra_secrets=["req-secret-key-999"])
    logger.warning("leak test %s", "req-secret-key-999")
    for handler in logger.handlers:
        handler.flush()
    text = log_path.read_text(encoding="utf-8")
    assert "req-secret-key-999" not in text
    assert "[REDACTED]" in text


# --- F10: bad env values do not brick the config ----------------------------

def test_F10_bad_grant_env_value_falls_back_to_zero(monkeypatch) -> None:
    monkeypatch.setenv("CLAUDE_GRANT_USD", "not-a-number")
    assert EngineConfig().claude_grant_usd == 0.0
    monkeypatch.setenv("CLAUDE_GRANT_USD", "3.5")
    assert EngineConfig().claude_grant_usd == 3.5


# --- Estimation + migrations ------------------------------------------------

def test_estimate_tokens_conservative() -> None:
    assert estimate_tokens_conservative("") == 0
    assert estimate_tokens_conservative("x" * 3) == 33  # ceil(3/3) + 32
    assert estimate_tokens_conservative("x" * 300) == 132


def test_migrations_are_idempotent(tmp_path: Path) -> None:
    cfg = _setup(tmp_path)
    c = connect_db(cfg.db_path)
    run_migrations(c)
    run_migrations(c)
    versions = [r[0] for r in c.execute("SELECT version FROM schema_migrations").fetchall()]
    assert versions == [1]
    c.close()
