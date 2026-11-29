"""Runtime configuration, validation, and secret-safe logging."""

from __future__ import annotations

from dataclasses import dataclass
import logging
import os
import re
import sys
from typing import Iterable, Mapping
from urllib.parse import urlparse

VALID_JOIN_MODES = ("AUTO", "MANUAL", "OFF")
VALID_INTAKE_MODES = ("ALL", "TEMPLATE")

_ORG_RE = re.compile(r"^[A-Za-z0-9](?:[A-Za-z0-9-]{0,37}[A-Za-z0-9])?$")
_REPO_RE = re.compile(r"^[A-Za-z0-9_.-]+/[A-Za-z0-9_.-]+$")
_TOKEN_PATTERNS = (
    re.compile(r"\bgh[pousr]_[A-Za-z0-9_]{10,}\b"),
    re.compile(r"\bgithub_pat_[A-Za-z0-9_]{10,}\b"),
    re.compile(
        r"-----BEGIN [A-Z0-9 ]*PRIVATE KEY-----[\s\S]*?-----END [A-Z0-9 ]*PRIVATE KEY-----"
    ),
)


class ConfigurationError(ValueError):
    """Raised when required configuration is missing or invalid."""


@dataclass(frozen=True)
class AppConfig:
    """Validated runtime configuration for invitation automation."""

    organization: str
    repository: str
    join_mode: str
    intake_mode: str = "ALL"
    max_retries: int = 5
    invitation_delay_seconds: float = 2.0
    queue_batch_size: int = 20
    queue_process_interval: int = 15
    lock_stale_seconds: int = 600
    max_retry_delay_seconds: float = 60.0
    app_id: int | None = None
    api_base_url: str = "https://api.github.com"

    @property
    def repo_owner(self) -> str:
        return self.repository.split("/", 1)[0]

    @property
    def repo_name(self) -> str:
        return self.repository.split("/", 1)[1]


def parse_join_mode(raw: str | None) -> str:
    """Validate JOIN_MODE strictly against AUTO, MANUAL, or OFF."""
    if raw is None:
        raise ConfigurationError("JOIN_MODE is missing")
    value = raw.strip()
    if value not in VALID_JOIN_MODES:
        raise ConfigurationError(
            f"JOIN_MODE must be one of {VALID_JOIN_MODES}, got {value!r}"
        )
    return value


def parse_intake_mode(raw: str | None) -> str:
    """Validate optional INTAKE_MODE (ALL or TEMPLATE), defaulting to ALL."""
    if raw is None or not raw.strip():
        return "ALL"
    value = raw.strip()
    if value not in VALID_INTAKE_MODES:
        raise ConfigurationError(
            f"INTAKE_MODE must be one of {VALID_INTAKE_MODES}, got {value!r}"
        )
    return value


def parse_positive_int(
    raw: str | None, name: str, default: int, minimum: int = 1, maximum: int = 1000
) -> int:
    """Parse a bounded positive integer from an optional environment variable."""
    if raw is None or not raw.strip():
        return default
    text = raw.strip()
    if not text.isdigit():
        raise ConfigurationError(f"{name} must be an integer, got {text!r}")
    value = int(text)
    if value < minimum or value > maximum:
        raise ConfigurationError(
            f"{name} must be between {minimum} and {maximum}, got {value}"
        )
    return value


def parse_non_negative_float(
    raw: str | None, name: str, default: float, maximum: float = 300.0
) -> float:
    """Parse a bounded non-negative float from an optional environment variable."""
    if raw is None or not raw.strip():
        return default
    text = raw.strip()
    try:
        value = float(text)
    except ValueError as exc:
        raise ConfigurationError(f"{name} must be a number, got {text!r}") from exc
    if value != value or value < 0.0 or value > maximum:
        raise ConfigurationError(
            f"{name} must be between 0 and {maximum}, got {text!r}"
        )
    return value


def validate_organization(raw: str | None) -> str:
    """Validate target GitHub organization slug."""
    if raw is None or not raw.strip():
        raise ConfigurationError("ORGANIZATION is missing")
    org = raw.strip()
    if not _ORG_RE.match(org):
        raise ConfigurationError(f"ORGANIZATION is not a valid GitHub slug: {org!r}")
    return org


def validate_repository(raw: str | None) -> str:
    """Validate owner/repo repository identifier."""
    if raw is None or not raw.strip():
        raise ConfigurationError("GITHUB_REPOSITORY is missing")
    repo = raw.strip()
    if not _REPO_RE.match(repo):
        raise ConfigurationError(
            f"GITHUB_REPOSITORY must be in 'owner/repo' format, got {repo!r}"
        )
    return repo


def validate_api_base_url(raw: str | None) -> str:
    """Validate GitHub REST API base URL."""
    if raw is None or not raw.strip():
        return "https://api.github.com"
    url = raw.strip().rstrip("/")
    parsed = urlparse(url)
    is_https = parsed.scheme == "https" and bool(parsed.netloc)
    is_local_http = parsed.scheme == "http" and parsed.hostname == "127.0.0.1"
    if not (is_https or is_local_http):
        raise ConfigurationError(
            f"GITHUB_API_URL must use https://, got {url!r}"
        )
    return url


def load_config(environ: Mapping[str, str] | None = None) -> AppConfig:
    """Load and validate configuration from environment variables."""
    env = os.environ if environ is None else environ
    organization = validate_organization(env.get("ORGANIZATION"))
    repository = validate_repository(env.get("GITHUB_REPOSITORY"))
    join_mode = parse_join_mode(env.get("JOIN_MODE"))
    intake_mode = parse_intake_mode(env.get("INTAKE_MODE"))
    max_retries = parse_positive_int(
        env.get("MAX_RETRIES"), "MAX_RETRIES", default=5, minimum=1, maximum=20
    )
    invitation_delay_seconds = parse_non_negative_float(
        env.get("INVITATION_DELAY_SECONDS"),
        "INVITATION_DELAY_SECONDS",
        default=2.0,
        maximum=300.0,
    )
    queue_batch_size = parse_positive_int(
        env.get("QUEUE_BATCH_SIZE"), "QUEUE_BATCH_SIZE", default=20, minimum=1, maximum=100
    )
    queue_process_interval = parse_positive_int(
        env.get("QUEUE_PROCESS_INTERVAL"),
        "QUEUE_PROCESS_INTERVAL",
        default=15,
        minimum=1,
        maximum=1440,
    )
    lock_stale_seconds = parse_positive_int(
        env.get("LOCK_STALE_SECONDS"),
        "LOCK_STALE_SECONDS",
        default=600,
        minimum=30,
        maximum=3600,
    )
    app_id_raw = env.get("APP_ID")
    app_id: int | None = None
    if app_id_raw is not None and app_id_raw.strip():
        app_id = parse_positive_int(
            app_id_raw, "APP_ID", default=0, minimum=1, maximum=10**12
        )
    api_base_url = validate_api_base_url(env.get("GITHUB_API_URL"))
    return AppConfig(
        organization=organization,
        repository=repository,
        join_mode=join_mode,
        intake_mode=intake_mode,
        max_retries=max_retries,
        invitation_delay_seconds=invitation_delay_seconds,
        queue_batch_size=queue_batch_size,
        queue_process_interval=queue_process_interval,
        lock_stale_seconds=lock_stale_seconds,
        app_id=app_id,
        api_base_url=api_base_url,
    )


class SecretRedactingFilter(logging.Filter):
    """Redacts known secrets and GitHub token patterns from log records."""

    def __init__(self, secrets: Iterable[str] = ()) -> None:
        super().__init__()
        self._secrets = tuple(s for s in secrets if s and len(s) >= 4)

    def redact(self, text: str) -> str:
        masked = text
        for secret in self._secrets:
            masked = masked.replace(secret, "[REDACTED]")
        for pattern in _TOKEN_PATTERNS:
            masked = pattern.sub("[REDACTED]", masked)
        return masked

    def filter(self, record: logging.LogRecord) -> bool:
        try:
            rendered = self.redact(record.getMessage())
        except (TypeError, ValueError):
            rendered = self.redact(str(record.msg))
        record.msg = rendered
        record.args = ()
        return True


def configure_logging(secrets: Iterable[str] = (), level: int = logging.INFO) -> logging.Logger:
    """Configure stderr logger with secret redaction."""
    logger = logging.getLogger("org_inviter")
    logger.setLevel(level)
    logger.handlers.clear()
    logger.propagate = False

    handler = logging.StreamHandler(sys.stderr)
    handler.setLevel(level)
    handler.setFormatter(
        logging.Formatter("%(asctime)s %(levelname)s [%(name)s] %(message)s")
    )
    handler.addFilter(SecretRedactingFilter(secrets))
    logger.addHandler(handler)
    return logger

