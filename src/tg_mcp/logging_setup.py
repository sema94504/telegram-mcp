from __future__ import annotations

import logging
import sys
from collections.abc import Iterable
from typing import Any

from telethon.tl.tlobject import TLObject

QUIET_LOGGERS = ("telethon", "mcp", "mcp_types", "httpx2", "sse_starlette", "uvicorn.access")
REDACTED = "***"
LOG_FORMAT = "%(asctime)s %(levelname)s %(name)s: %(message)s"


def _name_telethon_objects(value: Any) -> Any:
    if isinstance(value, TLObject) or type(value).__module__.startswith("telethon.tl."):
        return type(value).__name__
    if isinstance(value, tuple):
        return tuple(_name_telethon_objects(v) for v in value)
    if isinstance(value, list):
        return [_name_telethon_objects(v) for v in value]
    if isinstance(value, dict):
        return {k: _name_telethon_objects(v) for k, v in value.items()}
    return value


class TelethonObjectFilter(logging.Filter):
    def filter(self, record: logging.LogRecord) -> bool:
        record.msg = _name_telethon_objects(record.msg)
        if record.args:
            record.args = _name_telethon_objects(record.args)
        return True


class RedactingFormatter(logging.Formatter):
    def __init__(self, fmt: str, secrets: Iterable[str]) -> None:
        super().__init__(fmt)
        self._secrets = sorted({s for s in secrets if s and len(s) >= 8}, key=len, reverse=True)

    def format(self, record: logging.LogRecord) -> str:
        text = super().format(record)
        for secret in self._secrets:
            text = text.replace(secret, REDACTED)
        return text


def setup_logging(level: str, secrets: Iterable[str] = ()) -> None:
    handler = logging.StreamHandler(sys.stderr)
    handler.setFormatter(RedactingFormatter(LOG_FORMAT, secrets))
    handler.addFilter(TelethonObjectFilter())
    root = logging.getLogger()
    for existing in list(root.handlers):
        root.removeHandler(existing)
    root.addHandler(handler)
    root.setLevel(level)
    quiet_level = max(logging.WARNING, logging.getLevelName(level))
    for name in QUIET_LOGGERS:
        logging.getLogger(name).setLevel(quiet_level)
