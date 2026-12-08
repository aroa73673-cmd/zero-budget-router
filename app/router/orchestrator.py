import hashlib
import sqlite3
from datetime import datetime, timezone
from typing import Callable
from app.accounting.zero_spend_guard import (
    ZeroSpendViolationError,
    estimate_tokens_conservative,
    recover_orphaned_reservations,
    reserve_atomic,
    set_halt,
    settle_reservation,
)
from app.config import EngineConfig
from app.providers.adapters import CompletionResult, call_provider
from app.providers.registry import verify_provider_catalog
from app.security import configure_logger, redact_secrets

DEFAULT_MODEL_BY_PROVIDER: dict[str, str] = {
    "local_ollama": "qwen2.5:7b-instruct-q4_K_M",
    "requesty_free": "nvidia/nemotron-3-ultra-550b-a55b",
    "openrouter_free": "nvidia/nemotron-3-ultra-550b-a55b:free",
    "gemini_free": "gemini-3.5-flash-lite",
    "anthropic_grant": "claude-haiku-5-5",
}

# NOTE (audit): the model identifiers above and the prices in
# calculate_claude_haiku_5_5_cost_usd are UNVERIFIED — no live catalog or
# price sheet was checked during the audit (no cloud calls were made and
# the only Ollama host found has zero models installed). Treat every
# dollar figure as "per the project's own asserted rate table", not as a
# confirmed provider price. See AUDIT-REPORT.md.


def compute_job_fingerprint(complexity: str, sensitivity: str, prompt_text: str, max_output_tokens: int) -> str:
    raw = f"{complexity}|{sensitivity}|{max_output_tokens}|{prompt_text}".encode("utf-8")
    return hashlib.sha256(raw).hexdigest()


def _is_stale(iso_ts: str, stale_sec: int) -> bool:
    try:
        updated = datetime.fromisoformat(iso_ts)
    except (TypeError, ValueError):
        return False
    if updated.tzinfo is None:
        updated = updated.replace(tzinfo=timezone.utc)
    return (datetime.now(timezone.utc) - updated).total_seconds() > stale_sec


def claim_job_atomic(
    conn: sqlite3.Connection,
    job_id: str,
    fingerprint: str,
    sensitivity: str,
    complexity: str,
    prompt_text: str,
    max_output_tokens: int,
    stale_sec: int = 600,
) -> tuple[str, sqlite3.Row | None]:
    now_iso = datetime.now(timezone.utc).isoformat()
    conn.execute("BEGIN IMMEDIATE;")
    try:
        existing = conn.execute("SELECT * FROM jobs WHERE fingerprint = ?", (fingerprint,)).fetchone()
        if existing:
            if existing["status"] == "COMPLETED":
                conn.execute("COMMIT;")
                return "COMPLETED", existing
            if existing["status"] == "RUNNING":
                # AUDIT FIX F3: a RUNNING job whose worker crashed used to
                # stay IN_PROGRESS forever — every later submission of the
                # same fingerprint was turned away and the work never ran
                # (demonstrated with a 2-hour-old RUNNING row). A RUNNING
                # row older than stale_sec is a crashed worker: re-claim
                # it and clear the previous attempt's stale fields.
                if _is_stale(existing["updated_at"], stale_sec):
                    conn.execute(
                        """
                        UPDATE jobs
                        SET job_id = ?, status = 'RUNNING',
                            provider_id = NULL, model_id = NULL,
                            actual_input_tokens = 0, actual_output_tokens = 0,
                            grant_value_used_usd = 0.0,
                            response_text = NULL, error_message = NULL,
                            updated_at = ?
                        WHERE fingerprint = ?
                        """,
                        (job_id, now_iso, fingerprint),
                    )
                    conn.execute("COMMIT;")
                    return "CLAIMED", None
                conn.execute("COMMIT;")
                return "IN_PROGRESS", existing
            conn.execute(
                "UPDATE jobs SET job_id = ?, status = 'RUNNING', updated_at = ? WHERE fingerprint = ?",
                (job_id, now_iso, fingerprint),
            )
            conn.execute("COMMIT;")
            return "CLAIMED", None

        conn.execute(
            """
            INSERT INTO jobs (
                job_id, fingerprint, sensitivity, complexity, prompt_text,
                max_output_tokens, status, created_at, updated_at
            ) VALUES (?, ?, ?, ?, ?, ?, 'RUNNING', ?, ?)
            """,
            (job_id, fingerprint, sensitivity, complexity, prompt_text, max_output_tokens, now_iso, now_iso),
        )
        conn.execute("COMMIT;")
        return "CLAIMED", None
    except Exception:
        if conn.in_transaction:
            conn.execute("ROLLBACK;")
        raise


def _local_model_available(conn: sqlite3.Connection, cfg: EngineConfig, model_id: str) -> bool:
    """AUDIT FIX F7: verify the configured Ollama model is actually
    installed (localhost /api/tags) before reserving quota and calling it.
    The original code never called verify_provider_catalog anywhere, so a
    missing model was only discovered after a failed provider call. Any
    failure here is treated as 'not verified' — fail closed per provider.
    Only the local path is verified live: cloud catalogs are deliberately
    NOT called (no unapproved cloud calls), so cloud models stay
    allowlist-only and are labelled UNVERIFIED in the audit report."""
    try:
        return verify_provider_catalog(conn, "local_ollama", model_id, cfg) == "VERIFIED_LIVE"
    except Exception:
        return False


def execute_zero_spend_job(
    conn: sqlite3.Connection,
    cfg: EngineConfig,
    job_id: str,
    prompt_text: str,
    complexity: str = "bulk",
    sensitivity: str = "private",
    max_output_tokens: int = 256,
    transport_fn: Callable[[str, str, str, int, EngineConfig], CompletionResult] = call_provider,
) -> dict:
    secrets = [cfg.requesty_api_key, cfg.openrouter_api_key, cfg.gemini_api_key, cfg.anthropic_api_key]
    # AUDIT FIX F8: the logger now also redacts the configured keys, so a
    # key that matches no regex pattern cannot leak through a log line.
    logger = configure_logger(cfg.log_path, extra_secrets=secrets)
    fp = compute_job_fingerprint(complexity, sensitivity, prompt_text, max_output_tokens)

    # AUDIT FIX F2: recover reservations orphaned by crashed workers.
    # recover_orphaned_reservations existed but was never called anywhere
    # in the production flow, so a crashed job's reservation (and its
    # grant deduction) stayed open indefinitely. Recovery is idempotent
    # and runs under its own BEGIN IMMEDIATE transaction.
    recover_orphaned_reservations(conn, timeout_sec=cfg.reservation_timeout_sec)

    claim_state, existing = claim_job_atomic(
        conn, job_id, fp, sensitivity, complexity, prompt_text, max_output_tokens,
        stale_sec=cfg.job_stale_sec,
    )
    if claim_state == "COMPLETED" and existing is not None:
        return {
            "job_id": existing["job_id"],
            "deduplicated": True,
            "in_progress": False,
            "provider_id": existing["provider_id"],
            "model_id": existing["model_id"],
            "text": existing["response_text"],
            "personal_cash_spent_usd": 0.0,
        }
    if claim_state == "IN_PROGRESS" and existing is not None:
        return {
            "job_id": existing["job_id"],
            "deduplicated": True,
            "in_progress": True,
            "provider_id": existing["provider_id"],
            "model_id": existing["model_id"],
            "text": "",
            "personal_cash_spent_usd": 0.0,
        }

    est_in = estimate_tokens_conservative(prompt_text)
    candidates = (
        ["anthropic_grant", "local_ollama", "requesty_free", "openrouter_free", "gemini_free"]
        if complexity == "specialist_claude"
        else ["local_ollama", "requesty_free", "openrouter_free", "gemini_free"]
    )
    models = {**DEFAULT_MODEL_BY_PROVIDER, "local_ollama": cfg.ollama_model}

    last_err = "No eligible zero-cost provider available."
    for pid in candidates:
        model_id = models[pid]
        # AUDIT FIX F7: with the real transport, do not reserve quota for
        # a local model that is not installed. Mock transports (tests and
        # the mock benchmark) skip this check by design.
        if transport_fn is call_provider and pid == "local_ollama":
            if not _local_model_available(conn, cfg, model_id):
                last_err = f"Local Ollama model '{model_id}' is not installed/verified; skipping."
                logger.warning("MODEL_UNVERIFIED job=%s provider=%s model=%s", job_id, pid, model_id)
                continue
        try:
            res_id, _est_grant, alerts = reserve_atomic(
                conn=conn,
                task_id=job_id,
                provider_id=pid,
                model_id=model_id,
                sensitivity=sensitivity,
                est_input_tokens=est_in,
                max_output_tokens=max_output_tokens,
            )
            for a in alerts:
                logger.warning(a)
        except ZeroSpendViolationError as exc:
            last_err = redact_secrets(str(exc), extra_secrets=secrets)
            continue

        try:
            result = transport_fn(pid, model_id, prompt_text, max_output_tokens, cfg)
            actual_in = result.input_tokens or est_in
            # AUDIT FIX F4: when the provider reports no output usage
            # (0 / omitted), the old code settled with actual_out = 0 and
            # refunded the ENTIRE reserved output portion — even though
            # the output tokens were actually generated and (for grant
            # providers) billed. Unverified usage is never refunded:
            # charge the full reserved output amount instead.
            actual_out = result.output_tokens or max_output_tokens
            grant_used = settle_reservation(conn, res_id, True, actual_in, actual_out)
            conn.execute(
                """
                UPDATE jobs
                SET status = 'COMPLETED',
                    provider_id = ?,
                    model_id = ?,
                    actual_input_tokens = ?,
                    actual_output_tokens = ?,
                    grant_value_used_usd = ?,
                    personal_cash_spent_usd = 0.0,
                    response_text = ?,
                    updated_at = ?
                WHERE fingerprint = ?
                """,
                (pid, model_id, actual_in, actual_out, grant_used, result.text, datetime.now(timezone.utc).isoformat(), fp),
            )
            logger.info("COMPLETED job=%s provider=%s model=%s in=%d out=%d cash=$0.00", job_id, pid, model_id, actual_in, actual_out)
            return {
                "job_id": job_id,
                "deduplicated": False,
                "in_progress": False,
                "provider_id": pid,
                "model_id": model_id,
                "text": result.text,
                "input_tokens": actual_in,
                "output_tokens": actual_out,
                "personal_cash_spent_usd": 0.0,
            }
        except Exception as exc:
            # A failure to record the refund must not mask the provider
            # error; the reservation is picked up by orphan recovery on
            # the next job (AUDIT FIX F2).
            try:
                settle_reservation(conn, res_id, False)
            except Exception as settle_exc:  # noqa: BLE001 - logged, orphan recovery covers it
                logger.warning("SETTLE_FAILED job=%s provider=%s err=%s", job_id, pid, redact_secrets(str(settle_exc), extra_secrets=secrets))
            last_err = redact_secrets(str(exc), extra_secrets=secrets)
            logger.warning("PROVIDER_ERROR job=%s provider=%s err=%s", job_id, pid, last_err)
            status_code = getattr(exc, "status_code", 0)
            if status_code == 402 or "billing" in last_err.lower() or "payment required" in last_err.lower():
                conn.execute("BEGIN IMMEDIATE;")
                set_halt(conn, f"Billing/402 response from '{pid}'.")
                conn.execute("COMMIT;")
                break
            continue

    safe_err = redact_secrets(last_err, extra_secrets=secrets)
    conn.execute("BEGIN IMMEDIATE;")
    conn.execute(
        "UPDATE jobs SET status = 'FAILED', error_message = ?, updated_at = ? WHERE fingerprint = ?",
        (safe_err, datetime.now(timezone.utc).isoformat(), fp),
    )
    # AUDIT FIX F5: exhausting all providers no longer sets a permanent
    # global halt. The old code halted the whole system when every
    # provider failed — including a purely transient outage (e.g. Ollama
    # not running) — and there was no clear_halt, so the engine could
    # never process another job without hand-editing the database
    # (demonstrated). A halt is a billing/paid-usage response, not a
    # "nothing is reachable right now" response; billing still halts
    # above, and operators can clear a halt via clear_halt().
    conn.execute("COMMIT;")
    raise ZeroSpendViolationError(f"Zero-spend guard halted execution: {safe_err}")
