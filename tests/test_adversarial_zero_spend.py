import threading
import time
from concurrent.futures import ThreadPoolExecutor
from datetime import datetime, timedelta, timezone
from pathlib import Path
import pytest
from app.accounting.zero_spend_guard import (
    CreditExpiredAlert,
    ZeroSpendViolationError,
    is_halted,
    recover_orphaned_reservations,
    reserve_atomic,
    settle_reservation,
)
from app.config import EngineConfig
from app.dashboard.audit_report import render_forensic_report
from app.db import connect_db, run_migrations
from app.providers.adapters import CompletionResult
from app.providers.registry import seed_providers
from app.router.orchestrator import execute_zero_spend_job


def _setup(tmp_path: Path, **overrides) -> EngineConfig:
    cfg = EngineConfig(
        db_path=tmp_path / "audit.db",
        log_path=tmp_path / "audit.log",
        requesty_api_key="req-secret-key-999",
        openrouter_api_key="sk-or-v1-secretkey999999",
        gemini_api_key="AIzaSySecretKey9999999999",
        anthropic_api_key="sk-ant-api03-secretkey999999",
        enable_local_ollama=overrides.get("enable_local_ollama", False),
        enable_cloud_free_tiers=overrides.get("enable_cloud_free_tiers", True),
        claude_grant_usd=overrides.get("claude_grant_usd", 0.0),
        claude_grant_expires_at=overrides.get("claude_grant_expires_at", None),
    )
    conn = connect_db(cfg.db_path)
    run_migrations(conn)
    seed_providers(conn, cfg)
    conn.close()
    return cfg


def test_1_concurrent_workers_separate_connections_cannot_overspend(tmp_path: Path) -> None:
    cfg = _setup(tmp_path)
    admin = connect_db(cfg.db_path)
    admin.execute("UPDATE providers SET enabled = 0 WHERE provider_id != 'openrouter_free'")
    admin.execute("UPDATE providers SET rpd_limit = 5, rpm_limit = 5, max_concurrency = 5 WHERE provider_id = 'openrouter_free'")
    admin.close()

    def worker(idx: int) -> bool:
        c = connect_db(cfg.db_path)
        try:
            reserve_atomic(c, f"t-{idx}", "openrouter_free", "openrouter/free", "public_ok", 50, 50)
            return True
        except ZeroSpendViolationError:
            return False
        finally:
            c.close()

    with ThreadPoolExecutor(max_workers=12) as pool:
        results = list(pool.map(worker, range(12)))
    assert sum(results) == 5


def test_2_duplicate_job_race_while_running(tmp_path: Path) -> None:
    cfg = _setup(tmp_path, enable_local_ollama=True, enable_cloud_free_tiers=False)
    started = threading.Event()
    calls = {"count": 0}

    def slow_transport(pid, mid, prompt, max_out, c):
        calls["count"] += 1
        started.set()
        time.sleep(0.15)
        return CompletionResult(text="result", input_tokens=20, output_tokens=10)

    def run_worker(jid: str) -> dict:
        c = connect_db(cfg.db_path)
        try:
            return execute_zero_spend_job(c, cfg, jid, "identical-prompt", transport_fn=slow_transport)
        finally:
            c.close()

    with ThreadPoolExecutor(max_workers=2) as pool:
        f1 = pool.submit(run_worker, "job-first")
        assert started.wait(timeout=2.0)
        f2 = pool.submit(run_worker, "job-second")
        r1, r2 = f1.result(), f2.result()

    assert calls["count"] == 1
    assert r2["deduplicated"] is True and r2["in_progress"] is True


def test_3_grant_balance_not_restored_on_restart(tmp_path: Path) -> None:
    cfg = _setup(tmp_path, claude_grant_usd=10.0)
    c = connect_db(cfg.db_path)
    res_id, _, _ = reserve_atomic(c, "t1", "anthropic_grant", "claude-haiku-5-5", "private", 1000, 500)
    settle_reservation(c, res_id, True, 1000, 500)
    before = c.execute("SELECT grant_credit_remaining_usd FROM providers WHERE provider_id = 'anthropic_grant'").fetchone()[0]
    assert before < 10.0

    seed_providers(c, cfg)
    after = c.execute("SELECT grant_credit_remaining_usd FROM providers WHERE provider_id = 'anthropic_grant'").fetchone()[0]
    assert after == before
    c.close()


def test_4_reservation_cannot_be_settled_or_refunded_twice(tmp_path: Path) -> None:
    cfg = _setup(tmp_path, claude_grant_usd=5.0)
    c = connect_db(cfg.db_path)
    res_id, _, _ = reserve_atomic(c, "t1", "anthropic_grant", "claude-haiku-5-5", "private", 1000, 1000)
    settle_reservation(c, res_id, False)
    bal_after_first = c.execute("SELECT grant_credit_remaining_usd FROM providers WHERE provider_id = 'anthropic_grant'").fetchone()[0]
    settle_reservation(c, res_id, False)
    bal_after_second = c.execute("SELECT grant_credit_remaining_usd FROM providers WHERE provider_id = 'anthropic_grant'").fetchone()[0]
    assert bal_after_first == bal_after_second == 5.0
    c.close()


def test_5_unexpected_transport_exception_leaves_zero_open_reservations(tmp_path: Path) -> None:
    cfg = _setup(tmp_path, enable_local_ollama=True, enable_cloud_free_tiers=False)
    c = connect_db(cfg.db_path)

    def broken_transport(pid, mid, prompt, max_out, conf):
        raise RuntimeError("Unexpected socket reset with secret sk-ant-api03-secretkey999999")

    with pytest.raises(ZeroSpendViolationError):
        execute_zero_spend_job(c, cfg, "j-err", "hello", transport_fn=broken_transport)

    open_res = c.execute("SELECT COUNT(*) FROM reservations WHERE status = 'RESERVED'").fetchone()[0]
    assert open_res == 0
    log_text = cfg.log_path.read_text(encoding="utf-8")
    assert "sk-ant-api03-secretkey999999" not in log_text
    assert "sk-ant-api03-secretkey999999" not in render_forensic_report(c)
    c.close()


def test_6_expired_grant_persists_across_restart(tmp_path: Path) -> None:
    expired = (datetime.now(timezone.utc) - timedelta(minutes=1)).isoformat()
    cfg = _setup(tmp_path, claude_grant_usd=25.0, claude_grant_expires_at=expired)
    c = connect_db(cfg.db_path)
    with pytest.raises(CreditExpiredAlert):
        reserve_atomic(c, "t-exp", "anthropic_grant", "claude-haiku-5-5", "private", 100, 100)
    assert is_halted(c) is True
    seed_providers(c, cfg)
    row = c.execute("SELECT enabled, grant_permanently_disabled FROM providers WHERE provider_id = 'anthropic_grant'").fetchone()
    assert row["enabled"] == 0 and row["grant_permanently_disabled"] == 1
    c.close()


def test_7_and_8_orphan_recovery_and_paid_model_blocked(tmp_path: Path) -> None:
    cfg = _setup(tmp_path)
    c = connect_db(cfg.db_path)
    c.execute("UPDATE providers SET enabled = 0 WHERE provider_id != 'openrouter_free'")
    res_id, _, _ = reserve_atomic(c, "t-old", "openrouter_free", "openrouter/free", "public_ok", 50, 50)
    old_ts = (datetime.now(timezone.utc) - timedelta(seconds=600)).isoformat()
    c.execute("UPDATE reservations SET created_at = ? WHERE reservation_id = ?", (old_ts, res_id))
    assert recover_orphaned_reservations(c, timeout_sec=180) == 1

    with pytest.raises(ZeroSpendViolationError):
        reserve_atomic(c, "t-paid", "openrouter_free", "anthropic/claude-opus-5.5", "public_ok", 100, 100)
    assert is_halted(c) is True
    c.close()
