from __future__ import annotations

import logging
from datetime import datetime, timezone
from typing import Any, Iterable, Optional


def configure_logging(level: str) -> None:
    logging.basicConfig(
        level=getattr(logging, level.upper(), logging.INFO),
        format="%(asctime)s %(levelname)s %(name)s - %(message)s",
    )


def parse_datetime(value: Any) -> Optional[datetime]:
    if not value:
        return None
    if isinstance(value, datetime):
        parsed = value
    elif isinstance(value, str):
        parsed = datetime.fromisoformat(value.replace("Z", "+00:00"))
    else:
        return None

    if parsed.tzinfo is None:
        return parsed.replace(tzinfo=timezone.utc)
    return parsed.astimezone(timezone.utc)


def first_present(record: dict[str, Any], keys: Iterable[str]) -> Any:
    for key in keys:
        value = nested_get(record, key) if "." in key else record.get(key)
        if value not in (None, ""):
            return value
    return None


def nested_get(record: dict[str, Any], dotted_key: str, default: Any = None) -> Any:
    current: Any = record
    for part in dotted_key.split("."):
        if not isinstance(current, dict):
            return default
        current = current.get(part)
        if current is None:
            return default
    return current
