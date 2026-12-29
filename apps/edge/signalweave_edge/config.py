"""Edge configuration: a TOML file chooses adapters and settings; env vars override transport."""
from __future__ import annotations

import tomllib
from dataclasses import dataclass, field
from datetime import datetime
from typing import Any

from signalweave_sdk import Capabilities, Reason, SensorAdapter


def _registry() -> dict[str, type[SensorAdapter]]:
    # Imported lazily so a node only needs the dependencies of the adapters it uses.
    import importlib

    names = {
        "sim-gps": ("signalweave_adapter_gps", "SimGps"),
        "gpsd": ("signalweave_adapter_gps", "GpsdGps"),
        "sim-sdr": ("signalweave_adapter_sdr", "SimSdr"),
        "sdr": ("signalweave_adapter_sdr", "SpectrumAdapter"),
        "sim-vision": ("signalweave_adapter_vision", "SimVision"),
        "camera": ("signalweave_adapter_vision", "CameraAdapter"),
        "sim-weather": ("signalweave_adapter_env", "SimWeather"),
        "presence": ("signalweave_adapter_env.presence", "PresenceAdapter"),
        "isolated": ("signalweave_sdk.isolated", "IsolatedAdapter"),  # a plugin in a confined process (ADR-0011)
    }
    return {k: _Lazy(importlib, *v) for k, v in names.items()}  # type: ignore[misc]


class _Lazy:
    def __init__(self, importlib, module: str, name: str):
        self._importlib, self._module, self._name = importlib, module, name

    def __call__(self, *args: Any) -> SensorAdapter:
        return getattr(self._importlib.import_module(self._module), self._name)(*args)


@dataclass
class EdgeConfig:
    node_id: str = "node-sim"
    clock: str = "sim"  # sim (accelerated, from midnight) | real
    sim_speed: float = 60.0
    tick_s: float = 1.0
    profile: str = "production"
    masked_zones: tuple[str, ...] = ("neighbor_masked",)
    adapters: list[dict[str, Any]] = field(default_factory=lambda: [
        {"type": t, "id": s} for t, s in
        (("sim-gps", "gps"), ("sim-sdr", "sdr"), ("sim-vision", "cam"), ("sim-weather", "wx"))])
    options: list[Any] = field(default_factory=list)  # `[[option]]` blocks (ADR-0031), read by options.py


def load(path: str | None, env: dict[str, str]) -> EdgeConfig:
    cfg = EdgeConfig()
    if path:
        with open(path, "rb") as f:
            data = tomllib.load(f)
        node, privacy = data.get("node", {}), data.get("privacy", {})
        for key in ("clock", "sim_speed", "tick_s"):
            if key in node:
                setattr(cfg, key, node[key])
        cfg.node_id = node.get("id", cfg.node_id)
        cfg.profile = privacy.get("profile", cfg.profile)
        cfg.masked_zones = tuple(privacy.get("masked_zones", cfg.masked_zones))
        cfg.adapters = data.get("adapter", cfg.adapters)
        cfg.options = data.get("option", cfg.options)
    cfg.node_id = env.get("SW_NODE_ID", cfg.node_id)
    cfg.sim_speed = float(env.get("SW_SIM_SPEED", cfg.sim_speed))
    if cfg.clock not in ("sim", "real") or cfg.profile not in ("production", "lab"):
        raise ValueError("node.clock must be sim|real and privacy.profile production|lab")
    if not isinstance(cfg.adapters, list) or not all(
            isinstance(a, dict) and {"type", "id"} <= a.keys() for a in cfg.adapters):
        raise ValueError("each adapter needs a type and an id")
    return cfg


NO_CAMERA = ("sim-gps", "gpsd", "sim-sdr", "sdr", "sim-weather", "presence")


class UnusableAdapter(SensorAdapter):
    """Stands for a sensor that could not be made. It fails like a device that is not there, and the others go on."""

    adapter_name = "unusable"
    ready = False

    def __init__(self, sensor_id: str, node_id: str, kind: str, exc: Exception):
        super().__init__(sensor_id, node_id)
        self.synthetic, self._no_camera = kind.startswith("sim-"), kind in NO_CAMERA
        # the message of `exc` can repeat a setting, such as a camera's address with its password, and this is logged
        self._error, self._why = ((ImportError, "a Python package that this sensor needs is missing")
                                  if isinstance(exc, ImportError) else
                                  (ValueError, f"the settings of this sensor cannot be used ({type(exc).__name__})"))

    def capabilities(self) -> Capabilities:
        if self._no_camera:  # else core would take it for a camera that may have failed, and count nothing
            return Capabilities((), 0)
        raise self._error(Reason(self._why))

    def poll(self, now: datetime) -> list:
        raise self._error(Reason(self._why))


def make_adapter(node_id: str, spec: dict[str, Any], instance: int = 0) -> SensorAdapter:
    """One adapter from its block. Raises if it cannot be made. Opens no device."""
    settings = {k: v for k, v in spec.items() if k not in ("type", "id", "revision")}  # `revision`: firstrun.use
    registry, kind = _registry(), spec["type"]
    if kind not in registry:
        raise ValueError(f"unknown adapter type {kind!r}")
    if instance and kind.startswith("sim-"):
        settings["id_salt"] = str(instance)
    if kind == "sdr" and "rotation" in settings:
        from signalweave_plugins.rotation import RotationAdapter

        return RotationAdapter(f"{node_id}-{spec['id']}", node_id, settings)
    return registry[kind](f"{node_id}-{spec['id']}", node_id, settings)


def build_adapters(cfg: EdgeConfig, instance: int = 0, *, strict: bool = True) -> list[SensorAdapter]:
    """`instance`: this install's number (ADR-0016). Simulated adapters put it in their event ids. `strict`: raise if a
    sensor cannot be made, to check a configuration; a node that starts takes an UnusableAdapter for it instead."""
    out = []
    for spec in cfg.adapters:
        kind, sid = spec["type"], spec["id"]
        if sid == "supervisor":  # "<node>-supervisor" is how the server knows the node's own reports
            raise ValueError("adapter id 'supervisor' is reserved")
        try:
            out.append(make_adapter(cfg.node_id, spec, instance))
        except Exception as exc:  # noqa: BLE001 - one adapter must never keep the others from starting
            if strict:
                raise
            out.append(UnusableAdapter(f"{cfg.node_id}-{sid}", cfg.node_id, str(kind), exc))
    return out
