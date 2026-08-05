"""Structured log rendering helpers for Nautilus component logs."""
from __future__ import annotations

import json
import re
from typing import Any


_BARE_VALUE_RE = re.compile(r"^[A-Za-z0-9_.:/@+-]+$")
_SECRET_FIELD_TOKENS = (
    "secret",
    "password",
    "passwd",
    "token",
    "api_key",
    "apikey",
    "dsn",
    "private_key",
)


def _is_secret_field(name: str) -> bool:
    lowered = name.lower()
    return any(token in lowered for token in _SECRET_FIELD_TOKENS)


def _render_value(value: Any) -> str:
    if isinstance(value, bool):
        return "true" if value else "false"
    if isinstance(value, int | float):
        return str(value)
    if isinstance(value, str):
        if value == "":
            return '""'
        if _BARE_VALUE_RE.match(value):
            return value
        return json.dumps(value, ensure_ascii=True, separators=(",", ":"))
    return json.dumps(value, ensure_ascii=True, sort_keys=True, separators=(",", ":"))


def format_log_event(event: str, **fields: Any) -> str:
    """Return a stable key=value message for Nautilus ``Logger`` calls.

    Nautilus' component logger accepts a message string. This helper keeps the
    string parseable enough for JSONL-core-log searches without requiring every
    caller to hand-format correlation fields.
    """
    event_name = str(event).strip()
    if not event_name:
        raise ValueError("event must be non-empty")

    parts = [f"event={_render_value(event_name)}"]
    for key in sorted(fields):
        value = fields[key]
        if value is None:
            continue
        clean_key = str(key).strip()
        if not clean_key:
            continue
        rendered = "[redacted]" if _is_secret_field(clean_key) else _render_value(value)
        parts.append(f"{clean_key}={rendered}")
    return " ".join(parts)


def log_event(logger: Any, level: str, event: str, **fields: Any) -> None:
    """Render and emit a structured event through a Nautilus/Python logger."""
    method_name = str(level).strip().lower()
    method = getattr(logger, method_name)
    method(format_log_event(event, **fields))
