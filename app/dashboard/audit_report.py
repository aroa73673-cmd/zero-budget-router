import sqlite3
from app.accounting.zero_spend_guard import is_halted
from app.security import redact_secrets


def render_forensic_report(conn: sqlite3.Connection) -> str:
    totals = conn.execute(
        """
        SELECT
            COUNT(*) AS total_jobs,
            COALESCE(SUM(CASE WHEN status = 'COMPLETED' THEN 1 ELSE 0 END), 0) AS completed_jobs,
            COALESCE(SUM(actual_input_tokens), 0) AS in_toks,
            COALESCE(SUM(actual_output_tokens), 0) AS out_toks,
            COALESCE(SUM(grant_value_used_usd), 0.0) AS grant_used,
            COALESCE(SUM(personal_cash_spent_usd), 0.0) AS cash_spent
        FROM jobs
        """
    ).fetchone()
    open_res = conn.execute("SELECT COUNT(*) AS c FROM reservations WHERE status = 'RESERVED'").fetchone()["c"]
    reason = conn.execute("SELECT value FROM system_flags WHERE key = 'halt_reason'").fetchone()["value"]
    return redact_secrets(
        "\n".join(
            [
                "=== FORENSIC ZERO-SPEND AUDIT SUMMARY ===",
                f"Zero-Spend Halted       : {is_halted(conn)} ({reason or 'OK'})",
                f"Open Reservations       : {open_res}",
                f"Completed / Total Jobs  : {totals['completed_jobs']} / {totals['total_jobs']}",
                f"Processed Tokens        : {totals['in_toks']} in + {totals['out_toks']} out = {totals['in_toks'] + totals['out_toks']}",
                f"Grant Credit Consumed   : ${totals['grant_used']:.6f}",
                f"Personal Cash Spent     : ${totals['cash_spent']:.2f}",
            ]
        )
    )
