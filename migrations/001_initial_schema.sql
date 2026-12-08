PRAGMA journal_mode = WAL;
PRAGMA foreign_keys = ON;

CREATE TABLE IF NOT EXISTS schema_migrations (
    version INTEGER PRIMARY KEY,
    applied_at TEXT NOT NULL
);

CREATE TABLE IF NOT EXISTS providers (
    provider_id TEXT PRIMARY KEY,
    display_name TEXT NOT NULL,
    is_local INTEGER NOT NULL CHECK (is_local IN (0, 1)),
    requires_grant_credit INTEGER NOT NULL CHECK (requires_grant_credit IN (0, 1)),
    trains_on_data INTEGER NOT NULL CHECK (trains_on_data IN (0, 1)),
    rpm_limit INTEGER NOT NULL CHECK (rpm_limit > 0),
    tpm_limit INTEGER NOT NULL CHECK (tpm_limit > 0),
    rpd_limit INTEGER NOT NULL CHECK (rpd_limit > 0),
    tpd_limit INTEGER NOT NULL CHECK (tpd_limit > 0),
    max_concurrency INTEGER NOT NULL CHECK (max_concurrency > 0),
    in_flight INTEGER NOT NULL DEFAULT 0 CHECK (in_flight >= 0),
    requests_used_today INTEGER NOT NULL DEFAULT 0 CHECK (requests_used_today >= 0),
    tokens_used_today INTEGER NOT NULL DEFAULT 0 CHECK (tokens_used_today >= 0),
    grant_initial_usd REAL NOT NULL DEFAULT 0.0 CHECK (grant_initial_usd >= 0.0),
    grant_credit_remaining_usd REAL NOT NULL DEFAULT 0.0 CHECK (grant_credit_remaining_usd >= 0.0),
    grant_expires_at TEXT,
    grant_permanently_disabled INTEGER NOT NULL DEFAULT 0 CHECK (grant_permanently_disabled IN (0, 1)),
    catalog_status TEXT NOT NULL DEFAULT 'UNCONFIRMED_CATALOG',
    last_reset_utc_day TEXT NOT NULL,
    enabled INTEGER NOT NULL DEFAULT 1 CHECK (enabled IN (0, 1))
);

CREATE TABLE IF NOT EXISTS minute_usage (
    provider_id TEXT NOT NULL,
    utc_minute TEXT NOT NULL,
    requests_count INTEGER NOT NULL DEFAULT 0,
    tokens_count INTEGER NOT NULL DEFAULT 0,
    PRIMARY KEY (provider_id, utc_minute),
    FOREIGN KEY (provider_id) REFERENCES providers(provider_id)
);

CREATE TABLE IF NOT EXISTS reservations (
    reservation_id TEXT PRIMARY KEY,
    task_id TEXT NOT NULL,
    provider_id TEXT NOT NULL,
    model_id TEXT NOT NULL,
    reserved_tokens INTEGER NOT NULL,
    reserved_grant_usd REAL NOT NULL,
    status TEXT NOT NULL CHECK (status IN ('RESERVED', 'COMMITTED', 'FAILED_COUNTED')),
    created_at TEXT NOT NULL,
    updated_at TEXT NOT NULL,
    FOREIGN KEY (provider_id) REFERENCES providers(provider_id)
);

CREATE TABLE IF NOT EXISTS jobs (
    job_id TEXT PRIMARY KEY,
    fingerprint TEXT UNIQUE NOT NULL,
    sensitivity TEXT NOT NULL CHECK (sensitivity IN ('private', 'public_ok')),
    complexity TEXT NOT NULL CHECK (complexity IN ('bulk', 'specialist_claude')),
    prompt_text TEXT NOT NULL,
    max_output_tokens INTEGER NOT NULL,
    provider_id TEXT,
    model_id TEXT,
    actual_input_tokens INTEGER NOT NULL DEFAULT 0,
    actual_output_tokens INTEGER NOT NULL DEFAULT 0,
    grant_value_used_usd REAL NOT NULL DEFAULT 0.0,
    personal_cash_spent_usd REAL NOT NULL DEFAULT 0.0 CHECK (personal_cash_spent_usd = 0.0),
    status TEXT NOT NULL CHECK (status IN ('RUNNING', 'COMPLETED', 'FAILED')),
    response_text TEXT,
    error_message TEXT,
    created_at TEXT NOT NULL,
    updated_at TEXT NOT NULL
);

CREATE TABLE IF NOT EXISTS system_flags (
    key TEXT PRIMARY KEY,
    value TEXT NOT NULL
);

INSERT OR IGNORE INTO system_flags (key, value) VALUES ('zero_spend_halted', 'false');
INSERT OR IGNORE INTO system_flags (key, value) VALUES ('halt_reason', '');
