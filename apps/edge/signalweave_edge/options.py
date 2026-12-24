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
`masked_zones`: a choice can only add masks. A block that cannot be used is left out, and nothing in a log or an error
repeats a setting, because one can be a camera's address with its password.
"""
from __future__ import annotations

import hashlib
import json
import logging
import time
from collections.abc import Callable
from dataclasses import dataclass, replace
from typing import Any

from signalweave_events.commands import ABSENT, INSTALLED, option_name_ok
from signalweave_events.privacy import OPTION_TYPES
from signalweave_sdk import SensorAdapter

from .config import EdgeConfig, make_adapter

log = logging.getLogger("signalweave.edge")
MAX_OPTIONS = 8  # of one sensor
TRIED_S = 300.0  # a choice that has worked this long without a break is kept
FALLBACK_STARTS = 3  # so many starts of the last 30 minutes ended uncleanly, and the choice was never kept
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


class SensorOptions:
    """What each sensor can be, by full sensor id. `strict`: raise for a block that cannot be used (to check a file)."""

    def __init__(self, cfg: EdgeConfig, instance: int = 0, *, strict: bool = False,
                 monotonic: Callable[[], float] = time.monotonic):
        self.monotonic, self._node, self._instance = monotonic, cfg.node_id, instance
        self._masked = frozenset(cfg.masked_zones)
        installed = {a["id"]: a for a in cfg.adapters if isinstance(a["id"], str) and isinstance(a["type"], str)}
        self._specs: dict[str, dict[str, dict[str, Any] | None]] = {}  # sensor -> name -> block
        self._choices: dict[str, dict[str, Choice]] = {}
        blocks = cfg.options if isinstance(cfg.options, list) else [None]
        for number, given in enumerate(blocks, 1):
            try:
                self._read(given, installed)
            except BadOption as exc:
                if strict:
                    raise
                log.warning("option %d of edge.toml is left out: %s", number, exc)
        for sensor in list(self._specs):
            self._offer(sensor, strict)
        self._order = [f"{cfg.node_id}-{a['id']}" for a in cfg.adapters]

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

    def _offer(self, sensor: str, strict: bool) -> None:
        """Only what can be made is offered. This opens no device."""
        specs, offered = self._specs[sensor], {}
        for name, spec in list(specs.items()):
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
                if name == INSTALLED:  # nor any choice, because its masks may not be known
                    log.warning("%s: nothing can be chosen for it", why)
                    del self._specs[sensor]
                    return
                log.warning("%s: it is not offered", why)
                del specs[name]
                continue
            offered[name] = Choice(name, spec["type"], synthetic, digest)
        self._choices[sensor] = offered

    def sensors(self) -> list[str]:
        return [s for s in self._order if s in self._choices]

    def choices(self, sensor: str) -> dict[str, Choice]:
        return self._choices.get(sensor, {})

    def build(self, sensor: str, name: str) -> SensorAdapter | None:
        """A new adapter for this choice; None for no sensor. Raises if it cannot be made."""
        spec = self._masked_spec(sensor, name)
        return None if spec is None else make_adapter(self._node, spec, self._instance)

    def _masked_spec(self, sensor: str, name: str) -> dict[str, Any] | None:
        spec = self._specs[sensor][name]
        if spec is None or spec["type"] != "camera":
            return spec
        blocks = [spec, *(b for n, b in self._specs[sensor].items() if b is not None and n != name)]
        masks = [m for b in blocks for m in b.get("masks", [])]
        # a zone with a masked name hides what happens in it, so it stays too, and first (camera.py, apply_remote)
        hidden = [z for b in blocks for z in b.get("zones", []) if z.get("name") in self._masked]
        own = [z for z in spec.get("zones", [FRAME]) if z.get("name") not in self._masked]
        return {**spec, **({"masks": _once(masks)} if masks else {}),
                **({"zones": _once(hidden) + own} if hidden else {})}

    def installed(self, cfg: EdgeConfig) -> EdgeConfig:
        """`cfg` with every mask of its options on the installed cameras as well."""
        def masked(a: dict[str, Any]) -> dict[str, Any]:
            sensor = f"{self._node}-{a['id']}"
            return self._masked_spec(sensor, INSTALLED) if sensor in self._choices else a
        return replace(cfg, adapters=[masked(a) for a in cfg.adapters])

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
