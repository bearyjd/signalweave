"""Prepared settings of a sensor that the dashboard may choose by name (ADR-0031). Experimental.

The person who installs the node writes them into edge.toml, one block each:

    [[option]]
    sensor = "cam"          # the id of a sensor that has an [[adapter]] block
    name = "usb-camera"     # the only thing the server ever sends or learns, with the type
    type = "camera"
    source = 0

    [[option]]
    sensor = "wx"
    name = "absent"         # no sensor at all; only where a simulated one is installed

Beside these, `installed` is always there: the sensor as its [[adapter]] block has it. Whatever is chosen, a camera
gets every mask that its [[adapter]] block or any option of the same sensor has, and every zone whose name is in
`masked_zones`: a choice can only add masks. If one block of a sensor cannot be used, nothing is offered for that
sensor, because a mask in it may be lost; what can be read of its masks still counts for the installed camera, also on
a node without a command key. If it is not clear which sensor a block is for, nothing is offered at all. Nothing in a
log or an error repeats a setting, because one can be a camera's address with its password.
"""
from __future__ import annotations

import contextlib
import difflib
import hashlib
import json
import logging
import time
from collections.abc import Callable
from dataclasses import dataclass, replace
from typing import Any

from signalweave_events.commands import ABSENT, INSTALLED, option_name_ok, starts_real
from signalweave_events.privacy import OPTION_TYPES
from signalweave_events.regions import PLANS
from signalweave_sdk import SensorAdapter

from .config import EdgeConfig, build_adapters, make_adapter

log = logging.getLogger("signalweave.edge")
MAX_OPTIONS = 8  # of one sensor
TRIED_S = 300.0  # a choice that has worked this long without a break is kept
FALLBACK_STARTS = 3  # so many runs of the node with the choice on trial ended uncleanly
FORGIVEN_S = 1800.0  # a run that lasts this long forgives those before it
KINDS = {"camera": "camera", "sim-vision": "camera", "gpsd": "gps", "sim-gps": "gps", "sdr": "radio",
         "sim-sdr": "radio", "sim-weather": "weather"}
FRAME = {"name": "frame", "polygon": [[0, 0], [1, 0], [1, 1], [0, 1]]}  # what a camera without zones watches


class BadOption(ValueError):
    """The message names the sensor and the option, never a setting."""


@dataclass(frozen=True)
class Choice:
    name: str
    adapter: str | None  # the type; None: no sensor
    synthetic: bool
    digest: str

    @property
    def real(self) -> bool:
        return starts_real(self.name, self.adapter, self.synthetic)


class SensorOptions:
    """What each sensor can be, by full sensor id. `strict`: raise for a block that cannot be used (to check a file)."""

    def __init__(self, cfg: EdgeConfig, instance: int = 0, *, strict: bool = False,
                 monotonic: Callable[[], float] = time.monotonic):
        self.monotonic, self._node, self._instance = monotonic, cfg.node_id, instance
        self._masked = frozenset(cfg.masked_zones)
        installed = {a["id"]: a for a in cfg.adapters if isinstance(a["id"], str) and isinstance(a["type"], str)}
        self._specs: dict[str, dict[str, dict[str, Any] | None]] = {}  # sensor -> name -> block
        self._choices: dict[str, dict[str, Choice]] = {}
        self._extra: dict[str, tuple[list, list]] = {}  # sensor -> masks and masked zones of all its options
        blocks = cfg.options if isinstance(cfg.options, list) else [cfg.options]
        ids = {a["id"] for a in cfg.adapters if isinstance(a["id"], str)}
        spoiled: set[str] = set()  # sensors with a block that cannot be used
        for number, given in enumerate(blocks, 1):
            sid = given.get("sensor") if isinstance(given, dict) else None
            known = isinstance(sid, str) and sid in ids
            if known:
                masks, zones = self._extra.setdefault(f"{self._node}-{sid}", ([], []))
                masks += _usable(given.get("masks"))
                zones += [z for z in _usable(given.get("zones")) if z["name"] in self._masked]
            try:
                self._read(given, installed)
            except BadOption as exc:
                if strict:
                    raise
                spoiled |= {sid} if known else ids
                log.warning("option %d of edge.toml cannot be used, so nothing can be chosen for %s: %s", number,
                            sid if known else "any sensor", exc)
        for sid, base in installed.items():
            if sid not in spoiled:
                self._add_scans(sid, base)
        for sensor in list(self._specs):
            if sensor.removeprefix(f"{self._node}-") not in spoiled:
                self._offer(sensor, strict)
        self._order = [f"{cfg.node_id}-{a['id']}" for a in cfg.adapters]
        # those that nothing is offered for because a block cannot be used, not because there is none
        self.unusable = {f"{self._node}-{sid}" for sid in spoiled} | self._specs.keys() - self._choices.keys()

    def _read(self, given: Any, installed: dict[str, dict]) -> None:
        if not isinstance(given, dict):
            raise BadOption("it is no [[option]] block")
        sid, name = given.get("sensor"), given.get("name")
        if not isinstance(sid, str) or sid not in installed:
            raise BadOption("its sensor has no [[adapter]] block")
        if not option_name_ok(name) or name == INSTALLED:
            raise BadOption("its name has to be a label of lower-case letters, digits, _ and -, and not 'installed'")
        base = installed[sid]
        if base["type"] not in KINDS:
            raise BadOption(f"{sid} is of a type that is only changed on the node")
        sensor = f"{self._node}-{sid}"
        specs = self._specs.get(sensor) or {INSTALLED: dict(base)}
        if name in specs or len(specs) > MAX_OPTIONS:
            raise BadOption(f"{sid} has an option {name} already, or more than {MAX_OPTIONS} options")
        if name == ABSENT:
            if set(given) != {"sensor", "name"} or not base["type"].startswith("sim-"):
                raise BadOption("'absent' takes no settings, and is only for a sensor that is installed as simulated")
            specs[name] = None
        else:
            kind = given.get("type")
            if not isinstance(kind, str) or kind not in OPTION_TYPES or KINDS[kind] != KINDS[base["type"]]:
                raise BadOption(f"option {name} of {sid} needs a type of the same kind of sensor")
            spec = {**{k: v for k, v in given.items() if k not in ("sensor", "name")}, "id": sid}
            if KINDS[kind] == "gps":  # coordinates only if the person who wrote it asked for them
                spec.setdefault("position", False)
            specs[name] = spec
        self._specs[sensor] = specs

    def _add_scans(self, sid: str, base: dict) -> None:
        """A radio with a fixed gain can be told to search, for any region, with nothing prepared (ADR-0047). They do
        not count towards `MAX_OPTIONS`, and a block of the node's own with such a name wins."""
        gain = base.get("gain_db")
        if base["type"] != "sdr" or "rotation" in base or base.get("scan") is False:
            return
        if isinstance(gain, bool) or not isinstance(gain, (int, float)):
            return
        sensor = f"{self._node}-{sid}"
        specs = self._specs.get(sensor) or {INSTALLED: dict(base)}
        own = base.get("sweep") if isinstance(base.get("sweep"), dict) else {}
        own = {k: v for k, v in own.items() if k not in ("bands", "region")}
        for plan in PLANS:
            specs.setdefault(f"scan-{plan}", {**base, "sweep": {"gain_db": gain, **own, "region": plan}})
        self._specs[sensor] = specs

    def _offer(self, sensor: str, strict: bool) -> None:
        """All of them, if each can be made; else none. This opens no device."""
        specs, offered = self._specs[sensor], {}
        for name, spec in specs.items():
            digest = hashlib.sha256(json.dumps([specs[INSTALLED], name, spec], sort_keys=True,
                                               default=str).encode()).hexdigest()
            if spec is None:
                offered[name] = Choice(name, None, True, digest)
                continue
            try:
                if KINDS[spec["type"]] == "camera":  # also those of a simulated one count for a real one
                    from signalweave_adapter_vision.zones import parse_zones
                    parse_zones(spec.get("masks", [])), parse_zones(spec.get("zones", []))
                synthetic = make_adapter(self._node, spec, self._instance).synthetic
            except Exception as exc:  # noqa: BLE001 - one option must never keep the node from starting
                why = f"the settings of {name!r} of {sensor} cannot be used ({type(exc).__name__})"
                if strict and not isinstance(exc, (ImportError, OSError)):  # this machine may lack what the node has
                    raise BadOption(why) from None
                log.warning("%s, so nothing can be chosen for this sensor", why)
                return
            offered[name] = Choice(name, spec["type"], synthetic, digest)
        self._choices[sensor] = offered

    def sensors(self) -> list[str]:
        return [s for s in self._order if s in self._choices]

    def choices(self, sensor: str) -> dict[str, Choice]:
        return self._choices.get(sensor, {})

    def build(self, sensor: str, name: str) -> SensorAdapter | None:
        """A new adapter for this choice; None for no sensor. Raises if it cannot be made."""
        spec = self._masked_spec(sensor, self._specs[sensor][name])
        return None if spec is None else make_adapter(self._node, spec, self._instance)

    def _masked_spec(self, sensor: str, spec: dict[str, Any] | None) -> dict[str, Any] | None:
        """A camera's block with the masks of the installed one and of all options."""
        if spec is None or spec["type"] != "camera" or sensor not in self._extra:
            return spec
        base = self._specs[sensor][INSTALLED] if sensor in self._specs else spec
        masks, zones = spec.get("masks", []), spec.get("zones", [FRAME])
        if not all(isinstance(part, list) and all(isinstance(z, dict) for z in part) for part in (masks, zones)):
            return spec  # it cannot be made, and says so
        more, hidden = self._extra[sensor]
        masks = _once(masks + _usable(base.get("masks")) + more)
        # a zone with a masked name hides what happens in it, so it stays too, and first (camera.py, apply_remote)
        hidden = _once([z for z in [*zones, *_usable(base.get("zones"))] if z.get("name") in self._masked] + hidden)
        own = [z for z in zones if z.get("name") not in self._masked]
        return {**spec, **({"masks": masks} if masks else {}), **({"zones": hidden + own} if hidden else {})}

    def installed(self, cfg: EdgeConfig) -> EdgeConfig:
        """`cfg` with every mask of its options on the installed cameras as well."""
        return replace(cfg, adapters=[self._masked_spec(f"{self._node}-{a['id']}", a) for a in cfg.adapters])

    def in_order(self, adapters: list[SensorAdapter]) -> list[SensorAdapter]:
        """As edge.toml lists them."""
        place = {s: n for n, s in enumerate(self._order)}
        return sorted(adapters, key=lambda a: place.get(a.sensor_id, len(place)))


def _once(items: list[dict]) -> list[dict]:
    out: list[dict] = []
    for item in items:
        if item not in out:
            out.append(item)
    return out


def _usable(given: Any) -> list[dict]:
    """The masks or zones in here that a camera accepts, each judged alone."""
    from signalweave_adapter_vision.zones import parse_zones
    out = []
    for item in given if isinstance(given, list) else [given]:
        with contextlib.suppress(ValueError, KeyError, TypeError, AttributeError, OverflowError):
            parse_zones([item])
            out.append(item)
    return out


def sensors_and_options(cfg: EdgeConfig, instance: int = 0, **kw: Any) -> tuple[SensorOptions | None,
                                                                              list[SensorAdapter]]:
    """What a node starts with. A sensor that cannot be made fails alone, and no option keeps the node from starting."""
    for block in (*cfg.adapters, *(cfg.options if isinstance(cfg.options, list) else [])):
        if isinstance(block, dict) and block.get("type") == "camera":
            for meant in ("masks", "zones"):  # privacy: a mask that is not read hides nothing
                if meant not in block and difflib.get_close_matches(meant, block, cutoff=0.75):
                    log.warning("a camera in edge.toml has an entry that looks like %r but is spelled differently: it "
                                "does nothing", meant)
    options: SensorOptions | None = SensorOptions(cfg, instance, **kw)
    if not cfg.options and not options.sensors():  # nothing prepared, and no radio that offers a scan of itself
        options = None
    return options, build_adapters(options.installed(cfg) if options else cfg, instance, strict=False)
