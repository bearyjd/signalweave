from __future__ import annotations

import json
import math
from importlib import resources
from typing import Any, Callable

from jsonschema import Draft202012Validator

from .event import parse_ts

_VALIDATOR: Draft202012Validator | None = None


def _validator() -> Draft202012Validator:
    global _VALIDATOR
    if _VALIDATOR is None:
        text = resources.files(__package__).joinpath("schemas/event.v1.json").read_text()
        _VALIDATOR = Draft202012Validator(json.loads(text))
    return _VALIDATOR


def _finite(obj: Any) -> bool:
    if isinstance(obj, float):
        return math.isfinite(obj)
    if isinstance(obj, dict):
        return all(_finite(v) for v in obj.values())
    return all(_finite(v) for v in obj) if isinstance(obj, list) else True


def validate_event(d: dict[str, Any]) -> list[str]:
    """Return a list of human-readable validation errors (empty list means valid)."""
    errors = sorted(f"{'/'.join(map(str, e.path)) or '<root>'}: {e.message}"
                    for e in _validator().iter_errors(d))
    if errors:
        return errors
    # what JSON Schema cannot express (or Python's JSON parser lets through)
    try:
        parse_ts(d["timestamp"])
    except (ValueError, OverflowError):
        errors.append("timestamp: not a real date and time")
    if not _finite(d):
        errors.append("<root>: NaN and Infinity are not allowed")
    try:
        json.dumps(d, ensure_ascii=False).encode()
    except UnicodeEncodeError:
        errors.append("<root>: not valid Unicode")
    return errors


# --- migrations -------------------------------------------------------------
# Each migration upgrades a payload from version N to the next. Payloads with an
# unknown version are left untouched so validation rejects them explicitly.

def _migrate_0_9_to_1_0(d: dict[str, Any]) -> dict[str, Any]:
    """0.9 used `ts` instead of `timestamp` and had no timestamp uncertainty."""
    d = dict(d)
    if "ts" in d:
        d["timestamp"] = d.pop("ts")
    d.setdefault("timestamp_uncertainty_ms", 1000.0)
    d["schema_version"] = "1.0"
    return d


MIGRATIONS: dict[str, Callable[[dict[str, Any]], dict[str, Any]]] = {
    "0.9": _migrate_0_9_to_1_0,
}


def migrate(d: dict[str, Any]) -> dict[str, Any]:
    seen: set[str] = set()
    while (v := d.get("schema_version")) in MIGRATIONS and v not in seen:
        seen.add(v)
        d = MIGRATIONS[v](d)
    return d
