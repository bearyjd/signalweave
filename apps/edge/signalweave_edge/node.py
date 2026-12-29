from __future__ import annotations

import copy
import errno
import hashlib
import json
import logging
import os
import re
import secrets
import socket
import time
from collections.abc import Callable
from datetime import datetime, timedelta, timezone

from signalweave_events import Event, make_event, parse_ts
from signalweave_events.commands import INSTALLED, open_command, starts_real, validate_settings
from signalweave_events.privacy import STATE_UNREADABLE, permitted, redact
from signalweave_sdk import Reason, SensorAdapter, not_after, seconds_since

from .options import FALLBACK_STARTS, FORGIVEN_S, TRIED_S, SensorOptions
from .privacy import PrivacyFilter
from .remote import RemoteControl
from .restart_guard import RestartGuard
from .software import Software
from .spool import Spool
from .transport import Backpressure, Transport

log = logging.getLogger("signalweave.edge")
MAX_CONSECUTIVE_FAILURES = 5
SAVE_AGAIN_S = 300.0  # how soon the settings are saved again after that failed


def in_words(exc: Exception) -> str:
    """An exception for the log: its class and what can be said without repeating a setting. Its text is given only if
    our own code wrote it (`Reason`): any other may quote a path, an address or a password. Never raises: a driver can
    put anything into an exception, and one sensor must not stop the others."""
    try:
        return _in_words(exc)
    except Exception:  # noqa: BLE001
        return type(exc).__name__


def _in_words(exc: Exception) -> str:
    why = None
    if exc.args and isinstance(exc.args[0], Reason):
        why = redact(exc.args[0])
    elif isinstance(exc, ImportError):
        # the name of a Python package, never of a file
        named = exc.name if re.fullmatch(r"[A-Za-z0-9_.]{1,80}", exc.name or "") else None
        why = f"the Python package {named} is missing or does not work" if named else None
    elif isinstance(exc, socket.gaierror):
        why = "the address was not found"
    elif isinstance(exc, OSError) and exc.errno in errno.errorcode:
        why = os.strerror(exc.errno)  # the system's fixed text for this number
    if why is None and (at := exc.__traceback__):  # then at least where to look
        while at.tb_next:
            at = at.tb_next
        why = f"in {os.path.basename(at.tb_frame.f_code.co_filename)}, line {at.tb_lineno}"
    return type(exc).__name__ + (f": {why}" if why else "")


class EdgeNode:
    """Supervises adapters, applies privacy filtering, spools, and publishes.

    An adapter that raises is marked degraded (then failed) and reported through a
    `sensor.health` event; other adapters keep running.
    """

    def __init__(self, node_id: str, adapters: list[SensorAdapter], privacy: PrivacyFilter,
                 spool: Spool, transport: Transport, *, require_ack: bool = False,
                 retry_after: float = 30.0, heartbeat_s: float = 300.0, settle_s: float = 120.0,
                 remote: RemoteControl | None = None, command_clock: Callable[[], datetime] | None = None,
                 status_s: float = 0.0, instance: int = 0, salt_ids: bool = True,
                 guard: RestartGuard | None = None, options: SensorOptions | None = None,
                 software: Software | None = None):
        if not require_ack and not transport.confirms_delivery:
            raise ValueError("this transport does not confirm delivery: require_ack must be on, "
                             "or events would be delivered at most once")
        self.node_id, self.adapters = node_id, adapters
        self.instance = instance  # this install's number (ADR-0016); 0: none
        spool.losses.bind(instance)
        self._id_instance = instance if salt_ids else 0  # in event ids only if it survives a restart
        # A command's expiry is judged on the wall clock, not on a simulated tick clock.
        self.command_clock = command_clock or (lambda: datetime.now(timezone.utc))
        for a in adapters:
            a.protected_zones = privacy.policy.masked_zones
        self.remote = remote  # None: this node takes no settings from the server
        self.options = options if remote else None  # prepared settings, chosen by name (ADR-0031)
        self.software = software if remote else None  # versions that the dashboard may switch between (ADR-0037)
        self._software_said: dict | None = None
        self._software_at: datetime | None = None
        self._software_count = 0
        self._offered: dict[str, datetime] = {}  # when the choices of a sensor were last reported
        self._works_since: dict[str, float] = {}  # a choice on trial: since when it has worked without a break
        self._began = self.options.monotonic() if self.options else 0.0
        self._counted: set[str] = set()  # the choices on trial that this run counts for
        self._unsaved: datetime | None = None  # when the state could last not be saved
        self.disabled: set[str] = set()
        self.remote_refused: dict[str, int] = {}
        self.privacy, self.spool, self.transport = privacy, spool, transport
        self.require_ack, self.retry_after = require_ack, retry_after
        self.heartbeat_s = heartbeat_s
        self._beats: dict[str, datetime] = {}
        self.guard = guard  # reports earlier unclean starts and the wait this start made (restart_guard.py)
        self.status_s = status_s  # how often to report this node's own state; 0: never
        self._status_at: datetime | None = None
        # which process run, and which report of it: core orders reports by these when they arrive out of order, and
        # they keep event ids apart if the clock repeats a second
        self._boot, self._status_count = 1 + secrets.randbelow(2**31 - 1), 0
        self.settle_s = settle_s
        self._failed_at: dict[str, datetime] = {}
        self._described: dict[str, datetime] = {}
        self._not_ready: set[str] = set()  # logged once
        self.topic = f"signalweave/v1/{node_id}/events"
        self.moving = False  # what a sensor that can tell said last; without one, the node stands

    def start(self) -> None:
        if self.remote:  # what the server last set, before anything starts
            state = self.remote.state
            if state.unreadable:
                self._leave_real_sensors_off()
            if self.options and state.known_from is None:
                state.remember_from(int(self.command_clock().timestamp()))
                self._save_state()
            self._restore_choices()
            for a in self.adapters:
                self._restore_places(a)
            known = self._known_sensors()
            self.disabled = {s for s, enabled in self.remote.state.adapters.items() if not enabled and s in known}
        for a in self.adapters:
            if a.sensor_id not in self.disabled:
                try:
                    a.start()
                except Exception as exc:  # noqa: BLE001 - one adapter must never keep the others from starting
                    log.warning("adapter %s did not start: %s", a.sensor_id, type(exc).__name__)

    def stop(self, now: datetime) -> None:
        """What a sensor has still to tell goes into the spool, for the next run to send."""
        try:
            for a in self.adapters:
                for last in self._stop(a):
                    if a.sensor_id in self.disabled:
                        break
                    try:
                        for e in self.privacy.apply([last], now):
                            self.spool.enqueue(e)
                    except Exception as exc:  # noqa: BLE001 - the other sensors have to be stopped as well
                        log.warning("adapter %s: its last event is not kept: %s", a.sensor_id, type(exc).__name__)
            if self._counted:
                for sensor, choice in self.remote.state.options.items():  # type: ignore[union-attr]
                    if sensor in self._counted and choice["state"] == "trying":
                        choice["runs"] -= 1  # this run has ended cleanly
                self._save_state()
            self._settle()  # keep what is already acknowledged; hand nothing more over on the way out
        finally:
            self.spool.finish()

    def tick(self, now: datetime) -> None:
        collected: list[Event] = []
        if self._unsaved and seconds_since(self.command_clock(), self._unsaved) >= SAVE_AGAIN_S:
            self._save_state()
        answers: list[Event] = []  # go last: when core has one, it has what the command changed as well
        for raw in self.transport.drain_commands():
            try:
                for e in self._on_command(raw, now):
                    (answers if e.event_type == "node.command" else collected).append(e)
            except Exception as exc:  # noqa: BLE001 - a bad command must never stop the node
                log.warning("could not handle a settings command: %s", type(exc).__name__)
        self._keep_what_works()
        self._tell_motion()
        for a in self.adapters:
            described = self._describe(a, now)
            collected.extend(described)
            collected.extend(self._offers(a.sensor_id, now, a.synthetic, bool(described)))
            if a.sensor_id in self.disabled:  # off on purpose: say so, so that silence is not read as a fault
                if self.heartbeat_s and seconds_since(now, self._beats.get(a.sensor_id)) >= self.heartbeat_s:
                    self._beats[a.sensor_id] = now
                    collected.append(self._health_event(a, now, "disabled"))
                continue
            began = time.perf_counter()
            try:
                events = a.poll(now)
                a.health.resource["poll_ms"] = round((time.perf_counter() - began) * 1000, 1)
            except Exception as exc:  # noqa: BLE001 - isolation boundary
                collected.extend(self._on_failure(a, exc, now))
                collected.extend(getattr(exc, "partial_events", ()))  # what was observed before the failure
                continue
            collected.extend(events)
            if not events and not a.ready:
                continue  # nothing observed yet: neither "ok" nor "recovered"
            if a.fault_pending:  # these events came with a fault the next poll raises: not a recovery
                continue
            if a.health.consecutive_failures:
                # A poll that merely did not raise proves nothing (it may not have touched the device).
                # Recovered means it produced data, or has stayed quiet and error-free for a while.
                self._failed_at[a.sensor_id] = not_after(self._failed_at.get(a.sensor_id), now)
                if not events and seconds_since(now, self._failed_at[a.sensor_id]) < self.settle_s:
                    continue
                collected.append(self._health_event(a, now, "recovered"))
            a.health.consecutive_failures = 0
            a.health.state = "running"
            a.health.last_error = None
            # Heartbeat: separates "nothing happened" from "nobody was watching".
            if self.heartbeat_s and seconds_since(now, self._beats.get(a.sensor_id)) >= self.heartbeat_s:
                first = a.sensor_id not in self._beats  # tells core that earlier tracks are gone
                self._beats[a.sensor_id] = now
                collected.append(self._health_event(a, now, "ok", started=first))
        for sensor in self._known_sensors() - {a.sensor_id for a in self.adapters}:  # chosen to be absent
            collected.extend(self._offers(sensor, now, True))
        collected.extend(self._versions(now))
        if self.moving:  # readings from on the road must not pass for readings of the home
            for e in collected:
                if e.event_type in ("rf.band_power", "rf.spectrum"):
                    e.metadata["moving"] = True
        collected.extend(answers)
        report = self.status_s and seconds_since(now, self._status_at) >= self.status_s
        if report:  # the backlog before this tick's events are added: they have had no chance to leave yet
            self.spool.confirm(self.transport.drain_acks())
            waiting = self.spool.backlog()
        for e in self.privacy.apply(collected, now):
            # Both have the same id each time, and core may have lost what it once confirmed (a restore): a withdrawal
            # notice is said at every start, a command's answer whenever core asks again.
            self.spool.enqueue(e, again=e.event_type == "node.command" or (
                e.event_type == "presence.enrolled_device" and e.metadata.get("withdrawn") is True))
        if report:  # built after the filter, so that the counts include this tick
            status = self._status_event(now, started=self._status_at is None, backlog=waiting)
            self._status_at = now
            for e in self.privacy.apply([status], now):
                self.spool.enqueue(e)
        self.flush()

    def _tell_motion(self) -> None:
        """What a sensor saw of the node's own movement at the last tick, told to all of them. A sensor that cannot
        say for the moment (no fix) leaves it as it was; with none that can, or that one switched off, it stands."""
        telling = [a for a in self.adapters if a.sensor_id not in self.disabled
                   and getattr(a, "config", {}).get("motion") is True]  # a sensor need not be built as ours are
        said = [a.moving for a in telling if getattr(a, "moving", None) is not None]
        moving = any(said) if said else self.moving and bool(telling)
        if moving != self.moving:
            log.info("the node %s", "is moving" if moving else "stands")
        self.moving = moving
        for a in self.adapters:
            try:
                a.set_moving(moving)
            except Exception as exc:  # noqa: BLE001 - one adapter must never stop the node
                log.warning("adapter %s did not take that the node moves: %s", a.sensor_id, type(exc).__name__)

    # -- settings from the server (ADR-0010) ---------------------------------
    def _masked_names(self, zones: list[dict]) -> list[str]:
        masked = self.privacy.policy.masked_zones
        return [z["name"] for z in zones if z["name"] in masked]

    @staticmethod
    def _same_name(zones: list[dict], lines: list[dict]) -> bool:
        return bool({z["name"] for z in zones} & {line["name"] for line in lines})

    def _restore_places(self, a: SensorAdapter) -> None:
        """The zones and lines that the server sent."""
        zones = self.remote.state.zones_of(a.sensor_id)  # type: ignore[union-attr]
        if zones and "zones" in a.remote_settings and not self._masked_names(zones):
            try:
                a.apply_remote("zones", zones)
            except ValueError:
                log.warning("saved zones for %s are not valid any more", a.sensor_id)
        if "lines" in a.remote_settings:
            try:
                self._restore_lines(a)
            except Exception as exc:  # noqa: BLE001 - a sensor that fails here must not stop the node
                log.warning("the lines of %s could not be restored: %s", a.sensor_id, type(exc).__name__)

    def _restore_lines(self, a: SensorAdapter) -> None:
        lines = self.remote.state.lines_of(a.sensor_id)  # type: ignore[union-attr]
        zones = [{"name": name} for name, _ in a.describe_zones()]  # either may come from edge.toml, and have changed
        if lines is not None and not self._masked_names(lines) and not self._same_name(zones, lines):
            a.apply_remote("lines", lines)
            return
        if lines is not None:
            log.warning("saved lines for %s are not valid any more", a.sensor_id)
        if self._same_name(zones, [{"name": name} for name, _ in a.describe_lines()]):
            log.warning("%s counts at no line: one has the name of a zone", a.sensor_id)
            a.apply_remote("lines", [])

    # -- prepared settings, chosen by name (ADR-0031) -------------------------
    def _known_sensors(self) -> set[str]:
        """Those that run or are switched off, and those that were chosen to be absent."""
        return {a.sensor_id for a in self.adapters} | set(self.options.sensors() if self.options else ())

    def _restore_choices(self) -> None:
        """Before anything starts. What was edited on the node wins: a choice counts only for the very settings that
        it was made for. One that never worked for long, on a node that crashed again and again with it, is given up.
        The node never does so to start a real sensor in the place of one that is not: only a person decides that."""
        state, changed = self.remote.state, False  # type: ignore[union-attr]
        for sensor, choice in list(state.options.items()):
            offered = self.options.choices(sensor).get(choice["name"]) if self.options else None
            if offered is None or offered.digest != choice["digest"]:
                log.warning("the choice for %s has lapsed: its settings on this node were changed", sensor)
                del state.options[sensor]
                changed = True
                if self.options and sensor in self.options.unusable:  # that is no decision for what is installed
                    self._leave_off(sensor, choice)
                continue
            instead = self.options.choices(sensor)[INSTALLED].real and not offered.real  # type: ignore[union-attr]
            changed = changed or instead is not choice["instead_of_real"]
            choice["instead_of_real"] = instead
            # one that is switched off is not started, so it crashes nothing
            if choice["state"] == "trying" and not instead and state.adapters.get(sensor, True):
                changed = True
                if choice["runs"] >= FALLBACK_STARTS:
                    log.warning("%s goes back to what is installed: the node ended uncleanly %d times with %s on trial",
                                sensor, choice["runs"], choice["name"])
                    choice["state"] = "fallback"
                else:
                    choice["runs"] += 1  # until this run has ended cleanly (`stop`)
                    self._counted.add(sensor)
            if choice["state"] == "fallback":
                continue
            try:
                self._put(sensor, self.options.build(sensor, choice["name"]))  # type: ignore[union-attr]
            except Exception as exc:  # noqa: BLE001 - what is installed is there already
                log.warning("the choice for %s cannot be made: %s", sensor, type(exc).__name__)
                choice["state"], changed = "fallback", True
                self._leave_off(sensor, choice)
        for places, sensor, by_name in [(p, *item) for p in (state.option_zones, state.option_lines)
                                        for item in p.items()]:
            offers = self.options.choices(sensor) if self.options else {}
            kept = {n: z for n, z in by_name.items() if n in offers and offers[n].digest == z["digest"]}
            if kept != by_name:
                changed = True
                places.pop(sensor)
                if kept:
                    places[sensor] = kept
        if changed:
            self._save_state()

    def _leave_off(self, sensor: str, choice: dict) -> None:
        installed = next((a for a in self.adapters if a.sensor_id == sensor), None)
        if choice["instead_of_real"] is not False and installed and self._is_real(installed):
            log.warning("%s is switched off: what is installed is a real sensor, and a person chose another", sensor)
            self.remote.state.adapters[sensor] = False  # type: ignore[union-attr]

    @staticmethod
    def _is_real(a: SensorAdapter) -> bool:
        return starts_real(INSTALLED, a.adapter_name, a.synthetic)

    def _leave_real_sensors_off(self) -> None:
        """The state is lost, and with it every "off" and every simulated choice in the place of a real sensor. A sensor
        that is off by mistake shows as off, and a person switches it on; one that runs by mistake shows as nothing."""
        for a in self.adapters:
            if self._is_real(a):
                log.warning("%s stays switched off until a person switches it on", a.sensor_id)
                self.remote.state.adapters[a.sensor_id] = False  # type: ignore[union-attr]
                self.remote.state.left_off.append(a.sensor_id)  # type: ignore[union-attr]
        self._save_state()

    def _save_state(self) -> bool:
        try:
            self.remote.state.save()  # type: ignore[union-attr]
            self._unsaved = None
            return True
        except OSError as exc:  # kept in memory, and tried again later; the node goes on either way
            self._unsaved = self.command_clock()
            log.warning("could not save remote settings: %s", type(exc).__name__)
            return False

    def _put(self, sensor: str, new: SensorAdapter | None) -> None:
        """Put `new` (None: nothing) in the place of this sensor's adapter. Starts and stops nothing."""
        others = [a for a in self.adapters if a.sensor_id != sensor]
        if new is not None:
            new.protected_zones = self.privacy.policy.masked_zones
        self.adapters = self.options.in_order(others + ([new] if new else []))  # type: ignore[union-attr]

    def _stop(self, a: SensorAdapter) -> list[Event]:
        """Stop a sensor, whatever it does. Returns what it had still to tell."""
        try:
            a.stop()
            last = list(a.last_events())
            if not all(isinstance(e, Event) for e in last):
                raise TypeError
            return last
        except Exception as exc:  # noqa: BLE001 - it is stopped either way, and the others must stop too
            log.warning("adapter %s did not stop cleanly: %s", a.sensor_id, type(exc).__name__)
            return []

    def _swap(self, sensor: str, new: SensorAdapter | None, now: datetime) -> list[Event]:
        """Stop what this sensor was and start what it is now, unless it is switched off: a choice never switches a
        sensor on."""
        events: list[Event] = []
        off = sensor in self.disabled
        for a in self.adapters:
            if a.sensor_id != sensor:
                continue
            if not off:
                events += self._stop(a)
            if new is None and not off:  # so that its silence is not read as a fault
                a.health.last_error, a.health.consecutive_failures = None, 0
                events.append(self._health_event(a, now, "disabled"))
        for kept in (self._beats, self._failed_at, self._described, self._offered, self._works_since):
            kept.pop(sensor, None)
        self._not_ready.discard(sensor)
        self._put(sensor, new)
        if new is not None:
            self._restore_places(new)
            if not off:
                try:
                    new.start()
                except Exception as exc:  # noqa: BLE001 - polling will report it like any other fault
                    log.warning("adapter %s did not start: %s", sensor, type(exc).__name__)
        return events

    def _keep_what_works(self) -> None:
        """A choice is on trial until it has worked for five minutes in one run of the node. One that is switched off or
        whose device is missing stays on trial, because its driver has not been tried."""
        trying = {s for s, c in self.remote.state.options.items() if c["state"] == "trying"} if self.options else ()
        if not trying:
            return
        running = {a.sensor_id for a in self.adapters
                   if a.sensor_id not in self.disabled and a.health.state == "running" and a.ready}
        at, done = self.options.monotonic(), []  # type: ignore[union-attr]
        choices = self.remote.state.options  # type: ignore[union-attr]
        if at - self._began >= FORGIVEN_S and (tried := [
                s for s in trying if choices[s]["runs"] > (s in self._counted)]):
            for sensor in tried:  # this is no crash loop (any more)
                choices[sensor]["runs"] = int(sensor in self._counted)
            self._save_state()
        for sensor in trying:
            absent = all(a.sensor_id != sensor for a in self.adapters)  # nothing that could crash
            if sensor not in running and not absent:
                self._works_since.pop(sensor, None)
            elif at - self._works_since.setdefault(sensor, at) >= TRIED_S:
                done.append(sensor)
        for sensor in done:
            self.remote.state.options[sensor]["state"] = "kept"  # type: ignore[union-attr]
        if done and not self._save_state():
            for sensor in done:
                self.remote.state.options[sensor]["state"] = "trying"  # type: ignore[union-attr]
                self._works_since[sensor] = at  # not at every tick

    def _offers(self, sensor: str, now: datetime, synthetic: bool, again: bool = False) -> list[Event]:
        """What can be chosen for this sensor: names and types, never a setting. Always with the sensor's description
        (`again`), so that core can tell a list that still counts from one of an earlier version of the settings."""
        choices = self.options.choices(sensor) if self.options else {}
        if not choices or not again and seconds_since(now, not_after(self._offered.get(sensor), now)) < 3600:
            return []
        self._offered[sensor] = now
        state = self.remote.state  # type: ignore[union-attr]
        given_up = state.options.get(sensor, {}).get("name") if state.running(sensor) == INSTALLED else None
        return [make_event(
            sensor_id=sensor, node_id=self.node_id, event_type="sensor.option", when=now, adapter="edge-supervisor",
            stage="normalized", retention_category="standard", privacy_class="operational", synthetic=synthetic,
            event_id=self._event_id(f"{sensor}:sensor.option:{c.name}:{now.isoformat()}"),
            metadata={"option": c.name, "adapter": c.adapter, "synthetic": c.synthetic,
                      "chosen": c.name == state.running(sensor), "fallback": c.name == given_up})
            for c in choices.values()]

    def _versions(self, now: datetime) -> list[Event]:
        """The versions on this node (ADR-0037), at the start, when something changed and once an hour."""
        if not self.software:
            return []
        try:
            self.software.nudge()
            said = self.software.report()
        except Exception as exc:  # noqa: BLE001 - never at the cost of the sensors
            log.debug("the versions on this node cannot be read: %s", type(exc).__name__)
            return []
        if said == self._software_said and seconds_since(now, not_after(self._software_at, now)) < 3600:
            return []
        self._software_said, self._software_at = said, now
        self._software_count += 1
        return [make_event(
            sensor_id=f"{self.node_id}-supervisor", node_id=self.node_id, event_type="node.software", when=now,
            adapter="edge-supervisor", stage="normalized", retention_category="standard", privacy_class="operational",
            synthetic=all(a.synthetic for a in self.adapters),
            event_id=self._event_id(f"{self.node_id}:software:{self._boot}:{self._software_count}"),
            metadata={**said, "boot": self._boot, "seq": self._software_count})]

    def _refused(self, why: str) -> None:
        """Count a refused command and say so at the first one and at every power of ten after it, so that a
        stale key or a replaying attacker is visible in the log without filling it."""
        n = self.remote_refused[why] = self.remote_refused.get(why, 0) + 1
        if n in (1, 10, 100, 1000, 10_000, 100_000):
            log.warning("refused a settings command: %s (%d so far)", why, n)

    def _on_command(self, raw: bytes, now: datetime) -> list[Event]:
        rc = self.remote
        if rc is None:
            return []
        doc, why = open_command(rc.key, raw, self.node_id)
        if doc is None:  # not from core, or not for us: no answer, only a count
            self._refused(why)
            return []
        state, seq = rc.state, doc["seq"]
        if seq < state.last_seq:
            self._refused("replay")
            return []
        if seq == state.last_seq:  # core is asking again: repeat the answer
            return [self._command_result(now, seq, state.last_result, state.last_reason)]
        events: list[Event] = []
        try:
            wall = self.command_clock()
            expires = parse_ts(doc["expires"])
            expired = wall > expires or expires - wall > timedelta(hours=25)  # core never issues more than 24 h
        except ValueError:
            expired = True
        was = [] if validate_settings(doc["set"]) else doc["set"].get("was", [])
        if set(was) & set(state.done):  # it was done under an earlier number, and what came after that stays
            result, reason = "applied", None
        elif was and (state.known_from is None or min(was) < state.known_from):  # nobody knows: a person has to say
            log.warning("settings command %d may have been carried out before", seq)
            result, reason = "rejected", "failed"
        elif expired:
            result, reason = "rejected", "expired"
        else:
            try:
                result, reason = self._apply_settings(doc["set"], now, events, seq)
            except Exception as exc:  # noqa: BLE001 - answer instead of crashing, or core would send it again forever
                log.warning("settings command %d failed: %s", seq, type(exc).__name__)
                result, reason = "rejected", "failed"
        state.answered(seq, result, reason)
        self._save_state()  # kept in memory if it fails; the node answers either way
        log.warning("settings command %d: %s%s", seq, result, f" ({reason})" if reason else "")
        events.append(self._command_result(now, seq, result, reason))
        return events

    def _apply_settings(self, settings: dict, now: datetime, events: list[Event],
                        seq: int = 0) -> tuple[str, str | None]:
        """All or nothing: every change is checked first, so a bad one leaves the node untouched."""
        if validate_settings(settings):
            return "rejected", "invalid_setting"
        if wanted := settings.get("release"):  # "applied" says that it begins: `node.software` says how it ended
            why = self.software.ask(wanted, seq) if self.software else "unsupported"
            return ("rejected", why) if why else ("applied", None)
        by_id = {a.sensor_id: a for a in self.adapters}
        adapters, zones, lines = (settings.get(key, {}) for key in ("adapters", "zones", "lines"))
        places = [(key, sensor, listed) for key, given in (("zones", zones), ("lines", lines))
                  for sensor, listed in given.items()]
        known = self._known_sensors()  # one that is absent can be switched off, or it would come back running
        # only what this node has
        if any(s not in known for s in adapters) or any(s not in by_id for _, s, _ in places):
            return "rejected", "invalid_setting"
        chosen = settings.get("options", {})
        if any(not self.options or name not in self.options.choices(s) for s, name in chosen.items()):
            return "rejected", "invalid_setting"
        real = {s for s, name in chosen.items() if self.options.choices(s)[name].real}  # type: ignore[union-attr]
        if real != set(settings.get("real", [])):  # the person was asked about something else than what is here now
            return "rejected", "invalid_setting"
        state = self.remote.state  # type: ignore[union-attr]
        for key, sensor, listed in places:
            a = by_id[sensor]
            if settings.get("zones_for", {}).get(sensor, INSTALLED) != state.running(sensor):
                return "rejected", "invalid_setting"  # drawn on the picture of another camera
            if key not in a.remote_settings:
                return "rejected", "unsupported"
            if self._masked_names(listed):  # neither a zone nor a line must reuse the name of a masked zone
                return "rejected", "invalid_setting"
            try:
                a.check_remote(key, listed)
            except ValueError:
                return "rejected", "invalid_setting"
            # with what the camera will have after this command
            if self._same_name(zones.get(sensor) or [{"name": name} for name, _ in a.describe_zones()],
                               lines[sensor] if sensor in lines else [{"name": n} for n, _ in a.describe_lines()]):
                return "rejected", "invalid_setting"
        chosen = {s: n for s, n in chosen.items() if n != state.running(s) or s in state.options and n == INSTALLED}
        # made before anything is stopped: if it cannot be made, the old one goes on
        new = {s: self.options.build(s, n)  # type: ignore[union-attr]
               for s, n in chosen.items() if n != state.running(s)}
        off = [s for s, change in adapters.items() if not change["enabled"]]
        saved = not (off or chosen) or self._save_first(
            chosen, off, zones, lines, seq, len(off) == len(adapters))
        for sensor, change in adapters.items():
            if change["enabled"] and not saved:
                continue
            if sensor in state.left_off:  # now somebody has decided: say so at once
                state.left_off.remove(sensor)
                self._beats.pop(sensor, None)
            if sensor in by_id:
                events.extend(self._set_enabled(by_id[sensor], change["enabled"], now))
            else:
                self.disabled.discard(sensor) if change["enabled"] else self.disabled.add(sensor)
            state.adapters[sensor] = change["enabled"]
        if not saved:  # what goes off is off all the same, but it is not said that it stays so
            return "rejected", "failed"
        for sensor, adapter in new.items():
            events.extend(self._swap(sensor, adapter, now))
        for sensor in chosen:
            self._offered.pop(sensor, None)
        for key, sensor, listed in places:
            by_id[sensor].apply_remote(key, listed)
            (state.set_lines if key == "lines" else state.set_zones)(sensor, listed)
            self._described.pop(sensor, None)  # report the new zones and lines now, not in an hour
        return "applied", None

    def _save_first(self, chosen: dict[str, str], off: list[str], zones: dict, lines: dict, seq: int,
                    whole: bool) -> bool:
        """Write down what goes off and what is chosen before a sensor is stopped, because its driver, or the new one,
        may take the whole node down. With a choice also the answer to this command, or the server would send it again
        to a node that crashes on it. What is switched on is not in it: it is saved once it has started, so that a
        driver that crashes the node is not started for ever. If it does, the answer is that the command failed
        (`whole`: nothing is switched on). False: not saved, and the state is as it was."""
        state = self.remote.state  # type: ignore[union-attr]
        before, counted = copy.deepcopy(vars(state)), set(self._counted)
        for sensor, name in chosen.items():
            if name == INSTALLED:
                state.options.pop(sensor, None)
            else:
                offers = self.options.choices(sensor)  # type: ignore[union-attr]
                instead = offers[INSTALLED].real and not offers[name].real
                counts = not instead and sensor not in self.disabled
                state.options[sensor] = {"name": name, "digest": offers[name].digest, "state": "trying",
                                         "runs": int(counts), "instead_of_real": instead}
                (counted.add if counts else counted.discard)(sensor)
        for sensor in off:
            state.adapters[sensor] = False
        for sensor, listed in zones.items():
            state.set_zones(sensor, listed)
        for sensor, listed in lines.items():
            state.set_lines(sensor, listed)
        if chosen:
            state.answered(seq, *(("applied", None) if whole else ("rejected", "failed")))
        if self._save_state():
            self._counted = counted
            return True
        vars(state).update(before)
        return False

    def _set_enabled(self, a: SensorAdapter, enabled: bool, now: datetime) -> list[Event]:
        off = a.sensor_id in self.disabled
        if enabled == (not off):
            return []
        self._beats[a.sensor_id] = now
        if enabled:
            self.disabled.discard(a.sensor_id)
            choice = self.remote.state.options.get(a.sensor_id) if self.remote else None
            if (choice and choice["state"] == "trying" and not choice["instead_of_real"]
                    and a.sensor_id not in self._counted):
                choice["runs"] += 1
                self._counted.add(a.sensor_id)
            a.health.consecutive_failures, a.health.last_error = 0, None
            try:
                a.start()
            except Exception as exc:  # noqa: BLE001 - polling will report it like any other fault
                log.warning("adapter %s did not start: %s", a.sensor_id, type(exc).__name__)
            if not a.ready and self.heartbeat_s:  # the first heartbeat says "ok", once something was observed
                self._beats.pop(a.sensor_id, None)
                return []
            return [self._health_event(a, now, "ok", started=True)]
        last = self._stop(a)
        self.disabled.add(a.sensor_id)
        a.health.consecutive_failures, a.health.last_error = 0, None
        return [*last, self._health_event(a, now, "disabled")]

    def _event_id(self, key: str) -> str:
        """An id for the supervisor's own events: the same for the same install and key."""
        if self._id_instance:
            key = f"{key}:{self._id_instance}"
        return hashlib.sha1(key.encode()).hexdigest()[:32]

    def _command_result(self, now: datetime, seq: int, result: str, reason: str | None) -> Event:
        key = f"{self.node_id}:command:{seq}:{result}:{reason}"
        return make_event(
            sensor_id=f"{self.node_id}-supervisor", node_id=self.node_id, event_type="node.command", when=now,
            adapter="edge-supervisor", stage="normalized", retention_category="standard",
            privacy_class="operational", synthetic=all(a.synthetic for a in self.adapters),
            event_id=self._event_id(key),
            metadata={"seq": seq, "result": result, "reason": reason})

    def _status_event(self, now: datetime, *, started: bool, backlog: int) -> Event:
        refused = self.remote_refused
        self._status_count += 1
        key = f"{self.node_id}:status:{self._boot}:{self._status_count}:{int(now.timestamp())}:{started}"
        return make_event(
            sensor_id=f"{self.node_id}-supervisor", node_id=self.node_id, event_type="node.status", when=now,
            adapter="edge-supervisor", stage="aggregate", retention_category="short",
            privacy_class="operational", synthetic=all(a.synthetic for a in self.adapters),
            event_id=self._event_id(key),
            metadata={"remote_settings": self.remote is not None, "commands_refused": sum(refused.values()),
                      **{f"refused_{why}": refused.get(why, 0)
                         for why in ("bad_signature", "bad_format", "wrong_node", "replay")},
                      "spool_backlog": backlog, "spool_evicted": self.spool.evicted,
                      # of events that passed the privacy filter only: a masked zone is not in any of these either
                      "spool_held": self.spool.held, "spool_fault": self.spool.state(),
                      "events_lost": self.spool.losses.lost, "spool_damaged": self.spool.losses.damaged,
                      # never the masked-zone drops: a count over time would say when masked activity happened
                      "privacy_dropped": sum(v for why, v in self.privacy.dropped.items() if why != "masked_zone"),
                      "started": started, "instance": self.instance,
                      "session_takeovers": self.transport.session_takeovers,
                      "boot": self._boot, "seq": self._status_count,
                      **({"restarts_recent": self.guard.recent(now), "restart_backoff_s": self.guard.backoff_s}
                         if self.guard else {})})

    def _describe(self, a: SensorAdapter, now: datetime) -> list[Event]:
        """What this sensor is, which zones it watches and at which lines it counts, once an hour. Not a sign of life:
        core ignores these when judging whether a sensor is silent."""
        if seconds_since(now, not_after(self._described.get(a.sensor_id), now)) < 3600:
            return []
        try:
            caps = a.capabilities()
        except Exception as exc:  # noqa: BLE001 - not ready (a plugin still starting): ask again next tick
            if a.sensor_id not in self._not_ready:
                self._not_ready.add(a.sensor_id)
                log.debug("sensor %s cannot describe itself yet: %s", a.sensor_id, type(exc).__name__)
            return []
        self._described[a.sensor_id] = now

        def make(event_type, metadata, zone=None):
            # the time and not the hour: after a restart in the same hour, core would drop what it has already and keep
            # the old zones, so that one masked meanwhile went on being reported until the next hour
            key = f"{a.sensor_id}:{event_type}:{zone}:{now.isoformat()}:{json.dumps(metadata, sort_keys=True)}"
            return make_event(
                sensor_id=a.sensor_id, node_id=self.node_id, event_type=event_type, when=now, zone=zone,
                adapter="edge-supervisor", stage="normalized", retention_category="standard",
                privacy_class="operational", synthetic=a.synthetic, metadata=metadata,
                event_id=self._event_id(key))

        try:  # a plugin that cannot describe itself must never disturb polling
            out = [make("sensor.adapter", {
                "adapter": a.adapter_name, "version": a.adapter_version, "synthetic": a.synthetic,
                "requires_hardware": caps.requires_hardware,
                "timestamp_precision_ms": caps.timestamp_precision_ms,
                "vision_events": any(t.startswith("vision.") for t in caps.event_types),
                "vehicle_events": any(t.startswith("vision.vehicle.") for t in caps.event_types),
                **({"settings": settings} if (settings := self._settings_id(a)) else {})})]
            masked = self.privacy.policy.masked_zones
            lines = [x for x in a.describe_lines() if x[0] not in masked] if "lines" in a.remote_settings else []
            # how many there are goes before the zones and the lines: core can tell then that a part is missing
            # 0 is said too: that is how the server knows that this camera can count at lines
            out += [make("sensor.lines", {"count": len(lines)})] if "lines" in a.remote_settings else []
            zones = [z for z in a.describe_zones() if z[0] not in masked]
            shapes = [make("sensor.zones", {"polygon": polygon}, zone=name) for name, polygon in zones]
            # and how many zones, by name, so that a report that broke off is not taken for all of them. Not one that
            # the filter will refuse (too many corners): no report of this camera would ever be whole
            if "zones" in a.remote_settings:
                profile = self.privacy.policy.profile
                out += [make("sensor.lines", {"zones": len(
                    {e.zone for e in shapes if permitted(e.to_dict(), profile) is None})})]
            out += shapes
            return out + [make("sensor.lines", {"points": points}, zone=name) for name, points in lines]
        except Exception as exc:  # noqa: BLE001 - isolation boundary
            log.debug("sensor %s could not describe itself: %s", a.sensor_id, type(exc).__name__)
            return []

    def _settings_id(self, a: SensorAdapter) -> str | None:
        """A sensor that cannot name its settings is still described."""
        try:
            return a.settings_id()
        except Exception as exc:  # noqa: BLE001 - isolation boundary
            log.debug("sensor %s could not name its settings: %s", a.sensor_id, type(exc).__name__)
            return None

    def _on_failure(self, a: SensorAdapter, exc: Exception, now: datetime) -> list[Event]:
        h = a.health
        self._failed_at[a.sensor_id] = now
        h.consecutive_failures += 1
        h.last_error = in_words(exc)[:300]
        h.state = "failed" if h.consecutive_failures >= MAX_CONSECUTIVE_FAILURES else "degraded"
        # warn on state changes only: a dead sensor would otherwise fill the journal
        level = logging.WARNING if h.consecutive_failures in (1, MAX_CONSECUTIVE_FAILURES) else logging.DEBUG
        log.log(level, "adapter %s failed: %s", a.sensor_id, h.last_error)
        # Emit a health event only on state transitions to keep outage noise bounded.
        if h.consecutive_failures in (1, MAX_CONSECUTIVE_FAILURES):
            return [self._health_event(a, now, h.state)]
        return []

    def _health_event(self, a: SensorAdapter, now: datetime, state: str, *, started: bool = False) -> Event:
        lost = state == "disabled" and self.remote and a.sensor_id in self.remote.state.left_off
        return make_event(
            sensor_id=a.sensor_id, node_id=self.node_id, event_type="sensor.health", when=now,
            adapter="edge-supervisor", stage="normalized",
            retention_category="standard" if state in ("ok", "disabled") else "long",
            privacy_class="operational", confidence=1.0, synthetic=a.synthetic,
            event_id=self._event_id(f"{a.sensor_id}:{state}:{int(now.timestamp())}"),
            # the class name only: messages can carry addresses, names or credentials. Detail is logged here.
            metadata={"state": state,
                      "error": STATE_UNREADABLE if lost else (a.health.last_error or "").split(":")[0] or None,
                      "consecutive_failures": a.health.consecutive_failures,
                      **({"started": True} if started else {}),
                      **({"poll_ms": a.health.resource["poll_ms"]}
                         if state == "ok" and "poll_ms" in a.health.resource else {})})

    def _settle(self) -> None:
        """Record what core has confirmed and what the broker has acknowledged."""
        self.spool.confirm(self.transport.drain_acks())
        self.spool.mark_published_many(self.transport.drain_published())

    def flush(self) -> int:
        """Hand the transport as many spooled events as it will take now. Returns how many."""
        t = self.transport
        self._settle()
        published = 0
        free = t.window_free()
        if free > 0:
            busy = t.in_flight()
            for seq, payload in self.spool.pending(limit=free + len(busy),
                                                   retry_after=self.retry_after if self.require_ack else 0):
                if published >= free:
                    break
                if seq in busy:
                    continue
                try:
                    t.publish(self.topic, payload.encode(), token=seq)
                except Backpressure:
                    break
                except Exception as exc:  # noqa: BLE001 - keep spooling while offline
                    if log.isEnabledFor(logging.INFO):
                        log.info("publish failed (%s); %d buffered", in_words(exc), self.spool.backlog())
                    break
                if not t.pipelined:  # accepted means acknowledged; a pipelined one says so later
                    self.spool.mark_published(seq) if self.require_ack else self.spool.mark_sent(seq)
                published += 1
        self.spool.confirm(t.drain_acks())
        return published

    def status(self) -> dict:
        return {"node_id": self.node_id, "backlog": self.spool.backlog(),
                "commands_refused": dict(self.remote_refused),
                "broker_problem": getattr(self.transport, "problem", None),
                "in_flight": len(self.transport.in_flight()), "publish_window": self.transport.publish_window,
                "stalled": self.transport.stalled, "publish_refused": self.transport.publish_refused,
                "instance": self.instance, "session_takeovers": self.transport.session_takeovers,
                "spool_evicted": self.spool.evicted, "spool_held": self.spool.held,
                "spool_dropped": self.spool.dropped, "spool_fault": self.spool.state(),
                "events_lost": self.spool.losses.lost, "spool_damaged": self.spool.losses.damaged,
                "privacy_dropped": dict(self.privacy.dropped),
                "adapters": {a.sensor_id: json.loads(json.dumps(vars(a.health)))
                             for a in self.adapters}}
