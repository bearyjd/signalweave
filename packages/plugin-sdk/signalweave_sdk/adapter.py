from __future__ import annotations

import abc
import hashlib
import json
from dataclasses import dataclass, field
from datetime import datetime
from typing import Any

from signalweave_events import Event

SDK_API_VERSION = "1"


class Reason(str):
    """What is wrong, in the adapter's own words: `raise ConnectionError(Reason("the stream ended"))`. The node logs the
    text of an error only if it is one of these, because any other can hold a path, an address or a password."""


@dataclass(frozen=True)
class Capabilities:
    event_types: tuple[str, ...]
    timestamp_precision_ms: float
    requires_hardware: bool = False
    notes: str = ""


@dataclass
class AdapterHealth:
    state: str = "stopped"  # stopped | running | degraded | failed
    last_error: str | None = None
    consecutive_failures: int = 0
    events_emitted: int = 0
    resource: dict[str, float] = field(default_factory=dict)


_NO_HEX = str.maketrans("0123456789abcdef", "ghijklmnopqrstuv")


def fingerprint(settings: dict[str, Any]) -> str:
    """One set of settings told from another, in the shape of `sensor.adapter`'s `settings`."""
    text = json.dumps(settings, sort_keys=True, default=str)
    # the hash is written with g to v for 0 to f: the key must not be able to carry a MAC address
    return f"set-{hashlib.sha256(text.encode()).hexdigest()[:12].translate(_NO_HEX)}"


class SensorAdapter(abc.ABC):
    """Contract every sensor adapter implements.

    Adapters must never block the supervisor indefinitely and must not assume other
    adapters are healthy. Raising from `poll` marks only this adapter degraded/failed.
    """

    sdk_api_version = SDK_API_VERSION
    adapter_name = "unnamed"
    adapter_version = "0.0.1"
    synthetic = False  # True for adapters that invent their data
    remote_settings: frozenset[str] = frozenset()  # setting names the server may change, e.g. {"zones"}
    # Zone names the node masks. The supervisor sets this; replacing zones remotely must keep them, so that
    # a push cannot uncover an area the owner masked.
    protected_zones: frozenset[str] = frozenset()
    # False while quiet polls prove nothing: nothing observed yet (a first measurement still running), or the last
    # attempt ended in a failure. The supervisor then sends no "ok" or "recovered" for a poll that returns nothing.
    ready: bool = True
    # True after a `poll` that returned events but holds a fault for the next one to raise: the supervisor then
    # does not take those events for a recovery.
    fault_pending = False
    # Whether the node itself is moving, from a sensor that can tell (a GPS with `motion = true`); None: it cannot say
    moving: bool | None = None

    def __init__(self, sensor_id: str, node_id: str, config: dict[str, Any] | None = None):
        self.sensor_id = sensor_id
        self.node_id = node_id
        self.config = dict(config or {})
        self.health = AdapterHealth()

    @abc.abstractmethod
    def capabilities(self) -> Capabilities: ...

    def start(self) -> None:
        self.health.state = "running"

    def stop(self) -> None:
        self.health.state = "stopped"

    def settings_id(self) -> str | None:
        """A name (`fingerprint`) of the settings that decide what is counted or how strong a level is read, so that
        the server can say when they changed (experimental). Never a setting itself. None: it cannot say."""
        return None

    def set_moving(self, moving: bool) -> None:  # noqa: B027 - optional: most sensors have no use for it
        """The node is moving, or stands. A sensor with other settings for that takes them at its next measurement."""

    def last_events(self) -> list[Event]:
        """What was observed before `stop` and could not be told by then. The supervisor asks once, right after it has
        switched the sensor off or put another in its place, or when the node stops (in-process adapters only)."""
        return []

    def describe_zones(self) -> list[tuple[str, list[float]]]:
        """Property zones this adapter reports on, as (name, [x1, y1, x2, y2, ...]) in 0..1 image
        coordinates. Privacy masks must never be listed here."""
        return []

    def describe_lines(self) -> list[tuple[str, list[float]]]:
        """Lines this adapter counts at, as (name, [x1, y1, x2, y2]) in 0..1 image coordinates. "In" is on the right
        hand of whoever goes from the first point to the second. Only told if "lines" is in `remote_settings`."""
        return []

    def check_remote(self, key: str, value: Any) -> None:
        """Raise ValueError if `value` is not acceptable for `key`. Called for every change in a command
        before any of them is applied, so a bad one leaves the node untouched."""
        raise ValueError(f"{key} cannot be changed remotely")

    def apply_remote(self, key: str, value: Any) -> None:
        """Apply a value that `check_remote` accepted. Must not raise for such a value."""
        raise ValueError(f"{key} cannot be changed remotely")

    @abc.abstractmethod
    def poll(self, now: datetime) -> list[Event]:
        """Return events observed up to `now` (UTC, aware). May raise on hardware faults. The log gets the class of the
        exception, and its text only if that is a `Reason`.

        An exception raised after part of the work succeeded may carry those events in a `partial_events`
        attribute: the supervisor records the failure and keeps them (in-process adapters only).
        """
