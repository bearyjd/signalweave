from __future__ import annotations

import uuid
from dataclasses import asdict, dataclass, field
from datetime import datetime, timezone
from typing import Any, Callable

SCHEMA_VERSION = "1.0"
STAGES = ("raw", "normalized", "derived", "aggregate", "audit")
RETENTION_CATEGORIES = ("ephemeral", "short", "standard", "long", "audit")
# "identifier" marks data that could identify a device or person; production rejects it.
PRIVACY_CLASSES = ("public", "operational", "sensitive", "identifier")


def format_ts(dt: datetime) -> str:
    """Format an aware datetime as RFC 3339 UTC with a 'Z' suffix."""
    if dt.tzinfo is None:
        raise ValueError("naive datetime; timestamps must be timezone-aware")
    dt = dt.astimezone(timezone.utc)
    # strftime does not pad a year before 1000 everywhere, and then `parse_ts` could not read it
    return dt.strftime(f"{dt.year:04d}-%m-%dT%H:%M:%S.%f").rstrip("0").rstrip(".") + "Z"


def parse_ts(s: str) -> datetime:
    return datetime.fromisoformat(s.replace("Z", "+00:00")).astimezone(timezone.utc)


@dataclass
class Event:
    event_id: str
    sensor_id: str
    node_id: str
    event_type: str
    timestamp: str
    timestamp_uncertainty_ms: float
    zone: str | None
    confidence: float
    quality: dict[str, Any]
    stage: str
    retention_category: str
    privacy_class: str
    provenance: dict[str, Any]
    metadata: dict[str, Any] = field(default_factory=dict)
    schema_version: str = SCHEMA_VERSION

    def to_dict(self) -> dict[str, Any]:
        return asdict(self)

    @classmethod
    def from_dict(cls, d: dict[str, Any]) -> Event:
        return cls(**d)


def make_event(
    *,
    sensor_id: str,
    node_id: str,
    event_type: str,
    when: datetime,
    adapter: str,
    adapter_version: str = "0.0.1",
    synthetic: bool = False,
    zone: str | None = None,
    confidence: float = 1.0,
    quality_score: float = 1.0,
    quality_flags: list[str] | None = None,
    timestamp_uncertainty_ms: float = 50.0,
    stage: str = "normalized",
    retention_category: str = "standard",
    privacy_class: str = "operational",
    metadata: dict[str, Any] | None = None,
    event_id: str | None = None,
    id_factory: Callable[[], str] | None = None,
) -> Event:
    """Build an Event. Pass id_factory for deterministic IDs (simulations, replay)."""
    eid = event_id or (id_factory() if id_factory else uuid.uuid4().hex)
    return Event(
        event_id=eid,
        sensor_id=sensor_id,
        node_id=node_id,
        event_type=event_type,
        timestamp=format_ts(when),
        timestamp_uncertainty_ms=timestamp_uncertainty_ms,
        zone=zone,
        confidence=confidence,
        quality={"score": quality_score, "flags": list(quality_flags or [])},
        stage=stage,
        retention_category=retention_category,
        privacy_class=privacy_class,
        provenance={
            "adapter": adapter,
            "adapter_version": adapter_version,
            "synthetic": synthetic,
            "chain": [f"{adapter}@{adapter_version}"],
        },
        metadata=dict(metadata or {}),
    )
