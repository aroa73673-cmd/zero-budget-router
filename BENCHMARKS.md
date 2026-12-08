# Measured benchmarks — zero-budget router on nova

All numbers below come from runs actually executed on 2026-12-08. Nothing is
simulated. Raw per-job records are in `runs/*.jsonl` on the nova host
(`/home/ubuntu/zero-budget-router/runs/`); the SQLite job ledger is
`data/zero_budget_audit.db` on the same host.

## Hardware & model

- Host: Oracle Cloud VM `instance-20260916-2347` (nova), 2× ARM Neoverse-N1 CPU,
  11 GiB RAM, **no GPU**. Disk 98% full (1.3 GB free) at run time.
- Model: `qwen2.5:1.5b` (Q4_K_M, 986,061,892 bytes, digest `65ec06548149…`),
  served by Ollama 0.34.1 on `http://127.0.0.1:11434`.
- Router: `execute_zero_spend_job` in `app/router/orchestrator.py`, config
  `OLLAMA_MODEL=qwen2.5:1.5b`, `ENABLE_LOCAL_OLLAMA=true`,
  `ENABLE_CLOUD_FREE_TIERS=false` (no cloud provider was called).
- Token counts are Ollama-reported (`prompt_eval_count` / `eval_count`).
  tok/s = output tokens ÷ wall-clock seconds per job (includes router
  reservation + SQLite overhead, which is small next to generation time).

## Results

### 5-job smoke run — 2026-12-08 12:14:36 UTC (run `20261208T121436Z-97d227`)

| # | Prompt (short) | In | Out | Wall s | tok/s | Response (truncated) |
|---|---|---|---|---|---|---|
| 1 | What is the capital of France? | 41 | 8 | 0.857 | 9.33 | The capital of France is Paris. |
| 2 | Explain what a CPU does | 40 | 41 | 2.936 | 13.97 | A CPU, or Central Processing Unit, is the primary component… |
| 3 | Name three primary colours | 34 | 61 | 4.223 | 14.45 | Three primary colors are… 1. Red 2. Blue 3. Yellow |
| 4 | What is 17 plus 25? | 46 | 11 | 1.163 | 9.46 | 17 + 25 = 42 |
| 5 | Give one tip for saving water | 38 | 64 | 4.393 | 14.57 | One tip for saving water at home is to fix leaks quickly… |

Totals: 199 in / 185 out, 13.57 s wall, **13.63 aggregate output tok/s**.
All 5 via `local_ollama`, `$0.00`.

### 20-job run — 2026-12-08 12:14:59 UTC (run `20261208T121459Z-fc859f`)

20 short general-knowledge prompts (sky colour, largest planet,
photosynthesis, French for "good morning", boiling point of water, primes,
gravity, Moon landing, black holes, gold symbol, exercise, 8×7, water cycle,
smallest prime, penguins, DNA, lightning/thunder, capital of Japan,
photosynthesis process, 100÷4). All 20 completed, `$0.00`.

Totals: 786 in / 482 out, 37.55 s wall, **12.84 aggregate output tok/s**.
Per-job tok/s range 5.05–14.77 (short answers measure slower; fixed per-job
overhead dominates a 3-token answer).

### Combined scripted runs (25 jobs)

- **985 input tokens, 667 output tokens, 1,652 total, 51.12 s wall**
- **Aggregate: 13.05 output tok/s** (32.32 tok/s counting input+output)
- Per-job tok/s: **mean 11.67, median 11.66, min 5.05, max 14.77**
- Provider: `local_ollama` for all 25. Cash spent: **$0.00**

### Web jobs through the live demo

| Job | How submitted | In | Out | Wall s | tok/s |
|---|---|---|---|---|---|
| `web-20261208T122818Z-7085e3` | POST to `127.0.0.1:18080/api/ask` on nova | 39 | 8 | 0.767 | 10.43 |
| `web-20261208T122822Z-d87b30` | GET via public tunnel `https://diff-feof-net-prairie.trycloudflare.com/api/ask?prompt=…` | 39 | 21 | 1.669 | 12.59 |

Second job prompt: "Name one benefit of drinking water in one sentence."
Response: "Drinking water is essential for maintaining good health, preventing
dehydration, and aiding in overall bodily functions."

### Grand total (all router jobs to date, 2026-12-08)

- **27 jobs completed, 1,063 input tokens, 696 output tokens, 1,759 total**
- **Personal cash spent: $0.00**

### Earlier independent measurement (same morning, Phase 2 audit)

Two direct Ollama `/api/generate` calls (not through the router) measured
**15.13 tok/s over 100 tokens** (6.62 s call). Single 100-token sample —
a first measurement, not a benchmark. It is consistent with the router runs
above (~13–15 tok/s for longer generations).

## Exact commands used

Deploy (from the operator VM; tarball SHA-256 verified on both ends):

```bash
cd ~/workspace/zero-budget-500m-audit/fixed
tar --exclude='__pycache__' --exclude='.pytest_cache' -czf /tmp/zb-router-deploy.tar.gz zero-budget-500m-audit
# sha256: 6769d17653f433b9834a8d3eb080e60cf39237f2901571e6082bf0165f0b2247
scp /tmp/zb-router-deploy.tar.gz ubuntu@141.147.115.237:/home/ubuntu/
ssh ubuntu@141.147.115.237 'mkdir -p /home/ubuntu/zero-budget-router \
  && tar -xzf /home/ubuntu/zb-router-deploy.tar.gz -C /home/ubuntu/zero-budget-router --strip-components=1'
```

Run jobs (on nova, in `/home/ubuntu/zero-budget-router`):

```bash
OLLAMA_MODEL=qwen2.5:1.5b OLLAMA_BASE_URL=http://127.0.0.1:11434 \
  ENABLE_LOCAL_OLLAMA=true ENABLE_CLOUD_FREE_TIERS=false \
  DB_PATH=/home/ubuntu/zero-budget-router/data/zero_budget_audit.db \
  LOG_PATH=/home/ubuntu/zero-budget-router/logs/engine.log \
  python3 run_router_jobs.py prompts5.txt    # then prompts20.txt
```

Test suite (on the operator VM, Python 3.12, venv):

```bash
python3 -m pytest tests/ -q
# 25 passed in 1.80s
```

## What the numbers do NOT show

- 500M tokens were **not** processed. At ~13 output tok/s, 500M tokens
  would take ~440 days continuous on this hardware (the 15.13 tok/s
  single-sample figure gives ~382 days). The demo proves router + real local
  inference + $0 spend; a granted GPU is what would make large-scale
  inference feasible.
- The 1.5B model is small. Scripted runs capped output at 64 tokens, so
  longer answers are cut off mid-sentence; web jobs cap at 128.
