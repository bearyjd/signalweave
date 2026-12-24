"""Edge configuration: a TOML file chooses adapters and settings; env vars override transport."""
from __future__ import annotations

import tomllib
from dataclasses import dataclass, field
from datetime import datetime
from typing import Any

from signalweave_sdk import Capabilities, SensorAdapter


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
    cfg.node_id = env.get("SW_NODE_ID", cfg.node_id)
    cfg.sim_speed = float(env.get("SW_SIM_SPEED", cfg.sim_speed))
    if cfg.clock not in ("sim", "real") or cfg.profile not in ("production", "lab"):
        raise ValueError("node.clock must be sim|real and privacy.profile production|lab")
    return cfg


class UnusableAdapter(SensorAdapter):
    """Stands for a sensor that could not be made. It fails like a device that is not there, and the others go on."""

    adapter_name = "unusable"
    ready = False

    def __init__(self, sensor_id: str, node_id: str, synthetic: bool, exc: Exception):
        super().__init__(sensor_id, node_id)
        self.synthetic = synthetic
        # the message of `exc` can repeat a setting, such as a camera's address with its password, and this is logged
        self._error, self._why = ((ImportError, "a Python package that this sensor needs is missing")
                                  if isinstance(exc, ImportError) else
                                  (ValueError, f"the settings of this sensor cannot be used ({type(exc).__name__})"))

    def capabilities(self) -> Capabilities:
        raise self._error(self._why)

    def poll(self, now: datetime) -> list:
        raise self._error(self._why)


def build_adapters(cfg: EdgeConfig, instance: int = 0, *, strict: bool = True) -> list[SensorAdapter]:
    """`instance`: this install's number (ADR-0016). Simulated adapters put it in their event ids. `strict`: raise if a
    sensor cannot be made, to check a configuration; a node that starts takes an UnusableAdapter for it instead."""
    registry, out = _registry(), []
    for spec in cfg.adapters:
        spec = dict(spec)
        kind, sid = spec.pop("type"), spec.pop("id")
        if sid == "supervisor":  # "<node>-supervisor" is how the server knows the node's own reports
            raise ValueError("adapter id 'supervisor' is reserved")
        if instance and str(kind).startswith("sim-"):
            spec["id_salt"] = str(instance)
        try:
            if kind not in registry:
                raise ValueError(f"unknown adapter type {kind!r}")
            out.append(registry[kind](f"{cfg.node_id}-{sid}", cfg.node_id, spec))
        except Exception as exc:  # noqa: BLE001 - one adapter must never keep the others from starting
            if strict:
                raise
            out.append(UnusableAdapter(f"{cfg.node_id}-{sid}", cfg.node_id, str(kind).startswith("sim-"), exc))
    return out
