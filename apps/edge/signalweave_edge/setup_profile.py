"""The saved setup profile: the choices of a setup, in one plain TOML file, so that a reinstall or a second server or
node repeats them without asking again. Standard library only, so that scripts/signalweave_init.py can load this file
by path on a host where SignalWeave is not installed.

    version = 1
    [server]                 # scripts/signalweave_init.py
    api_port = 8443          # 1..65535
    mqtt_port = 8883
    stack = "server"         # "server" or "full" (the compose profile)
    hosts = ["sw.lan"]       # LAN names or addresses for the certificates
    nodes = ["porch"]        # node ids that get an account
    timezone = "Europe/Berlin"   # the site's time zone, for days and hours on the dashboard
    [retention]              # days per category; audit at least 30; 1..3650
    standard = 90
    [edge]                   # python -m signalweave_edge.firstrun
    node_id = "porch"
    [sensors]                # gps, sdr, cam, wx: "simulated" | "real" | "none"
    gps = "real"

Not stored, by design: any secret, key, password, token, certificate or address of a device, zones and their names or
presets (they live in the edge config), counts or readings of any kind. The reader is closed: an unknown section, key
or value is refused with a fixed sentence (it never repeats what the file said), and a file from a newer version
says so.
A profile is a record of choices; reading one changes nothing by itself.
"""
from __future__ import annotations

import os
import re
import tomllib
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any

VERSION = 1
MAX_BYTES = 16 * 1024
HOST_RE = re.compile(r"^[A-Za-z0-9]([A-Za-z0-9.-]{0,251}[A-Za-z0-9])?$")
NODE_RE = re.compile(r"[a-z][a-z0-9-]{0,40}")  # what scripts/init_secrets.py allows
STACKS = ("server", "full")
RETENTION_KEYS = ("ephemeral", "short", "standard", "long", "audit")  # events.RETENTION_CATEGORIES
MIN_AUDIT_DAYS = 30                                                   # core.service.MIN_AUDIT_DAYS
ZONE_RE = re.compile(r"[A-Za-z][A-Za-z0-9_+-]{0,30}(/[A-Za-z0-9_+-]{1,30}){0,2}")  # the shape only
SENSOR_IDS = ("gps", "sdr", "cam", "wx")                              # the sensor ids of firstrun.SIMULATED
SENSOR_MODES = ("simulated", "real", "none")
MAX_LIST = 32
SECTIONS: dict[str, tuple[str, ...]] = {
    "server": ("api_port", "mqtt_port", "stack", "hosts", "nodes", "timezone"),
    "retention": RETENTION_KEYS,
    "edge": ("node_id",),
    "sensors": SENSOR_IDS,
}

# Every refusal is one of these sentences. Nothing from the file is repeated in them.
ERRORS = {
    "unreadable": "The profile file cannot be read.",
    "too_big": "The profile file is too large (over 16 KiB).",
    "not_toml": "The profile file is not valid TOML.",
    "no_version": "The profile has no version number.",
    "newer": "The profile was made by a newer version of SignalWeave; update this install before using it.",
    "bad_version": "The profile version is not a supported number.",
    "unknown_section": "The profile has a section that is not part of the setup profile.",
    "unknown_key": "The profile has a key that is not part of the setup profile.",
    "bad_value": "The profile has a value that is not allowed for its key.",
    "exists_not_profile": "The file to write exists and is not a setup profile; it was left alone.",
}


class ProfileError(ValueError):
    def __init__(self, code: str):
        super().__init__(ERRORS[code])
        self.code = code


@dataclass
class Profile:
    """None (or an empty list or dict) means "not decided here"."""
    api_port: int | None = None
    mqtt_port: int | None = None
    stack: str | None = None
    hosts: list[str] = field(default_factory=list)
    nodes: list[str] = field(default_factory=list)
    timezone: str | None = None
    retention: dict[str, int] = field(default_factory=dict)
    node_id: str | None = None
    sensors: dict[str, str] = field(default_factory=dict)


def _port(v: Any) -> bool:
    return isinstance(v, int) and not isinstance(v, bool) and 1 <= v <= 65535


def _zone(v: Any) -> bool:
    return isinstance(v, str) and bool(ZONE_RE.fullmatch(v))


def _names(v: Any, ok) -> bool:
    return (isinstance(v, list) and len(v) <= MAX_LIST and len(set(v)) == len(v)
            and all(isinstance(x, str) and ok(x) for x in v))


def _days(key: str, v: Any) -> bool:
    return (isinstance(v, int) and not isinstance(v, bool) and 1 <= v <= 3650
            and (key != "audit" or v >= MIN_AUDIT_DAYS))


def parse(text: str) -> Profile:
    if len(text.encode("utf-8", "replace")) > MAX_BYTES:
        raise ProfileError("too_big")
    try:
        raw = tomllib.loads(text)
    except tomllib.TOMLDecodeError:
        raise ProfileError("not_toml") from None
    if "version" not in raw:
        raise ProfileError("no_version")
    ver = raw["version"]
    if not isinstance(ver, int) or isinstance(ver, bool) or ver < 1:
        raise ProfileError("bad_version")
    if ver > VERSION:
        raise ProfileError("newer")
    p = Profile()
    for name, table in raw.items():
        if name == "version":
            continue
        if name not in SECTIONS or not isinstance(table, dict):
            raise ProfileError("unknown_section")
        for key in table:
            if key not in SECTIONS[name]:
                raise ProfileError("unknown_key")
    s = raw.get("server", {})
    if "api_port" in s:
        if not _port(s["api_port"]):
            raise ProfileError("bad_value")
        p.api_port = s["api_port"]
    if "mqtt_port" in s:
        if not _port(s["mqtt_port"]):
            raise ProfileError("bad_value")
        p.mqtt_port = s["mqtt_port"]
    if "stack" in s:
        if s["stack"] not in STACKS:
            raise ProfileError("bad_value")
        p.stack = s["stack"]
    for key, ok in (("hosts", HOST_RE.fullmatch), ("nodes", NODE_RE.fullmatch)):
        if key in s:
            if not _names(s[key], ok):
                raise ProfileError("bad_value")
            setattr(p, key, list(s[key]))
    if "timezone" in s:
        if not _zone(s["timezone"]):
            raise ProfileError("bad_value")
        p.timezone = s["timezone"]
    for key, v in raw.get("retention", {}).items():
        if not _days(key, v):
            raise ProfileError("bad_value")
        p.retention[key] = v
    e = raw.get("edge", {})
    if "node_id" in e:
        if not (isinstance(e["node_id"], str) and NODE_RE.fullmatch(e["node_id"])):
            raise ProfileError("bad_value")
        p.node_id = e["node_id"]
    for key, v in raw.get("sensors", {}).items():
        if v not in SENSOR_MODES:
            raise ProfileError("bad_value")
        p.sensors[key] = v
    return p


def load(path: Path) -> Profile:
    try:
        with open(path, "rb") as f:
            data = f.read(MAX_BYTES + 1)
        text = data.decode("utf-8")
    except (OSError, UnicodeDecodeError):
        raise ProfileError("unreadable") from None
    return parse(text)


def _q(s: str) -> str:
    return '"' + s + '"'  # every string here has passed a pattern with no quote, backslash or control character


def validate(p: Profile) -> None:
    """The same rules the reader applies, for a profile built in code or from the command line."""
    ok = ((p.api_port is None or _port(p.api_port)) and (p.mqtt_port is None or _port(p.mqtt_port))
          and (p.stack is None or p.stack in STACKS) and _names(p.hosts, HOST_RE.fullmatch)
          and _names(p.nodes, NODE_RE.fullmatch) and (p.timezone is None or _zone(p.timezone))
          and all(k in RETENTION_KEYS and _days(k, v) for k, v in p.retention.items())
          and (p.node_id is None or (isinstance(p.node_id, str) and bool(NODE_RE.fullmatch(p.node_id))))
          and all(k in SENSOR_IDS and v in SENSOR_MODES for k, v in p.sensors.items()))
    if not ok:
        raise ProfileError("bad_value")


def dumps(p: Profile) -> str:
    """The file text: validated again on the way out, in a fixed order, so the same choices give the same bytes."""
    validate(p)
    lines = ["# SignalWeave setup profile: choices only, nothing sensitive is ever written here.",
             "# Read by `scripts/signalweave_init.py --profile FILE` and `python -m signalweave_edge.firstrun`.",
             f"version = {VERSION}"]
    server = []
    if p.api_port is not None:
        server.append(f"api_port = {p.api_port}")
    if p.mqtt_port is not None:
        server.append(f"mqtt_port = {p.mqtt_port}")
    if p.stack is not None:
        server.append(f"stack = {_q(p.stack)}")
    if p.hosts:
        server.append("hosts = [" + ", ".join(_q(h) for h in p.hosts) + "]")
    if p.nodes:
        server.append("nodes = [" + ", ".join(_q(n) for n in p.nodes) + "]")
    if p.timezone is not None:
        server.append(f"timezone = {_q(p.timezone)}")
    if server:
        lines += ["", "[server]"] + server
    if p.retention:
        lines += ["", "[retention]"] + [f"{k} = {p.retention[k]}" for k in RETENTION_KEYS if k in p.retention]
    if p.node_id is not None:
        lines += ["", "[edge]", f"node_id = {_q(p.node_id)}"]
    if p.sensors:
        lines += ["", "[sensors]"] + [f"{k} = {_q(p.sensors[k])}" for k in SENSOR_IDS if k in p.sensors]
    text = "\n".join(lines) + "\n"
    parse(text)  # what is written must be what the reader accepts
    return text


def write(path: Path, p: Profile) -> str:
    """Write atomically. Returns created | kept | replaced. A file that is not a setup profile is never replaced."""
    text = dumps(p)
    state = "created"
    if path.exists():
        try:
            old = path.read_text()
            parse(old)
        except (OSError, UnicodeDecodeError, ProfileError):
            raise ProfileError("exists_not_profile") from None
        state = "kept" if old == text else "replaced"
    if state != "kept":
        tmp = path.with_name(path.name + ".tmp")
        tmp.write_text(text)
        os.replace(tmp, path)
    return state


def merge(base: Profile, over: Profile) -> Profile:
    """`over` wins where it decides something; lists are the union, `base` first."""
    out = Profile(**{k: list(v) if isinstance(v, list) else dict(v) if isinstance(v, dict) else v
                     for k, v in base.__dict__.items()})
    for k in ("api_port", "mqtt_port", "stack", "node_id", "timezone"):
        if getattr(over, k) is not None:
            setattr(out, k, getattr(over, k))
    for k in ("hosts", "nodes"):
        setattr(out, k, list(dict.fromkeys(getattr(base, k) + getattr(over, k))))
    out.retention.update(over.retention)
    out.sensors.update(over.sensors)
    return out
