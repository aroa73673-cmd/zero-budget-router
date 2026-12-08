import logging
import re
from pathlib import Path

_SECRET_PATTERNS = [
    re.compile(r"sk-ant-[A-Za-z0-9\-_]{6,}"),
    re.compile(r"sk-or-v1-[A-Za-z0-9]{6,}"),
    re.compile(r"AIza[0-9A-Za-z\-_]{10,}"),
    re.compile(r"Bearer\s+[A-Za-z0-9\-_\.]{6,}", re.IGNORECASE),
    re.compile(r"([?&]key=)[^&\s]+", re.IGNORECASE),
]


def redact_secrets(text: str, extra_secrets: list[str] | None = None) -> str:
    redacted = text
    for secret in extra_secrets or []:
        if secret and len(secret) >= 4:
            redacted = redacted.replace(secret, "[REDACTED]")
    for pat in _SECRET_PATTERNS:
        redacted = pat.sub("[REDACTED]", redacted)
    return redacted


class RedactingFormatter(logging.Formatter):
    """Redacts known secret patterns AND the caller's configured keys.

    AUDIT FIX F8: the formatter previously only applied regex patterns, so
    a configured key whose format matches no pattern (e.g. a Requesty key)
    could reach the log file if any code path logged it without explicitly
    redacting first. The orchestrator now passes the configured keys here.
    """

    def __init__(self, fmt: str, extra_secrets: list[str] | None = None) -> None:
        super().__init__(fmt)
        self._extra_secrets = [s for s in (extra_secrets or []) if s and len(s) >= 4]

    def format(self, record: logging.LogRecord) -> str:
        return redact_secrets(super().format(record), extra_secrets=self._extra_secrets)


def configure_logger(log_path: Path, extra_secrets: list[str] | None = None) -> logging.Logger:
    log_path.parent.mkdir(parents=True, exist_ok=True)
    logger = logging.getLogger(f"zero_budget_audit.{log_path}")
    logger.setLevel(logging.INFO)
    if not logger.handlers:
        fh = logging.FileHandler(log_path, encoding="utf-8")
        fh.setFormatter(RedactingFormatter("%(asctime)s [%(levelname)s] %(message)s", extra_secrets=extra_secrets))
        logger.addHandler(fh)
    return logger
