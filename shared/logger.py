from collections.abc import Generator
from contextlib import contextmanager
from contextvars import ContextVar
from datetime import UTC, datetime
from enum import StrEnum
import json
import logging
from typing import Any


class LogFormat(StrEnum):
    CONSOLE = "console"
    JSON = "json"


_EXTRA_FIELDS = (
    "category",
    "user_id",
    "chat_id",
    "target_chat_id",
    "media_id",
    "media_type",
    "status_code",
)

_user_id_ctx: ContextVar[int | None] = ContextVar("log_user_id", default=None)

_RESET = "\033[0m"
_DIM = "\033[2m"
_CYAN = "\033[36m"
_MAGENTA = "\033[35m"
_LEVEL_COLORS = {
    logging.DEBUG: "\033[94m",
    logging.INFO: "\033[32m",
    logging.WARNING: "\033[33m",
    logging.ERROR: "\033[31m",
    logging.CRITICAL: "\033[1;31m",
}


@contextmanager
def bind_user_id(user_id: int) -> Generator[None]:
    token = _user_id_ctx.set(user_id)
    try:
        yield
    finally:
        _user_id_ctx.reset(token)


def _extract_fields(record: logging.LogRecord) -> dict[str, Any]:
    fields: dict[str, Any] = {}
    bound_user_id = _user_id_ctx.get()
    if bound_user_id is not None:
        fields["user_id"] = bound_user_id
    for key in _EXTRA_FIELDS:
        value = record.__dict__.get(key)
        if value is not None:
            fields[key] = value
    return fields


def _format_exc(formatter: logging.Formatter, record: logging.LogRecord) -> str | None:
    if record.exc_text:
        return record.exc_text
    if record.exc_info:
        return formatter.formatException(record.exc_info)
    return None


class _JsonFormatter(logging.Formatter):
    def format(self, record: logging.LogRecord) -> str:
        timestamp = (
            datetime.fromtimestamp(record.created, tz=UTC)
            .isoformat()
            .replace("+00:00", "Z")
        )
        payload: dict[str, Any] = {
            "timestamp": timestamp,
            "level": record.levelname.lower(),
            "logger": record.name,
            "event": record.getMessage(),
            **_extract_fields(record),
        }
        exc_text = _format_exc(self, record)
        if exc_text:
            payload["exception"] = exc_text
        if record.stack_info:
            payload["stack_info"] = self.formatStack(record.stack_info)
        return json.dumps(payload, ensure_ascii=False, default=str)


class _ConsoleFormatter(logging.Formatter):
    def format(self, record: logging.LogRecord) -> str:
        ts = datetime.fromtimestamp(record.created).strftime("%Y-%m-%d %H:%M:%S")
        level_color = _LEVEL_COLORS.get(record.levelno, "")
        fields = _extract_fields(record)
        suffix = ""
        if fields:
            pairs = " ".join(
                f"{_CYAN}{key}{_RESET}={_MAGENTA}{value}{_RESET}"
                for key, value in fields.items()
            )
            suffix = f" {pairs}"
        line = (
            f"{_DIM}{ts}{_RESET} - "
            f"{_CYAN}{record.name}{_RESET} - "
            f"{level_color}{record.levelname}{_RESET} - "
            f"{record.getMessage()}{suffix}"
        )
        exc_text = _format_exc(self, record)
        if exc_text:
            line = f"{line}\n{exc_text}"
        if record.stack_info:
            line = f"{line}\n{self.formatStack(record.stack_info)}"
        return line


def setup_logging(
    level: int = logging.INFO,
    *,
    log_format: LogFormat = LogFormat.CONSOLE,
) -> None:
    handler = logging.StreamHandler()
    if log_format == LogFormat.JSON:
        handler.setFormatter(_JsonFormatter())
    else:
        handler.setFormatter(_ConsoleFormatter())
    root_logger = logging.getLogger()
    root_logger.setLevel(level)
    root_logger.handlers = [handler]
