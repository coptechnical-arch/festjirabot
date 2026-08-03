"""structlog configuration: JSON in production, human-readable locally."""

from __future__ import annotations

import logging
import sys
from typing import Any

import structlog

from app.config import Settings

# Keys whose values must never reach the logs.
_REDACTED_KEYS = frozenset(
    {
        "access_token",
        "refresh_token",
        "token",
        "code",
        "code_verifier",
        "client_secret",
        "authorization",
        "email",
        "payload",
        "body",
    }
)


def _redact(
    _logger: Any, _method: str, event_dict: structlog.types.EventDict
) -> structlog.types.EventDict:
    for key in list(event_dict):
        if key.lower() in _REDACTED_KEYS:
            event_dict[key] = "<redacted>"
    return event_dict


def configure_logging(settings: Settings) -> None:
    """Install structlog processors and route stdlib logging through them."""
    json_output = settings.environment != "development"

    shared: list[structlog.types.Processor] = [
        structlog.contextvars.merge_contextvars,
        structlog.stdlib.add_log_level,
        structlog.processors.TimeStamper(fmt="iso", utc=True),
        structlog.processors.StackInfoRenderer(),
        structlog.processors.format_exc_info,
        _redact,
    ]
    renderer: structlog.types.Processor = (
        structlog.processors.JSONRenderer() if json_output else structlog.dev.ConsoleRenderer()
    )

    structlog.configure(
        processors=[*shared, renderer],
        wrapper_class=structlog.make_filtering_bound_logger(
            logging.getLevelNamesMapping()[settings.log_level]
        ),
        logger_factory=structlog.PrintLoggerFactory(file=sys.stdout),
        cache_logger_on_first_use=True,
    )

    logging.basicConfig(
        format="%(message)s",
        stream=sys.stdout,
        level=settings.log_level,
        force=True,
    )
    for noisy in ("httpx", "httpcore", "aiogram.event"):
        logging.getLogger(noisy).setLevel(logging.WARNING)


def get_logger(name: str) -> structlog.types.FilteringBoundLogger:
    """Module-scoped logger. The name is bound explicitly because the
    PrintLogger factory has no notion of logger names."""
    return structlog.get_logger().bind(logger=name)  # type: ignore[no-any-return]
