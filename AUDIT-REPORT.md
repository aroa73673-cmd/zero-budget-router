# Independent Forensic Audit — Zero-Budget 500M Token Engine

**Auditor:** independent subagent review (not the original author, not the
previous tester). **Date:** 2026-12-07. **Archive:**
`zero-budget-500m-audit.zip`

## 0. Archive verification — VERIFIED

| Check | Result |
|---|---|
| SHA-256 of supplied archive | `cddf1b1be4973b1500b815c3b1e32b10a22b26fac56371329a071e66eef73af7` — **matches** the expected value exactly |
| Archive size | 53,020 bytes; 36 files (19 source/test files + 17 `__pycache__` `.pyc` files) |
| Environment used | Python 3.12.3 (note: prior evidence cited 3.13.5; this VM has 3.12.3), pytest 9.2.0 installed in a venv from the project's own `requirements.txt` (system python3 has no pytest — see §9) |

Labels used throughout: **VERIFIED** (directly tested), **SIMULATED**
(mock/synthetic), **UNVERIFIED** (not independently confirmed), **FAILED**
(executed and failed), **NOT TESTED**.

## 1. Baseline reproduction (original code, before fixes) — VERIFIED

- `python3 -m pytest -v` (venv python): **7 passed** — reproduces the
  prior claim.
- `python3 benchmarks/run_audit_benchmark.py` from the project root:
  **FAILED** with `ModuleNotFoundError: No module named 'app'` —
  reproduces the reported failure. With `PYTHONPATH=.` it runs:
  200 jobs in 0.0571 s, **400,000 SIMULATED tokens** (300,000 in +
  100,000 out), 3,504.5 jobs/s. The 400k figure is mock transport only.
- No cloud API call is made by the test suite or the benchmark (mock
  transports; fake keys). The only network code paths are the provider
  adapters (only invoked via the real transport) and
  `verify_provider_catalog` (never called by the original flow).

## 2. Defects demonstrated against the original code — VERIFIED

Each was reproduced by executing the original code (see
`defect-demonstrations-original.txt` in the audit folder):

| # | Defect | Evidence |
|---|---|---|
| D1 | **Unknown output usage is refunded.** A provider that reports 0 output tokens gets the whole reserved output portion refunded, even though the output was generated (and, for grant providers, billed). Reserve 100 in + 500 out, settle with actual 100 in / 0 out → grant charged only $0.00001; the $0.00025 of reserved output cost was refunded. At scale this systematically understates grant consumption. | Executed |
| D2 | **Transient failure permanently halts the system.** When all providers fail (e.g. Ollama not running), the orchestrator sets the global halt flag — and there is no `clear_halt`, so every later job fails until the database is hand-edited. Demonstrated: broken transport → halted; follow-up good job failed. | Executed |
| D3 | **Crashed RUNNING jobs are stuck forever.** A job whose worker died stays `RUNNING`; every later submission of the same fingerprint is turned away as IN_PROGRESS and the work never runs. Demonstrated with a 2-hour-old RUNNING row: transport calls 0, status stays RUNNING. | Executed |
| D4 | **The model allowlist only ever grows.** `seed_providers` only *added* the configured Ollama model to a module-global set. Seeding model-a, then model-b, left both approved — a model removed from the config stayed approved indefinitely. | Executed |
| D5 | **Orphan recovery is dead code.** `recover_orphaned_reservations` exists and is tested, but nothing in the production flow ever calls it. A stale RESERVED reservation (aged 600 s) stayed RESERVED and its grant deduction unrefunded after a fresh job ran. | Executed |

## 3. Further findings (code inspection + targeted tests)

| # | Finding | Severity / status |
|---|---|---|
| F6 | (same as D4) allowlist growth | Fixed |
| F7 | **Local model never verified before use.** `verify_provider_catalog` existed but was never called; a missing Ollama model was discovered only after a failed provider call. Cloud models have no catalog verification at all. | Fixed for local Ollama (localhost check, real transport only). Cloud models remain allowlist-only by design (no unapproved cloud calls) and are labelled UNVERIFIED. |
| F8 | **Log formatter redacted patterns only.** `RedactingFormatter` did not know the configured keys, so a key whose format matches no regex (e.g. a Requesty key) could reach the log if any path logged it without explicit redaction first. | Fixed — `configure_logger` now takes `extra_secrets`. |
| F9 | **Migration race.** `run_migrations` used a plain `INSERT` for the version row; two processes migrating concurrently could crash on the primary key. | Fixed — `INSERT OR IGNORE`. |
| F10 | **Bad env value bricks the app at import.** `float(os.getenv("CLAUDE_GRANT_USD"))` ran at class-definition time, so `CLAUDE_GRANT_USD=abc` raised `ValueError` during `import app.config`. Env was also frozen at import time. | Fixed — env read at instantiation, safe float parse with fallback to 0.0. |
| R1 | **Report showed `None` for completed jobs** when the jobs table was empty (`SUM` over zero rows is NULL). | Fixed — `COALESCE(..., 0)`. |
| R2 | **Benchmark printed the forensic report twice** in ollama NOT TESTED mode. | Fixed. |
| R3 | **`minute_usage` grew forever** (one row per provider per minute, never deleted). | Fixed — rows older than today are deleted on daily rollover. |
| R4 | **Stale fields on re-claim.** Re-claiming a FAILED job did not reset provider/model/actual/response/error fields. | Fixed (part of F3). |
| L1 | **Private prompts stored in plaintext** in the SQLite `jobs` table (the fingerprint is a hash, but `prompt_text` is stored in full). Treat the DB file as sensitive. | UNRESOLVED (documented; schema change out of scope). |
| L2 | **One provider's grant expiry halts everything**, including free local Ollama (the halt flag is global; test 6 encodes this). Fail-closed, but heavy-handed. | UNRESOLVED by design (documented). |
| L3 | **Model identifiers and the Claude price table are UNVERIFIED.** `gemini-3.5-flash-lite`, `claude-haiku-5-5`, `nvidia/nemotron-3-ultra-550b-a55b`, `google/gemma-4-31b-it`, `qwen2.5:7b-instruct-q4_K_M` (as a *configured* default — the model itself was verified absent on nova, §6) and the `$0.10/$0.50` per-M-token Claude rates are the project's own assertions. No live catalog or price sheet was checked (no cloud calls were made during the audit, per the assignment). All dollar figures in this codebase are only as good as that unverified rate table. | UNVERIFIED (cannot be resolved without cloud calls / a real grant). |
| L4 | **Free-tier daily caps are asserted, not confirmed** (Requesty 1.6M, OpenRouter 400K, Gemini 2M tokens/day in the seed data). | UNVERIFIED. |
| L5 | **README referenced `build_release.py`, which is not in the archive.** | Fixed — README rewritten with the real commands. |
| L6 | **No API keys, secrets, or credentials were present** in the archive, logs, or test fixtures (only fake test keys). No exfiltration or phone-home code was found in the audited paths. | VERIFIED (static inspection + test runs). |

## 4. What was already correct (verified, not changed)

- Atomic reservation under `BEGIN IMMEDIATE` — the 12-worker concurrency
  test holds (exactly 5 of 12 succeed at RPD 5). No overspend race found.
- Double settlement / double refund is impossible (status-guarded
  `WHERE status='RESERVED'` + early return); verified for both the
  failure path (existing test 4) and the success path (new test).
- Grant balances survive re-seeding (existing test 3); expired grants stay
  permanently disabled across restarts (existing test 6); the stored
  expiry is kept by `COALESCE`, so re-seeding cannot extend a grant.
- Paid OpenRouter models are blocked and halt the system (existing test 7).
- Secret redaction in logs and reports for the tested patterns (existing
  test 5) plus the new configured-keys coverage (F8 test).
- Provider adapters send keys in headers (never in URLs), enforce
  `allow_fallbacks: false` on OpenRouter, and redact errors.
- `personal_cash_spent_usd` is CHECK-constrained to 0.0 in the schema.

## 5. Modifications made (fixes F1–F10 + R1–R4)

- **F1** `benchmarks/run_audit_benchmark.py`: sys.path bootstrap (fixes the
  `ModuleNotFoundError`); `--mode mock|ollama` and `--jobs N`; prints
  tokens/s; mock and real results strictly separated; ollama mode prints
  `NOT TESTED` and exits 2 when the model/server is unavailable.
- **F2** `app/router/orchestrator.py`: `recover_orphaned_reservations` is
  now called at the start of every job.
- **F3** same file: `claim_job_atomic` re-claims a `RUNNING` job older than
  `job_stale_sec` (new `EngineConfig.job_stale_sec`, default 600 s) and
  resets its stale fields; fresh in-flight jobs are still deduplicated.
- **F4** same file: unknown output usage (`output_tokens == 0`) is charged
  at the full reserved `max_output_tokens` instead of being refunded.
- **F5** same file + `app/accounting/zero_spend_guard.py`: exhausting all
  providers no longer sets a permanent halt (billing/402 still halts);
  added `clear_halt()` for explicit operator recovery.
- **F6** `app/providers/registry.py`: `seed_providers` now *replaces* the
  local allowlist entry instead of adding to it.
- **F7** orchestrator: with the real transport, the local Ollama model is
  verified against localhost `/api/tags` before any reservation; an
  unverified model is skipped (fail closed per provider, no halt).
- **F8** `app/security.py`: `configure_logger(log_path, extra_secrets=...)`;
  the orchestrator passes the configured keys.
- **F9** `app/db.py`: migration version insert is `INSERT OR IGNORE`.
- **F10** `app/config.py`: env read at instantiation via
  `default_factory`; safe float parsing for `CLAUDE_GRANT_USD`.
- **R1** `app/dashboard/audit_report.py`: `COALESCE` on completed count.
- **R2** benchmark: single report print on the NOT TESTED path.
- **R3** `zero_spend_guard._reset_daily_if_needed`: deletes stale
  `minute_usage` rows on day rollover.
- **R4** `claim_job_atomic`: re-claim resets stale attempt fields.
- **Docs**: `README.md` rewritten (real commands, guarantees, labels,
  honest limits). New test file `tests/test_audit_fixes.py` (18 tests,
  one per fix). Original test file untouched.

## 6. Real Ollama verification — VERIFIED (server present, NO model)

| Check | Result |
|---|---|
| This VM | No `ollama` binary; no server. NOT TESTED. |
| Nova (141.147.115.237, SSH read-only) | `ollama` 0.34.1 installed; `ollama serve` running since Dec 4 (pid 784) |
| Nova `ollama list` / `GET /api/tags` | **`{"models":[]}` — zero models installed** |
| Nova `ollama show qwen2.5:7b-instruct-q4_K_M` | `Error: model 'qwen2.5:7b-instruct-q4_K_M' not found` — the configured model is **VERIFIED UNAVAILABLE** |
| Nova hardware | 2 CPU; 11,932 MB RAM (8,498 MB available); disk 45 GB, **3.4 GB free (93% used)** — a 7B Q4 model (~4.7 GB download) does not fit on disk today |
| Real test prompt / real token counts / real tok/s | **NOT TESTED** — no model is installed, and no install/pull was performed (read-only assignment; also blocked by disk space) |
| Paid provider called during verification | None — only localhost `GET /api/tags` and `ollama list/show` |

The fixed benchmark's ollama mode was run against nova's real server via
an SSH port-forward (read-only `GET /api/tags` only): it correctly
reported `NOT TESTED` and exited 2. No mock numbers were substituted.

## 7. Benchmark results — VERIFIED

Mock mode (system `python3`, exact task command, no `PYTHONPATH`):

```
Mode: mock (SIMULATED/MOCK TRANSPORT — no model ran)
Jobs: 200 in 0.0581s (3440.0 jobs/s)
Simulated tokens: 400000 (6,879,934.0 SIMULATED tokens/s — orchestration overhead only)
Completed / Total Jobs  : 200 / 200
Processed Tokens        : 300000 in + 100000 out = 400000
Grant Credit Consumed   : $0.000000
Personal Cash Spent     : $0.00
```

Ollama mode: `NOT TESTED`, exit 2, on this VM and against nova's real
server. No real cloud results exist (no cloud calls were made).

## 8. The 500-million-token question — NOT DEMONSTRATED

- **Measured real throughput: none.** No real inference was measured
  anywhere (no model installed on the only Ollama host). There is no
  measured tokens/sec figure to extrapolate from.
- The mock figure (~6.5–6.9M SIMULATED tokens/s) measures SQLite/Python
  orchestration overhead only. It says nothing about model inference
  and must never be quoted as throughput.
- The `500,000,000` in the seed data is a **configuration limit** for
  local Ollama (`tpd_limit`), not a measured capability.
- Config-derived arithmetic (exact arithmetic on the project's own
  asserted limits — **not measured**): the three cloud free tiers
  combined assert 4.0M tokens/day (1.6M + 0.4M + 2.0M), so 500M tokens
  would take **125 days** of perfect, uninterrupted free-tier usage —
  assuming those quotas are real (UNVERIFIED). Locally, 500M tokens in
  24 h would require a sustained **~5,787 tokens/s** for a full day.
- Illustrative time table (pure arithmetic on hypothetical sustained
  rates — **none of these rates were measured**):

  | Hypothetical sustained rate | Time for 500M tokens |
  |---|---|
  | 5 tok/s | ~1,157 days |
  | 10 tok/s | ~579 days |
  | 20 tok/s | ~289 days |
  | 50 tok/s | ~116 days |
  | 100 tok/s | ~58 days |

- Hardware reality on nova (the only Ollama host): 2 CPU, ~8.5 GB RAM
  free, **3.4 GB disk free** — the configured 7B Q4 model cannot even
  be downloaded today. Local 500M-token processing is **not
  demonstrable** in the current environment.
- **Verdict on the target: 500 million tokens is NOT DEMONSTRATED.**
  Nothing in the archive, the tests, or the live environment provides
  real evidence for it. The engine can orchestrate 500M *simulated*
  tokens; it cannot show 500M *real* tokens.

## 9. Test results — VERIFIED

`python3 -m pytest -v` (venv python, Python 3.12.3, pytest 9.2.0):
**25 passed in ~1.8 s** — 7 original adversarial tests (unchanged) + 18
new audit tests, one per fix (see `tests/test_audit_fixes.py`).

Environment note: this VM's system `python3` has no pytest
(PEP 668 externally-managed environment); pytest was installed into a
venv from the project's own `requirements.txt`. The task command
`python3 -m pytest -v` therefore works only where pytest is installed.
The benchmark command works with plain system `python3` (stdlib only).

## 10. Unresolved defects and limitations

1. Cloud model IDs and the Claude price table are UNVERIFIED (L3); the
   engine's dollar figures depend on that asserted rate table.
2. Free-tier daily caps are asserted, not confirmed (L4).
3. Private prompts are stored in plaintext in SQLite (L1).
4. A single provider's grant expiry halts all providers including local
   Ollama (L2, by design).
5. No real inference throughput was measured (no model installed); the
   500M target is NOT DEMONSTRATED (§8).
6. `verify_provider_catalog` supports only local Ollama and OpenRouter;
   Requesty/Gemini/Anthropic models cannot be live-verified by this code.
7. `settle_reservation` does not adjust `minute_usage` on settlement, so
   per-minute token counts stay at reserved (not actual) values — minor
   accounting inconsistency, no money impact.
8. A failed job still consumes its reserved daily/minute quota (by
   design — failed attempts count against rate limits).
9. The global halt flag is a single on/off switch with no per-provider
   granularity and no audit trail of who cleared it.

## 11. Final independent assessment — CONDITIONAL PASS

**The corrected code passes its tests and its zero-spend enforcement is
sound for what it controls.** The atomic reservation, settlement,
double-settlement protection, grant-expiry handling, paid-model blocking
and secret redaction all held under adversarial tests, and the five
demonstrated defects (D1–D5) are fixed and covered by new tests.

**But the product's headline claim fails:** there is no evidence in the
archive, the tests, or the live environment that this system can process
500 million real tokens at zero personal cost. The only Ollama host has
no model installed and too little free disk to install one; no real
inference throughput was ever measured; the cloud model IDs and prices
are unverified; and the free-tier quotas are asserted, not confirmed.

**Pass/fail: PASS as a zero-spend job router (fixed version); FAIL as a
demonstrated 500M-token engine.** Do not present the mock benchmark's
400,000 simulated tokens, or the 500M/day configuration limit, as
evidence of real 500M-token capability.
