"""Deterministic owner journey replay. Each instance covers one portable node and one trip."""
from dataclasses import dataclass, field
from math import isfinite

from signalweave_events import parse_ts


@dataclass
class Journey:
    """Use monotonic seconds for dwell. Displacement is from the candidate start, in metres."""

    mode: str = "stationary"
    started: bool = False
    ended: bool = False
    covered: bool = False
    paused: bool = False
    control_at: float | None = None
    segment: int = 0
    received: float | None = None
    last: float | None = None
    moving: float | None = None
    stopped: float | None = None
    fast: float | None = None
    initial_error: float = 0
    transitions: list = field(default_factory=list)
    reports: dict = field(default_factory=dict)
    unassigned: dict = field(default_factory=dict)

    def _change(self, at, mode):
        if mode != self.mode:
            self.mode = mode
            self.transitions.append((at, mode))

    def control(self, at, action):
        """Manual controls do not require GPS. While paused, accept safety reports only."""
        if self.ended or not isfinite(at) or (self.received is not None and at < self.received):
            return False
        if action == "start" and not self.started:
            self.started = True
            self.segment = 1
        elif action == "pause" and self.started and not self.paused:
            self.paused = True
        elif action == "resume" and self.paused:
            self.paused = False
        elif action == "end" and self.started:
            self.ended = True
            self.paused = False
        else:
            return False
        self.received = self.control_at = at
        self.last = self.moving = self.stopped = self.fast = None
        self.covered = False
        self.transitions.append((at, action))
        return True

    def fix(self, at, *, speed, accuracy, displacement, age=0, home=False):
        if self.paused or self.ended or not isfinite(at) or (self.received is not None and at <= self.received):
            return
        valid = all(isfinite(x) and x >= 0 for x in (speed, accuracy, displacement, age))
        valid = valid and accuracy <= 30 and age <= 15 and speed <= 100
        self.received = at
        measured = at - age
        if valid and self.control_at is not None and measured < self.control_at:
            return
        if valid and self.last is not None and measured <= self.last:
            return
        if valid:
            at = measured
        gap = self.last is not None and at - self.last > 15
        if gap or not valid:
            self.moving = self.stopped = self.fast = None
            if self.covered:
                self.transitions.append((self.last + 15 if gap else at, "gps_gap"))
            self.covered = False
        if not valid:
            return
        self.last = at
        if not self.covered:
            self.transitions.append((at, "gps_available"))
        self.covered = True
        if speed > 0.8:
            self.stopped = None
            if self.moving is None:
                self.moving, self.initial_error = at, accuracy
            self.fast = (at if self.fast is None else self.fast) if speed >= 6 else None
            if at - self.moving < 30 or displacement <= self.initial_error + accuracy:
                return
            if not self.started or self.mode in {"stopped", "parked"}:
                self.started = True
                self.segment += 1
            if self.fast is not None and at - self.fast >= 20:
                self._change(at, "vehicular")
            elif self.mode != "vehicular":
                self._change(at, "pedestrian" if speed < 6 else "moving")
        else:
            self.moving = self.fast = None
            if speed >= 0.5 or not self.started:
                self.stopped = None
                return
            if self.stopped is None:
                self.stopped = at
            elapsed = at - self.stopped
            if elapsed >= 90 and self.mode not in {"stopped", "parked"}:
                self.segment += 1
                self._change(at, "stopped")
            if elapsed >= 600:
                self.ended = home
                self.covered = not home
                self._change(at, "home" if home else "parked")

    def report(self, source_id, at, kind):
        """Source IDs identify original reports, including copies received after reconnect."""
        if kind not in {"mark", "nearby", "travel", "distress"}:
            raise ValueError("invalid report category")
        if self.ended and source_id not in self.reports:
            self.unassigned.setdefault(source_id, {"at": at, "kind": kind, "segment": None})
            return
        reliable = self.covered and self.last is not None and 0 <= at - self.last <= 15
        self.reports.setdefault(source_id, {"at": at, "kind": kind, "segment": self.segment if reliable else None})

    def review(self):
        reasons = []
        kinds = {r["kind"] for r in self.reports.values()}
        marks = [r for r in self.reports.values() if r["kind"] == "mark"]
        if "distress" in kinds:
            reasons.append("explicit_distress")
        if "travel" in kinds:
            reasons.append("phone_reported_travel")
        if len({r["segment"] for r in marks if r["segment"]}) >= 2:
            reasons.append("owner_marks_in_separate_segments")
        return {"rule": "journey-1", "urgency": "urgent" if "distress" in kinds else "review" if reasons else "routine",
                "reasons": reasons, "observations": self.reports, "transitions": self.transitions,
                "limitations": "Shared travel is possible. Separate observations do not identify a common actor."}


def enrolled_episodes(events):
    """Count absent-to-present changes in an authorized, event-time-ordered history."""
    counts, active, withdrawn = {}, set(), {}
    for event in events:
        if event["event_type"] != "presence.enrolled_device":
            continue
        meta = event["metadata"]
        key = (event["provenance"]["synthetic"], event["node_id"], meta["enrollment_ref"])
        if meta.get("withdrawn"):
            active.discard(key)
            withdrawn[key] = parse_ts(event["timestamp"])
            counts.pop(key, None)
        elif not meta["present"]:
            active.discard(key)
        elif key not in active and (key not in withdrawn or parse_ts(event["timestamp"]) > withdrawn[key]):
            counts[key] = counts.get(key, 0) + 1
            active.add(key)
    return counts
