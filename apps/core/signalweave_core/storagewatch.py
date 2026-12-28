"""When core cannot store, and what nodes say they lost (ADR-0025).

**Core's own store.** Core and the API are two processes on one database, so the API has to be told that core cannot
write. Core says so in a row of `settings` (`FAULT_KEY`), which works when only a part of the database fails. On a full
disk that row cannot be written either, but then the API's own write fails, because the needs-attention list writes each
time it runs. `attention` puts the two together. While a fault stands the list is not evaluated: core stores nothing,
so every node looks silent, and that is not evidence about the nodes. When core stores again, the time without
evaluations is a gap to the list, and its rules for a gap apply unchanged (attention.py).

**Losses of the nodes.** A node reports totals since it was installed (`events_lost`, `spool_damaged` in `node.status`).
Core notes what they rose by and when it heard so, on its receipt clock, in one row of `settings` per node. A loss is
shown for `LOSS_SHOWN` after the last rise; a quiet network, an empty backlog or a restart of the node does not end it.
A total that is lower than one already seen from the same install is an old report that came late, and changes nothing.
When core's clock is set right while core runs, `LossClock` moves the times noted by the wrong one along.
"""
from __future__ import annotations

import json
import logging
import time
from collections.abc import Callable
from datetime import datetime, timedelta
from typing import Any

from signalweave_events import format_ts, parse_ts
from signalweave_events.privacy import conforming

from .attention import Attention
from .storage import StoredStateUnreadable

log = logging.getLogger("signalweave.core")
FAULT_KEY = "storage_fault"
LASTING = ("unwritable", "damaged")  # the kinds that are shown; a "busy" store passes by itself
LOSS_KEY = "node_losses:"  # + the node id
LOSS_SHOWN = timedelta(days=7)
INSTALLS_KEPT = 8  # totals are remembered per install number: two installs may share a node id (ADR-0016)


class StorageWatch:
    """Core's view of its own store. Every method belongs to the thread that owns the connection."""
    BUSY_S = 60.0  # a store that is locked for this long is a fault too
    PROBE_S = 10.0
    QUIET_S = 120.0  # without an event that is stored: this long without a failure ends the fault. A node offers
    # what was not stored every 30 s, so a fault that is still there shows itself again before that

    def __init__(self, core: Any, clock: Callable[[], float] = time.monotonic):
        self.core, self._clock = core, clock
        self.fault: str | None = None  # one of LASTING
        self._busy_since: float | None = None
        self._busy_last = self._failed_at = self._next = 0.0
        self._row = True  # an earlier process may have left one

    def failed(self, exc: BaseException) -> bool:
        """An operation on the store failed. False if that was not the store's fault, else it is rolled back here."""
        storage = self.core.storage
        if not (isinstance(exc, StoredStateUnreadable) or storage.is_fault(exc)):
            return False
        if (kind := storage.fault_kind(exc)) == "software":
            return False
        try:
            self.core.db.rollback()
        except Exception as again:  # noqa: BLE001 - the first error is the one that counts
            log.warning("could not roll back: %s", type(again).__name__)
        now = self._clock()
        if kind == "busy":
            if self._busy_since is None or now - self._busy_last > self.BUSY_S:  # else one lock, not two
                self._busy_since = now
            self._busy_last = now
            if self.fault is None and now - self._busy_since < self.BUSY_S:
                return True
            kind = "unwritable"
        if self.fault == "damaged":
            kind = "damaged"
        self._failed_at = now
        if kind != self.fault:  # once, not for every event that is offered again: the log may be on the same disk
            log.error("core cannot store events (%s); it does not confirm them, so the nodes keep them", kind)
            self.fault = kind
            self._next = 0.0  # tell the API at the next check
        return True

    def stored(self) -> None:
        """An event was stored. That ends a fault, except in a damaged database: it may take one event and not the
        next, and is in order again only when nothing has failed for `QUIET_S`."""
        self._busy_since = None
        if self.fault == "unwritable":
            self._recovered()

    def _recovered(self) -> None:
        log.warning("core can store events again")
        self.fault = None
        self._next = 0.0

    def check(self) -> None:
        """Call often: tells the API about a fault, which is also the test whether writing works again."""
        now = self._clock()
        if now < self._next or not (self.fault or self._row):
            return
        self._next = now + self.PROBE_S
        try:
            with self.core.db:
                self.core.storage.begin_write("attention")
                if self.fault:
                    self._row = True  # before the write: it may be committed although it seems to fail
                    self.core.db.execute(self.core.storage.upsert_setting_sql, (FAULT_KEY, self.fault))
                else:
                    self.core.db.execute("DELETE FROM settings WHERE key=?", (FAULT_KEY,))
            if not self.fault:
                self._row = False
            elif now - self._failed_at >= self.QUIET_S:
                self._recovered()
        except Exception as exc:  # noqa: BLE001 - tried again
            if not self.failed(exc):
                log.exception("the storage check failed")


def stored_fault(core: Any) -> str | None:
    """What core last said about its store: one of LASTING, or None."""
    row = core.db.execute("SELECT value FROM settings WHERE key=?", (FAULT_KEY,)).fetchone()
    return row[0] if row and row[0] in LASTING else None


def attention(core: Any, now: datetime) -> tuple[dict[str, Any], str | None]:
    """The needs-attention report, and the fault of the server's store (one of LASTING) if there is one. With a fault,
    or while another writer holds the store, the list is the one last stored."""
    att, fault = Attention(core), stored_fault(core)
    if fault is None:
        try:
            return att.report(now), None
        except Exception as exc:  # noqa: BLE001 - only a fault of the store is dealt with
            if not core.storage.is_fault(exc) or (kind := core.storage.fault_kind(exc)) == "software":
                raise
            core.db.rollback()
            fault = kind if kind in LASTING else None
    return att.report(now, evaluate=False), fault


def current_issues(core: Any, now: datetime) -> list[dict[str, Any]]:
    """The groups of the needs-attention list for the poll of saved alerts, by the rules of `attention`: a store that
    fails neither ends the poll nor makes every node look silent."""
    att = Attention(core)
    if stored_fault(core) is None:
        try:
            return att.current(now)
        except Exception as exc:  # noqa: BLE001 - only a fault of the store is dealt with
            if not core.storage.is_fault(exc) or core.storage.fault_kind(exc) == "software":
                raise
            core.db.rollback()
    return att.current(now, evaluate=False)


# -- what nodes lost -------------------------------------------------------------------------------------
def _state(value: str | None) -> dict[str, Any]:
    try:
        state = json.loads(value or "")
        return {"seen": [[int(n) for n in s] for s in state["seen"]],
                **{k: (int(state[k][0]), parse_ts(state[k][1])) if state[k] else None for k in ("lost", "damaged")}}
    except (ValueError, KeyError, TypeError, IndexError, AttributeError):
        return {"seen": [], "lost": None, "damaged": None}


def _standing(rise: tuple[int, datetime] | None, now: datetime) -> int:
    """The count of a loss that is still shown. A time ahead of `now` (core's clock stepped back) counts as now."""
    return rise[0] if rise and now - rise[1] <= LOSS_SHOWN else 0


def _stored(state: dict[str, Any]) -> str:
    return json.dumps({"seen": state["seen"],
                       **{k: [state[k][0], format_ts(state[k][1])] if state[k] else None for k in ("lost", "damaged")}})


def _loss_rows(core: Any) -> list[tuple[str, dict[str, Any]]]:
    return [(key, _state(value)) for key, value in core.db.execute(
        "SELECT key, value FROM settings WHERE substr(key, 1, ?)=? ORDER BY key", (len(LOSS_KEY), LOSS_KEY)).fetchall()]


def _since_boot() -> float:
    """Seconds that no setting of the clock changes, and that go on while the machine sleeps where that is known."""
    return time.clock_gettime(getattr(time, "CLOCK_BOOTTIME", time.CLOCK_MONOTONIC))


class LossClock:
    """Keeps the times of the losses right when core's clock is set, as on a server without a battery clock that starts
    in the past. The clock was set if it moved by more than `STEP_S` more or less than the time since the machine
    started. Then the times noted since core started move with it. A time that is still ahead becomes now."""
    STEP_S = 60.0

    def __init__(self, core: Any, clock: Callable[[], float] = _since_boot):
        self.core, self._clock = core, clock
        core.loss_clock = self  # core checks it before it notes a loss
        self._from: datetime | None = None  # when core started, by the clock as it is now
        self._at: datetime | None = None  # the last look, by both clocks
        self._ticks = 0.0

    def check(self, now: datetime) -> None:
        """Call often, and before an event is taken. If it raises, the next call tries the same again."""
        ticks, step = self._clock(), timedelta(0)
        if self._from is not None:
            step = (now - self._at) - timedelta(seconds=ticks - self._ticks)
            if abs(step.total_seconds()) <= self.STEP_S:
                self._at, self._ticks = now, ticks
                return
        self._move(step, now)
        self._from = now if self._from is None else self._from + step
        self._at, self._ticks = now, ticks

    def _move(self, step: timedelta, now: datetime) -> None:
        """All rows in one commit: `check` repeats what failed, and a row that was stored already would move twice."""
        moved = []
        for key, state in _loss_rows(self.core):
            before = _stored(state)
            for what in ("lost", "damaged"):
                if state[what]:
                    n, at = state[what]
                    if step and self._from <= at <= self._at:
                        at += step
                    state[what] = (n, min(at, now))
            if (value := _stored(state)) != before:
                moved.append((key, value))
        if moved:
            with self.core.db:
                self.core.storage.begin_write("audit")
                for row in moved:
                    self.core.db.execute(self.core.storage.upsert_setting_sql, row)


def note_losses(core: Any, event: dict[str, Any], now: datetime) -> None:
    """Take the totals from a supervisor's `node.status`. `now`: when it was received. Call it in the transaction that
    stores the event: the node erases a report once it is confirmed, and that one may be its last. Before that
    transaction call `LossClock.check`: else a time noted by a clock just set would be moved with the older ones."""
    meta = conforming("node.status", event["metadata"])
    lost, damaged, install = (max(0, int(meta[k] or 0)) for k in ("events_lost", "spool_damaged", "instance"))
    if not lost and not damaged:
        return
    key = LOSS_KEY + event["node_id"]
    row = core.db.execute("SELECT value FROM settings WHERE key=?", (key,)).fetchone()
    state = _state(row[0] if row else None)
    before = next((s for s in state["seen"] if s[0] == install), [install, 0, 0])
    rises = {"lost": lost - before[1], "damaged": damaged - before[2]}
    if max(rises.values()) <= 0:
        return
    for what, n in rises.items():
        if n > 0:
            state[what] = (_standing(state[what], now) + n, now)
    seen = [s for s in state["seen"] if s[0] != install] + [[install, max(lost, before[1]), max(damaged, before[2])]]
    state["seen"] = seen[-INSTALLS_KEPT:]
    core.storage.begin_write("audit")
    core.db.execute(core.storage.upsert_setting_sql, (key, _stored(state)))


def recent_losses(core: Any, now: datetime) -> list[dict[str, Any]]:
    """Per node that is not forgotten: events lost and spools damaged, while that is to be shown. `lost_at` and
    `damaged_at`: when core was last told that this one rose; None if it is not shown."""
    out, forgotten = [], core.forgotten_nodes()
    for key, state in _loss_rows(core):
        node = key[len(LOSS_KEY):]
        lost, damaged = _standing(state["lost"], now), _standing(state["damaged"], now)
        if (lost or damaged) and node not in forgotten:
            out.append({"node": node, "lost": lost, "damaged": damaged,
                        **{f"{k}_at": min(state[k][1], now) if n else None
                           for k, n in (("lost", lost), ("damaged", damaged))}})
    return out
