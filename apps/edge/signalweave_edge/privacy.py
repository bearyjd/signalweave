"""Edge privacy filter: drops anything the shared policy rejects and anything in a masked zone.

A policy drop yields an audit event with the reason only, never the dropped value. A masked-zone
drop is only counted: recording when it happened would itself record the masked activity.
"""
from __future__ import annotations

import hashlib
from dataclasses import dataclass, field
from datetime import datetime

from signalweave_events import Event, make_event
from signalweave_events.privacy import (
    EVENT_TYPES,
    FORBIDDEN_KEYS,
    GENERATED_ID_RE,
    IDENTIFIER_RE,
    LABEL,
    NAME,
    permitted,
)

__all__ = ["FORBIDDEN_KEYS", "PrivacyFilter", "PrivacyPolicy"]


def _ref(event_id: str) -> str:
    if GENERATED_ID_RE.fullmatch(event_id):
        return event_id
    return hashlib.sha256(event_id.encode(errors="replace")).hexdigest()[:32]


@dataclass
class PrivacyPolicy:
    profile: str = "production"  # production | lab
    masked_zones: frozenset[str] = field(default_factory=frozenset)


class PrivacyFilter:
    def __init__(self, policy: PrivacyPolicy, node_id: str):
        self.policy, self.node_id = policy, node_id
        self.dropped: dict[str, int] = {}

    def apply(self, events: list[Event], now: datetime) -> list[Event]:
        out: list[Event] = []
        for e in events:
            masked = bool(e.zone) and e.zone in self.policy.masked_zones
            reason = "masked_zone" if masked else permitted(e.to_dict(), self.policy.profile)
            if reason is None:
                out.append(e)
                continue
            self.dropped[reason] = self.dropped.get(reason, 0) + 1
            if masked:
                continue
            ref = _ref(e.event_id)
            known = e.event_type in EVENT_TYPES or LABEL.fullmatch(e.event_type.split(".")[0])
            out.append(make_event(
                sensor_id=e.sensor_id if NAME.fullmatch(e.sensor_id)
                and not (IDENTIFIER_RE.search(e.sensor_id) and not GENERATED_ID_RE.fullmatch(e.sensor_id))
                else "invalid",
                node_id=self.node_id, event_type="audit.privacy_drop", when=now,
                adapter="edge-privacy-filter", synthetic=bool(e.provenance.get("synthetic")),
                stage="audit", retention_category="audit", privacy_class="operational",
                event_id=f"audit-{ref}"[:64],  # idempotent: re-filtering the same event dedupes
                metadata={"reason": reason, "dropped_event_id": ref,
                          "dropped_event_type": e.event_type if e.event_type in EVENT_TYPES
                          else "unregistered" if known else "invalid"},
            ))
        return out
