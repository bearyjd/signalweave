"""Deterministic end-to-end scenario runner (edge -> transport -> core), no hardware."""
from __future__ import annotations

from dataclasses import dataclass, field
from datetime import datetime, timedelta, timezone
from typing import Any

from signalweave_adapter_env import SimWeather
from signalweave_adapter_gps import SimGps
from signalweave_adapter_sdr import SimSdr
from signalweave_adapter_vision import SimVision
from signalweave_core import CoreService, cameras
from signalweave_edge import EdgeNode, MemoryTransport, PrivacyFilter, PrivacyPolicy, Spool


@dataclass
class Scenario:
    seed: int = 1
    days: int = 2
    start: datetime = datetime(2026, 1, 5, tzinfo=timezone.utc)  # a Monday
    end: datetime | None = None  # overrides `days`
    tick_s: int = 60
    period_s: int = 60  # GPS/SDR/weather sampling period; raise for long, light scenarios
    nodes: tuple[str, ...] = ("node-a",)
    profile: str = "production"
    emit_synthetic_identifiers: bool = False
    vision_config: dict[str, Any] = field(default_factory=dict)
    outages: dict[str, list[list[str]]] = field(default_factory=dict)  # sensor_id -> windows
    network_down: list[tuple[datetime, datetime]] = field(default_factory=list)
    duplicate_every: int = 0  # re-deliver every Nth message (at-least-once simulation)
    inject_garbage: bool = False
    masked_zones: tuple[str, ...] = ("neighbor_masked",)
    db_path: str = ":memory:"


@dataclass
class SimResult:
    core: CoreService
    nodes: dict[str, EdgeNode]
    transport: MemoryTransport
    end: datetime


def run_scenario(s: Scenario) -> SimResult:
    core = CoreService(s.db_path, profile=s.profile)
    core.throwaway_data()  # throwaway data: a disk flush per event takes minutes
    transport = MemoryTransport()
    transport.subscribers.append(lambda topic, payload: core.ingest(payload, _now[0]))
    if s.duplicate_every:
        count = [0]

        def dup(topic: str, payload: bytes) -> None:
            count[0] += 1
            if count[0] % s.duplicate_every == 0:
                core.ingest(payload, _now[0])
        transport.subscribers.append(dup)

    _now = [s.start]
    nodes: dict[str, EdgeNode] = {}
    for n in s.nodes:
        cfg = lambda sid, extra=None: {"seed": s.seed, "outages": s.outages.get(sid, []),  # noqa: E731
                                       "period_s": s.period_s, **(extra or {})}
        adapters = [
            SimGps(f"{n}-gps", n, cfg(f"{n}-gps", {"pps": True, "clock_drift_ppm": 2.0})),
            SimSdr(f"{n}-sdr", n, cfg(f"{n}-sdr", {"emit_synthetic_identifiers":
                                                    s.emit_synthetic_identifiers})),
            SimVision(f"{n}-cam", n, cfg(f"{n}-cam", s.vision_config)),
            SimWeather(f"{n}-wx", n, cfg(f"{n}-wx")),
        ]
        nodes[n] = EdgeNode(
            n, adapters, PrivacyFilter(PrivacyPolicy(s.profile, frozenset(s.masked_zones)), n),
            Spool(), transport)
        nodes[n].start()

    t, end = s.start, s.end or s.start + timedelta(days=s.days)
    while t < end:
        _now[0] = t
        transport.up = not any(a <= t < b for a, b in s.network_down)
        for node in nodes.values():
            node.tick(t)
        if s.inject_garbage and int((t - s.start).total_seconds()) % 3600 == 0:
            core.ingest(b"{not json", t)
            core.ingest(b'{"event_id":"x","schema_version":"1.0"}', t)
        t += timedelta(seconds=s.tick_s)
    # Final drain so buffered events from the last network outage are delivered.
    transport.up = True
    _now[0] = end
    for node in nodes.values():
        node.flush()
    cameras.update(core, end)  # core's own loop does this every few minutes
    return SimResult(core, nodes, transport, end)
