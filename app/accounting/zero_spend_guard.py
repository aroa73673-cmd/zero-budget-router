import math
import sqlite3
import uuid
from datetime import datetime, timedelta, timezone
from app.providers.registry import FREE_MODEL_ALLOWLIST


class ZeroSpendViolationError(RuntimeError):
    pass


class CreditExpiredAlert(ZeroSpendViolationError):
    pass


def estimate_tokens_conservative(text: str) -> int:
    if not text:
        return 0
    return int(math.ceil(len(text) / 3.0)) + 32


def calculate_claude_haiku_5_5_cost_usd(input_tokens: int, output_tokens: int, use_batch: bool = False) -> float:
    if input_tokens <= 100_000:
        in_rate, out_rate = (0.05, 0.25) if use_batch else (0.10, 0.50)
    else:
        in_rate, out_rate = (0.25, 1.25) if use_batch else (0.50, 2.50)
    return round((input_tokens / 1_000_000.0) * in_rate + (output_tokens / 1_000_000.0) * out_rate, 8)


def is_halted(conn: sqlite3.Connection) -> bool:
    row = conn.execute("SELECT value FROM system_flags WHERE key = 'zero_spend_halted'").fetchone()
    return bool(row and row["value"].lower() == "true")


def set_halt(conn: sqlite3.Connection, reason: str) -> None:
    conn.execute("INSERT OR REPLACE INTO system_flags (key, value) VALUES ('zero_spend_halted', 'true')")
    conn.execute("INSERT OR REPLACE INTO system_flags (key, value) VALUES ('halt_reason', ?)", (reason,))


def clear_halt(conn: sqlite3.Connection, reason: str = "") -> None:
    """AUDIT FIX F5: the engine previously had no way back from a halt —
    once set (even by a transient failure), every later job failed until
    someone edited the database by hand. Operators clear a halt explicitly
    after investigating the recorded reason; clearing never refunds money
    or resets balances, it only re-enables processing."""
    conn.execute("INSERT OR REPLACE INTO system_flags (key, value) VALUES ('zero_spend_halted', 'false')")
    conn.execute("INSERT OR REPLACE INTO system_flags (key, value) VALUES ('halt_reason', ?)", (reason,))


def _reset_daily_if_needed(conn: sqlite3.Connection, now: datetime) -> None:
    today = now.strftime("%Y-%m-%d")
    conn.execute(
        """
        UPDATE providers
        SET requests_used_today = 0,
            tokens_used_today = 0,
            last_reset_utc_day = ?
        WHERE last_reset_utc_day != ?
        """,
        (today, today),
    )
    # AUDIT FIX: minute_usage rows are only ever read for the current
    # minute, but nothing ever deleted them, so the table grew by one row
    # per provider per minute forever. Drop rows from previous days when
    # the daily counters roll over.
    conn.execute("DELETE FROM minute_usage WHERE utc_minute < ?", (f"{today}T00:00",))


def recover_orphaned_reservations(conn: sqlite3.Connection, timeout_sec: int = 180) -> int:
    cutoff = (datetime.now(timezone.utc) - timedelta(seconds=timeout_sec)).isoformat()
    conn.execute("BEGIN IMMEDIATE;")
    try:
        stale = conn.execute(
            "SELECT reservation_id, provider_id, reserved_grant_usd FROM reservations WHERE status = 'RESERVED' AND created_at < ?",
            (cutoff,),
        ).fetchall()
        for r in stale:
            conn.execute(
                """
                UPDATE providers
                SET in_flight = MAX(0, in_flight - 1),
                    grant_credit_remaining_usd = ROUND(grant_credit_remaining_usd + ?, 8)
                WHERE provider_id = ?
                """,
                (float(r["reserved_grant_usd"]), r["provider_id"]),
            )
            conn.execute(
                "UPDATE reservations SET status = 'FAILED_COUNTED', updated_at = ? WHERE reservation_id = ? AND status = 'RESERVED'",
                (datetime.now(timezone.utc).isoformat(), r["reservation_id"]),
            )
        conn.execute("COMMIT;")
        return len(stale)
    except Exception:
        if conn.in_transaction:
            conn.execute("ROLLBACK;")
        raise


def reserve_atomic(
    conn: sqlite3.Connection,
    task_id: str,
    provider_id: str,
    model_id: str,
    sensitivity: str,
    est_input_tokens: int,
    max_output_tokens: int,
) -> tuple[str, float, list[str]]:
    if is_halted(conn):
        raise ZeroSpendViolationError("System halted under zero-spend guard.")

    allowed = FREE_MODEL_ALLOWLIST.get(provider_id)
    if allowed is None or model_id not in allowed:
        conn.execute("BEGIN IMMEDIATE;")
        set_halt(conn, f"Blocked unapproved model '{model_id}' on '{provider_id}'.")
        conn.execute("COMMIT;")
        raise ZeroSpendViolationError(f"Model '{model_id}' is not in the free allowlist for '{provider_id}'.")

    if provider_id == "openrouter_free" and not (model_id.endswith(":free") or model_id == "openrouter/free"):
        conn.execute("BEGIN IMMEDIATE;")
        set_halt(conn, f"Blocked paid OpenRouter model '{model_id}'.")
        conn.execute("COMMIT;")
        raise ZeroSpendViolationError("Paid OpenRouter model blocked.")

    now = datetime.now(timezone.utc)
    now_iso = now.isoformat()
    minute_key = now.strftime("%Y-%m-%dT%H:%M")
    total_est_tokens = est_input_tokens + max_output_tokens
    est_grant_usd = (
        calculate_claude_haiku_5_5_cost_usd(est_input_tokens, max_output_tokens, use_batch=False)
        if provider_id == "anthropic_grant"
        else 0.0
    )

    conn.execute("BEGIN IMMEDIATE;")
    try:
        if is_halted(conn):
            raise ZeroSpendViolationError("System halted under zero-spend guard.")
        _reset_daily_if_needed(conn, now)

        p = conn.execute("SELECT * FROM providers WHERE provider_id = ?", (provider_id,)).fetchone()
        if not p or not p["enabled"] or int(p["grant_permanently_disabled"]) == 1:
            raise ZeroSpendViolationError(f"Provider '{provider_id}' is disabled.")

        if sensitivity == "private" and int(p["trains_on_data"]) == 1:
            raise ZeroSpendViolationError(f"Privacy rule blocks '{sensitivity}' data on '{provider_id}'.")

        alerts: list[str] = []
        if int(p["requires_grant_credit"]) == 1:
            exp_raw = p["grant_expires_at"]
            if exp_raw:
                exp_dt = datetime.fromisoformat(exp_raw)
                if exp_dt <= now:
                    conn.execute(
                        "UPDATE providers SET enabled = 0, grant_permanently_disabled = 1 WHERE provider_id = ?",
                        (provider_id,),
                    )
                    set_halt(conn, f"Grant credits for '{provider_id}' expired at {exp_raw}.")
                    conn.execute("COMMIT;")
                    raise CreditExpiredAlert(f"Grant credits expired at {exp_raw}.")
                days_left = (exp_dt - now).days
                if days_left <= 7:
                    alerts.append(f"ALERT: '{provider_id}' grant expires in {days_left} day(s).")

            remaining = float(p["grant_credit_remaining_usd"])
            if remaining <= 0.0 or est_grant_usd > remaining:
                conn.execute(
                    "UPDATE providers SET enabled = 0, grant_permanently_disabled = 1 WHERE provider_id = ?",
                    (provider_id,),
                )
                conn.execute("COMMIT;")
                raise ZeroSpendViolationError(f"Insufficient grant credit on '{provider_id}'.")

        if int(p["in_flight"]) >= int(p["max_concurrency"]):
            raise ZeroSpendViolationError(f"Concurrency limit reached on '{provider_id}'.")
        if int(p["requests_used_today"]) + 1 > int(p["rpd_limit"]):
            raise ZeroSpendViolationError(f"Daily RPD quota exhausted on '{provider_id}'.")
        if int(p["tokens_used_today"]) + total_est_tokens > int(p["tpd_limit"]):
            raise ZeroSpendViolationError(f"Daily TPD quota exhausted on '{provider_id}'.")

        m_row = conn.execute(
            "SELECT requests_count, tokens_count FROM minute_usage WHERE provider_id = ? AND utc_minute = ?",
            (provider_id, minute_key),
        ).fetchone()
        if (int(m_row["requests_count"]) if m_row else 0) + 1 > int(p["rpm_limit"]):
            raise ZeroSpendViolationError(f"Per-minute RPM limit reached on '{provider_id}'.")
        if (int(m_row["tokens_count"]) if m_row else 0) + total_est_tokens > int(p["tpm_limit"]):
            raise ZeroSpendViolationError(f"Per-minute TPM limit reached on '{provider_id}'.")

        res_id = str(uuid.uuid4())
        conn.execute(
            """
            UPDATE providers
            SET in_flight = in_flight + 1,
                requests_used_today = requests_used_today + 1,
                tokens_used_today = tokens_used_today + ?,
                grant_credit_remaining_usd = ROUND(grant_credit_remaining_usd - ?, 8)
            WHERE provider_id = ?
            """,
            (total_est_tokens, est_grant_usd, provider_id),
        )
        conn.execute(
            """
            INSERT INTO minute_usage (provider_id, utc_minute, requests_count, tokens_count)
            VALUES (?, ?, 1, ?)
            ON CONFLICT(provider_id, utc_minute) DO UPDATE SET
                requests_count = requests_count + 1,
                tokens_count = tokens_count + excluded.tokens_count
            """,
            (provider_id, minute_key, total_est_tokens),
        )
        conn.execute(
            """
            INSERT INTO reservations (
                reservation_id, task_id, provider_id, model_id,
                reserved_tokens, reserved_grant_usd, status, created_at, updated_at
            ) VALUES (?, ?, ?, ?, ?, ?, 'RESERVED', ?, ?)
            """,
            (res_id, task_id, provider_id, model_id, total_est_tokens, est_grant_usd, now_iso, now_iso),
        )
        conn.execute("COMMIT;")
        return res_id, est_grant_usd, alerts
    except CreditExpiredAlert:
        raise
    except Exception:
        if conn.in_transaction:
            conn.execute("ROLLBACK;")
        raise


def settle_reservation(
    conn: sqlite3.Connection,
    reservation_id: str,
    succeeded: bool,
    actual_input_tokens: int = 0,
    actual_output_tokens: int = 0,
) -> float:
    now_iso = datetime.now(timezone.utc).isoformat()
    conn.execute("BEGIN IMMEDIATE;")
    try:
        r = conn.execute("SELECT * FROM reservations WHERE reservation_id = ?", (reservation_id,)).fetchone()
        if not r or r["status"] != "RESERVED":
            conn.execute("COMMIT;")
            return 0.0

        pid = r["provider_id"]
        reserved_toks = int(r["reserved_tokens"])
        reserved_usd = float(r["reserved_grant_usd"])

        if succeeded:
            actual_toks = actual_input_tokens + actual_output_tokens
            actual_usd = (
                calculate_claude_haiku_5_5_cost_usd(actual_input_tokens, actual_output_tokens, use_batch=False)
                if pid == "anthropic_grant"
                else 0.0
            )
            tok_delta = actual_toks - reserved_toks
            usd_refund = round(reserved_usd - actual_usd, 8)
            p_row = conn.execute("SELECT grant_credit_remaining_usd FROM providers WHERE provider_id = ?", (pid,)).fetchone()
            new_rem = round(float(p_row["grant_credit_remaining_usd"]) + usd_refund, 8)
            if pid == "anthropic_grant" and new_rem < 0.0:
                set_halt(conn, f"Actual token cost exceeded reserved grant balance on '{pid}'.")
                new_rem = 0.0
            conn.execute(
                """
                UPDATE providers
                SET in_flight = MAX(0, in_flight - 1),
                    tokens_used_today = MAX(0, tokens_used_today + ?),
                    grant_credit_remaining_usd = ?
                WHERE provider_id = ?
                """,
                (tok_delta, max(0.0, new_rem), pid),
            )
            conn.execute(
                "UPDATE reservations SET status = 'COMMITTED', updated_at = ? WHERE reservation_id = ? AND status = 'RESERVED'",
                (now_iso, reservation_id),
            )
            conn.execute("COMMIT;")
            return actual_usd
        else:
            conn.execute(
                """
                UPDATE providers
                SET in_flight = MAX(0, in_flight - 1),
                    grant_credit_remaining_usd = ROUND(grant_credit_remaining_usd + ?, 8)
                WHERE provider_id = ?
                """,
                (reserved_usd, pid),
            )
            conn.execute(
                "UPDATE reservations SET status = 'FAILED_COUNTED', updated_at = ? WHERE reservation_id = ? AND status = 'RESERVED'",
                (now_iso, reservation_id),
            )
            conn.execute("COMMIT;")
            return 0.0
    except Exception:
        if conn.in_transaction:
            conn.execute("ROLLBACK;")
        raise
