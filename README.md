# Zero-Budget Router — a zero-spend job router for local + free-tier inference

> **Live demo:** https://diff-feof-net-prairie.trycloudflare.com
> (ephemeral Cloudflare quick-tunnel URL — it changes if the tunnel restarts.
> The verified numbers are in BENCHMARKS.md.)
>
> **What this is:** a small Python router that runs inference jobs through the
> cheapest available route — a local Ollama model first, then free tiers —
> while enforcing a hard **$0.00 personal spend** policy. If anything ever
> asks for payment, the router halts instead of spending.
>
> **What it is not:** it is not a 500M-token engine. On the CPU-only hardware
> it runs on today it does ~13 output tokens/second. This repo proves
> **router + real local inference + $0 spend**. Large-scale inference needs a
> GPU; that is exactly what the grant this demo supports would fund.

## Try the live demo

1. Open the live demo URL above.
2. Type a short question in the box and press **Ask**.
3. The page shows the real response from `qwen2.5:1.5b` running on an Oracle
   Cloud VM, with real token counts (reported by Ollama), wall time, tok/s,
   and `$0.00` spent. Nothing on the page is mocked.

You can also check the numbers directly:

```bash
curl https://diff-feof-net-prairie.trycloudflare.com/api/stats
# {"jobs_completed": 27, "total_input_tokens": 1063, "total_output_tokens": 696, ...}
```

## Measured benchmarks (real runs, 2026-12-08)

Hardware: Oracle Cloud VM `instance-20260916-2347` — 2× ARM Neoverse-N1 CPU,
11 GiB RAM, **no GPU**. Model: `qwen2.5:1.5b` (Q4_K_M, 986 MB) via local Ollama.
Every job below ran through `execute_zero_spend_job` in
`app/router/orchestrator.py`. Token counts are Ollama-reported
(`prompt_eval_count` / `eval_count`); tok/s is output tokens ÷ wall-clock
seconds per job (includes router overhead).

| Run | Jobs | Tokens in | Tokens out | Wall time | Output tok/s |
|---|---|---|---|---|---|
| 5-job smoke run | 5 | 199 | 185 | 13.57 s | 13.63 aggregate |
| 20-job run | 20 | 786 | 482 | 37.55 s | 12.84 aggregate |
| **25 scripted jobs total** | **25** | **985** | **667** | **51.12 s** | **13.05 aggregate** |
| Web job via local POST | 1 | 39 | 8 | 0.77 s | 10.43 |
| Web job via public tunnel | 1 | 39 | 21 | 1.67 s | 12.59 |
| **All router jobs to date** | **27** | **1,063** | **696** | — | — |

Per-job tok/s across the 25 scripted jobs: **mean 11.67, median 11.66,
min 5.05, max 14.77**. Short answers measure slower because fixed per-job
overhead dominates; longer generations converge to ~14–15 tok/s.
An independent earlier single-sample measurement the same morning was
**15.13 tok/s over 100 tokens**.

**Personal cash spent across all runs: $0.00.** No cloud provider was called;
cloud free tiers were disabled (`ENABLE_CLOUD_FREE_TIERS=false`).

**Honest limits**

- At ~13 output tok/s, 500M tokens would take **~440 days continuous** on
  this hardware (the earlier single-sample measurement of 15.13 tok/s gives
  ~382 days; either way, far beyond any reasonable demo window). 500M-token
  throughput is **not demonstrated** and is not claimed anywhere in this repo.
- The 1.5B model is small; answers are short and sometimes truncated at the
  64-token cap used for the scripted runs (128 for web jobs).
- The demo URL is an ephemeral quick tunnel: it changes on restart and
  Cloudflare's bot protection blocks non-browser clients (curl/Python get
  HTTP 403; a real browser works).

## How the zero-spend guarantee works

- **Free-model allowlist** (`app/providers/registry.py`): only models listed
  for a provider may run. An unlisted model halts the system — this happened
  once during setup (the local model had not been seeded into the allowlist)
  and the guard behaved exactly as designed.
- **Atomic reservations** (`app/accounting/zero_spend_guard.py`): every job
  reserves its estimated tokens before running; the reservation is settled
  against actual usage afterwards. Orphaned reservations from crashed
  workers are recovered on the next job.
- **Halt on any billing signal**: a 402 / "payment required" response from
  any provider sets a global halt. A halt is cleared only explicitly, by an
  operator, via `clear_halt()` after investigating the recorded reason.
- **Privacy rule**: `private` jobs are refused on any provider flagged as
  training on data.
- **Deduplication**: jobs are fingerprinted (complexity + sensitivity +
  prompt + max tokens); a completed fingerprint is returned from the store
  instead of re-running.
- **Quotas**: per-minute and per-day request/token limits per provider,
  enforced in the reservation step.

## How to run it

Requirements: Python 3.10+ (stdlib only — no third-party packages), Ollama
with a model installed.

```bash
# 1. Copy the example env and point it at your local model
cp .env.example .env   # then set OLLAMA_MODEL to a model you have installed

# 2. Run jobs through the router (5 example prompts)
OLLAMA_MODEL=qwen2.5:1.5b OLLAMA_BASE_URL=http://127.0.0.1:11434 \
  ENABLE_LOCAL_OLLAMA=true ENABLE_CLOUD_FREE_TIERS=false \
  DB_PATH=./data/zero_budget_audit.db LOG_PATH=./logs/engine.log \
  python3 run_router_jobs.py prompts.txt

# 3. Or start the demo server (binds 127.0.0.1:18080)
OLLAMA_MODEL=qwen2.5:1.5b OLLAMA_BASE_URL=http://127.0.0.1:11434 \
  ENABLE_LOCAL_OLLAMA=true ENABLE_CLOUD_FREE_TIERS=false \
  DB_PATH=./data/zero_budget_audit.db LOG_PATH=./logs/engine.log \
  DEMO_PORT=18080 python3 demo_server.py
# Expose it with: cloudflared tunnel --url http://127.0.0.1:18080
```

The operator startup sequence matters: `run_migrations()` then
`seed_providers(conn, cfg)` — seeding is what puts the configured local
model into the free-model allowlist. Skipping it halts the first job with
"Blocked unapproved model", which is the guard working, not a bug.

## Tests

```bash
python3 -m pytest tests/ -q
# 25 passed (run 2026-12-08, Python 3.12)
```

## Layout

```
app/
  config.py                  # env-driven config (read at instantiation)
  db.py                      # sqlite connect + migrations
  security.py                # log redaction
  accounting/zero_spend_guard.py   # reservations, halt, quotas
  providers/
    registry.py              # free-model allowlist + provider seeding/catalog
    adapters.py              # transports: local Ollama + free-tier APIs
  router/orchestrator.py     # execute_zero_spend_job — the entry point
  dashboard/audit_report.py
benchmarks/run_audit_benchmark.py
migrations/001_initial_schema.sql
tests/                       # 25 tests incl. adversarial zero-spend tests
run_router_jobs.py           # batch runner: prompts file -> JSONL results
demo_server.py               # stdlib-only live demo web server
AUDIT-REPORT.md              # independent Phase 2 audit of this code
BENCHMARKS.md                # measured numbers with exact commands
```

## License

MIT — see [LICENSE](LICENSE). Copyright (c) 2026 Rasul Zada.

## Audit

See `AUDIT-REPORT.md` — an independent audit (Phase 2, 2026-12-07/08) that
found and fixed 10 defects (F1–F10) in the original code. The fixed code in
this repo is the audited version. The audit's verdict: **conditional pass as
a zero-spend router; fail as a demonstrated 500M-token engine** — a verdict
this README repeats rather than hides.
