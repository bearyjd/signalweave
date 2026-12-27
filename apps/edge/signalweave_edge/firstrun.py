"""First run of an edge node on simulated sensors, then one sensor at a time to real ones.

    python -m signalweave_edge.firstrun init   [--config edge.toml] [--node-id node-1] [--force]
    python -m signalweave_edge.firstrun status [--config edge.toml]
    python -m signalweave_edge.firstrun remove <sensor-id> [--config edge.toml]
    python -m signalweave_edge.firstrun use <sensor-id> <adapter-type> [--set key=value ...] [--config edge.toml]
    python -m signalweave_edge.firstrun offer <sensor-id> <adapter-type|absent> [name] [--set key=value ...]
    python -m signalweave_edge.firstrun withdraw <sensor-id> <name>
    python -m signalweave_edge.firstrun init --profile setup.toml     # node id and real sensors, from a profile
    python -m signalweave_edge.firstrun save-profile setup.toml       # write those choices of this config to a profile

`init` writes a config in which every sensor is a labelled simulated adapter (`sim-*`; their events carry
provenance.synthetic = true, and the dashboard marks them SIMULATED). `use` changes ONE adapter block of that file to
another type, keeping its id, so nothing else has to be edited; the previous file is kept as `<config>.bak`. Nothing
here opens a device or a network connection: the new adapter is only tried when the node starts. Restart the node
afterwards. `use <id> sim-<kind>` goes back. There is no real weather adapter: `remove wx` drops the simulated
weather sensor, which is the only way to reach a first-run state with real sensors alone.

`offer` prepares a second set of settings for a sensor, which an admin can then choose by name in the dashboard
(ADR-0031, experimental; the node needs a command key). It changes nothing by itself. `use` on such a sensor ends
whatever was chosen in the dashboard: what is done here wins.
"""
from __future__ import annotations

import argparse
import contextlib
import json
import os
import re
import stat
import sys
import tomllib
from pathlib import Path
from typing import Any

from signalweave_events.commands import option_name_ok
from signalweave_events.privacy import OPTION_TYPES

from . import setup_profile
from .config import _registry, build_adapters, load
from .options import KINDS, SensorOptions

NODE_ID = re.compile(r"[a-z][a-z0-9-]{0,40}")  # what scripts/init_secrets.py allows
SIMULATED = (("sim-gps", "gps", {}), ("sim-sdr", "sdr", {}),
             # many visits, so that there is an arrival to show a few minutes after midnight UTC
             ("sim-vision", "cam", {"visits_per_day": 1000}), ("sim-weather", "wx", {}))
# what a real adapter needs to start at all; any of it can be replaced with --set
PRESETS: dict[str, dict[str, Any]] = {
    "gpsd": {"host": "127.0.0.1", "port": 2947},
    "sdr": {"source": "soapy", "driver": "driver=bladerf", "period_s": 60,
            "bands": [{"name": "ism_915", "center_hz": 915e6, "sample_rate": 2e6}]},
    "camera": {"source": 0, "detector": "motion"},  # `motion` needs no model file; use yolox for vehicles
}
HEADER = """\
# First-run edge configuration, written by `python -m signalweave_edge.firstrun init`.
# Every sensor below is SIMULATED (type = "sim-..."): its events are labelled synthetic and the dashboard shows
# SIMULATED next to them. Switch one sensor at a time with
#   python -m signalweave_edge.firstrun use <id> <real type> [--set key=value ...]
# and restart the node. See docs/DEPLOYMENT.md, "First run".
"""


# a table after an [[adapter]] block that is not part of it. An [[option]] may be indented; other lines that
# start so are rather a part of a list
AFTER = r"(?m)^\[(?!\[adapter\]\])(?!adapter[.\]])|^[ \t]*\[\[[ \t]*option[ \t]*\]\]"
OWN_KEYS = ("sensor", "name", "type", "id", "revision")  # of a block: no setting


class FirstRunError(ValueError):
    """A request that cannot be carried out; the message says what to change."""


def fmt(value: Any) -> str:
    """A TOML value for the few shapes adapter settings have: scalars, lists and inline tables."""
    if isinstance(value, bool):
        return "true" if value else "false"
    if isinstance(value, (int, float)):
        return repr(value)
    if isinstance(value, str):
        return json.dumps(value)  # a JSON string is a valid TOML basic string
    if isinstance(value, list):
        return "[" + ", ".join(fmt(v) for v in value) + "]"
    if isinstance(value, dict):
        return "{ " + ", ".join(f"{k} = {fmt(v)}" for k, v in value.items()) + " }"
    raise FirstRunError(f"cannot write a {type(value).__name__} value")


def block(kind: str, sid: str, settings: dict[str, Any]) -> str:
    return "[[adapter]]\n" + f"type = {fmt(kind)}\nid = {fmt(sid)}\n" + "".join(
        f"{k} = {fmt(v)}\n" for k, v in settings.items())


def first_run_text(node_id: str = "node-1") -> str:
    if not NODE_ID.fullmatch(node_id):
        raise FirstRunError("node id: lower-case letters, digits and '-', starting with a letter")
    head = f'{HEADER}\n[node]\nid = "{node_id}"\nclock = "real"\ntick_s = 1.0\n\n[privacy]\nprofile = "production"\n'
    return head + "".join("\n" + block(t, i, s) for t, i, s in SIMULATED)


def _split(text: str) -> tuple[str, list[str]]:
    """The part before the first adapter block, and each adapter block with the text up to the next one."""
    parts = re.split(r"(?m)^(?=\[\[adapter\]\])", text)
    return parts[0], parts[1:]


def _id(chunk: str) -> str | None:
    m = re.search(r'(?m)^id\s*=\s*"([^"]+)"', chunk)
    return m.group(1) if m else None


def _type(chunk: str) -> str | None:
    m = re.search(r'(?m)^type\s*=\s*"([^"]+)"', chunk)
    return m.group(1) if m else None


def sensors(text: str) -> list[dict[str, Any]]:
    """Each sensor in the config: id, adapter type, and whether it is simulated."""
    return [{"id": _id(c), "type": _type(c), "simulated": (_type(c) or "").startswith("sim-")}
            for c in _split(text)[1]]


def switch(text: str, sensor_id: str, kind: str, settings: dict[str, Any] | None = None) -> str:
    """The config with the adapter `sensor_id` replaced by one of type `kind` (same id), everything else untouched.
    Settings of the old block are dropped, because they belonged to another adapter type. A camera's zones and privacy
    masks are kept, and so is a GPS's `position`: nobody would miss them until it was too late.
    A GPS that was simulated until now sends no position unless `settings` ask for it. One that is real already goes on
    as before, also if its block does not say (written by an older version)."""
    if kind not in _registry():
        raise FirstRunError(f"unknown adapter type; known: {', '.join(sorted(_registry()))}")
    if kind == "isolated":
        raise FirstRunError("plugins need a manifest and grants: write that block by hand (docs/PLUGIN-SDK.md)")
    head, chunks = _split(text)
    found = [i for i, c in enumerate(chunks) if _id(c) == sensor_id]
    if not found:
        have = ", ".join(str(_id(c)) for c in chunks) or "none"
        raise FirstRunError(f"no sensor of that name; the file has: {have}")
    old = chunks[found[0]]
    # a table after the adapter ([privacy], ...) is not part of it: the last block runs to the end of the file
    m = re.search(AFTER, old)
    tail = old[m.start():] if m else ""
    body = old[:m.start()] if m else old
    try:
        had = tomllib.loads(body)["adapter"][0]
    except tomllib.TOMLDecodeError as exc:
        raise FirstRunError(f"the block of {sensor_id} is not valid TOML ({exc}); nothing was written") from None
    keep = {"camera": ("zones", "masks", "lines"), "sim-vision": ("zones", "masks", "lines"),
            "gpsd": ("position", "motion", "moving_speed_mps", "still_speed_mps", "moving_after_s", "still_after_s",
                     "lost_after_s"),
            "sim-gps": ("position", "motion"), "sdr": ("mobile", "sweep", "scan")}.get(kind, ())
    place = {"position": False} if kind == "gpsd" and had.get("type") != "gpsd" else {}
    merged = {**PRESETS.get(kind, {}), **place, **{k: had[k] for k in keep if k in had}, **(settings or {})}
    trailing = body[len(body.rstrip("\n")):]  # keep the blank line before the next block
    chunks[found[0]] = block(kind, sensor_id, merged) + trailing + tail
    out = head + "".join(chunks)
    try:
        tomllib.loads(out)
    except tomllib.TOMLDecodeError as exc:
        raise FirstRunError(f"the result is not valid TOML ({exc}); nothing was written") from None
    return out


def drop(text: str, sensor_id: str) -> str:
    """The config without the adapter `sensor_id`; a table after the last adapter stays."""
    head, chunks = _split(text)
    found = [i for i, c in enumerate(chunks) if _id(c) == sensor_id]
    if not found:
        have = ", ".join(str(_id(c)) for c in chunks) or "none"
        raise FirstRunError(f"no sensor of that name; the file has: {have}")
    old = chunks[found[0]]
    m = re.search(AFTER, old)
    chunks[found[0]] = old[m.start():] if m else ""
    out = head + "".join(chunks)
    try:
        tomllib.loads(out)
    except tomllib.TOMLDecodeError as exc:
        raise FirstRunError(f"the result is not valid TOML ({exc}); nothing was written") from None
    return out


def _write(path: Path, text: str, *, backup: bool) -> None:
    if backup and path.exists():
        _private(path, ".bak", path.read_text())
    os.replace(_private(path, ".tmp", text), path)


def _private(path: Path, suffix: str, text: str) -> Path:
    """A file beside `path` that nobody can read who cannot read `path`: it may hold a camera's password."""
    beside = path.with_name(path.name + suffix)
    beside.unlink(missing_ok=True)
    mode = stat.S_IMODE(path.stat().st_mode) if path.exists() else None
    with os.fdopen(os.open(beside, os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o666 if mode is None else 0o600), "w") as f:
        if mode is not None:
            os.fchmod(f.fileno(), mode)
        f.write(text)
    return beside


def init(path: Path, node_id: str, force: bool = False) -> None:
    if path.exists() and not force:
        raise FirstRunError(f"{path} exists; pass --force to replace it (the old file is kept as {path}.bak)")
    _write(path, first_run_text(node_id), backup=True)
    load(str(path), {})  # it must load, or it is not written for the node to trip over


def use(path: Path, sensor_id: str, kind: str, settings: dict[str, Any]) -> None:
    if not path.exists():
        raise FirstRunError(f"{path} does not exist. If you ran `init` with --config <path>, pass the same --config "
                            "(or set SW_EDGE_CONFIG); otherwise run `init` first")
    text = path.read_text()
    if options(text, sensor_id):  # a choice made in the dashboard counts only for the very same settings: change them
        had = next((a for a in tomllib.loads(text).get("adapter", []) if a.get("id") == sensor_id), {}).get("revision")
        settings = {**settings, "revision": (had if type(had) is int else 0) + 1}
    if kind == "gpsd" and "position" not in settings and any(
            o.get("type") == "gpsd" and o.get("position") is True for o in options(text, sensor_id)) and not any(
            a.get("id") == sensor_id and a.get("type") == "gpsd" for a in tomllib.loads(text).get("adapter", [])):
        # which choice is in use is not written here, and neither answer may be given without a word
        raise FirstRunError(f"a choice that is prepared for {sensor_id} sends where it is. Say whether this one is to: "
                            "add --set position=true or --set position=false")
    out = switch(text, sensor_id, kind, settings)
    tmp = _private(path, ".check", out)
    try:
        cfg = load(str(tmp), {})  # the node's own reading of the file, before it replaces the old one
        cfg.adapters = [a for a in cfg.adapters if a.get("id") == sensor_id]
        with contextlib.suppress(ImportError, OSError):  # a package or file that this machine lacks: the node may not
            build_adapters(cfg)  # opens no device
    except (ValueError, KeyError, TypeError) as exc:
        raise FirstRunError(f"the node would not accept the result ({exc}); nothing was changed") from None
    finally:
        tmp.unlink()
    _write(path, out, backup=True)


def remove(path: Path, sensor_id: str) -> None:
    if not path.exists():
        raise FirstRunError(f"{path} does not exist. If you ran `init` with --config <path>, pass the same --config "
                            "(or set SW_EDGE_CONFIG); otherwise run `init` first")
    out = drop(path.read_text(), sensor_id)
    for option in options(out, sensor_id):
        out = drop_option(out, sensor_id, option["name"])
    if not sensors(out):  # without any, the node would start the simulated ones it has built in
        raise FirstRunError(f"{sensor_id} is the only sensor of this node: switch it to another type, or stop the node")
    tmp = _private(path, ".check", out)
    try:
        load(str(tmp), {})
    except (ValueError, KeyError) as exc:
        raise FirstRunError(f"the node would not accept the result ({exc}); nothing was changed") from None
    finally:
        tmp.unlink()
    _write(path, out, backup=True)


def options(text: str, sensor_id: str | None = None) -> list[dict[str, Any]]:
    """The [[option]] blocks, of one sensor or of all."""
    found = tomllib.loads(text).get("option", [])
    return [o for o in (found if isinstance(found, list) else []) if isinstance(o, dict)
            and isinstance(o.get("name"), str) and sensor_id in (None, o.get("sensor"))]


def drop_option(text: str, sensor_id: str, name: str) -> str:
    before = tomllib.loads(text)
    left = [o for o in before.get("option", []) if not isinstance(o, dict)
            or (o.get("sensor"), o.get("name")) != (sensor_id, name)] if isinstance(before.get("option"), list) else []
    wanted = {**{k: v for k, v in before.items() if k != "option"}, **({"option": left} if left else {})}
    parts = re.split(r"(?m)^(?=[ \t]*\[)", text)  # at each header, and also at some lines within a list
    for i, part in enumerate(parts):
        if not re.match(r"[ \t]*\[\[[ \t]*option[ \t]*\]\]", part):
            continue
        for end in range(i + 1, len(parts) + 1):
            out = "".join(parts[:i] + parts[end:])
            with contextlib.suppress(tomllib.TOMLDecodeError):
                if tomllib.loads(out) == wanted:
                    return out
            if end < len(parts) and re.match(r"[ \t]*\[\[[ \t]*option", parts[end]):
                break  # the next block
    raise FirstRunError("that sensor has no option of this name that can be taken out; edit the file by hand. What was "
                        "given is not repeated here, because it can hold a password")


def withdraw(path: Path, sensor_id: str, name: str) -> None:
    """Also without the backup: an earlier one can hold the settings that are taken out here."""
    _write(path, drop_option(path.read_text(), sensor_id, name), backup=False)
    path.with_name(path.name + ".bak").unlink(missing_ok=True)


def offer(path: Path, sensor_id: str, kind: str, name: str | None, settings: dict[str, Any]) -> str:
    """Prepare another set of settings for a sensor, for the dashboard to choose by name. Returns the name."""
    if wrong := sorted(set(settings) & set(OWN_KEYS)):
        raise FirstRunError(f"{', '.join(wrong)} cannot be given with --set: the sensor, the type and the name come "
                            "before it")
    text, name = path.read_text(), name or kind
    installed = next((a for a in tomllib.loads(text).get("adapter", []) if a.get("id") == sensor_id), None)
    if installed is None:
        raise FirstRunError("no sensor of that name; the file has: "
                            + (", ".join(str(s["id"]) for s in sensors(text)) or "none"))
    if any(o["name"] == name for o in options(text, sensor_id)):
        text = drop_option(text, sensor_id, name)
    given: dict[str, Any] = {"sensor": sensor_id, "name": name}
    if kind != "absent":
        keep = {k: installed[k] for k in ("zones", "masks", "lines") if k in installed} if (
            KINDS.get(kind) == "camera") else {}
        # a position only if it is asked for here: nobody in front of the dashboard could tell that it is sent
        place = {"position": False} if KINDS.get(kind) == "gps" else {}
        given |= {"type": kind, **PRESETS.get(kind, {}), **keep, **place, **settings}
    elif settings or name != "absent":
        raise FirstRunError("absent takes no name and no settings")
    out = text.rstrip("\n") + "\n\n[[option]]\n" + "".join(f"{k} = {fmt(v)}\n" for k, v in given.items())
    tmp = _private(path, ".check", out)
    try:
        cfg = load(str(tmp), {})
        SensorOptions(cfg, strict=True)  # all of them: one bad block can end the others. Opens no device
    except (ValueError, KeyError, TypeError) as exc:
        raise FirstRunError(f"the node would not accept the result ({exc}); nothing was changed") from None
    finally:
        tmp.unlink()
    _write(path, out, backup=True)
    return name


# profile sensor id -> the real adapter type (its settings are the presets, as with `use`); weather has none
REAL_TYPE = {"gps": "gpsd", "sdr": "sdr", "cam": "camera"}


def profile_of(path: Path) -> setup_profile.Profile:
    """The sensor part of the setup profile for this config: the node id and, for each first-run sensor id, whether
    it is simulated, real or absent. A sensor of another kind (a plugin, a different id) is left out, not guessed.
    Zones, presets and every other setting stay in the config and are not copied."""
    if not path.exists():
        raise FirstRunError(f"{path} does not exist; nothing to save")
    text = path.read_text()
    try:
        node_id = tomllib.loads(text).get("node", {}).get("id")
    except tomllib.TOMLDecodeError as exc:
        raise FirstRunError(f"{path} is not valid TOML ({exc})") from None
    prof = setup_profile.Profile()
    if isinstance(node_id, str) and NODE_ID.fullmatch(node_id):
        prof.node_id = node_id
    found = {s["id"]: s for s in sensors(text)}
    for _, sid, _ in SIMULATED:
        s = found.get(sid)
        if s is None:
            prof.sensors[sid] = "none"
        elif s["simulated"]:
            prof.sensors[sid] = "simulated"
        elif s["type"] == REAL_TYPE.get(sid):
            prof.sensors[sid] = "real"
    return prof


def apply_profile(text: str, prof: setup_profile.Profile) -> str:
    """The first-run config text changed to the sensor choices of the profile (the same switch as `use`)."""
    for sid, mode in prof.sensors.items():
        if mode == "real":
            if sid not in REAL_TYPE:
                raise FirstRunError("the profile asks for a real weather sensor; there is none")
            text = switch(text, sid, REAL_TYPE[sid])
        elif mode == "none":
            text = drop(text, sid)
    return text


def init_from_profile(path: Path, prof: setup_profile.Profile, node_id: str | None, force: bool = False) -> None:
    if path.exists() and not force:
        raise FirstRunError(f"{path} exists; pass --force to replace it (the old file is kept as {path}.bak)")
    out = apply_profile(first_run_text(node_id or prof.node_id or "node-1"), prof)
    tmp = _private(path, ".check", out)
    try:
        load(str(tmp), {})
    except (ValueError, KeyError) as exc:
        raise FirstRunError(f"the node would not accept the result ({exc}); nothing was written") from None
    finally:
        tmp.unlink()
    _write(path, out, backup=True)


def parse_setting(item: str) -> tuple[str, Any]:
    key, sep, raw = item.partition("=")
    if not sep or not re.fullmatch(r"[a-z][a-z0-9_]*", key):
        raise FirstRunError("--set wants key=value, with a key of lower-case letters, digits and _. What was given is "
                            "not repeated here, because it can hold a password")
    try:
        return key, json.loads(raw)
    except json.JSONDecodeError:
        return key, raw  # a bare word is text


def main(argv: list[str] | None = None) -> int:
    ap = argparse.ArgumentParser(prog="python -m signalweave_edge.firstrun", description=__doc__.split("\n\n")[0])
    ap.add_argument("--config", default=os.environ.get("SW_EDGE_CONFIG", "edge.toml"))
    sub = ap.add_subparsers(dest="cmd", required=True)
    # --config also after the subcommand, as docs/DEPLOYMENT.md writes it (SUPPRESS keeps a value given before it)
    shared = argparse.ArgumentParser(add_help=False)
    shared.add_argument("--config", default=argparse.SUPPRESS)
    p = sub.add_parser("init", parents=[shared], help="write a config with simulated sensors only")
    p.add_argument("--node-id", default=os.environ.get("SW_NODE_ID"))
    p.add_argument("--force", action="store_true")
    p.add_argument("--profile", type=Path, help="setup profile: node id and which sensors are real (DEPLOYMENT.md)")
    sub.add_parser("status", parents=[shared], help="list each sensor and whether it is simulated")
    p = sub.add_parser("save-profile", parents=[shared], help="write the node id and sensor choices to a file")
    p.add_argument("file", type=Path)
    p = sub.add_parser("remove", parents=[shared], help="drop one sensor (the simulated weather has no real type)")
    p.add_argument("sensor_id")
    p = sub.add_parser("use", parents=[shared], help="switch one sensor to another adapter type")
    p.add_argument("sensor_id")
    p.add_argument("adapter_type")
    p.add_argument("--set", action="append", default=[], metavar="KEY=VALUE", help="a setting (JSON or text)")
    p = sub.add_parser("offer", parents=[shared], help="prepare settings that the dashboard may choose by name")
    p.add_argument("sensor_id")
    p.add_argument("adapter_type", help="or `absent`, for a simulated sensor: that there is none")
    p.add_argument("name", nargs="?", help="what the dashboard calls it (default: the type)")
    p.add_argument("--set", action="append", default=[], metavar="KEY=VALUE", help="a setting (JSON or text)")
    p = sub.add_parser("withdraw", parents=[shared], help="take a prepared choice back")
    p.add_argument("sensor_id")
    p.add_argument("name")
    a = ap.parse_args(argv)
    path = Path(a.config)
    try:
        if a.cmd == "init":
            if a.profile:
                init_from_profile(path, setup_profile.load(a.profile), a.node_id, a.force)  # --node-id wins
                print(f"wrote {path} from {a.profile}. Real sensors are tried only when the node starts.")
            else:
                init(path, a.node_id or "node-1", a.force)
                print(f"wrote {path}: all sensors simulated. Start the node, then switch sensors one at a time.")
        elif a.cmd == "save-profile":
            prof = profile_of(path)
            if a.file.exists():  # one profile serves server and edge: keep the sections this command does not own
                try:
                    prof = setup_profile.merge(setup_profile.load(a.file), prof)
                except setup_profile.ProfileError:
                    raise setup_profile.ProfileError("exists_not_profile") from None
                prof.sensors = profile_of(path).sensors  # the config is the truth for sensors, not the old file
            state = setup_profile.write(a.file, prof)
            print(f"{a.file}: {state} (node id and sensor choices updated; other sections kept; "
                  f"zones and settings stay in {path})")
        elif a.cmd == "use":
            use(path, a.sensor_id, a.adapter_type, dict(parse_setting(s) for s in a.set))
            print(f"{a.sensor_id} is now {a.adapter_type}. Restart the node to apply it (old file: {path}.bak).")
            if a.adapter_type == "gpsd":
                gps = next(s for s in tomllib.loads(path.read_text())["adapter"] if s.get("id") == a.sensor_id)
                print("With a fix, its readings say where it is. To end that, add --set position=false."
                      if gps.get("position", True) else
                      "Its new readings do not say where it is (older ones that still wait to be sent may). To "
                      "send that too, add --set position=true.")
        elif a.cmd == "offer":
            name = offer(path, a.sensor_id, a.adapter_type, a.name, dict(parse_setting(s) for s in a.set))
            print(f"{name} can be chosen for {a.sensor_id} in the dashboard once the node was restarted "
                  f"(old file: {path}.bak).")
        elif a.cmd == "withdraw":
            withdraw(path, a.sensor_id, a.name)
            print(f"That choice is no longer offered for {a.sensor_id}. Restart the node to apply it. No backup is "
                  "kept, because it would still hold these settings.")
        elif a.cmd == "remove":
            remove(path, a.sensor_id)
            print(f"{a.sensor_id} is removed. Restart the node to apply it (old file: {path}.bak).")
        else:
            text = path.read_text()
            for s in sensors(text):
                print(f"{s['id']:<12} {s['type']:<12} {'SIMULATED' if s['simulated'] else 'real'}")
                for o in options(text, s["id"]):
                    if option_name_ok(o["name"]) and o.get("type", "no sensor") in (*OPTION_TYPES, "no sensor"):
                        print(f"{'':<12} the dashboard may choose {o['name']} ({o.get('type', 'no sensor')})")
                    else:  # not repeated: it can be anything, also an address
                        print(f"{'':<12} an option whose name or type cannot be used, so none can be chosen")
    except (FirstRunError, setup_profile.ProfileError, OSError, tomllib.TOMLDecodeError) as exc:
        print(f"error: {exc}", file=sys.stderr)
        return 1
    return 0


if __name__ == "__main__":
    sys.exit(main())
