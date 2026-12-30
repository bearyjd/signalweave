"""Production privacy and content policy shared by edge and core. Fails closed.

1. Allowlist: registered event types only, with their registered metadata keys; every value is a
   number, a boolean, a member of a fixed list, or a short label of a fixed shape. There is no
   free-text field.
2. Identifier check (backstop): values shaped like device or subscriber identifiers are refused.
"""
from __future__ import annotations

import math
import re
from typing import Any

# MAC/BD_ADDR (separated) and bare 14-16 digit runs (IMEI/IMSI).
IDENTIFIER_RE = re.compile(
    r"(?<![0-9A-Fa-f])(?:[0-9A-Fa-f]{2}[:\-]){5}[0-9A-Fa-f]{2}(?![0-9A-Fa-f])|(?<![0-9A-Za-z])\d{14,16}(?![0-9A-Za-z])")
GENERATED_ID_RE = re.compile(r"(audit-)?[0-9a-f]{32}")

NUM, BOOL, NUMS = "number", "bool", "number[]"
LABEL = re.compile(r"[a-z][a-z0-9_-]{0,31}")
# the name of a prepared setting: a label that cannot hold a MAC, a serial number or a key (12 hex digits)
OPTION = re.compile(r"(?!.*(?:[0-9a-f][_-]*){12})[a-z][a-z0-9_-]{0,31}")
RELEASE = re.compile(r"src-[0-9a-f]{12}")  # a version of a node's software, named by its content (ADR-0037)
SETTINGS = re.compile(r"set-[g-v]{12}")  # a sensor's settings, told apart, never told; no hex, so no MAC
TRACK = re.compile(r"[a-z0-9]{1,16}")
EVENT_ID = re.compile(r"[A-Za-z0-9_.-]{8,64}")
# Normalised identifier shapes for `wireless.identifier_observed` (lab capture only).
MAC_ADDRESS = re.compile(r"(?:[0-9a-f]{2}:){5}[0-9a-f]{2}")
IMSI_DIGITS = re.compile(r"\d{14,15}")
IMEI_DIGITS = re.compile(r"\d{15}")
TPMS_HEX = re.compile(r"[0-9a-f]{8}")
_HNPKID = r"(?:0|[1-9][0-9]?|1[0-9]{2}|2[0-4][0-9]|25[0-5])"
SUCI_VALUE = re.compile(
    r"suci-0-[0-9]{3}-[0-9]{2,3}-[0-9]{4}-(?:"
    rf"0-{_HNPKID}-[0-9]{{1,15}}|"
    rf"[12]-{_HNPKID}-(?:[0-9a-f]{{2}})+"
    r")"
)
GUTI_VALUE = re.compile(r"guti-[0-9]{3}-[0-9]{2,3}-[0-9a-f]{6}-[0-9a-f]{8}")
TMSI_VALUE = re.compile(r"(?:[0-9a-f]{8}|[0-9a-f]{12})")
WIRELESS_KINDS = frozenset({
    "wifi_mac", "bt_mac", "ble_mac", "imsi", "imei", "suci", "guti", "tmsi", "tpms_id",
})
NAME = re.compile(r"[A-Za-z0-9_.-]{1,128}")
ZONE = re.compile(r"[A-Za-z][A-Za-z0-9 _-]{0,31}")
COMPONENT = re.compile(r"[A-Za-z0-9@_.-]{1,80}")
ERROR_TYPE = re.compile(r"[A-Za-z_][A-Za-z0-9_]{0,59}")  # exception class name, never its message
# in the `error` of a sensor that is `disabled`: the node could not read what was set, and switched it off (ADR-0031)
STATE_UNREADABLE = "StateUnreadable"
TYPE_NAME = re.compile(r"[a-z][a-z0-9_.]{2,63}")
VERSION = re.compile(r"\d{1,4}(\.\d{1,4}){0,3}([-+][0-9A-Za-z.]{1,12})?")

DIRECTIONS = frozenset({"left", "right", "up", "down", "stationary", "inbound", "outbound", "unknown"})
VEHICLES = frozenset({"bicycle", "car", "motorcycle", "bus", "truck", "sedan", "suv", "pickup", "van"})
COLORS = frozenset({"white", "black", "gray", "silver", "red", "orange", "yellow", "green", "blue",
                    "purple", "unknown"})
ANIMALS = frozenset({"bird", "cat", "dog"})
DROP_REASONS = frozenset({"identifier_blocked", "unregistered_event_type", "unregistered_metadata",
                          "invalid_label"})
# The closed list of `quality.flags` (docs/EVENT-SCHEMA.md): a flag must not become a free-text field.
QUALITY_FLAGS = frozenset({"no_fix", "uncalibrated", "overflow", "rate_corrected", "rate_suspect"})

# The closed list of "needs attention" causes (docs/EVENT-SCHEMA.md, section "Needs attention"). They are derived by
# core from events it stores and are never carried by an event; the API shows fixed text per cause, never a
# message that a node or an adapter wrote. Adding one needs its text in signalweave_core/attention.py.
ATTENTION_CAUSES = frozenset({
    "no_data", "adapter_error", "device_missing", "device_unreachable", "permission_denied", "degraded", "failed",
    "picture_frozen", "clock_suspect", "delivery_backlog", "node_offline", "node_conflict", "push_refused",
    "ingest_silent", "server_clock", "state_unreadable"})
# Advisories stand beside the list but are not issues: computed on each request from stored data, with no state of
# their own (no raise or clear time), so they are outside the attention state machine. See docs/EVENT-SCHEMA.md.
ADVISORY_CAUSES = frozenset({"baseline_drift", "restart_loop", "cert_expiring", "events_lost", "spool_damaged",
                             "node_storage", "server_storage", "disk_low", "alert_delivery", "alert_mail",
                             "view_blocked", "view_moved"})
# what a node says about its own store of undelivered events (`node.status.spool_fault`)
SPOOL_STATES = frozenset({"ok", "full", "unwritable", "damaged"})
# What a camera says of its own view (`sensor.view`, ADR-0035). The last four are faults of the view. "ok": it was
# compared, and none of the checks that are on for this camera finds a fault. A camera that has only one of them on says
# nothing of what the other would find.
VIEWS = frozenset({"ok", "learning", "not_checked", "dark", "blocked", "moved", "other_view"})
ATTENTION_SEVERITIES = frozenset({"error", "warning"})

# what a sensor can be prepared as (`sensor.option`, ADR-0031): never a plugin, nor the sensor of enrolled devices
OPTION_TYPES = frozenset({"camera", "gpsd", "sdr", "sim-vision", "sim-gps", "sim-sdr", "sim-weather"})

MAX_LINES = 4  # that one camera counts at (ADR-0038)
MAX_ZONES_SAID = 1000  # in the number of zones of a report: a config file may have more than a settings command takes

_TRACKED = {"track_id": TRACK, "direction": DIRECTIONS, "dwell_s": NUM}
_PERSON = {**_TRACKED, "upper_color": COLORS, "lower_color": COLORS}
_VEHICLE = {**_TRACKED, "category": VEHICLES, "color": COLORS}
_ANIMAL = {**_TRACKED, "category": ANIMALS}

EVENT_TYPES: dict[str, dict[str, Any]] = {
    "gps.fix": {"fix": frozenset({"none", "2d", "3d"}), "pps": BOOL, "lat": NUM, "lon": NUM,
                "satellites": NUM, "clock_offset_ms": NUM, "moving": BOOL},
    "rf.band_power": {"band": LABEL, "center_hz": NUM, "bandwidth_hz": NUM, "noise_floor_dbm": NUM,
                      "power_dbm": NUM, "occupancy": NUM, "moving": BOOL},
    "rf.spectrum": {"band": LABEL, "center_hz": NUM, "span_hz": NUM, "bins_dbm": NUMS, "moving": BOOL},
    "rf.sweep": {"band": LABEL, "center_hz": NUM, "power_dbm": NUM, "occupancy": NUM, "band_count": NUM},
    "weather.observation": {"temp_c": NUM, "raining": BOOL, "humidity_pct": NUM},
    "contact.state": {"name": LABEL, "open": BOOL},
    "presence.enrolled_device": {"enrollment_ref": LABEL, "present": BOOL, "withdrawn": BOOL},
    # whether anything not registered was on the node's network, and how many at once (ADR-0048): nothing about which
    "presence.unrecognized": {"present": BOOL, "count": NUM},
    "vision.motion.detected": {"area_fraction": NUM},
    "vision.vehicle.entered": _VEHICLE,
    "vision.vehicle.exited": _VEHICLE,
    "vision.person.detected": _PERSON,
    "vision.person.entered": _PERSON,
    "vision.person.exited": _PERSON,
    "vision.animal.entered": _ANIMAL,
    "vision.animal.exited": _ANIMAL,
    "vision.package.entered": _TRACKED,
    "vision.package.exited": _TRACKED,
    # somebody passed a line of this camera (ADR-0038). The line's name is the event's `zone`, and there is no more
    **{f"vision.{kind}.{way}": {} for kind in ("person", "vehicle", "animal") for way in ("crossed_in", "crossed_out")},
    "sensor.health": {"state": frozenset({"ok", "degraded", "failed", "recovered", "disabled"}), "error": ERROR_TYPE,
                      "consecutive_failures": NUM, "started": BOOL, "poll_ms": NUM},
    # what this sensor is (shown in the dashboard) and the property zones it watches; never masks
    "sensor.adapter": {"adapter": LABEL, "version": VERSION, "synthetic": BOOL, "requires_hardware": BOOL,
                       "timestamp_precision_ms": NUM, "vision_events": BOOL, "vehicle_events": BOOL,
                       "settings": SETTINGS},
    "sensor.zones": {"polygon": NUMS},
    # the lines it counts at, if it has any: how many there are, without a name, and the two points of each. And how
    # many zones the report names, on an event of its own: an older core refuses that one event and keeps the zones
    "sensor.lines": {"count": NUM, "points": NUMS, "zones": NUM},
    # how the view of a camera compares with how it was. `for_s`: how long it had been so. `learned`: the first "ok"
    # after the view was learned anew, at the start of the node, because a person said that
    # it is right, or because the check had failed for a while
    "sensor.view": {"view": VIEWS, "for_s": NUM, "learned": frozenset({"start", "person", "error"})},
    # one per choice that the node offers for this sensor (ADR-0031): its name and type, never its settings.
    # `adapter` is null for "absent" (no sensor)
    "sensor.option": {"option": OPTION, "adapter": OPTION_TYPES, "synthetic": BOOL, "chosen": BOOL, "fallback": BOOL},
    # the node's answer to a settings command from the server (ADR-0010)
    "node.command": {"seq": NUM, "result": frozenset({"applied", "rejected"}),
                     "reason": frozenset({"invalid_setting", "unsupported", "expired", "failed"})},
    # the edge supervisor's own state, so that the server can tell "settings pushes off" from "offline"
    "node.status": {"remote_settings": BOOL, "commands_refused": NUM, "refused_bad_signature": NUM,
                    "refused_bad_format": NUM, "refused_wrong_node": NUM, "refused_replay": NUM,
                    "spool_backlog": NUM, "spool_evicted": NUM, "privacy_dropped": NUM, "started": BOOL,
                    "spool_held": NUM, "spool_fault": SPOOL_STATES, "events_lost": NUM, "spool_damaged": NUM,
                    "instance": NUM, "session_takeovers": NUM, "boot": NUM, "seq": NUM,
                    "restarts_recent": NUM, "restart_backoff_s": NUM},
    # which versions the dashboard can switch this node between, and how the last switch ended (ADR-0037)
    "node.software": {"active": RELEASE, "previous": RELEASE, "staged": RELEASE, "switchable": BOOL,
                      "last_switch": frozenset({"none", "trying", "done", "went_back"}), "last_to": RELEASE,
                      "reason": frozenset({"not_delivered", "not_started", "interrupted", "refused"}),
                      "boot": NUM, "seq": NUM},
    "audit.privacy_drop": {"reason": DROP_REASONS, "dropped_event_type": TYPE_NAME,
                           "dropped_event_id": EVENT_ID},
    # Identifier-class lab observations. Production drops them; see `violation` and `permitted`.
    "wireless.identifier_observed": {"kind": WIRELESS_KINDS, "mac": MAC_ADDRESS, "imsi": IMSI_DIGITS,
                                     "imei": IMEI_DIGITS, "suci": SUCI_VALUE, "guti": GUTI_VALUE,
                                     "tmsi": TMSI_VALUE, "tpms_id": TPMS_HEX, "rssi_dbm": NUM},
}

# Keys consumers rely on: an event without them is not usable.
REQUIRED: dict[str, tuple[str, ...]] = {
    "gps.fix": ("fix",),
    "rf.band_power": ("band", "power_dbm", "noise_floor_dbm", "occupancy"),
    "rf.spectrum": ("band", "bins_dbm"),
    "rf.sweep": ("band", "power_dbm"),
    "weather.observation": ("temp_c",),
    "contact.state": ("name", "open"),
    "presence.enrolled_device": ("enrollment_ref", "present"),
    "presence.unrecognized": ("present", "count"),
    "sensor.health": ("state",),
    "sensor.adapter": ("adapter", "synthetic"),
    "sensor.zones": ("polygon",),
    "sensor.view": ("view",),
    "sensor.option": ("option", "synthetic", "chosen"),
    "node.command": ("seq", "result"),
    "node.status": ("remote_settings", "commands_refused"),
    "node.software": ("switchable", "last_switch"),
    "wireless.identifier_observed": ("kind",),
    **{t: ("track_id",) for t in EVENT_TYPES if "track_id" in EVENT_TYPES[t]},
}
_WIRELESS_KEY = {"wifi_mac": "mac", "bt_mac": "mac", "ble_mac": "mac",
                 "imsi": "imsi", "imei": "imei", "suci": "suci", "guti": "guti", "tmsi": "tmsi",
                 "tpms_id": "tpms_id"}


def redact(text: str) -> str:
    return IDENTIFIER_RE.sub("[redacted]", text)


def _number(v: Any) -> bool:
    return isinstance(v, (int, float)) and not isinstance(v, bool) and abs(v) < 1e13 and math.isfinite(v)


def _value_ok(value: Any, kind: Any) -> bool:
    if value is None:
        return True  # optional and unknown; required keys are checked separately
    if kind == BOOL:
        return isinstance(value, bool)
    if kind == NUM:
        return _number(value)
    if kind == NUMS:
        return isinstance(value, list) and 0 < len(value) <= 2048 and all(_number(v) for v in value)
    if not isinstance(value, str):
        return False
    return value in kind if isinstance(kind, frozenset) else bool(kind.fullmatch(value))


def conforming(event_type: str, metadata: dict[str, Any]) -> dict[str, Any]:
    """Every registered key of the type, with its value only if it is of the registered kind, else None.
    For readers of stored events: the lab profile stores synthetic ones without these checks."""
    return {k: metadata.get(k) if _value_ok(metadata.get(k), kind) else None
            for k, kind in EVENT_TYPES[event_type].items()}


def _strings(obj: Any):
    """Yield every nested string."""
    if isinstance(obj, dict):
        for v in obj.values():
            yield from _strings(v)
    elif isinstance(obj, list):
        for v in obj:
            yield from _strings(v)
    elif isinstance(obj, str):
        yield obj


def _envelope_ok(event: dict[str, Any]) -> bool:
    zone, prov = event.get("zone"), event.get("provenance", {})
    texts = [prov.get("adapter"), prov.get("adapter_version"), *prov.get("chain", [])]
    return bool(
        EVENT_ID.fullmatch(event.get("event_id", ""))
        and NAME.fullmatch(event.get("sensor_id", "")) and NAME.fullmatch(event.get("node_id", ""))
        and (zone is None or ZONE.fullmatch(zone))
        and all(isinstance(t, str) and COMPONENT.fullmatch(t) for t in texts)
        and all(isinstance(f, str) and f in QUALITY_FLAGS for f in event.get("quality", {}).get("flags", [])))


def _polygon_ok(event: dict[str, Any]) -> bool:
    """A zone has a name and at least three corners, as x,y pairs."""
    flat = event.get("metadata", {}).get("polygon")
    return bool(event.get("zone")) and isinstance(flat, list) and len(flat) >= 6 and len(flat) % 2 == 0


def _line_ok(event: dict[str, Any]) -> bool:
    """A line has a name and two points; how many lines there are, or how many zones, has no name."""
    metadata = event.get("metadata", {})
    if event.get("zone"):
        points = metadata.get("points")
        return set(metadata) == {"points"} and isinstance(points, list) and len(points) == 4
    if set(metadata) == {"zones"}:
        return type(metadata["zones"]) is int and 0 <= metadata["zones"] <= MAX_ZONES_SAID
    return set(metadata) == {"count"} and type(metadata["count"]) is int and 0 <= metadata["count"] <= MAX_LINES


def _wireless_ok(event: dict[str, Any]) -> bool:
    """`kind` chooses exactly one identifier key; the other identifier keys are refused."""
    metadata = event.get("metadata", {})
    kind = metadata.get("kind")
    key = _WIRELESS_KEY.get(kind) if isinstance(kind, str) else None
    return bool(key) and metadata.get(key) is not None and set(metadata) <= {"kind", key, "rssi_dbm"}


def _structural_violation(event: dict[str, Any]) -> str | None:
    """Everything violation() checks after the identifier backstop, which is waived for valid lab captures."""
    metadata = event.get("metadata", {})
    event_type = event.get("event_type")
    allowed = EVENT_TYPES.get(event_type)
    if allowed is None:
        return "unregistered_event_type"
    if (event_type == "sensor.zones" and not _polygon_ok(event)
            or event_type == "sensor.lines" and not _line_ok(event)):
        return "unregistered_metadata"
    if event_type == "wireless.identifier_observed" and not _wireless_ok(event):
        return "unregistered_metadata"
    if ".crossed_" in event_type and not event.get("zone"):  # at which line is all that it says
        return "unregistered_metadata"
    if (any(k not in allowed or not _value_ok(v, allowed[k]) for k, v in metadata.items())
            or any(metadata.get(k) is None for k in REQUIRED.get(event_type, ()))):
        return "unregistered_metadata"
    return None if _envelope_ok(event) else "invalid_label"


def violation(event: dict[str, Any]) -> str | None:
    """Reason this event may not enter production storage, or None. `event` is schema-shaped."""
    metadata = event.get("metadata", {})
    texts = [event.get(k) for k in ("sensor_id", "node_id", "zone", "event_id")]
    for item in _strings([metadata, texts, event.get("quality"), event.get("provenance")]):
        # generated hex ids can contain long digit runs
        if IDENTIFIER_RE.search(item) and not GENERATED_ID_RE.fullmatch(item):
            return "identifier_blocked"
    if event.get("privacy_class") == "identifier" or event.get("event_type") == "wireless.identifier_observed":
        return "identifier_blocked"
    return _structural_violation(event)


def permitted(event: dict[str, Any], profile: str) -> str | None:
    """Like violation(). The lab profile accepts other synthetic data unchecked, and valid real identifier events
    (still structurally validated). Production rejects every identifier event."""
    if profile == "lab" and event.get("event_type") == "wireless.identifier_observed":
        if event.get("privacy_class") != "identifier":
            return "identifier_blocked"
        problem = _structural_violation(event)
        if event.get("stage") != "raw" or event.get("retention_category") != "ephemeral":
            return problem or "identifier_blocked"
        return problem
    reason = violation(event)
    if reason is None or profile != "lab":
        return reason
    if event.get("provenance", {}).get("synthetic") is True:
        return None
    if reason == "identifier_blocked":
        return _structural_violation(event)
    return reason
