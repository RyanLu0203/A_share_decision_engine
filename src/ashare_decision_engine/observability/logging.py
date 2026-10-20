from __future__ import annotations

import json
import logging
from datetime import UTC, date, datetime, time
from pathlib import Path
from typing import Final, TextIO

_BASE_FIELDS: Final[frozenset[str]] = frozenset(
    {"timestamp", "level", "logger", "message", "exception", "stack"}
)
_STANDARD_RECORD_FIELDS: Final[frozenset[str]] = frozenset(
    logging.makeLogRecord({}).__dict__
) | frozenset({"asctime", "message"})


def _json_default(value: object) -> str:
    if isinstance(value, datetime):
        if value.tzinfo is not None and value.utcoffset() is not None:
            return value.astimezone(UTC).isoformat().replace("+00:00", "Z")
        return value.isoformat()
    if isinstance(value, (date, time)):
        return value.isoformat()
    if isinstance(value, Path):
        return str(value)
    return str(value)


class JsonFormatter(logging.Formatter):
    """Render one compact JSON object per log record."""

    def format(self, record: logging.LogRecord) -> str:
        payload: dict[str, object] = {
            "timestamp": datetime.fromtimestamp(record.created, tz=UTC)
            .isoformat(timespec="milliseconds")
            .replace("+00:00", "Z"),
            "level": record.levelname,
            "logger": record.name,
            "message": record.getMessage(),
        }

        for key, value in vars(record).items():
            if key not in _STANDARD_RECORD_FIELDS and key not in _BASE_FIELDS:
                payload[key] = value

        if record.exc_info is not None:
            payload["exception"] = self.formatException(record.exc_info)
        if record.stack_info is not None:
            payload["stack"] = self.formatStack(record.stack_info)

        return json.dumps(
            payload,
            default=_json_default,
            ensure_ascii=False,
            separators=(",", ":"),
            sort_keys=True,
        )


class _JsonStreamHandler(logging.StreamHandler[TextIO]):
    """Marker type used to make logger configuration idempotent."""


def configure_json_logging(
    logger_name: str = "ashare_decision_engine",
    *,
    level: int | str = logging.INFO,
    stream: TextIO | None = None,
    propagate: bool = False,
) -> logging.Logger:
    """Configure one reusable JSON handler on ``logger_name``.

    Repeated calls update the managed handler instead of adding another one.
    Handlers installed by callers are left untouched.
    """

    logger = logging.getLogger(logger_name)
    managed_handlers = [
        handler for handler in logger.handlers if isinstance(handler, _JsonStreamHandler)
    ]

    if managed_handlers:
        handler = managed_handlers[0]
        for duplicate in managed_handlers[1:]:
            logger.removeHandler(duplicate)
            duplicate.close()
        if stream is not None and handler.stream is not stream:
            handler.setStream(stream)
    else:
        handler = _JsonStreamHandler(stream)
        logger.addHandler(handler)

    handler.setLevel(level)
    handler.setFormatter(JsonFormatter())
    logger.setLevel(level)
    logger.propagate = propagate
    logger.disabled = False
    return logger
