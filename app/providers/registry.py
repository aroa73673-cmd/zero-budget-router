import json
import sqlite3
import urllib.request
from datetime import datetime, timezone
from app.config import EngineConfig

FREE_MODEL_ALLOWLIST: dict[str, set[str]] = {
    "local_ollama": set(),
    "requesty_free": {
        "nvidia/nemotron-3-ultra-550b-a55b",
        "google/gemma-4-31b-it",
    },
    "openrouter_free": {
        "nvidia/nemotron-3-ultra-550b-a55b:free",
        "openrouter/free",
    },
    "gemini_free": {
        "gemini-3.5-flash-lite",
    },
    "anthropic_grant": {
        "claude-haiku-5-5",
    },
}


def seed_providers(conn: sqlite3.Connection, cfg: EngineConfig) -> None:
    today_utc = datetime.now(timezone.utc).strftime("%Y-%m-%d")
    # AUDIT FIX F6: REPLACE the local allowlist entry instead of adding to
    # it. The old code only ever added, so a model removed from the config
    # stayed approved forever (demonstrated: seeding model-a, then model-b
    # left both approved). The allowlist must mirror the current config.
    FREE_MODEL_ALLOWLIST["local_ollama"] = {cfg.ollama_model}
    grant_init = max(0.0, cfg.claude_grant_usd)

    rows = [
        ("local_ollama", "Local Ollama (Existing Hardware)", 1, 0, 0, 10_000, 10_000_000, 1_000_000, 500_000_000, 2, 0.0, 0.0, None, today_utc, 1 if cfg.enable_local_ollama else 0),
        ("requesty_free", "Requesty Free Tier (200 RPD)", 0, 0, 1, 20, 200_000, 200, 1_600_000, 2, 0.0, 0.0, None, today_utc, 1 if (cfg.enable_cloud_free_tiers and cfg.requesty_api_key) else 0),
        ("openrouter_free", "OpenRouter :free Tier (50 RPD)", 0, 0, 1, 20, 200_000, 50, 400_000, 1, 0.0, 0.0, None, today_utc, 1 if (cfg.enable_cloud_free_tiers and cfg.openrouter_api_key) else 0),
        ("gemini_free", "Google AI Studio Free (gemini-3.5-flash-lite)", 0, 0, 1, 10, 250_000, 250, 2_000_000, 1, 0.0, 0.0, None, today_utc, 1 if (cfg.enable_cloud_free_tiers and cfg.gemini_api_key) else 0),
        ("anthropic_grant", "Anthropic Claude API (Verified Grant Only)", 0, 1, 0, 50, 500_000, 4_000, 2_000_000, 1, grant_init, grant_init, cfg.claude_grant_expires_at, today_utc, 1 if (grant_init > 0.0 and cfg.anthropic_api_key) else 0),
    ]
    conn.executemany(
        """
        INSERT INTO providers (
            provider_id, display_name, is_local, requires_grant_credit, trains_on_data,
            rpm_limit, tpm_limit, rpd_limit, tpd_limit, max_concurrency,
            grant_initial_usd, grant_credit_remaining_usd, grant_expires_at,
            last_reset_utc_day, enabled
        ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
        ON CONFLICT(provider_id) DO UPDATE SET
            display_name=excluded.display_name,
            rpm_limit=excluded.rpm_limit,
            tpm_limit=excluded.tpm_limit,
            rpd_limit=excluded.rpd_limit,
            tpd_limit=excluded.tpd_limit,
            max_concurrency=excluded.max_concurrency,
            grant_expires_at=COALESCE(providers.grant_expires_at, excluded.grant_expires_at),
            enabled=CASE
                WHEN providers.grant_permanently_disabled = 1 THEN 0
                WHEN providers.requires_grant_credit = 1 AND providers.grant_credit_remaining_usd <= 0.0 THEN 0
                ELSE excluded.enabled
            END
        """,
        rows,
    )


def verify_provider_catalog(conn: sqlite3.Connection, provider_id: str, model_id: str, cfg: EngineConfig) -> str:
    """Queries live provider catalog where supported; returns VERIFIED_LIVE or UNCONFIRMED_CATALOG."""
    status = "UNCONFIRMED_CATALOG"
    try:
        if provider_id == "local_ollama":
            req = urllib.request.Request(f"{cfg.ollama_base_url.rstrip('/')}/api/tags", method="GET")
            with urllib.request.urlopen(req, timeout=5.0) as resp:
                data = json.loads(resp.read().decode("utf-8"))
                names = {m.get("name", "") for m in data.get("models", [])}
                if model_id in names or f"{model_id}:latest" in names:
                    status = "VERIFIED_LIVE"
        elif provider_id == "openrouter_free":
            req = urllib.request.Request("https://openrouter.ai/api/v1/models", method="GET")
            with urllib.request.urlopen(req, timeout=8.0) as resp:
                data = json.loads(resp.read().decode("utf-8"))
                ids = {m.get("id", "") for m in data.get("data", [])}
                if model_id in ids:
                    status = "VERIFIED_LIVE"
    except Exception:
        status = "UNCONFIRMED_CATALOG"

    conn.execute("UPDATE providers SET catalog_status = ? WHERE provider_id = ?", (status, provider_id))
    return status
