"""Structured logging via structlog.

Two sinks:

* a human-readable console renderer (only when running headless — the TUI
  owns the terminal, so in TUI mode console output is suppressed), and
* an always-on JSON-lines file at ``<data_dir>/otto.log.jsonl`` for
  post-hoc debugging and audit. It rotates, so a long-lived install cannot
  fill the disk.

A redaction processor runs over every event before it is written: tokens and
keys reach the logger by accident sooner or later (an exception repr, a
payload echoed into context), and a log file is exactly the wrong place for
them to land.
"""

from __future__ import annotations

import logging
import re
import sys
from logging.handlers import RotatingFileHandler
from pathlib import Path
from typing import Any

import structlog

#: Keys whose values are replaced wholesale, whatever they contain.
_SECRET_KEYS = frozenset(
    {
        "api_key",
        "access_token",
        "refresh_token",
        "id_token",
        "authorization",
        "password",
        "secret",
        "token",
        "code_verifier",
        "webhook_auth_token",
        "x-api-key",
    }
)

#: Secret-shaped substrings anywhere in a rendered value.
_SECRET_PATTERNS = (
    re.compile(r"sk-[A-Za-z0-9_\-]{12,}"),
    re.compile(r"\bBearer\s+[A-Za-z0-9._\-]{12,}", re.IGNORECASE),
    re.compile(r"\bey[A-Za-z0-9_\-]{10,}\.[A-Za-z0-9_\-]{10,}\.[A-Za-z0-9_\-]+"),  # JWT
)

_REDACTED = "«redacted»"


def _scrub(value: Any, *, depth: int = 0) -> Any:
    if depth > 6:  # pragma: no cover — defensive against cyclic structures
        return value
    if isinstance(value, str):
        for pattern in _SECRET_PATTERNS:
            value = pattern.sub(_REDACTED, value)
        return value
    if isinstance(value, dict):
        return {
            key: (
                _REDACTED
                if isinstance(key, str) and key.lower() in _SECRET_KEYS and val is not None
                else _scrub(val, depth=depth + 1)
            )
            for key, val in value.items()
        }
    if isinstance(value, (list, tuple)):
        return type(value)(_scrub(item, depth=depth + 1) for item in value)
    return value


def redact_secrets(
    _logger: structlog.typing.WrappedLogger,
    _method: str,
    event_dict: structlog.typing.EventDict,
) -> structlog.typing.EventDict:
    """structlog processor: never write a credential to a log sink."""
    scrubbed = _scrub(dict(event_dict))
    return scrubbed if isinstance(scrubbed, dict) else event_dict


def setup_logging(
    *,
    level: str = "INFO",
    log_file: Path | None = None,
    console: bool = True,
    max_bytes: int = 10 * 1024 * 1024,
    backup_count: int = 5,
) -> None:
    """Configure stdlib logging + structlog. Safe to call more than once."""
    handlers: list[logging.Handler] = []

    if console:
        console_handler = logging.StreamHandler(sys.stderr)
        console_handler.setFormatter(
            structlog.stdlib.ProcessorFormatter(
                processor=structlog.dev.ConsoleRenderer(colors=sys.stderr.isatty()),
                foreign_pre_chain=_shared_processors(),
            )
        )
        handlers.append(console_handler)

    if log_file is not None:
        log_file.parent.mkdir(parents=True, exist_ok=True)
        file_handler: logging.Handler = (
            RotatingFileHandler(
                log_file, maxBytes=max_bytes, backupCount=backup_count, encoding="utf-8"
            )
            if max_bytes > 0
            else logging.FileHandler(log_file, encoding="utf-8")
        )
        file_handler.setFormatter(
            structlog.stdlib.ProcessorFormatter(
                processor=structlog.processors.JSONRenderer(),
                foreign_pre_chain=_shared_processors(),
            )
        )
        handlers.append(file_handler)

    logging.basicConfig(level=level.upper(), handlers=handlers, force=True)
    # Third-party chatter stays at WARNING unless we're debugging.
    for noisy in ("httpx", "httpcore", "openai", "asyncio"):
        logging.getLogger(noisy).setLevel(max(logging.WARNING, logging.getLevelName(level.upper())))

    structlog.configure(
        processors=[
            *_shared_processors(),
            structlog.stdlib.ProcessorFormatter.wrap_for_formatter,
        ],
        logger_factory=structlog.stdlib.LoggerFactory(),
        wrapper_class=structlog.stdlib.BoundLogger,
        cache_logger_on_first_use=True,
    )


def _shared_processors() -> list[structlog.typing.Processor]:
    return [
        structlog.contextvars.merge_contextvars,
        structlog.stdlib.add_logger_name,
        structlog.stdlib.add_log_level,
        structlog.processors.TimeStamper(fmt="iso", utc=True),
        structlog.processors.StackInfoRenderer(),
        structlog.processors.format_exc_info,
        redact_secrets,
    ]


def get_logger(name: str) -> structlog.stdlib.BoundLogger:
    return structlog.get_logger(name)  # type: ignore[no-any-return]
