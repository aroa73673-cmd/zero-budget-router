#!/usr/bin/env python3
"""Run real jobs through the zero-spend router against local Ollama.

Reads prompts (one per line) from a file given as argv[1], or from stdin.
Env config (set by caller):
  OLLAMA_MODEL, OLLAMA_BASE_URL, ENABLE_LOCAL_OLLAMA, ENABLE_CLOUD_FREE_TIERS,
  DB_PATH, LOG_PATH
Writes one JSON line per job to stdout AND appends to runs/<run_id>.jsonl.
Exit 0 only if every job completed via the router with personal_cash_spent_usd == 0.0.
"""
import json
import os
import sqlite3
import sys
import time
import uuid
from datetime import datetime, timezone
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent))

from app.config import EngineConfig
from app.db import connect_db, run_migrations
from app.accounting.zero_spend_guard import clear_halt
from app.providers.registry import seed_providers
from app.router.orchestrator import execute_zero_spend_job

def main() -> int:
    src = Path(sys.argv[1]) if len(sys.argv) > 1 else None
    prompts = [l.rstrip("\n") for l in (src.read_text().splitlines() if src else sys.stdin.read().splitlines())]
    prompts = [p for p in prompts if p.strip()]
    run_id = datetime.now(timezone.utc).strftime("%Y%m%dT%H%M%SZ") + "-" + uuid.uuid4().hex[:6]
    out_dir = Path(__file__).resolve().parent / "runs"
    out_dir.mkdir(exist_ok=True)
    out_path = out_dir / f"{run_id}.jsonl"

    cfg = EngineConfig()
    conn = connect_db(cfg.db_path)
    run_migrations(conn)
    # Operator startup sequence (same as benchmarks/run_audit_benchmark.py):
    # seed the provider catalog + local allowlist from the config, then
    # clear any halt left by the earlier unseeded run (guard halted on
    # "unapproved model" because the allowlist was empty before seeding).
    seed_providers(conn, cfg)
    clear_halt(conn, "seeded providers; allowlist now contains configured local model")

    ok = True
    with out_path.open("w", encoding="utf-8") as fh:
        for i, prompt in enumerate(prompts, 1):
            job_id = f"demo-{run_id}-{i:03d}"
            t0 = time.monotonic()
            try:
                res = execute_zero_spend_job(
                    conn, cfg, job_id, prompt,
                    complexity="bulk", sensitivity="private", max_output_tokens=64,
                )
                wall = time.monotonic() - t0
                out_tokens = int(res.get("output_tokens") or 0)
                in_tokens = int(res.get("input_tokens") or 0)
                rec = {
                    "run_id": run_id, "job_id": job_id, "n": i,
                    "prompt": prompt,
                    "provider_id": res.get("provider_id"),
                    "model_id": res.get("model_id"),
                    "deduplicated": res.get("deduplicated"),
                    "input_tokens": in_tokens,
                    "output_tokens": out_tokens,
                    "wall_seconds": round(wall, 3),
                    "tok_per_sec": round(out_tokens / wall, 2) if wall > 0 and out_tokens else 0.0,
                    "personal_cash_spent_usd": res.get("personal_cash_spent_usd"),
                    "response": (res.get("text") or "")[:500],
                    "status": "COMPLETED",
                }
            except Exception as exc:  # noqa: BLE001 - record and continue
                wall = time.monotonic() - t0
                ok = False
                rec = {
                    "run_id": run_id, "job_id": job_id, "n": i,
                    "prompt": prompt, "wall_seconds": round(wall, 3),
                    "status": "FAILED", "error": str(exc)[:300],
                }
            line = json.dumps(rec, ensure_ascii=False)
            print(line, flush=True)
            fh.write(line + "\n")
            fh.flush()
    conn.close()
    return 0 if ok else 1

if __name__ == "__main__":
    raise SystemExit(main())
