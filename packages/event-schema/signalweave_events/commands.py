"""Settings commands from the server to a node (ADR-0010): format, signature and the allowed vocabulary.

A command is a JSON object signed with HMAC-SHA256 under a key shared by core and one node. The same
`validate_settings` runs in the API, in core and on the node, so none of them trusts the others to have
checked. The vocabulary is closed on purpose: it can switch adapters the node already has on or off and
replace the zones and lines of cameras, and choose by name between settings that were prepared on the node (ADR-0031).
It says which of these start a real sensor, and for which of them the zones and lines were drawn. It can name one of
the versions that are on the node (ADR-0037). It cannot add adapters, name sources, change masks, the profile or
retention, or bring any code.
"""
from __future__ import annotations

import hashlib
import hmac
import json
import math
from datetime import datetime
from typing import Any

from .privacy import IDENTIFIER_RE, MAX_LINES, NAME, OPTION, RELEASE, ZONE

COMMAND_VERSION = 1
MAX_COMMAND_BYTES = 16384
MIN_KEY_LENGTH = 32
MAX_ADAPTERS, MAX_ZONE_SETS, MAX_ZONES, MAX_POINTS = 16, 8, 16, 32
MIN_LINE = 0.05  # a shorter line has no clear direction
LINES_RULE = "lines: 0-4 of {name, two points in 0..1 that are at least 0.05 apart}, each name once"
SAME_NAME = "a line needs another name than a zone of the same camera"
MAX_CHOICES = 16  # sensors in one command
# Two choices that are no prepared option: the sensor as the node's settings file has it, and no sensor at all.
INSTALLED, ABSENT = "installed", "absent"
# What a node's answer to a push is called to a person: a closed list, fixed text (docs/EVENT-SCHEMA.md).
PUSH_RESULTS = {"applied": "Applied", "refused": "Refused by the node", "no_answer": "No answer yet",
                "timed_out": "Timed out: no answer before it expired",
                "replaced": "Replaced: a later switch-off was sent first. What was left of this change, if anything, "
                            "follows it as a new one"}
# Why a push cannot be reverted (the API answers 404 for not_found and 409 for the rest).
REVERT_REFUSALS = {"not_found": "No such settings change.",
                   "not_applied": "Only a change the node applied can be reverted.",
                   "no_previous": "The value before this change was not known, so it cannot be put back.",
                   "version": "A switch of the version has no Revert. The way back is under Versions.",
                   "already_reverted": "This change was already reverted.",
                   "superseded": "A newer change touches the same sensors; revert that one first.",
                   "other_choice": "The sensor is something else now than what these zones were drawn for."}
SETTING_KEYS = ("adapters", "zones", "lines", "options", "real", "zones_for", "was", "release")
MAX_WAS = 50  # earlier numbers of one command
_DOC_KEYS = {"v", "id", "node", "seq", "expires", "set"}


def _coord(v: Any) -> bool:
    return isinstance(v, (int, float)) and not isinstance(v, bool) and math.isfinite(v) and 0 <= v <= 1


def _zone_ok(zone: Any) -> bool:
    if not isinstance(zone, dict) or set(zone) != {"name", "polygon"}:
        return False
    name, poly = zone["name"], zone["polygon"]
    if not isinstance(name, str) or not ZONE.fullmatch(name) or IDENTIFIER_RE.search(name):
        return False
    return (isinstance(poly, list) and 3 <= len(poly) <= MAX_POINTS
            and all(isinstance(p, list) and len(p) == 2 and all(_coord(v) for v in p) for p in poly))


def lines_ok(lines: Any) -> bool:
    """The lines of one camera. None at all is a list too, or the last one could not be taken away."""
    if not isinstance(lines, list) or len(lines) > MAX_LINES:
        return False
    for line in lines:
        if not isinstance(line, dict) or set(line) != {"name", "points"}:
            return False
        name, points = line["name"], line["points"]
        if not isinstance(name, str) or not ZONE.fullmatch(name) or IDENTIFIER_RE.search(name):
            return False
        if not (isinstance(points, list) and len(points) == 2 and all(
                isinstance(p, list) and len(p) == 2 and all(_coord(v) for v in p) for p in points)):
            return False
        if math.dist(*points) < MIN_LINE - 1e-9:  # 0.15 - 0.1 is a little less than 0.05
            return False
    return len({line["name"] for line in lines}) == len(lines)


def option_name_ok(name: Any) -> bool:
    """A choice is a short label and nothing else: it names what the node has, and can hold no setting."""
    return isinstance(name, str) and OPTION.fullmatch(name) is not None and not IDENTIFIER_RE.search(name)


def starts_real(name: Any, adapter: Any, synthetic: Any) -> bool:
    """Whether this choice (as in `sensor.option`) starts a real sensor. Simulated is only what says so and is of a
    simulated type, or no sensor at all: a camera that calls itself synthetic is still a camera."""
    return synthetic is not True or not (name == ABSENT if adapter is None else str(adapter).startswith("sim-"))


def validate_settings(settings: Any) -> str | None:
    """None if `settings` is within the vocabulary, else a short reason. Never raises."""
    if not isinstance(settings, dict) or not settings or not set(settings) <= set(SETTING_KEYS):
        return "unknown or empty settings"
    if "release" in settings:
        wanted = settings["release"]
        if (len(settings) != 1 or not isinstance(wanted, dict) or set(wanted) != {"from", "to"}
                or not all(isinstance(v, str) and RELEASE.fullmatch(v) for v in wanted.values())
                or wanted["from"] == wanted["to"]):
            return "release names two versions of the node, from and to, and comes alone"
        return None
    adapters, zones = settings.get("adapters", {}), settings.get("zones", {})
    options, lines = settings.get("options", {}), settings.get("lines", {})
    if not all(isinstance(part, dict) for part in (adapters, zones, options, lines)) or not (
            adapters or zones or options or lines):
        return "adapters, zones, lines and options must be non-empty objects"
    if len(adapters) > MAX_ADAPTERS or max(len(zones), len(lines)) > MAX_ZONE_SETS or len(options) > MAX_CHOICES:
        return "too many entries"
    for sensor, name in options.items():
        if not isinstance(sensor, str) or not NAME.fullmatch(sensor):
            return "bad sensor id"
        if not option_name_ok(name):
            return "an option is the name of a prepared setting and nothing else"
    # the sensors for which the choice starts a real one, as the server had it when it asked for the password: the node
    # refuses if that is not so (a list made of the API's own knowledge, never of what a person sent)
    real = settings.get("real", [])
    if not isinstance(real, list) or "real" in settings and not real or not all(
            isinstance(s, str) and s in options for s in real) or len(set(real)) != len(real):
        return "real lists sensors that an option is chosen for"
    # which choice the zones and lines were drawn for: only said for a sensor that has some, else it is `installed`
    drawn_for = settings.get("zones_for", {})
    if not isinstance(drawn_for, dict) or "zones_for" in settings and not drawn_for or not all(
            (s in zones or s in lines) and option_name_ok(name) for s, name in drawn_for.items()):
        return "zones_for names the choice of sensors that zones or lines are sent for"
    # the numbers under which this was sent before: the node does not carry out again what it did under one of them
    was = settings.get("was", [])
    if not isinstance(was, list) or "was" in settings and not was or len(was) > MAX_WAS or not all(
            type(n) is int and 0 < n < 2**63 for n in was):
        return "was lists the earlier numbers of this command"
    for sensor in options:
        # another choice has other zones, and nothing may switch it on
        if sensor in adapters or sensor in zones or sensor in lines:
            return "choose an option alone, without another change of the same sensor"
    for sensor, change in adapters.items():
        if not isinstance(sensor, str) or not NAME.fullmatch(sensor):
            return "bad sensor id"
        if not isinstance(change, dict) or set(change) != {"enabled"} or not isinstance(change["enabled"], bool):
            return "an adapter change is {enabled: true|false} and nothing else"
    for sensor, listed in zones.items():
        if not isinstance(sensor, str) or not NAME.fullmatch(sensor):
            return "bad sensor id"
        if not isinstance(listed, list) or not 1 <= len(listed) <= MAX_ZONES or not all(map(_zone_ok, listed)):
            return "zones: 1-16 of {name, polygon of 3-32 points in 0..1}"
        names = [z["name"] for z in listed]
        if len(set(names)) != len(names):
            return "zone names must be unique"
    for sensor, listed in lines.items():
        if not isinstance(sensor, str) or not NAME.fullmatch(sensor):
            return "bad sensor id"
        if not lines_ok(listed):
            return LINES_RULE
        if {line["name"] for line in listed} & {z["name"] for z in zones.get(sensor, [])}:
            return SAME_NAME
    return None


def only_switches_off(settings: dict) -> bool:
    """Such a command never waits for another one (ADR-0031)."""
    return set(settings) == {"adapters"} and not any(c["enabled"] for c in settings["adapters"].values())


def command(node: str, seq: int, expires: datetime, settings: dict) -> dict[str, Any]:
    return {"v": COMMAND_VERSION, "id": hashlib.sha1(f"{node}:{seq}".encode()).hexdigest()[:32], "node": node,
            "seq": seq, "expires": expires.strftime("%Y-%m-%dT%H:%M:%SZ"), "set": settings}


def too_large(doc: dict[str, Any]) -> bool:
    """Whether a node would drop this command unread, and so without an answer. The key does not change the length."""
    return len(sign(b"0" * MIN_KEY_LENGTH, doc)) > MAX_COMMAND_BYTES


def canonical(doc: dict[str, Any]) -> bytes:
    return json.dumps(doc, sort_keys=True, separators=(",", ":"), ensure_ascii=True).encode()


def sign(key: bytes, doc: dict[str, Any]) -> bytes:
    """The wire form of a command: the document plus its MAC."""
    if len(key) < MIN_KEY_LENGTH:
        raise ValueError("command key too short")
    mac = hmac.new(key, canonical(doc), hashlib.sha256).hexdigest()
    return json.dumps({**doc, "mac": mac}, sort_keys=True, separators=(",", ":")).encode()


def open_command(key: bytes, raw: bytes, node_id: str) -> tuple[dict[str, Any] | None, str]:
    """(document, "ok") for a genuine command for this node, else (None, reason).

    Reasons: bad_format, bad_signature, wrong_node. Expiry and replay are the caller's, because they
    depend on its clock and on what it has already applied."""
    if len(key) < MIN_KEY_LENGTH or len(raw) > MAX_COMMAND_BYTES:
        return None, "bad_format"
    try:
        wire = json.loads(raw)
    except (ValueError, RecursionError):
        return None, "bad_format"
    if not isinstance(wire, dict) or not isinstance(wire.get("mac"), str):
        return None, "bad_format"
    doc = {k: v for k, v in wire.items() if k != "mac"}
    expected = hmac.new(key, canonical(doc), hashlib.sha256).hexdigest()
    if not hmac.compare_digest(wire["mac"].encode(errors="replace"), expected.encode()):
        return None, "bad_signature"
    if set(doc) != _DOC_KEYS or doc["v"] != COMMAND_VERSION:
        return None, "bad_format"
    if not (isinstance(doc["seq"], int) and not isinstance(doc["seq"], bool) and doc["seq"] > 0
            and isinstance(doc["id"], str) and isinstance(doc["expires"], str) and isinstance(doc["node"], str)):
        return None, "bad_format"
    if doc["node"] != node_id:
        return None, "wrong_node"
    return doc, "ok"
