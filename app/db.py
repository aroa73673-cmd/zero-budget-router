import sqlite3
from datetime import datetime, timezone
from pathlib import Path


def connect_db(db_path: Path) -> sqlite3.Connection:
    db_path.parent.mkdir(parents=True, exist_ok=True)
    conn = sqlite3.connect(str(db_path), timeout=30.0, isolation_level=None, check_same_thread=False)
    conn.row_factory = sqlite3.Row
    conn.execute("PRAGMA journal_mode = WAL;")
    conn.execute("PRAGMA foreign_keys = ON;")
    conn.execute("PRAGMA busy_timeout = 30000;")
    return conn


def run_migrations(conn: sqlite3.Connection, migrations_dir: Path | None = None) -> None:
    mdir = migrations_dir or Path(__file__).resolve().parent.parent / "migrations"
    conn.execute(
        "CREATE TABLE IF NOT EXISTS schema_migrations (version INTEGER PRIMARY KEY, applied_at TEXT NOT NULL);"
    )
    applied = {int(r["version"]) for r in conn.execute("SELECT version FROM schema_migrations").fetchall()}
    for sql_file in sorted(mdir.glob("*.sql")):
        version = int(sql_file.name.split("_", 1)[0])
        if version not in applied:
            conn.executescript(sql_file.read_text(encoding="utf-8"))
            # AUDIT FIX F9: INSERT OR IGNORE so two processes migrating
            # concurrently cannot crash each other on the PRIMARY KEY when
            # the other one recorded the same version first.
            conn.execute(
                "INSERT OR IGNORE INTO schema_migrations (version, applied_at) VALUES (?, ?)",
                (version, datetime.now(timezone.utc).isoformat()),
            )
