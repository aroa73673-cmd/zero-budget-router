import os
from dataclasses import dataclass, field
from pathlib import Path


def _env_float(name: str, default: float) -> float:
    """Parse a float env var; a malformed value falls back to the default
    instead of crashing the process at import time (AUDIT FIX F10)."""
    try:
        return float(os.getenv(name, str(default)))
    except (TypeError, ValueError):
        return default


def _env_bool(name: str, default: bool) -> bool:
    return os.getenv(name, "true" if default else "false").lower() == "true"


@dataclass(frozen=True)
class EngineConfig:
    # AUDIT FIX F10: environment is read at instantiation time (via
    # default_factory), not at import time. A bad CLAUDE_GRANT_USD value
    # previously raised ValueError during `import app.config`, bricking
    # the whole engine before any code could run.
    db_path: Path = field(default_factory=lambda: Path(os.getenv("DB_PATH", "./data/zero_budget_audit.db")))
    log_path: Path = field(default_factory=lambda: Path(os.getenv("LOG_PATH", "./logs/engine.log")))
    ollama_base_url: str = field(default_factory=lambda: os.getenv("OLLAMA_BASE_URL", "http://127.0.0.1:11434"))
    ollama_model: str = field(default_factory=lambda: os.getenv("OLLAMA_MODEL", "qwen2.5:7b-instruct-q4_K_M"))
    requesty_api_key: str = field(default_factory=lambda: os.getenv("REQUESTY_API_KEY", ""))
    openrouter_api_key: str = field(default_factory=lambda: os.getenv("OPENROUTER_API_KEY", ""))
    gemini_api_key: str = field(default_factory=lambda: os.getenv("GEMINI_API_KEY", ""))
    anthropic_api_key: str = field(default_factory=lambda: os.getenv("ANTHROPIC_API_KEY", ""))
    claude_grant_usd: float = field(default_factory=lambda: _env_float("CLAUDE_GRANT_USD", 0.0))
    claude_grant_expires_at: str | None = field(default_factory=lambda: os.getenv("CLAUDE_GRANT_EXPIRES_AT") or None)
    enable_local_ollama: bool = field(default_factory=lambda: _env_bool("ENABLE_LOCAL_OLLAMA", True))
    enable_cloud_free_tiers: bool = field(default_factory=lambda: _env_bool("ENABLE_CLOUD_FREE_TIERS", False))
    reservation_timeout_sec: int = 180
    # AUDIT FIX F3: a job left RUNNING longer than this is treated as crashed
    # and may be re-claimed by a later submission of the same fingerprint.
    job_stale_sec: int = 600
