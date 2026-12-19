from __future__ import annotations

import logging
import re
from collections.abc import MutableMapping
from contextvars import ContextVar
from typing import Any, cast

import structlog

correlation_id_ctx: ContextVar[str | None] = ContextVar("correlation_id", default=None)
user_id_ctx: ContextVar[str | None] = ContextVar("user_id", default=None)

_SENSITIVE_KEY_PATTERN = re.compile(
    r"(password|passwd|secret|token|api[_-]?key|authorization|totp|pin|credential|cookie|private[_-]?key)",
    re.IGNORECASE,
)


def redact_sensitive_data(obj: Any) -> Any:
    """Recursively mask sensitive fields before emitting structured logs."""
    if isinstance(obj, dict):
        sanitized: dict[Any, Any] = {}
        for k, v in obj.items():
            if isinstance(k, str) and _SENSITIVE_KEY_PATTERN.search(k):
                sanitized[k] = "***REDACTED***"
            else:
                sanitized[k] = redact_sensitive_data(v)
        return sanitized
    if isinstance(obj, list):
        return [redact_sensitive_data(item) for item in obj]
    if isinstance(obj, tuple):
        return tuple(redact_sensitive_data(item) for item in obj)
    return obj


def _add_context_processor(
    logger: Any, method_name: str, event_dict: MutableMapping[str, Any]
) -> MutableMapping[str, Any]:
    cid = correlation_id_ctx.get()
    uid = user_id_ctx.get()
    if cid:
        event_dict.setdefault("correlation_id", cid)
    if uid:
        event_dict.setdefault("user_id", uid)
    return cast(MutableMapping[str, Any], redact_sensitive_data(dict(event_dict)))


_TOKEN_IN_URL_PATTERN = re.compile(r"((?:access_token|token)=)[^&\s\"']+", re.IGNORECASE)


class TokenRedactionFilter(logging.Filter):
    """M-26: keep bearer tokens out of uvicorn access logs (WS query tokens)."""

    def filter(self, record: logging.LogRecord) -> bool:
        if isinstance(record.msg, str):
            record.msg = _TOKEN_IN_URL_PATTERN.sub(r"\1***REDACTED***", record.msg)
        if record.args:
            record.args = tuple(
                _TOKEN_IN_URL_PATTERN.sub(r"\1***REDACTED***", arg) if isinstance(arg, str) else arg
                for arg in record.args
            )
        return True


def configure_logging(log_level: str = "INFO") -> None:
    """Configure structured JSON logging via structlog."""
    numeric_level = getattr(logging, log_level.upper(), logging.INFO)
    logging.basicConfig(level=numeric_level, format="%(message)s")
    # M-26: redact tokens from uvicorn access/error logs.
    _token_filter = TokenRedactionFilter()
    for _logger_name in ("uvicorn.access", "uvicorn.error"):
        _lg = logging.getLogger(_logger_name)
        if not any(isinstance(f, TokenRedactionFilter) for f in _lg.filters):
            _lg.addFilter(_token_filter)
    structlog.configure(
        processors=[
            structlog.contextvars.merge_contextvars,
            structlog.stdlib.add_log_level,
            structlog.stdlib.add_logger_name,
            structlog.processors.TimeStamper(fmt="iso", utc=True),
            _add_context_processor,
            structlog.processors.StackInfoRenderer(),
            structlog.processors.format_exc_info,
            structlog.processors.JSONRenderer(),
        ],
        wrapper_class=structlog.stdlib.BoundLogger,
        logger_factory=structlog.stdlib.LoggerFactory(),
        cache_logger_on_first_use=True,
    )


def get_logger(name: str) -> structlog.stdlib.BoundLogger:
    return cast(structlog.stdlib.BoundLogger, structlog.get_logger(name))
