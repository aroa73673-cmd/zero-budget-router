"""Zero-budget audit benchmark.

AUDIT FIX F1: this script used to fail with
``ModuleNotFoundError: No module named 'app'`` when run as
``python3 benchmarks/run_audit_benchmark.py`` from the project root,
because the project root was not on ``sys.path``. The bootstrap below
inserts the project root (derived from this file's location) so both
``python3 -m pytest -v`` and ``python3 benchmarks/run_audit_benchmark.py``
work from the project root with no environment tweaks.

Modes (never mixed):
  --mode mock    (default) Simulated transport. Measures orchestration
                 overhead only (SQLite + Python). Token counts are
                 SIMULATED and say nothing about model inference speed.
  --mode ollama  Real local Ollama calls via the real transport. Only
                 runs if the configured model is installed and the
                 server answers; otherwise prints NOT TESTED and exits 2.
                 No cloud provider is ever called by either mode.

Usage:
  python3 benchmarks/run_audit_benchmark.py [--mode mock|ollama] [--jobs N]
"""

import argparse
import sys
import tempfile
import time
from pathlib import Path

# AUDIT FIX F1: make the project root importable regardless of how this
# script is invoked (direct path, any CWD, no PYTHONPATH required).
_PROJECT_ROOT = Path(__file__).resolve().parent.parent
if str(_PROJECT_ROOT) not in sys.path:
    sys.path.insert(0, str(_PROJECT_ROOT))

from app.config import EngineConfig  # noqa: E402
from app.dashboard.audit_report import render_forensic_report  # noqa: E402
from app.db import connect_db, run_migrations  # noqa: E402
from app.providers.adapters import CompletionResult, call_provider  # noqa: E402
from app.providers.registry import seed_providers, verify_provider_catalog  # noqa: E402
from app.router.orchestrator import execute_zero_spend_job  # noqa: E402

MOCK_INPUT_TOKENS = 1500
MOCK_OUTPUT_TOKENS = 500


def _run_mock(cfg, conn, num_jobs: int) -> tuple[int, float]:
    """SIMULATED: fixed fake token counts, no model involved."""

    def mock_local(pid, mid, prompt, max_out, c):
        return CompletionResult(text="ok", input_tokens=MOCK_INPUT_TOKENS, output_tokens=MOCK_OUTPUT_TOKENS)

    t0 = time.perf_counter()
    for i in range(num_jobs):
        execute_zero_spend_job(
            conn, cfg, f"bench-{i}", f"Payload {i}",
            complexity="bulk", sensitivity="private", max_output_tokens=500,
            transport_fn=mock_local,
        )
    dt = time.perf_counter() - t0
    total_simulated = num_jobs * (MOCK_INPUT_TOKENS + MOCK_OUTPUT_TOKENS)
    print(f"Mode: mock (SIMULATED/MOCK TRANSPORT — no model ran)")
    print(f"Jobs: {num_jobs} in {dt:.4f}s ({num_jobs / max(dt, 1e-9):.1f} jobs/s)")
    print(f"Simulated tokens: {total_simulated} "
          f"({total_simulated / max(dt, 1e-9):,.1f} SIMULATED tokens/s — orchestration overhead only)")
    print("NOTE: simulated tokens/s measures SQLite/Python overhead, NOT model inference speed.")
    return total_simulated, dt


def _run_ollama(cfg, conn, num_jobs: int) -> tuple[int, float] | None:
    """REAL: local Ollama only. Returns None (NOT TESTED) when the server
    or the configured model is unavailable. Never calls a cloud provider."""
    status = verify_provider_catalog(conn, "local_ollama", cfg.ollama_model, cfg)
    if status != "VERIFIED_LIVE":
        print(f"Mode: ollama (REAL local inference)")
        print(f"NOT TESTED: Ollama model '{cfg.ollama_model}' is not installed/verified "
              f"at {cfg.ollama_base_url} (catalog status: {status}).")
        print("Install the model locally (e.g. `ollama pull <model>`) and re-run; "
              "no mock numbers are substituted.")
        return None

    prompt = "Write one short sentence about why the sky is blue."
    total_tokens = 0
    t0 = time.perf_counter()
    for i in range(num_jobs):
        res = execute_zero_spend_job(
            conn, cfg, f"bench-real-{i}", prompt,
            complexity="bulk", sensitivity="private", max_output_tokens=128,
            transport_fn=call_provider,
        )
        total_tokens += int(res.get("input_tokens", 0)) + int(res.get("output_tokens", 0))
    dt = time.perf_counter() - t0
    print("Mode: ollama (REAL local inference — genuine token counts)")
    print(f"Model: {cfg.ollama_model} at {cfg.ollama_base_url}")
    print(f"Jobs: {num_jobs} in {dt:.4f}s ({num_jobs / max(dt, 1e-9):.1f} jobs/s)")
    print(f"Real tokens: {total_tokens} ({total_tokens / max(dt, 1e-9):,.1f} REAL tokens/s)")
    return total_tokens, dt


def main(num_jobs: int = 200, mode: str = "mock") -> int:
    with tempfile.TemporaryDirectory() as tmp:
        root = Path(tmp)
        cfg = EngineConfig(
            db_path=root / "bench.db",
            log_path=root / "bench.log",
            enable_local_ollama=True,
            enable_cloud_free_tiers=False,
        )
        conn = connect_db(cfg.db_path)
        run_migrations(conn)
        seed_providers(conn, cfg)
        try:
            if mode == "ollama":
                result = _run_ollama(cfg, conn, num_jobs)
                if result is None:
                    # NOT TESTED: the finally block below prints the report
                    # once; do not print it here as well.
                    return 2
            elif mode == "mock":
                _run_mock(cfg, conn, num_jobs)
            else:
                print(f"Unknown mode: {mode!r} (use mock or ollama)")
                return 2
        finally:
            print(render_forensic_report(conn))
            conn.close()
    return 0


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--mode", choices=["mock", "ollama"], default="mock")
    parser.add_argument("--jobs", type=int, default=200)
    args = parser.parse_args()
    raise SystemExit(main(num_jobs=args.jobs, mode=args.mode))
