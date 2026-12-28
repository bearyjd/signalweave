"""Core ingest + storage. SQLite is the backend; an experimental PostgreSQL one sits behind storage.py (ADR-0017)."""
from __future__ import annotations

import hashlib
import json
import logging
import math
import sqlite3
import sys
import threading
import time
from collections import Counter
from collections.abc import Collection
from contextlib import contextmanager
from dataclasses import dataclass, field
from datetime import datetime, timedelta, timezone
from pathlib import Path
from typing import Any, Callable, Iterable, Iterator

from signalweave_analytics.spans import Report, ViewReport, proofs
from signalweave_events import format_ts, migrate, parse_ts, validate_event
from signalweave_events.commands import (
    INSTALLED,
    MAX_WAS,
    PUSH_RESULTS,
    REVERT_REFUSALS,
    command,
    only_switches_off,
    starts_real,
    too_large,
    validate_settings,
)
from signalweave_events.privacy import EVENT_TYPES, GENERATED_ID_RE, STATE_UNREADABLE, conforming, permitted, redact
from signalweave_sdk import seconds_since

from . import cameras, storagewatch, workfiles
from .cameras import LIVE
from .cameras import named as _named
from .storage import StoredStateUnreadable, open_storage

MAX_PAYLOAD = 64 * 1024
# a node whose clock is far ahead is noted this often (other deferrals once an hour): the needs-attention list takes a
# note older than a few of these to mean the node has stopped sending, which is a power problem, not a clock one
FUTURE_NOTE = timedelta(minutes=5)
KNOWN_FIELDS = frozenset({"<root>", "event_id", "schema_version", "sensor_id", "node_id", "event_type",
                          "timestamp", "timestamp_uncertainty_ms", "zone", "confidence", "quality", "stage",
                          "retention_category", "privacy_class", "provenance", "metadata"})

SCHEMA = """
CREATE TABLE IF NOT EXISTS events (
  event_id TEXT NOT NULL, ts TEXT NOT NULL, node_id TEXT NOT NULL, sensor_id TEXT NOT NULL,
  event_type TEXT NOT NULL, stage TEXT NOT NULL, zone TEXT, retention TEXT NOT NULL,
  privacy TEXT NOT NULL, synthetic INTEGER NOT NULL, received_at TEXT NOT NULL, body TEXT NOT NULL,
  PRIMARY KEY (node_id, event_id));
CREATE INDEX IF NOT EXISTS ix_events_ts ON events(ts);
CREATE INDEX IF NOT EXISTS ix_events_type_ts ON events(event_type, ts);
CREATE INDEX IF NOT EXISTS ix_events_type_ts_syn ON events(event_type, ts, synthetic);
CREATE INDEX IF NOT EXISTS ix_events_status ON events(node_id, sensor_id) WHERE event_type='node.status';
CREATE INDEX IF NOT EXISTS ix_events_health ON events(node_id, sensor_id) WHERE event_type='sensor.health';
CREATE TABLE IF NOT EXISTS audit (
  id INTEGER PRIMARY KEY AUTOINCREMENT, at TEXT NOT NULL, kind TEXT NOT NULL,
  detail TEXT NOT NULL, hash TEXT NOT NULL);
CREATE TABLE IF NOT EXISTS settings (key TEXT PRIMARY KEY, value TEXT NOT NULL);
CREATE TABLE IF NOT EXISTS node_commands (
  seq INTEGER NOT NULL, node_id TEXT NOT NULL, settings TEXT NOT NULL, issued TEXT NOT NULL,
  expires TEXT NOT NULL, actor TEXT NOT NULL, state TEXT NOT NULL, reason TEXT, published_at TEXT,
  PRIMARY KEY (node_id, seq));
CREATE TABLE IF NOT EXISTS node_command_meta (
  node_id TEXT NOT NULL, seq INTEGER NOT NULL, previous TEXT, reverts INTEGER, PRIMARY KEY (node_id, seq));
CREATE TABLE IF NOT EXISTS presence_withdrawals (
  node_id TEXT NOT NULL, ref TEXT NOT NULL, ts TEXT NOT NULL, PRIMARY KEY (node_id, ref));
CREATE TABLE IF NOT EXISTS attention_issues (
  issue_id TEXT PRIMARY KEY, node_id TEXT NOT NULL, sensor_id TEXT NOT NULL, cause TEXT NOT NULL,
  severity TEXT NOT NULL, first_seen TEXT NOT NULL, clear_since TEXT);
CREATE TABLE IF NOT EXISTS attention_ignored (
  issue_id TEXT PRIMARY KEY, actor TEXT NOT NULL, at TEXT NOT NULL, expires TEXT NOT NULL);
CREATE TABLE IF NOT EXISTS attention_maintenance (
  node_id TEXT NOT NULL, sensor_id TEXT NOT NULL, actor TEXT NOT NULL, at TEXT NOT NULL, expires TEXT NOT NULL,
  PRIMARY KEY (node_id, sensor_id));
CREATE TABLE IF NOT EXISTS attention_forgotten (
  node_id TEXT PRIMARY KEY, actor TEXT NOT NULL, at TEXT NOT NULL);
"""

# Rain per 15 minutes of UTC (ADR-0015). Triggers keep it, so that no delete can leave a total behind:
# a row exists only while at least one of its source events does. Events are never updated.
# Raining is what bool() makes of the flag, so "" is not.
BUCKET_MIN = 15


def _only(synthetic: bool | None) -> str:
    """SQL to append to a WHERE clause: only simulated (True) or only real (False) events; nothing for None."""
    return "" if synthetic is None else f" AND synthetic={int(synthetic)}"


Zones = Collection[tuple[str, str, str]]  # (node, sensor, zone)


@dataclass(frozen=True)
class Places(Collection):
    """The zones and lines of an account that sees only those it was given (ADR-0041). Stricter than other `Zones`:
    nothing counts but what was seen in one of these, so what names no zone is left out too. A type of its own: a viewer
    may be shown the same zones, and gets other answers."""
    shown: tuple[tuple[str, str, str], ...]
    missing: tuple[tuple[str, str, str], ...] = ()  # given, but not to be shown to any viewer now

    def __iter__(self):
        return iter(self.shown)

    def __len__(self) -> int:
        return len(self.shown)

    def __contains__(self, zone: object) -> bool:
        return zone in self.shown


def _in_zones(zones: Zones | None) -> tuple[str, list[str]]:
    """SQL to append to a WHERE clause, and what fills it in: only events that name no zone or one of these; nothing for
    None. No statement picks its index by this: `||''` keeps the names out of it, and a list of values has none. With
    `Places` only what a camera or a contact reported in one of them."""
    if zones is None:
        return "", []
    names = [name for zone in sorted(zones) for name in zone]
    strict = isinstance(zones, Places)
    if not names:
        return " AND 1=0" if strict else " AND zone IS NULL", names
    rows = ", ".join(["(CAST(? AS TEXT), CAST(? AS TEXT), CAST(? AS TEXT))"] * (len(names) // 3))
    if strict:
        return (" AND (substr(event_type, 1, 7)='vision.' OR substr(event_type, 1, 8)='contact.') "
                f"AND (node_id||'', sensor_id||'', zone) IN (VALUES {rows})"), names
    return f" AND (zone IS NULL OR (node_id||'', sensor_id||'', zone) IN (VALUES {rows}))", names


def _with_health(zones: Zones | None) -> tuple[str, list[str]]:
    """`_in_zones`, and with `Places` also the health reports of the sensors of those: whether one works tells what may
    be made of what it saw. Other `Zones` let them pass anyway."""
    only, names = _in_zones(zones)
    pairs = sorted({place[:2] for place in zones}) if isinstance(zones, Places) else []
    if not pairs:
        return only, names
    rows = ", ".join(["(CAST(? AS TEXT), CAST(? AS TEXT))"] * len(pairs))
    return (f" AND (event_type='sensor.health' AND zone IS NULL AND (node_id||'', sensor_id||'') IN (VALUES {rows}) "
            f"OR {only.removeprefix(' AND ')})"), [*(name for pair in pairs for name in pair), *names]


def _without(exclude: tuple[str, ...], zones: Zones | None) -> tuple[str, list[Any]]:
    """The same for what a role may read: no event type that begins with one of `exclude`, and `_in_zones`."""
    only, names = _in_zones(zones)
    # one condition, however many are hidden: with each more, SQLite expects fewer rows, and at some number it sorts
    # (seen in 3.46 with six) instead of reading in the order of the index
    hide = " OR ".join(["substr(event_type, 1, ?)=?"] * len(exclude))
    return ((f" AND NOT ({hide})" if hide else "") + only,
            [value for hidden in exclude for value in (len(hidden), hidden)] + names)


def _rain(row: str) -> str:
    """The rain flag of an event row; NULL if it has none. A body SQLite cannot read counts as none,
    so that it can never make an insert, a delete or the backfill fail."""
    return f"(CASE WHEN json_valid({row}body) THEN json_extract({row}body, '$.metadata.raining') END)"


def _bucket(row: str) -> str:
    """Start of the bucket of a `sort_key` timestamp, in the same form."""
    return (f"(substr({row}ts, 1, 14) || printf('%02d', (CAST(substr({row}ts, 15, 2) AS INTEGER) / {BUCKET_MIN})"
            f" * {BUCKET_MIN}) || ':00.000000Z')")


# Maintenance queries and each sensor’s newest events (`sensor_status`). Built by core at its start, not by the API
# (which opens with backfill=False): on a large existing database the build holds the write lock for about 2 s per
# 650,000 events, and without them the queries are correct, only slow. PostgreSQL has them in PG_SCHEMA.
SENSOR_INDEXES = """
CREATE INDEX IF NOT EXISTS ix_events_expiry ON events(retention, ts)
  WHERE event_type NOT IN ('sensor.health', 'node.status');
CREATE INDEX IF NOT EXISTS ix_events_report_expiry ON events(retention, substr(received_at, 1, 19))
  WHERE event_type IN ('sensor.health', 'node.status');
CREATE INDEX IF NOT EXISTS ix_events_received ON events(substr(received_at, 1, 19));
CREATE INDEX IF NOT EXISTS ix_events_sensor ON events(node_id, sensor_id);
CREATE INDEX IF NOT EXISTS ix_events_sensor_ts ON events(node_id, sensor_id, ts);
DROP INDEX IF EXISTS ix_camera_brief;
CREATE INDEX IF NOT EXISTS ix_health_reports ON events(
  event_type, node_id, sensor_id, ts, json_extract(body, '$.metadata.state'),
  json_extract(body, '$.metadata.started'), received_at, synthetic) WHERE event_type='sensor.health';
"""

ROLLUP_SCHEMA = f"""
CREATE TABLE IF NOT EXISTS rollup_weather (
  bucket TEXT PRIMARY KEY, observations INTEGER NOT NULL, raining INTEGER NOT NULL) WITHOUT ROWID;
CREATE TRIGGER IF NOT EXISTS rollup_weather_add AFTER INSERT ON events
WHEN NEW.event_type = 'weather.observation' AND {_rain("NEW.")} IS NOT NULL
BEGIN
  INSERT INTO rollup_weather VALUES ({_bucket("NEW.")}, 1, {_rain("NEW.")} NOT IN (0, ''))
  ON CONFLICT(bucket) DO UPDATE SET observations = observations + 1, raining = raining + excluded.raining;
END;
"""
ROLLUP_REMOVE = f"""
CREATE TRIGGER IF NOT EXISTS rollup_weather_remove AFTER DELETE ON events
WHEN OLD.event_type = 'weather.observation' AND {_rain("OLD.")} IS NOT NULL
BEGIN
  UPDATE rollup_weather SET observations = observations - 1, raining = raining - ({_rain("OLD.")} NOT IN (0, ''))
  WHERE bucket = {_bucket("OLD.")};
  DELETE FROM rollup_weather WHERE bucket = {_bucket("OLD.")} AND observations <= 0;
END;
"""
# the same totals computed from the events: the backfill, and the check of what the triggers keep
ROLLUP_FROM_EVENTS = (f"SELECT {_bucket('')}, COUNT(*), SUM({_rain('')} NOT IN (0, '')) FROM events "
                      f"WHERE event_type = 'weather.observation' AND {_rain('')} IS NOT NULL GROUP BY 1 ORDER BY 1")


def _rollup_subtract(where: str) -> str:
    """What the remove trigger would do, one event at a time, for every event matching `where`; the caller then
    drops the rows that reached nothing. Needs the events still there, and the trigger gone."""
    return (f"UPDATE rollup_weather SET observations = observations - gone.n, raining = raining - gone.wet FROM ("
            f"SELECT {_bucket('')} AS start, COUNT(*) AS n, SUM({_rain('')} NOT IN (0, '')) AS wet FROM events "
            f"WHERE ({where}) AND event_type = 'weather.observation' AND {_rain('')} IS NOT NULL GROUP BY 1) AS gone "
            f"WHERE bucket = gone.start")


# Page cache of a SQLite connection while it deletes. The default (2 MB) is smaller than what a large delete touches,
# so the same index pages are read again and again.
DELETE_CACHE_KIB = 65536
SCRUB_WAIT_S = 10.0  # the busy timeout of the connection
SCRUB_RETRY_S = (1, 2, 4, 8, 16, 32, *[60] * 58)  # pauses between later tries: about an hour, then the sweep's turn


def _keep_truncating(path: str) -> None:
    """In a thread of its own, after a delete had to leave its rows in the WAL. Each try has its own connection and
    waits at most a second for readers, because writers wait with it. Ends with the process: core sweeps at start."""
    for pause in SCRUB_RETRY_S:
        time.sleep(pause)
        if not Path(path).exists():
            return
        try:
            db = sqlite3.connect(f"{Path(path).as_uri()}?mode=rw", uri=True, timeout=1)  # rw: never creates a file
            try:
                busy = db.execute("PRAGMA wal_checkpoint(TRUNCATE)").fetchone()[0]
            finally:
                db.close()
        except sqlite3.Error as exc:
            log.warning("a later truncation of the write-ahead log failed: %s", type(exc).__name__)
            continue
        if not busy:
            log.info("the write-ahead log is truncated: the rows deleted before are gone from it")
            return
    log.warning("the write-ahead log was still in use after every later try: deleted rows may remain in it")


MIN_AUDIT_DAYS = 30
DEFAULT_RETENTION = {"ephemeral": 1, "short": 7, "standard": 90, "long": 730, "audit": 365}
# The longest category core will honour per event type, whatever the sender asks for.
RETENTION_CAP = {"rf.spectrum": "short", "rf.sweep": "short",
                 "sensor.zones": "short", "sensor.adapter": "short", "node.status": "short",
                 "sensor.option": "short", "sensor.lines": "short", "node.software": "short",
                 "presence.enrolled_device": "short", "sensor.health": "long",
                 "audit.privacy_drop": "audit", "wireless.identifier_observed": "ephemeral"}
MAX_PENDING_PER_NODE, MAX_PENDING_TOTAL = 5, 100  # an "off" is never refused for these
STOP_ACTOR = "consent-expiry"  # who queued the stop of a consent that ended
# The reason with which a command is closed that a later "off" took the place of. Its state is "expired", which every
# released version knows: one that is put back must still be able to show the list.
REPLACED = "replaced"
# + a node: a row of `settings` once that node has reported choices, whatever becomes of the events
CHOICES_KEY = "knows_choices:"
CORE_REFUSALS = ("no_key", "too_large")  # reasons to close a command that only core gives: not the node's answer
COMMAND_TTL_S = 3600  # how long a node may take to answer, from when the command is first sent
# two installs sharing a node id (ADR-0016)
CONFLICT_REPORTS, CONFLICT_WINDOW, CONFLICT_RETURNS = 12, timedelta(minutes=30), 2
MAX_INSTANCE = 2**31 - 1
log = logging.getLogger("signalweave.core")


def _touched(settings: dict) -> set[tuple[str, str]]:
    """The (kind, sensor) pairs a settings command changes. Another option of a sensor has other zones (ADR-0031), so
    a choice touches both, and its lines."""
    return ({(kind, sensor) for kind in ("adapters", "zones", "lines", "options") for sensor in settings.get(kind, {})}
            | {(kind, sensor) for kind in ("zones", "lines") for sensor in settings.get("options", {})}
            | ({("release", "")} if "release" in settings else set()))


def _places(settings: dict) -> set[str]:
    """The sensors that this sends zones or lines for."""
    return {*settings.get("zones", {}), *settings.get("lines", {})}


def _switched_off(settings: dict) -> set[str]:
    return {s for s, change in settings.get("adapters", {}).items() if not change["enabled"]}


def _what_is_left(settings: dict, settled: set[tuple[str, str]], off: Collection[str],
                  said: Iterable[set[str]] = ()) -> dict:
    """This command without what is settled, and without what is not itself an "off" of the sensors in `off`. An "off"
    that a person said again later is left out too (`said`: the sensors of each such command that is good for as
    long), if the node, which refuses a command that names a sensor it has not, would refuse this one with that one."""
    out: dict = {}
    again = {s for sensors in said if sensors <= settings.get("adapters", {}).keys() for s in sensors}
    settled = settled | {("adapters", s) for s in again}
    for kind in ("adapters", "zones", "lines", "options"):
        if left := {s: v for s, v in settings.get(kind, {}).items()
                    if (kind, s) not in settled and (s not in off or v == {"enabled": False})}:
            out[kind] = left
    if real := [s for s in settings.get("real", []) if s in out.get("options", {})]:
        out["real"] = real
    if drawn_for := {s: n for s, n in settings.get("zones_for", {}).items() if s in _places(out)}:
        out["zones_for"] = drawn_for
    return out


class TooLarge(ValueError):
    """A node would drop this command unread."""


class TooManyCommands(ValueError):
    """Too many settings commands are waiting for answers."""


class StillWaiting(ValueError):
    """An earlier change of the same sensor has no answer yet, and this one may not be mixed with it."""


class Unrevertable(Exception):
    """A push cannot be reverted; `code` is one of `REVERT_REFUSALS`."""

    def __init__(self, code: str):
        super().__init__(REVERT_REFUSALS[code])
        self.code = code


def capped_retention(event_type: str, wanted: str) -> str:
    cap = RETENTION_CAP.get(event_type, "standard")
    return min((wanted, cap), key=DEFAULT_RETENTION.__getitem__)


# records about the install itself, not about what a sensor collects: they are kept (and read by monitoring) after a
# consent ends, and a deletion by sensor or range leaves them (ADR-0022). Not `sensor.view`: it is made from
# the picture, and tells when a light was switched on (ADR-0035).
# SUPERVISOR_TYPES: what the supervisor of a node says, also for a sensor that is dead: it proves nothing about it.
SUPERVISOR_TYPES = ("sensor.adapter", "sensor.zones", "sensor.lines", "sensor.option", "node.command", "node.status",
                    "node.software")
OPERATING_TYPES = ("sensor.health", *SUPERVISOR_TYPES)
# nor does what a camera says of its view: only its health and what it saw do
NO_READING = f"event_type NOT IN ({', '.join(repr(t) for t in (*SUPERVISOR_TYPES, 'sensor.view'))})"


def _event_ref(event_id: Any) -> str | None:
    """How a rejected event is named in the audit log: never with text the sender chose."""
    if not isinstance(event_id, str):
        return None
    if GENERATED_ID_RE.fullmatch(event_id):
        return event_id
    return "sha256:" + hashlib.sha256(event_id.encode(errors="replace")).hexdigest()[:16]


@dataclass
class RetentionPolicy:
    days: dict[str, int] = field(default_factory=lambda: dict(DEFAULT_RETENTION))


def instance_returns(instances: list) -> int:
    """How often an instance number shows up again after a different one: A,B,A,B is 2, A,A,B,B is 0."""
    seen: set = set()
    returns, last = 0, None
    for n in instances:
        if n != last:
            returns += n in seen
            seen.add(n)
            last = n
    return returns


def sort_key(ts: str) -> str:
    """Fixed-width form of a schema timestamp, so that text order is time order."""
    head, _, frac = ts.rstrip("Z").partition(".")
    return f"{head}.{frac:<06}Z".replace(" ", "0")


FIRST, LAST = (datetime(year, 1, 1, tzinfo=timezone.utc) for year in (1000, 9999))
GONE_KEY = "zone_reports_gone"  # in `settings`: names and arrival numbers only
MAX_GONE = 1000  # sensors in it; beyond that, one entry for all


class CoreService:
    def __init__(self, db_path: str = ":memory:", *, profile: str = "production",
                 retention: RetentionPolicy | None = None, check_same_thread: bool = True,
                 max_future_s: float = 3600.0, node_rate: float = 50.0, node_burst: int = 5000,
                 backfill: bool = True):
        """backfill: fill a rollup that an older database lacks, holding the write lock while it does.
        Core does; the API passes False, so that it can never stall core's ingest."""
        schema = SCHEMA + ROLLUP_SCHEMA + ROLLUP_REMOVE
        self.db_path = db_path
        self.storage = open_storage(db_path, schema, check_same_thread=check_same_thread)
        self.db = self.storage.connection
        self._rollup_from_events = (ROLLUP_FROM_EVENTS if self.storage.name == "sqlite"
                                    else self.storage.rollup_from_events)
        if backfill:
            self._backfill_rollups()
            if self.storage.name == "sqlite":
                self.db.executescript(SENSOR_INDEXES)
            if self._gone() is None:
                with self.db:
                    self.storage.begin_write("audit")
                    self._put_gone(self._gone() or self._unknown_gone())  # another process may have done it
        self.profile = profile
        self.max_future = timedelta(seconds=max_future_s)
        self._retention = retention
        self.loss_clock: storagewatch.LossClock | None = None  # set by the clock itself, in core's own process
        self.counters = {"accepted": 0, "duplicate": 0, "rejected": 0, "deferred": 0}
        self._deferred_noted: dict[tuple[str, str], datetime] = {}
        self._refused_noted: set[tuple[str, ...]] = set()
        if not (math.isfinite(node_rate) and node_rate >= 0 and node_burst >= 1):
            raise ValueError("node_rate must be a finite number >= 0 and node_burst >= 1")
        self.node_rate, self.node_burst = node_rate, node_burst  # messages/s per node; rate 0 disables
        self._buckets: dict[str, tuple[float, datetime]] = {}

    @contextmanager
    def snapshot(self) -> Iterator[None]:
        """Several reads that see one state: else a deletion or a backlog between them would make them disagree. Within
        a transaction of the caller (who may have the write lock) that one is used."""
        if self.db.in_transaction:
            yield
            return
        with self.db:
            self.storage.begin_snapshot()
            yield

    def _rollups_filled(self) -> bool:
        """Until then the rollup holds only what the triggers saw, and must not be read."""
        return self.db.execute("SELECT 1 FROM settings WHERE key='rollup_weather'").fetchone() is not None

    def throwaway_data(self) -> None:
        """Do not flush to disk on every commit: for simulated or test data that is not worth keeping."""
        self.db.execute("PRAGMA synchronous=OFF" if self.storage.name == "sqlite" else "SET synchronous_commit=off")

    def _backfill_rollups(self) -> None:
        """Once, for a database written before the rollup existed."""
        if self._rollups_filled():
            return
        with self.db:
            self.storage.begin_write("backfill")
            if not self._rollups_filled():  # another process may have done it while this one waited
                self.db.execute("DELETE FROM rollup_weather")
                self.db.execute("INSERT INTO rollup_weather " + self._rollup_from_events)
                self.db.execute("INSERT INTO settings VALUES ('rollup_weather', '1')")

    # -- zone reports that are no longer stored (ADR-0027) ------------------
    def _gone(self) -> dict | None:
        row = self.db.execute("SELECT value FROM settings WHERE key=?", (GONE_KEY,)).fetchone()
        return json.loads(row[0]) if row else None

    def _unknown_gone(self) -> dict:
        """For a store that an older version wrote: reports of any sensor it knows may have expired, and after a
        deletion any that came before now may be missing, also of a sensor of which nothing is left."""
        deleted = self.db.execute("SELECT 1 FROM audit WHERE kind='data.deleted' LIMIT 1").fetchone()
        return {"every": self._top() if deleted else None, "sensors": [
            [*_named(*key), 0] for key in self.db.execute("SELECT DISTINCT node_id, sensor_id FROM events").fetchall()]}

    def _top(self) -> int:
        return self.db.execute("SELECT COALESCE(MAX(rowid), 0) FROM events").fetchone()[0]

    def _put_gone(self, gone: dict) -> None:
        """On SQLite an arrival number here is never above the last one in use, because it gives the numbers above it
        again. PostgreSQL does not, and there the full number tells a reader that has just read those reports, without
        a snapshot, that they are gone."""
        every = gone["every"]
        top = self._top() if self.storage.name == "sqlite" else sys.maxsize
        sensors = {(node, sensor): min(row, top) for node, sensor, row in gone["sensors"]}
        if len(sensors) > MAX_GONE:
            every, sensors = max(every or 0, *sensors.values()), {}
        new = {"every": None if every is None else min(every, top),
               "sensors": [[*key, row] for key, row in sorted(sensors.items())]}
        if new != self._gone():
            self.db.execute(self.storage.upsert_setting_sql, (GONE_KEY, json.dumps(new)))

    @contextmanager
    def _noting_gone(self, filters: list[tuple[str, tuple]]) -> Iterator[None]:
        """Around a deletion of the events that match `filters`, in its transaction: which sensors lose zone reports.
        Which zones a camera has goes by the order in which its reports came, so a missing one matters."""
        rows = [row for where, args in filters for row in self.db.execute(
            f"SELECT node_id, sensor_id, MAX(rowid) FROM events WHERE ({where}) AND event_type IN "
            "('sensor.zones', 'sensor.lines', 'sensor.adapter', 'sensor.option') GROUP BY node_id, sensor_id",
            args).fetchall()]
        yield
        gone = self._gone() or self._unknown_gone()
        last = {(node, sensor): row for node, sensor, row in gone["sensors"]}
        for node, sensor, row in rows:
            key = _named(node, sensor)
            last[key] = max(last.get(key, 0), row)
        self._put_gone({"every": gone["every"], "sensors": [[*key, row] for key, row in last.items()]})

    def zone_reports_gone(self) -> Callable[[str, str], int | None]:
        """For a sensor: the arrival number up to which zone reports of it may be missing (deleted or expired), or
        None if core has every one that it ever had."""
        gone = self._gone() or {"every": 0, "sensors": []}  # the API came before core, which knows more
        last = {(node, sensor): row for node, sensor, row in gone["sensors"]}

        def of(node: str, sensor: str) -> int | None:
            return max((n for n in (gone["every"], last.get(_named(node, sensor))) if n is not None), default=None)
        return of

    def verify_rollups(self) -> bool:
        """True if the stored rollups are exactly what the stored events add up to."""
        with self.db:  # one snapshot for both reads
            self.storage.begin_snapshot()
            kept = self.db.execute("SELECT bucket, observations, raining FROM rollup_weather ORDER BY bucket")
            return kept.fetchall() == self.db.execute(self._rollup_from_events).fetchall()

    @property
    def retention(self) -> RetentionPolicy:
        """Explicit policy, else the stored setting (editable through the API), else defaults."""
        if self._retention:
            return self._retention
        row = self.db.execute("SELECT value FROM settings WHERE key='retention_days'").fetchone()
        return RetentionPolicy({**DEFAULT_RETENTION, **json.loads(row[0])} if row else dict(DEFAULT_RETENTION))

    @staticmethod
    def check_retention(days: dict[str, int]) -> None:
        """ValueError unless every entry is a known category with a whole number of days that may be set."""
        for k, v in days.items():
            if k not in DEFAULT_RETENTION or type(v) is not int or not 1 <= v <= 3650:  # type: True is an int as well
                raise ValueError(f"invalid retention setting {k!r}")
            if k == "audit" and v < MIN_AUDIT_DAYS:  # a hijacked session must not be able to erase its tracks
                raise ValueError(f"audit records must be kept at least {MIN_AUDIT_DAYS} days")

    def set_retention(self, days: dict[str, int], now: datetime, actor: str, *,
                      check: Callable[[], tuple[str, dict] | None] | None = None) -> RetentionPolicy:
        """`check` is called under the write lock, before anything changes: it raises to refuse the change, or returns
        a second audit record, which is written in the same commit as the setting."""
        self.check_retention(days)
        with self.db:  # the setting and its audit records are one commit: no change without a record
            self.storage.begin_write("audit")
            was = self.retention.days
            merged = {**was, **days}
            also = check() if check else None
            self.db.execute(self.storage.upsert_setting_sql, ("retention_days", json.dumps(merged)))
            self._audit_row(now, "retention.changed", {"by": actor, "days": merged, "was": was})
            if also:
                self._audit_row(now, *also)
        return RetentionPolicy(merged)

    # -- ingest ------------------------------------------------------------
    def ingest(self, payload: bytes | str, now: datetime, *, source_node: str | None = None) -> str:
        """Returns 'accepted' | 'duplicate' | 'rejected' | 'deferred'. Never raises on bad input.

        'deferred' (timestamp too far ahead, usually a wrong clock) must not be acknowledged, so
        that the sender keeps the event and offers it again. For the same reason a fault of the store (full,
        locked, damaged) is raised: the event was not stored, and the sender may hold the only copy.

        source_node: the node identity vouched for by the transport (topic ACL), if any.
        """
        try:
            return self._ingest(payload, now, source_node)
        except Exception as exc:  # noqa: BLE001 - no input may stop core
            if isinstance(exc, StoredStateUnreadable) or self.storage.is_fault(exc):
                raise  # not the event's fault: do not acknowledge, the edge will retry
            log.warning("rejected an event that raised %s", type(exc).__name__)
            self.db.rollback()
            return self._reject(now, "invalid", {"error": type(exc).__name__})

    def _admit(self, node: str, now: datetime) -> bool:
        """Token bucket, so that one node cannot fill the database or audit log faster than a set rate."""
        if not self.node_rate:
            return True
        if len(self._buckets) > 1000:
            self._buckets.clear()
        tokens, last = self._buckets.get(node, (float(self.node_burst), now))
        tokens = min(self.node_burst, tokens + max(0.0, (now - last).total_seconds()) * self.node_rate)
        admitted = tokens >= 1
        self._buckets[node] = (tokens - admitted, now)
        return admitted

    def _give_back(self, node: str) -> None:
        """The token of an event that is put off for its timestamp: it is offered again and again, and would
        otherwise use up what the node's newer events need."""
        if node in self._buckets:
            tokens, last = self._buckets[node]
            self._buckets[node] = (min(self.node_burst, tokens + 1), last)

    def _ingest(self, payload: bytes | str, now: datetime, source_node: str | None) -> str:
        if source_node is not None:
            self._heard_again(source_node, now)
        if source_node is not None and not self._admit(source_node, now):
            return self._defer(now, source_node, "rate_limit")
        if len(payload) > MAX_PAYLOAD:
            return self._reject(now, "oversized", {"bytes": len(payload)})
        try:
            d = json.loads(payload)
            if not isinstance(d, dict):
                raise ValueError("payload is not an object")
        except (ValueError, TypeError, RecursionError) as exc:
            return self._reject(now, "unparseable", {"error": type(exc).__name__})
        d = migrate(d)
        errs = validate_event(d)
        if errs:
            # known field names only: validator messages quote the offending value
            fields = sorted({f if f in KNOWN_FIELDS else "<other>" for f in (e.split(":", 1)[0] for e in errs)})
            return self._reject(now, "schema_invalid", {"fields": fields}, d.get("event_id"))
        if source_node is not None and d["node_id"] != source_node:
            return self._reject(now, "node_mismatch", {"source": redact(source_node)[:64]}, d["event_id"])
        if source_node is None:
            self._heard_again(d["node_id"], now)
        # Defence in depth: core re-enforces the privacy policy independent of the edge.
        reason = permitted(d, self.profile)
        kind = d["event_type"] if d["event_type"] in EVENT_TYPES else "unregistered"
        if reason:
            return self._refuse(now, d, reason, kind)
        if parse_ts(d["timestamp"]) > now + self.max_future:
            # a forged or broken clock must not outlive retention or move the dashboard's "now"
            if source_node is not None:
                self._give_back(source_node)
            return self._defer(now, d["node_id"], "future_timestamp", event_type=kind)
        presence = d["event_type"] == "presence.enrolled_device"
        if presence and d["metadata"].get("withdrawn") is not True:
            row = self.db.execute("SELECT ts FROM presence_withdrawals WHERE node_id=? AND ref=?",
                                  (d["node_id"], d["metadata"]["enrollment_ref"])).fetchone()
            try:
                until = parse_ts(row[0]) if row else None
            except (ValueError, TypeError, AttributeError) as exc:  # core's own record, not the event
                raise StoredStateUnreadable("a withdrawal notice cannot be read") from exc
            if until is not None and sort_key(d["timestamp"]) <= row[0]:  # sent late, from before consent ended
                return self._reject(now, "withdrawn", {"event_type": kind}, d["event_id"])
        if self._consent_ended(d, now):
            return self._consent_refused(now, d["node_id"], d["sensor_id"], kind)
        d["retention_category"] = capped_retention(d["event_type"], d["retention_category"])
        removed = 0
        report = d["event_type"] == "node.status" and d["sensor_id"] == f"{d['node_id']}-supervisor"
        if report and self.loss_clock:
            self.loss_clock.check(now)
        with self.db:  # one transaction: a withdrawal notice is never stored without the erasure, nor a report of
            # losses without the losses
            cur = self.db.execute(
                self.storage.insert_event_sql,
                (d["event_id"], sort_key(d["timestamp"]), d["node_id"], d["sensor_id"], d["event_type"],
                 d["stage"], d["zone"], d["retention_category"], d["privacy_class"],
                 int(d["provenance"]["synthetic"]), format_ts(now), json.dumps(d)))
            if presence and d["metadata"].get("withdrawn") is True:  # also on redelivery
                removed = self._erase_presence(d)
            if report and cur.rowcount:
                storagewatch.note_losses(self, d, now)
            if d["event_type"] == "sensor.option" and not self._knows_choices(d["node_id"]):
                self.db.execute(self.storage.upsert_setting_sql, (CHOICES_KEY + d["node_id"], "true"))
        self._heard_again(d["node_id"], now, settle=True)  # again: a forget may have landed since the first look
        if removed:
            self.audit(now, "presence.withdrawn", {"node": d["node_id"], "removed": removed})
            workfiles.clear(workfiles.parent_of(self.db_path))
            self._truncate_wal()
        if d["event_type"] == "node.command":  # also on redelivery: closing is idempotent, and a crash between
            self._command_result(d, now)      # the insert above and this line must not leave it pending
        if cur.rowcount and report:
            self._note_conflict(d["node_id"], now)
        outcome = "accepted" if cur.rowcount else "duplicate"
        self.counters[outcome] += 1
        return outcome

    # -- forgotten nodes (ADR-0024) -----------------------------------------
    def forgotten_nodes(self) -> set[str]:
        """Nodes an admin has forgotten: left out of node views until they send something."""
        return {r[0] for r in self.db.execute("SELECT node_id FROM attention_forgotten")}

    def forgotten_since(self) -> dict[str, datetime]:
        """Forgotten nodes and when each was forgotten, on the list's time base."""
        return {n: parse_ts(at) for n, at in self.db.execute("SELECT node_id, at FROM attention_forgotten")}

    def _heard_again(self, node: str, now: datetime, *, settle: bool = False) -> None:
        """A forgotten node sent something, whatever became of it: it is listed again. No clock or row number
        decides this. `settle`: after the event is stored. On PostgreSQL a forget that began before the insert was
        committed may not have seen it, and its row is not visible until it commits, so wait for it (it holds the
        attention lock) before looking. SQLite runs one writer at a time, so a forget there saw the insert or is
        already committed."""
        if settle and self.storage.name != "sqlite":
            with self.db:
                self.storage.begin_write("attention")
                self._clear_forgotten(node, now)
            return
        if not self.db.execute("SELECT 1 FROM attention_forgotten WHERE node_id=?", (node,)).fetchone():
            return
        with self.db:
            self._clear_forgotten(node, now)

    def _clear_forgotten(self, node: str, now: datetime) -> None:
        """Inside a transaction."""
        if self.db.execute("SELECT 1 FROM attention_forgotten WHERE node_id=?", (node,)).fetchone():
            self.storage.begin_write("audit")
            if self.db.execute("DELETE FROM attention_forgotten WHERE node_id=?", (node,)).rowcount:
                self._audit_row(now, "node.returned", {"node": redact(node)[:64]})
                cameras.node_returned(self, node, now)

    def turned_away_since(self, node: str, since: datetime) -> dict[str, str]:
        """Audit kinds by which core put off or refused something from the node since `since`, newest time of each."""
        name, out = redact(node)[:64], {}
        kinds = ("defer.future_timestamp", "defer.rate_limit", "reject.node_mismatch", "reject.consent_ended")
        quoted = json.dumps(name)
        for kind, at, detail in self.db.execute(
                f"SELECT kind, at, detail FROM audit WHERE at >= ? AND kind IN ({','.join('?' * len(kinds))}) "
                "AND (detail LIKE ? OR detail LIKE ?) ORDER BY id",
                (format_ts(since), *kinds, f'%"node": {quoted}%', f'%"source": {quoted}%')):
            d = json.loads(detail)
            if name in (d.get("node"), d.get("source")):
                out[kind] = at
        return out

    def _consent_ended(self, d: dict, now: datetime) -> bool:
        """True when the sensor's consent deadline has passed (ADR-0022). Judged at the later of the receipt time and
        the latest time the consent clock has seen, so a clock set back does not reopen it; the event's own stamp is
        not trusted, so a late copy of older data from a node that kept running is refused too. Operating records
        are never refused. No consent record, or a renewed one, means nothing is refused."""
        if d["event_type"] in OPERATING_TYPES or d["event_type"].startswith("audit."):
            return False
        if d["event_type"] == "presence.enrolled_device" and d["metadata"].get("withdrawn") is True:
            return False  # a withdrawal is an erasure request: honoured even after the consent has ended
        rows = dict(self.db.execute("SELECT key, value FROM settings WHERE key IN ('consents', 'consent_seen', "
                                    "'consent_cand')").fetchall())
        if "consents" not in rows:
            return False
        try:
            rec = json.loads(rows["consents"]).get(f"{d['node_id']}/{d['sensor_id']}")
            if rec is None:
                return False
            if rec["state"] == "expired":
                return True
            latest = now
            for key in ("consent_seen", "consent_cand"):  # an unconfirmed reading ahead also counts: the safe side
                if rows.get(key) and json.loads(rows[key]):
                    latest = max(latest, parse_ts(json.loads(rows[key])))
            return latest >= parse_ts(rec["deadline"])
        except (ValueError, KeyError, TypeError, AttributeError) as exc:  # core's own records, not the event
            raise StoredStateUnreadable("the consent records cannot be read") from exc

    def _consent_refused(self, now: datetime, node: str, sensor: str, kind: str) -> str:
        """Refused, not deferred: the sender must drop it, not keep offering it. One audit note per hour for each
        sensor, so a node that ignores its stop cannot fill the log."""
        key = (node, f"consent_ended/{sensor}")
        last = self._deferred_noted.get(key)
        if len(self._deferred_noted) > 1000:
            self._deferred_noted.clear()
        if last is None or not timedelta(0) <= now - last < timedelta(hours=1):
            self._deferred_noted[key] = now
            self.audit(now, "reject.consent_ended", {"node": redact(node)[:64], "sensor": redact(sensor)[:64],
                                                      "event_type": kind})
        self.counters["rejected"] += 1
        return "rejected"

    # -- two installs with one node id (ADR-0016) ---------------------------
    def node_conflict(self, node: str, now: datetime) -> bool:
        """True if the node's recent reports, in arrival order, alternate between install numbers. Flags
        only: nothing from the node is refused. `now` is compared with when the reports arrived."""
        rows = self.db.execute("SELECT body, received_at FROM events WHERE node_id=? AND sensor_id=? AND "
                               "event_type='node.status' ORDER BY rowid DESC LIMIT ?",
                               (node, f"{node}-supervisor", CONFLICT_REPORTS)).fetchall()
        instances = [json.loads(body).get("metadata", {}).get("instance") for body, received in reversed(rows)
                     if seconds_since(now, parse_ts(received)) <= CONFLICT_WINDOW.total_seconds()]
        # anything else is no instance number (a lab core stores synthetic reports unchecked)
        return instance_returns([n for n in instances if type(n) is int and 0 < n <= MAX_INSTANCE]) >= CONFLICT_RETURNS

    def _note_conflict(self, node: str, now: datetime) -> None:
        if not self.node_conflict(node, now):
            return
        detail = {"node": redact(node)[:64]}
        row = self.db.execute("SELECT at FROM audit WHERE kind='node.conflict' AND detail=? ORDER BY id DESC "
                              "LIMIT 1", (json.dumps(detail, sort_keys=True),)).fetchone()
        if row is None or seconds_since(now, parse_ts(row[0])) >= 3600:
            self.audit(now, "node.conflict", detail)

    # -- commands to nodes (ADR-0010) ---------------------------------------
    def node_known(self, node: str) -> bool:
        return self.db.execute("SELECT 1 FROM events WHERE node_id=? LIMIT 1", (node,)).fetchone() is not None

    def queue_command(self, node: str, settings: dict, now: datetime, actor: str, ttl_s: int = COMMAND_TTL_S, *,
                      previous: dict | Callable[[], dict | None] | None = None, reverts: int | None = None,
                      guard: Callable[[], None] | None = None, rehearse: bool = False) -> int:
        """Record a settings command for a node; core signs and publishes it. Returns its sequence number,
        which rises with every command, and with the clock so that wiping this database cannot make
        a node refuse every later command as a replay. `previous` is what the settings were before, kept so that
        the push can be reverted (as a new command: ADR-0017); `reverts` the sequence number this command undoes;
        `guard`, if given, runs under the write lock and may raise to stop the command (a revert's checks).
        So does `previous` if it is a function: what it returns is kept as what it checked. Raises `StillWaiting` for a
        choice (ADR-0031) while the sensor is being switched on or off, and for zones while a choice waits: they would
        be saved for another camera than the one they were drawn for. That one is named in the command (`zones_for`),
        so that the node can refuse the zones if it has left it by itself. `TooLarge`: the node would drop it unread.
        `rehearse`: only say whether it could be queued now, by raising the same, and write nothing.

        A command that only switches sensors off never waits (`due_commands`) and is never one too many. Its sensors
        are taken out of every older command that still waits; what is left of those follows it (`_put_in_order`)."""
        reason = validate_settings(settings)
        if reason:
            raise ValueError(reason)
        if not 60 <= ttl_s <= 24 * 3600:
            raise ValueError("ttl_s must be between 1 minute and 24 hours")
        with self.db:
            self.storage.begin_write("commands")
            if guard is not None:
                guard()
            waiting = self._waiting(node, now)
            if (any(s in w.get("adapters", {}) for w in waiting for s in settings.get("options", {}))
                    or any(s in w.get("options", {}) for w in waiting for s in _places(settings))):
                raise StillWaiting("An earlier change of this sensor waits for the node's answer. Try again then.")
            if "release" in settings and any("release" in w for w in waiting):
                raise StillWaiting("An earlier switch of this node's version waits for its answer. Try again then.")
            if callable(previous):
                previous = previous()
            chosen = self.chosen(node) if _places(settings) else {}
            if drawn_for := {s: chosen[s] for s in sorted(_places(settings)) if s in chosen}:
                settings = {**settings, "zones_for": drawn_for}
            pending = self.db.execute("SELECT COUNT(*), SUM(CASE WHEN node_id=? THEN 1 ELSE 0 END), "
                                      "MAX(CASE WHEN node_id=? THEN expires END) FROM node_commands "
                                      "WHERE state='pending' AND expires>?",
                                      (node, node, sort_key(format_ts(now)))).fetchone()
            off, ends = only_switches_off(settings), now
            if not off and ((pending[1] or 0) >= MAX_PENDING_PER_NODE or pending[0] >= MAX_PENDING_TOTAL):
                raise TooManyCommands("too many commands are waiting for answers; wait for the node or for expiry")
            (last,) = self.db.execute("SELECT COALESCE(MAX(seq), 0) FROM node_commands WHERE node_id=?",
                                      (node,)).fetchone()
            seq = max(last + 1, int(now.timestamp()))
            if too_large(command(node, seq, now, settings)):
                raise TooLarge("This change is too large to send at once. Send it in parts, one camera at a time.")
            if rehearse:
                return seq
            if not off and pending[2]:  # it may have to wait until those before it ran out, and has its own time then
                ends = max(now, parse_ts(pending[2]))
            self.storage.begin_write("audit")
            self._insert_command(node, seq, settings, sort_key(format_ts(now)),
                                 sort_key(format_ts(ends + timedelta(seconds=ttl_s))), actor, previous, reverts, now)
            if off:
                self._put_in_order(node, now, seq)
        return seq

    def _insert_command(self, node: str, seq: int, settings: dict, issued: str, expires: str, actor: str,
                        previous: dict | None, reverts: int | None, now: datetime, **noted: int) -> None:
        """In the caller's write transaction, with its audit record."""
        self.db.execute("INSERT INTO node_commands VALUES (?,?,?,?,?,?,'pending',NULL,NULL)",
                        (seq, node, json.dumps(settings, sort_keys=True), issued, expires, actor))
        if previous is not None or reverts is not None:
            self.db.execute("INSERT INTO node_command_meta VALUES (?,?,?,?)",
                            (node, seq, None if previous is None else json.dumps(previous, sort_keys=True), reverts))
        # sensor ids and zone names are label-shaped (validated), so they can be kept: the table is pruned sooner
        self._audit_row(now, "node.command.queued", {
            "by": actor, "node": redact(node)[:64], "seq": seq, **noted,
            **({"reverts": reverts} if reverts is not None else {}),
            "adapters": {s: c["enabled"] for s, c in settings.get("adapters", {}).items()},
            "zones": {s: [z["name"] for z in zs] for s, zs in settings.get("zones", {}).items()},
            **({"lines": {s: [x["name"] for x in xs] for s, xs in settings["lines"].items()}}
               if settings.get("lines") else {}),
            **({k: settings[k] for k in ("options", "real", "zones_for", "release") if settings.get(k)})})

    def _put_in_order(self, node: str, now: datetime, new: int | None = None) -> None:
        """Give the waiting commands of a node (but `new`) numbers behind everything else, in the order in which they
        were given. Whatever a later command switches off is taken out of the older ones first, so an "off" can go
        ahead of them, and nothing older undoes it. An older "off" stays, unless the node has carried out a later
        command or cannot refuse a later "off" without refusing this one too. The old rows are closed as replaced: a
        node carries out nothing with a lower number than the last one it had, so a copy that is still on its way does
        no harm. When it was given and until when it is good stay as they were. The node may have carried it out under
        the old number and its answer be late, so the new one says which numbers it had (`was`): the node does not do it
        twice, because it may have decided something else since. In the caller's write transaction."""
        rows = self.db.execute(
            "SELECT c.seq, c.settings, c.issued, c.expires, c.actor, c.state, m.previous, m.reverts "
            "FROM node_commands c LEFT JOIN node_command_meta m ON m.node_id=c.node_id AND m.seq=c.seq "
            "WHERE c.node_id=? AND c.state IN ('pending', 'applied') AND c.seq>=(SELECT MIN(seq) FROM node_commands "
            "WHERE node_id=? AND state='pending') ORDER BY c.seq DESC", (node, node)).fetchall()
        settled: set[tuple[str, str]] = set()
        off: set[str] = set()
        said: list[tuple[str, set[str]]] = []  # until when, and what
        again = []
        for seq, raw, issued, expires, actor, state, previous, reverts in rows:  # the newest first
            settings = json.loads(raw)
            if state == "pending" and seq != new:
                over = expires <= sort_key(format_ts(now))  # may not come back if the clock is set back
                numbers = [*settings.get("was", []), seq]
                over = over or len(numbers) > MAX_WAS
                self._close_command(node, seq, "expired", None if over else REPLACED, now, in_txn=True)
                left = _what_is_left(settings, settled, off, [sensors for until, sensors in said if until >= expires])
                if left and not over:
                    was = json.loads(previous) if previous else {}
                    was = {kind: {s: v for s, v in was.get(kind, {}).items() if s in left[kind]}
                           for kind in left if kind not in ("real", "zones_for")}
                    if not only_switches_off(left):  # an "off" may come twice: it undoes nothing
                        left["was"] = numbers
                    again.append((seq, left, issued, expires, actor,
                                  {k: v for k, v in was.items() if v} or None, reverts))
            off |= _switched_off(settings)
            if state == "applied":
                settled |= _touched(settings)
            elif only_switches_off(settings) and actor != STOP_ACTOR:  # that one may be withdrawn
                said.append((expires, _switched_off(settings)))
        (last,) = self.db.execute("SELECT MAX(seq) FROM node_commands WHERE node_id=?", (node,)).fetchone()
        for number, (seq, *row) in enumerate(reversed(again), last + 1):
            self._insert_command(node, number, *row, now, again=seq)

    def _waiting(self, node: str, now: datetime) -> list[dict]:
        """What the commands of this node say that still wait for an answer."""
        return [json.loads(raw) for (raw,) in self.db.execute(
            "SELECT settings FROM node_commands WHERE node_id=? AND state='pending' AND expires>?",
            (node, sort_key(format_ts(now)))).fetchall()]

    def unanswered_changes(self, node: str, now: datetime, since: datetime) -> list[tuple[str, dict]]:
        """(who sent it, what it says), oldest first, of each command of this node of which it is not known what became.
        `since`: when the node made its last report that is here. A command that was sent is settled by the node's
        answer, or by a report made after it ran out: until then the node may have carried it out after the report.
        One that ran out and was never sent was not carried out. One that a switch-off took the place of may have been,
        before that: it is settled like any other, or by the answer to what was left of it. What it says of a sensor
        that a later command changed is settled too: the node does nothing older after that. One that core closed
        by itself after it was sent has no answer either. An old `since` shortens nothing: the clock of the node may be
        behind, but as well newer reports may still be in its store, and what it did with them."""
        ours = ", ".join("?" * len(CORE_REFUSALS))
        rows = [(seq, actor, json.loads(raw), "expired" if reason in CORE_REFUSALS else state, expires,
                 sent is not None)
                for seq, actor, raw, state, reason, expires, sent in self.db.execute(
                    "SELECT seq, actor, settings, state, reason, expires, published_at FROM node_commands "
                    "WHERE node_id=? AND seq>=(SELECT MIN(seq) FROM node_commands WHERE node_id=? "
                    f"AND (state IN ('pending', 'expired') OR reason IN ({ours})) AND expires>=?) ORDER BY seq",
                    (node, node, *CORE_REFUSALS, min(sort_key(format_ts(t)) for t in (now, since)))).fetchall()]
        answered = {n for _, _, said, state, _, sent in rows if state == "applied" or state == "rejected" and sent
                    for n in said.get("was", [])}
        out: list[tuple[str, dict]] = []
        done: set[tuple[str, str]] = set()  # what a later command changed
        for seq, actor, said, state, expires, sent in reversed(rows):
            if state == "applied":
                done |= _touched(said)
            waits = state == "pending" and expires > sort_key(format_ts(now))
            maybe = state in ("pending", "expired") and sent and expires >= sort_key(format_ts(since))
            if waits or maybe and seq not in answered:
                left = {kind: {s: v for s, v in said.get(kind, {}).items() if (kind, s) not in done}
                        for kind in ("zones", "lines")}
                out.append((actor, {kind: of for kind, of in left.items() if of}))
        return out[::-1]

    def real_choices(self, node: str, settings: dict) -> list[str]:
        """The sensors for which a choice in here starts a real one. What the node has not called simulated counts as
        real."""
        simulated = {(s, o["option"]) for (n, s), listed in self.sensor_options().items() if n == node
                     for o in listed if not starts_real(o["option"], o["adapter"], o["synthetic"])}
        return sorted(s for s, name in settings.get("options", {}).items() if (s, name) not in simulated)

    def chosen(self, node: str) -> dict[str, str]:
        """What each sensor of this node that has choices is now, as the node last said."""
        return {s: o["option"] for (n, s), listed in self.sensor_options().items() if n == node
                for o in listed if o["chosen"]}

    def became_real(self, node: str, settings: dict) -> bool:
        """Whether the node's present list says that a choice in here starts a real sensor, which the person was not
        asked about. Without a list, or if the choice is not in it, only the node can tell, and it checks."""
        return any(settings.get("options", {}).get(s) == o["option"] and s not in settings.get("real", [])
                   and starts_real(o["option"], o["adapter"], o["synthetic"])
                   for (n, s), listed in self.sensor_options().items() if n == node for o in listed)

    def commands(self, limit: int = 50) -> list[dict[str, Any]]:
        """Recent commands, newest first, each with its per-node result (`PUSH_RESULTS`), the sequence number it
        reverts (if it is a revert) and whether an admin could revert it now. `no_previous`: it never can be, because
        it was not known what the command replaced. Not said of a switch of the version, which has another way back, nor
        of a stop that core sent by itself: it has no way back because a consent ended."""
        rows = self.db.execute(
            "SELECT c.seq, c.node_id, c.settings, c.issued, c.expires, c.actor, c.state, c.reason, m.reverts, "
            "m.previous IS NOT NULL FROM node_commands c LEFT JOIN node_command_meta m "
            "ON m.node_id=c.node_id AND m.seq=c.seq ORDER BY c.issued DESC, c.seq DESC LIMIT ?", (limit,))
        out = []
        for r in rows.fetchall():
            result, said = self._result(r[6], r[7]), json.loads(r[2])
            out.append({"seq": r[0], "node_id": r[1], "issued": r[3],
                        "settings": {k: v for k, v in said.items() if k != "was"}, "expires": r[4],
                        "actor": r[5], "state": r[6], "reason": None if result == "replaced" else r[7],
                        "result": result, "result_text": PUSH_RESULTS[result], "reverts": r[8],
                        "revertable": bool(r[9]) and self.revert_blocker(r[1], r[0]) is None,
                        "no_previous": not r[9] and "release" not in said and r[5] != STOP_ACTOR})
        return out

    @staticmethod
    def _result(state: str, reason: str | None) -> str:
        if (state, reason) == ("expired", REPLACED):
            return "replaced"
        return {"applied": "applied", "rejected": "refused", "pending": "no_answer", "expired": "timed_out"}[state]

    def push_results(self) -> list[dict[str, Any]]:
        """Each node's newest settings command and how that node answered it: applied, refused (with the node's
        closed reason), no answer yet, or timed out. The newest is the highest `seq`, not the latest `issued`."""
        out = []
        for r in self.db.execute("SELECT c.node_id, c.seq, c.issued, c.state, c.reason FROM node_commands c "
                                 "WHERE c.seq=(SELECT MAX(seq) FROM node_commands WHERE node_id=c.node_id "
                                 "AND COALESCE(reason, '')!='replaced') "
                                 "ORDER BY c.node_id").fetchall():
            result = self._result(r[3], r[4])
            out.append({"node_id": r[0], "seq": r[1], "issued": r[2], "result": result,
                        "result_text": PUSH_RESULTS[result], "reason": None if result == "replaced" else r[4]})
        return out

    def commanded_settings(self, node: str, states: tuple[str, ...] = ("pending", "applied"),
                           heard: dict[str, datetime] | None = None) -> dict[str, dict]:
        """What the node's own commands in `states` say, oldest first, newer over older, per sensor. The
        node's last report can be older than these (reports come hourly), so a push must start from this view.
        Not the zones or lines of a choice that the node has left: they are not those of what the sensor is now.
        `heard`: when each camera made its last report. Lines of a command that had run out by then are left out, as
        the report is the newer word: a version of the node from before the lines loses them (ADR-0037)."""
        out: dict[str, dict] = {"adapters": {}, "zones": {}, "lines": {}, "options": {}}
        chosen = self.chosen(node)
        marks = ", ".join("?" * len(states))
        for raw, expires in self.db.execute(f"SELECT settings, expires FROM node_commands WHERE node_id=? "
                                            f"AND state IN ({marks}) ORDER BY seq", (node, *states)).fetchall():
            said = json.loads(raw)
            for sensor in said.get("options", {}):
                out["lines"].pop(sensor, None)
                out["zones"].pop(sensor, None)  # those of what the sensor was before: its list may not say so yet
            for kind in out:
                drawn = kind in ("zones", "lines")
                out[kind].update({s: v for s, v in said.get(kind, {}).items()
                                  if not drawn or self._drawn_for(said, s) == chosen.get(s, INSTALLED)})
            for sensor in said.get("lines", {}):
                if heard and sensor in heard and expires < sort_key(format_ts(heard[sensor])):
                    out["lines"].pop(sensor, None)
        return out

    @staticmethod
    def _drawn_for(settings: dict, sensor: str) -> str:
        return settings.get("zones_for", {}).get(sensor, INSTALLED)

    def pending_touches(self, node: str, settings: dict) -> bool:
        """True if a command still waiting for an answer changes any sensor that `settings` changes. Whether
        it will apply is not known, so what the node has for those sensors is not either."""
        mine = _touched(settings)
        return any(mine & _touched(json.loads(raw)) for (raw,) in self.db.execute(
            "SELECT settings FROM node_commands WHERE node_id=? AND state='pending'", (node,)).fetchall())

    def revert_blocker(self, node: str, seq: int) -> str | None:
        """Why command `seq` of `node` cannot be reverted now (a key of `REVERT_REFUSALS`), or None. Reverting
        undoes only a push the node applied, only once, and only while nothing newer touches the same sensors:
        a revert that ran over a later change would undo a change the admin never asked to undo."""
        row = self.db.execute("SELECT c.settings, c.state, m.previous FROM node_commands c LEFT JOIN "
                              "node_command_meta m ON m.node_id=c.node_id AND m.seq=c.seq "
                              "WHERE c.node_id=? AND c.seq=?", (node, seq)).fetchone()
        if row is None:
            return "not_found"
        if row[1] != "applied":
            return "not_applied"
        settings = json.loads(row[0])
        if "release" in settings:
            return "version"
        if row[2] is None:
            return "no_previous"
        mine = _touched(settings)
        for _later, later, _state, reverts in self.db.execute(
                "SELECT c.seq, c.settings, c.state, m.reverts FROM node_commands c LEFT JOIN node_command_meta m "
                "ON m.node_id=c.node_id AND m.seq=c.seq WHERE c.node_id=? AND c.seq>? "
                "AND c.state IN ('pending', 'applied') ORDER BY c.seq", (node, seq)).fetchall():
            if reverts == seq:
                return "already_reverted"
            if mine & _touched(json.loads(later)):
                return "superseded"
        if places := _places(settings):
            chosen = self.chosen(node)  # the node may have left a choice by itself
            if any(self._drawn_for(settings, s) != chosen.get(s, INSTALLED) for s in places):
                return "other_choice"
        return None

    def revert_command(self, node: str, seq: int, now: datetime, actor: str, ttl_s: int = COMMAND_TTL_S, *,
                       real: list[str] | None = None, allowed: Callable[[], None] | None = None,
                       rehearse: bool = False) -> int:
        """Queue a NEW command that puts back what push `seq` replaced (ADR-0017). Nothing old is sent again: the
        revert has its own, higher sequence number, expiry and signature, so the node's replay guard treats it
        like any other change. `real`: the sensors for which this starts a real one, as the person confirmed;
        `allowed` may raise, as the `guard` of `queue_command`, and `rehearse` is as there. Raises `Unrevertable`."""
        def guard() -> None:
            if allowed is not None:
                allowed()
            code = self.revert_blocker(node, seq)
            if code:
                raise Unrevertable(code)

        settings, previous = self.replaced_by(node, seq)
        for of_then in ("real", "zones_for", "was"):  # a revert of the revert asks again
            settings.pop(of_then, None)
        previous = {**previous, **({"real": real} if real else {})}
        return self.queue_command(node, previous, now, actor, ttl_s, previous=settings, reverts=seq, guard=guard,
                                  rehearse=rehearse)

    def replaced_by(self, node: str, seq: int) -> tuple[dict, dict]:
        """(what push `seq` set, what it replaced: the settings that a revert of it sends). Raises `Unrevertable`."""
        row = self.db.execute("SELECT c.settings, m.previous FROM node_commands c LEFT JOIN node_command_meta m "
                              "ON m.node_id=c.node_id AND m.seq=c.seq WHERE c.node_id=? AND c.seq=?",
                              (node, seq)).fetchone()
        if row is None:
            raise Unrevertable("not_found")
        if row[1] is None:
            raise Unrevertable("version" if "release" in json.loads(row[0]) else "no_previous")
        return json.loads(row[0]), json.loads(row[1])

    def due_commands(self, now: datetime, every_s: float = 30.0) -> list[dict[str, Any]]:
        """Pending commands to (re)publish now: of each node the oldest, and every one that only switches off. Any other
        waits until those before it are answered or expired, because a node refuses what it gets after a newer one.
        A command has an hour from when it is first sent. Commands past their expiry are closed here, and what waits
        although the node has answered a later command is put in order: the node did not get it, and would now refuse
        it. It is seen from the table, so it is done also after a crash, and for the rows of the version before."""
        for node, seq in self.db.execute("SELECT node_id, seq FROM node_commands WHERE state='pending' "
                                         "AND expires<=?", (sort_key(format_ts(now)),)).fetchall():
            self._close_command(node, seq, "expired", None, now)
        overtaken = ("SELECT DISTINCT w.node_id FROM node_commands w JOIN node_commands a ON a.node_id=w.node_id "
                     "AND a.seq>w.seq WHERE w.state='pending' AND (a.state='applied' OR a.state='rejected' "
                     "AND a.published_at IS NOT NULL)")  # one that was never sent was refused by core itself
        if self.db.execute(overtaken).fetchone():
            with self.db:
                self.storage.begin_write("commands")
                self.storage.begin_write("audit")
                for (node,) in self.db.execute(overtaken).fetchall():
                    self._put_in_order(node, now)
        out, first = [], set()
        for r in self.db.execute("SELECT seq, node_id, settings, expires, published_at FROM node_commands "
                                 "WHERE state='pending' ORDER BY seq").fetchall():
            settings, oldest = json.loads(r[2]), r[1] not in first
            first.add(r[1])
            # only a node that has reported choices can read `was`; an older one refuses what it does not know
            if "was" in settings and not self._knows_choices(r[1]):
                del settings["was"]
            if not oldest and not only_switches_off(settings):
                continue
            # seconds_since: infinite when core's clock stepped back past the publish, so it is sent again at once
            if seconds_since(now, None if r[4] is None else parse_ts(r[4])) >= every_s:
                out.append({"seq": r[0], "node_id": r[1], "settings": settings, "sent": r[4] is not None,
                            "expires": min(r[3], self._ends(now))})
        return out

    def _knows_choices(self, node: str) -> bool:
        return self.db.execute("SELECT 1 FROM settings WHERE key=?", (CHOICES_KEY + node,)).fetchone() is not None

    @staticmethod
    def _ends(now: datetime) -> str:
        return sort_key(format_ts(now + timedelta(seconds=COMMAND_TTL_S)))

    def mark_published(self, node: str, seq: int, now: datetime) -> None:
        with self.db:
            self.db.execute("UPDATE node_commands SET published_at=?, expires=CASE WHEN published_at IS NULL AND "
                            "expires>? THEN ? ELSE expires END WHERE node_id=? AND seq=? AND state='pending'",
                            (format_ts(now), self._ends(now), self._ends(now), node, seq))

    def fail_command(self, node: str, seq: int, reason: str, now: datetime) -> None:
        self._close_command(node, seq, "rejected", reason, now)

    def _command_result(self, d: dict, now: datetime) -> None:
        meta = d["metadata"]
        node, seq = d["node_id"], int(meta["seq"])
        with self.db:
            self.storage.begin_write("commands")
            self.storage.begin_write("audit")
            # the node's word is final, even if core gave up waiting a moment before it arrived
            self._close_command(node, seq, meta["result"], meta.get("reason"), now, late_ok=True, in_txn=True)
            if meta["result"] == "applied":  # then what follows it under a new number is done as well
                for copy, raw in self.db.execute("SELECT seq, settings FROM node_commands WHERE node_id=? "
                                                 "AND state='pending' AND seq>?", (node, seq)).fetchall():
                    if seq in json.loads(raw).get("was", []):
                        self._close_command(node, copy, "expired", REPLACED, now, in_txn=True)

    def _close_command(self, node: str, seq: int, state: str, reason: str | None, now: datetime, *,
                       late_ok: bool = False, in_txn: bool = False) -> None:
        """`in_txn`: the caller has a write transaction open (begun with `begin_write`) and commits it."""
        def close() -> None:
            # "applied" also corrects a refusal that was core's own guess: a node gives one answer to a command
            late = ("expired", "rejected" if state == "applied" else "pending") if late_ok else ()
            changed = self.db.execute(
                "UPDATE node_commands SET state=?, reason=? WHERE node_id=? AND seq=? AND state IN "
                f"('pending'{', ?' * len(late)})", (state, reason, node, seq, *late)).rowcount
            if changed:
                self._audit_row(now, "node.command.result", {"node": redact(node)[:64], "seq": seq,
                                                            "result": state, "reason": reason})
        if in_txn:
            close()
            return
        with self.db:
            self.storage.begin_write("audit")
            close()

    def _erase_presence(self, d: dict) -> int:
        """Consent withdrawn: delete that person's presence history up to the notice, and remember
        the time so that late copies of older events are refused."""
        node, ref, ts = d["node_id"], d["metadata"]["enrollment_ref"], sort_key(d["timestamp"])
        self.db.execute("INSERT INTO presence_withdrawals VALUES (?,?,?) ON CONFLICT(node_id, ref) "
                        f"DO UPDATE SET ts={self.storage.greatest}(presence_withdrawals.ts, excluded.ts)",
                        (node, ref, ts))
        return self.db.execute(
            "DELETE FROM events WHERE node_id=? AND event_type='presence.enrolled_device' AND event_id!=? "
            f"AND ts<=? AND {self.storage.jtext('body', 'metadata.enrollment_ref')}=?",
            (node, d["event_id"], ts, ref)).rowcount

    def _defer(self, now: datetime, node: str, reason: str, **detail: Any) -> str:
        if len(self._deferred_noted) > 1000:
            self._deferred_noted.clear()
        last = self._deferred_noted.get((node, reason))
        every = FUTURE_NOTE if reason == "future_timestamp" else timedelta(hours=1)
        if last is None or not timedelta(0) <= now - last < every:  # not once per retry
            self._deferred_noted[node, reason] = now
            if reason == "future_timestamp":
                # the newest stored event: a later one from this node means its clock is right again (needs attention)
                detail["after_row"] = self.db.execute("SELECT COALESCE(MAX(rowid), 0) FROM events").fetchone()[0]
            self.audit(now, f"defer.{reason}", {"node": redact(node)[:64], **detail})
        self.counters["deferred"] += 1
        return "deferred"

    def _reject(self, now: datetime, reason: str, detail: dict, event_id: Any = None) -> str:
        self.audit(now, f"reject.{reason}", {"event_id": _event_ref(event_id), **detail})
        self.counters["rejected"] += 1
        return "rejected"

    def _refuse(self, now: datetime, d: dict, reason: str, kind: str) -> str:
        """The record names whose event it was and the UTC day of its stamp: that day the sensor's counts are not known
        (ADR-0029). Once for each sensor, reason, type and day while core runs, and only for a sensor that core has
        events of: a name that the sender made up is not kept."""
        node, sensor = d["node_id"], d["sensor_id"]
        day = parse_ts(d["timestamp"]).date().isoformat()
        key = (node, sensor, reason, kind, day)
        if key in self._refused_noted or not self.db.execute(
                "SELECT 1 FROM events WHERE node_id=? AND sensor_id=? LIMIT 1", (node, sensor)).fetchone():
            return self._reject(now, reason, {"event_type": kind}, d["event_id"])
        whose = dict(zip(("node", "sensor"), _named(node, sensor), strict=True), day=day)
        result = self._reject(now, reason, {"event_type": kind, **whose}, d["event_id"])
        if len(self._refused_noted) > 1000:
            self._refused_noted.clear()
        self._refused_noted.add(key)  # only now: if the record could not be written, the event is sent again
        return result

    def replay(self, lines: Iterable[str], now: datetime) -> dict[str, int]:
        """Replay JSONL events through the normal ingest path (idempotent)."""
        before = dict(self.counters)
        for line in lines:
            if line.strip():
                self.ingest(line, now)
        return {k: self.counters[k] - before[k] for k in self.counters}

    # -- audit -------------------------------------------------------------
    def audit(self, now: datetime, kind: str, detail: dict, *more: tuple[str, dict]) -> None:
        """`more`: further records (kind, detail), of the same change: all of them are written, or none."""
        with self.db:  # one writer at a time, so two processes cannot chain from the same predecessor
            self.storage.begin_write("audit")
            for each in ((kind, detail), *more):
                self._audit_row(now, *each)

    def _audit_row(self, now: datetime, kind: str, detail: dict) -> None:
        """Insert one audit record into the transaction the caller has open (and has begun with `begin_write`).
        A change that must not exist without its record writes it with this, before the one commit."""
        at, body = format_ts(now), json.dumps(detail, sort_keys=True)
        row = self.db.execute("SELECT hash FROM audit ORDER BY id DESC LIMIT 1").fetchone()
        prev = row[0] if row else self._audit_anchor()
        digest = hashlib.sha256("\0".join([prev, at, kind, body]).encode()).hexdigest()
        self.db.execute("INSERT INTO audit(at, kind, detail, hash) VALUES (?,?,?,?)", (at, kind, body, digest))

    def _audit_anchor(self) -> str:
        """Hash of the newest pruned record: where the remaining chain starts."""
        row = self.db.execute("SELECT value FROM settings WHERE key='audit_anchor'").fetchone()
        return row[0] if row else ""

    def audit_from(self) -> datetime | None:
        """From when on no audit record was pruned, or None if none ever was."""
        anchor = self._audit_anchor()
        if not anchor:
            return None
        row = self.db.execute("SELECT value FROM settings WHERE key='audit_from'").fetchone()
        if row and row[0].startswith(f"{anchor} "):
            return parse_ts(row[0].split(" ")[1])
        # an older version pruned last, and did not say up to when: trust only what follows the oldest record left
        return parse_ts(self.db.execute("SELECT at FROM audit ORDER BY id LIMIT 1").fetchone()[0])

    def _expired_audit(self, days: int, now: datetime) -> tuple[int, tuple[int, str] | None]:
        """The records a prune with this many days would remove: how many, and the id and hash of the last one. Used
        by the prune and by its preview (`expired_audit_count`)."""
        cutoff = sort_key(format_ts(now - timedelta(days=days)))
        count, last = 0, None
        for row_id, at, digest in self.db.execute("SELECT id, at, hash FROM audit ORDER BY id"):
            if sort_key(at) >= cutoff:
                break
            count, last = count + 1, (row_id, digest)
        return count, last

    def expired_audit_count(self, days: int, now: datetime) -> int:
        """How many audit records a sweep run now with this many days would remove. Changes nothing."""
        return self._expired_audit(days, now)[0]

    def _prune_audit(self, now: datetime) -> int:
        """Delete the oldest run of expired audit records, keeping the chain verifiable."""
        days = self.retention.days["audit"]
        cutoff, (_, last) = now - timedelta(days=days), self._expired_audit(days, now)
        if last is None:
            return 0
        with self.db:
            removed = self.db.execute("DELETE FROM audit WHERE id<=?", (last[0],)).rowcount
            self.db.execute(self.storage.upsert_setting_sql, ("audit_anchor", last[1]))
            self.db.execute(self.storage.upsert_setting_sql, ("audit_from", f"{last[1]} {format_ts(cutoff)}"))
        self.audit(now, "audit.pruned", {"removed": removed})
        return removed

    def verify_audit(self) -> bool:
        """False if any record was edited or removed from the middle. Does not detect truncation of the
        tail; export the latest hash off-box for that."""
        for _ in range(3):  # a prune between reading the anchor and the rows looks like damage: look again
            anchor = prev = self._audit_anchor()
            ok = True
            for at, kind, body, digest in self.db.execute("SELECT at, kind, detail, hash FROM audit ORDER BY id"):
                if hashlib.sha256("\0".join([prev, at, kind, body]).encode()).hexdigest() != digest:
                    ok = False
                    break
                prev = digest
            if ok or self._audit_anchor() == anchor:
                return ok
        return False

    def audit_log(self, limit: int | None = None) -> list[tuple[str, str, dict]]:
        q, args = "SELECT at, kind, detail FROM audit ORDER BY id", ()
        if limit:
            q, args = "SELECT at, kind, detail FROM audit ORDER BY id DESC LIMIT ?", (limit,)
        rows = self.db.execute(q, args).fetchall()
        return [(a, k, json.loads(d)) for a, k, d in (rows[::-1] if limit else rows)]

    def audit_page(self, limit: int, *, before: int | None = None, prefixes: tuple[str, ...] = ()
                   ) -> tuple[list[tuple[str, str, dict]], int | None]:
        """(records, newest first, `before` for the older ones or None if there are none). `prefixes`: only records
        whose kind begins with one of these, counted before the limit."""
        q, args = "SELECT id, at, kind, detail FROM audit WHERE 1=1", []
        if before is not None:
            q, args = f"{q} AND id<?", [before]
        if prefixes:
            q += f" AND ({' OR '.join('substr(kind, 1, ?)=?' for _ in prefixes)})"
            args += [x for p in prefixes for x in (len(p), p)]
        rows = self.db.execute(f"{q} ORDER BY id DESC LIMIT ?", (*args, limit + 1)).fetchall()
        page = [(at, kind, json.loads(d)) for _, at, kind, d in rows[:limit]]
        return page, rows[limit - 1][0] if rows[limit:] else None

    # -- queries -----------------------------------------------------------
    def events(self, event_type: str | None = None, since: str | None = None,
               include_synthetic: bool = True, *, until: str | None = None, prefix: str | None = None,
               limit: int | None = None, exclude: tuple[str, ...] = (),
               synthetic: bool | None = None, zones: Zones | None = None) -> list[dict[str, Any]]:
        """Oldest first. With `limit`, the most recent `limit` matches. `exclude`: event type prefixes to leave
        out, before the limit is applied. `synthetic`: True for simulated events only, False for real ones only,
        None for both (`include_synthetic=False` is the same as False). `zones`: see `_in_zones`, also before the
        limit."""
        q, args = "SELECT body FROM events WHERE 1=1", []
        if event_type:
            q += " AND event_type=?"
            args.append(event_type)
        if prefix:
            q += " AND substr(event_type, 1, ?)=?"
            args += [len(prefix), prefix]
            after = ord(prefix[-1]) + 1
            # the same rows, as a range the type index can serve: not a scan of the whole window. The last
            # code point, and the one before the surrogates, have no successor to bound it with
            if not limit and after <= sys.maxunicode and after != 0xD800:
                q += " AND event_type>=? AND event_type<?"
                args += [prefix, prefix[:-1] + chr(after)]
        if since:
            q += " AND ts>=?"
            args.append(sort_key(since))
        if until:
            q += " AND ts<?"
            args.append(sort_key(until))
        if not include_synthetic:
            synthetic = False
        if synthetic is not None:
            q += f" AND synthetic={int(synthetic)}"
        only, names = _without(exclude, zones)
        q, args = q + only, args + names
        if limit:
            q += " ORDER BY ts DESC, event_id DESC LIMIT ?"
            args.append(limit)
            return [json.loads(r[0]) for r in self.db.execute(q, args)][::-1]
        return [json.loads(r[0]) for r in self.db.execute(q + " ORDER BY ts, event_id", args)]

    def latest_sensor_adapters(self, synthetic: bool | None = None) -> dict[tuple[str, str], dict[str, Any]]:
        """The newest `sensor.adapter` event of each (node, sensor): what each sensor last said it is. The same as
        reading every such event oldest first and keeping the last of each pair (by time, then event id), but only
        the newest body of each pair is parsed."""
        rows = self.db.execute(
            "SELECT body FROM (SELECT body, ROW_NUMBER() OVER (PARTITION BY node_id, sensor_id "
            "ORDER BY ts DESC, event_id DESC) AS n FROM events "
            f"WHERE event_type='sensor.adapter'{_only(synthetic)}) AS latest WHERE n=1").fetchall()
        out = {}
        for (body,) in rows:
            e = json.loads(body)
            out[e["node_id"], e["sensor_id"]] = e
        return out

    def sensor_options(self) -> dict[tuple[str, str], list[dict[str, Any]]]:
        """What each (node, sensor) offers to be chosen (ADR-0031), as its node last said, by name. A node sends the
        whole list at once, together with the sensor's description if there is one. So a description that is newer
        than the list means that the node offers nothing any more: an older version runs there, or the options were
        taken away."""
        described = {key: e["timestamp"] for key, e in self.latest_sensor_adapters().items()}
        forgotten, out = self.forgotten_nodes(), {}
        for (body,) in self.db.execute(
                "SELECT e.body FROM events e JOIN (SELECT node_id, sensor_id, MAX(ts) AS ts FROM events "
                "WHERE event_type='sensor.option' GROUP BY node_id, sensor_id) latest ON e.node_id=latest.node_id "
                "AND e.sensor_id=latest.sensor_id AND e.ts=latest.ts WHERE e.event_type='sensor.option'").fetchall():
            e = json.loads(body)
            key = e["node_id"], e["sensor_id"]
            if key[0] not in forgotten and sort_key(described.get(key, "")) <= sort_key(e["timestamp"]):
                out.setdefault(key, []).append(conforming("sensor.option", e["metadata"]))
        return {key: sorted(listed, key=lambda o: o["option"] or "") for key, listed in sorted(out.items())}

    def health_reports(self, node: str, sensor: str, since: datetime, until: datetime, *,
                       synthetic: bool) -> list[Report]:
        """What `spans.replay` needs to tell the state of a sensor from `since` to `until`, in order of arrival: its
        reports back to one before the period that proves the clock (`spans.proofs`), on to one after it that does and
        is no fault, and every other one stamped or received between the earliest and the latest time of those; also
        what shows within `LIVE` after that time that the clock was ahead. If no report on one side proves it, all on
        that side; if some came live only by chance, those of some days. A simulated clock is not judged, so there any
        report will do. Call it within `snapshot`."""
        columns = (f"rowid, ts, {self.storage.jval('body', 'metadata.state')}, "
                   f"{self.storage.jval('body', 'metadata.started')}, received_at")
        mine = f"SELECT {columns} FROM events WHERE event_type='sensor.health' AND node_id=? AND sensor_id=? " \
               f"AND synthetic={int(synthetic)}"

        def read(where: str, *args: Any) -> list[tuple[int, Report]]:
            # one form of time in the store, so the quick reader will do: a year has 100,000 of them
            return [(row, Report(datetime.fromisoformat(ts), str(state), bool(started), datetime.fromisoformat(came)))
                    for row, ts, state, started, came in self.db.execute(f"{mine} AND {where}", (node, sensor, *args))]

        def nearest(where: str, at: datetime, fault_will_do: bool) -> Report | None:
            for limit in (100, sys.maxsize):  # nearly always the first one will do
                for _, r in read(f"{where} LIMIT {limit}", sort_key(format_ts(at))):
                    if (synthetic or abs(r.received - r.stamp) <= LIVE) and (fault_will_do or not r.fault):
                        return r
            return None

        def between(before: Report | None, after: Report | None) -> list[Report]:
            first = sort_key(format_ts(before.stamp)) if before else ""
            last = sort_key(format_ts(after.stamp)) if after else "~"
            rows = read("ts>=? AND ts<=?", first, last)
            times = [t for _, r in rows for t in (r.stamp, r.received)]
            if times:
                low, high = min(times) if before else FIRST, max(times) if after else LAST - LIVE
                came = "substr(received_at, 1, 19)"
                rows += [(row, r) for row, r in read(
                    f"(ts<? OR ts>?) AND (ts>=? AND ts<=? OR {came}>=? AND {came}<=?)", first, last,
                    *(sort_key(format_ts(t)) for t in (low, high)), *(format_ts(t)[:19] for t in (low, high + LIVE)))
                    if low <= r.stamp <= high or low <= r.received <= high
                    or high < r.received <= high + LIVE and r.stamp - r.received > LIVE]
            return [r for _, r in sorted(rows, key=lambda row: row[0])]

        step = timedelta(hours=1)
        while True:
            before, after = nearest("ts<=? ORDER BY ts DESC", since, True), nearest("ts>=? ORDER BY ts", until, False)
            reports = between(before, after)
            if synthetic:
                return reports
            arrived = sorted(reports, key=lambda r: r.received)
            sure = {None, *(r for r, proof in zip(arrived, proofs(arrived), strict=True) if proof)}
            if before in sure and after in sure or step > timedelta(days=2):
                return reports
            # it came live by chance: look further away, and each time twice as far. Not for ever: a clock that is wrong
            # for days is not made right by what it said a month ago, and the whole store would be read
            since, until = (since if before in sure else before.stamp - step,
                            until if after in sure else after.stamp + step)
            step *= 2

    def view_reports(self, node: str, sensor: str, since: datetime, until: datetime, *,
                     synthetic: bool) -> list[ViewReport]:
        """What a camera said of its view from `since` to `until`, for `spans.noted`."""
        out = []
        for ts, body in self.db.execute(
                "SELECT ts, body FROM events WHERE event_type='sensor.view' AND ts>=? AND ts<=? AND "
                f"node_id||''=? AND sensor_id||''=? AND synthetic={int(synthetic)} ORDER BY ts, event_id",
                (sort_key(format_ts(since)), sort_key(format_ts(until)), node, sensor)):
            says = conforming("sensor.view", json.loads(body)["metadata"])
            if says["view"]:  # the lab stores events of any shape
                lasted = timedelta(seconds=min(max(says["for_s"] or 0, 0), 1e6))
                out.append(ViewReport(parse_ts(ts), says["view"], lasted, says["learned"]))
        return out

    def starts(self, node: str, sensor: str, since: datetime, until: datetime, *, synthetic: bool) -> list[datetime]:
        """When this sensor said that it had just been started, in a time that is short: it reads each report."""
        return [parse_ts(ts) for ts, body in self.db.execute(
            "SELECT ts, body FROM events WHERE event_type='sensor.health' AND node_id=? AND sensor_id=? "
            f"AND synthetic={int(synthetic)} AND ts>=? AND ts<=?",
            (node, sensor, sort_key(format_ts(since)), sort_key(format_ts(until))))
            if conforming("sensor.health", json.loads(body)["metadata"])["started"]]

    def rain_observations(self, since: str, synthetic: bool | None = None) -> list[dict[str, Any]]:
        """Only the rain flag of each weather observation, shaped like the event so `weather_effect`
        reads it unchanged. Skips parsing the rest of every observation."""
        flag = self.storage.rain_flag()
        rows = self.db.execute(
            f"SELECT {self.storage.jval('body', 'timestamp')}, {flag} FROM events "
            f"WHERE event_type='weather.observation' AND ts>=? AND {flag} IS NOT NULL{_only(synthetic)} "
            "ORDER BY ts, event_id",
            (sort_key(since),))
        return [{"event_type": "weather.observation", "timestamp": t, "metadata": {"raining": bool(r)}}
                for t, r in rows]

    def rain_by_bucket(self, since: str) -> list[tuple[str, int, int]] | None:
        """(bucket start, observations, raining) from `since` on, oldest first. Whole buckets come from
        the rollup; if `since` falls inside one, that part is counted from the events, so the answer is
        exact. None while the rollup has not been backfilled: read the observations instead."""
        if not self._rollups_filled():
            return None
        start = sort_key(since)
        floor = parse_ts(start).replace(second=0, microsecond=0)
        floor -= timedelta(minutes=floor.minute % BUCKET_MIN)
        first, whole = sort_key(format_ts(floor)), start
        if start != first:
            whole = sort_key(format_ts(floor + timedelta(minutes=BUCKET_MIN)))
        if self.storage.name != "sqlite":
            return [tuple(r) for r in self.db.execute(self.storage.rain_by_bucket_sql, (first, start, whole, whole))]
        return self.db.execute(  # one statement, so that both parts see the same data
            f"SELECT * FROM (SELECT ? AS bucket, COUNT(*) AS n, SUM({_rain('')} NOT IN (0, '')) FROM events "
            f"WHERE event_type='weather.observation' AND ts>=? AND ts<? AND {_rain('')} IS NOT NULL) WHERE n>0 "
            "UNION ALL SELECT bucket, observations, raining FROM rollup_weather WHERE bucket>=? ORDER BY 1",
            (first, start, whole, whole)).fetchall()

    def _sensors(self) -> list[tuple[str, str]]:
        """Every (node, sensor) pair in the events, in that order, found by hopping along `ix_events_sensor`
        instead of grouping a scan of every event."""
        pairs = []
        (node,) = self.db.execute("SELECT MIN(node_id) FROM events").fetchone()
        while node is not None:
            (sid,) = self.db.execute("SELECT MIN(sensor_id) FROM events WHERE node_id=?", (node,)).fetchone()
            while sid is not None:
                pairs.append((node, sid))
                (sid,) = self.db.execute("SELECT MIN(sensor_id) FROM events WHERE node_id=? AND sensor_id>?",
                                         (node, sid)).fetchone()
            (node,) = self.db.execute("SELECT MIN(node_id) FROM events WHERE node_id>?", (node,)).fetchone()
        return pairs

    def sensor_status(self, now: datetime, stale_after: timedelta = timedelta(minutes=15), *,
                      exclude: tuple[str, ...] = (), zones: Zones | None = None) -> dict:
        """Last-seen and latest reported state per sensor. Silence is not the same as no activity. `exclude`, `zones`:
        as for `events`, so that "last seen" is not the time of an event that a viewer is not told of."""
        only, hide = _without(exclude, zones)
        own = None
        if isinstance(zones, Places):  # then all of `exclude` is out already
            (only, hide), own = _with_health(zones), {place[:2] for place in zones}
        # descriptions are sent by the supervisor even when a sensor is dead, so they prove nothing
        lasts = {}
        forgotten = self.forgotten_nodes()
        for node, sid in self._sensors():
            if node in forgotten or own is not None and (node, sid) not in own:
                continue
            (last,) = self.db.execute(
                "SELECT MAX(ts) FROM events WHERE node_id=? AND sensor_id=? AND stage!='audit' "
                f"AND {NO_READING}{only}",
                (node, sid, *hide)).fetchone()
            if last is not None:  # else only descriptions or supervisor reports: not a sensor
                lasts[(node, sid)] = last
        names = Counter(sid for _, sid in lasts)  # only real sensors can share a name
        out = {}
        for (node, sid), last in lasts.items():
            # stale is about when core last HEARD the sensor (receipt clock), not the node's own timestamp, which a
            # node with a wrong clock gets wrong either way
            (heard,) = self.db.execute(
                "SELECT received_at FROM events WHERE node_id=? AND sensor_id=? AND stage!='audit' "
                f"AND {NO_READING}{only} "
                "ORDER BY rowid DESC LIMIT 1", (node, sid, *hide)).fetchone()
            row = self.db.execute(
                "SELECT body FROM events WHERE node_id=? AND sensor_id=? AND event_type='sensor.health' "
                "ORDER BY ts DESC LIMIT 1", (node, sid)).fetchone()
            health = json.loads(row[0])["metadata"] if row else {}
            # whether the latest thing this sensor said was simulated (a sensor switched from a simulated adapter
            # to a real one keeps its id, so the newest event decides)
            newest = self.db.execute("SELECT synthetic FROM events WHERE node_id=? AND sensor_id=? AND ts=? "
                                     f"AND stage!='audit'{only} ORDER BY synthetic LIMIT 1",
                                     (node, sid, last, *hide)).fetchone()
            state = health.get("state", "ok")
            # one node cannot shadow another's sensor by reusing its name
            key = sid if names[sid] == 1 else f"{node}/{sid}"
            out[key] = {"node_id": node, "last_seen": last, "reported_state": state,
                        "poll_ms": health.get("poll_ms"),
                        "synthetic": bool(newest[0]) if newest else False,
                        "stale": now - parse_ts(heard) > stale_after}
        return out

    def left_off(self) -> set[tuple[str, str]]:
        """The (node, sensor) that a node switched off because it could not read its state (ADR-0031), and that nobody
        has switched since."""
        out = set()
        for node, sensor in self._sensors():
            row = self.db.execute("SELECT body FROM events WHERE event_type='sensor.health' AND node_id=? AND "
                                  "sensor_id=? ORDER BY rowid DESC LIMIT 1", (node, sensor)).fetchone()
            says = json.loads(row[0])["metadata"] if row else {}
            if (says.get("state"), says.get("error")) == ("disabled", STATE_UNREADABLE):
                out.add((node, sensor))
        return out

    def _software_said(self, node: str) -> dict[str, Any] | None:
        """The node's current `node.software`. None if a later run of the node reported about itself without one: it
        says its versions at each start, so it is installed without --remote-updates now, or with an older version."""
        event = self._current_report(node, "node.software")
        status = self._current_report(node)
        if not event or not status:
            return event
        boot, running = (e.get("metadata", {}).get("boot") for e in (event, status))
        if running is None or boot == running:
            return event
        first = self.db.execute("SELECT rowid FROM events WHERE node_id=? AND event_id=?", (node, event["event_id"]))
        then = self.db.execute("SELECT rowid FROM events WHERE node_id=? AND event_id=?", (node, status["event_id"]))
        return event if first.fetchone()[0] > then.fetchone()[0] else None

    def _current_report(self, node: str, kind: str = "node.status") -> dict[str, Any] | None:
        """The supervisor's current `node.status`, or another `kind` that carries `boot` and `seq` (another of the
        node's sensor ids, a plugin, must not speak for it). Goes by arrival, not timestamp, because the node's clock
        may step back. Deferred reports are retried and so arrive late: within the run of the latest arrival, its
        highest `seq` of the last 12 arrivals wins."""
        events = [json.loads(body) for (body,) in self.db.execute(
            f"SELECT body FROM events WHERE node_id=? AND sensor_id=? AND event_type='{kind}' "
            "ORDER BY rowid DESC LIMIT 12", (node, f"{node}-supervisor"))]
        if not events:
            return None
        order = [conforming(kind, e.get("metadata", {})) for e in events]
        boot = order[0]["boot"]
        same_run = [i for i, m in enumerate(order) if boot is not None and m["boot"] == boot and m["seq"] is not None]
        if order[0]["seq"] is None or not same_run:  # an older edge: arrival is all there is
            return events[0]
        return events[max(same_run, key=lambda i: order[i]["seq"])]

    def node_software(self) -> list[dict[str, Any]]:
        """The versions of each node that has stored events, as its supervisor last said (ADR-0037). All None for a
        node that says nothing: an older one, or one that was not installed with --remote-updates. `waiting`: a switch
        was asked for and has no answer yet."""
        out, forgotten = [], self.forgotten_nodes()
        for (node,) in self.db.execute("SELECT DISTINCT node_id FROM events ORDER BY node_id").fetchall():
            if node not in forgotten:
                event = self._software_said(node)
                said = conforming("node.software", event.get("metadata", {}) if event else {})
                out.append({"node_id": node, "reported": event["timestamp"] if event else None,
                            **{k: v for k, v in said.items() if k not in ("boot", "seq")},
                            "waiting": self.pending_touches(node, {"release": {}})})
        return out

    def _heard(self, node: str, event: dict[str, Any]) -> datetime:
        """When core received this report (receipt clock). The report's own timestamp is the node's claim and is only
        shown; the receipt is what "has it reported lately" is judged by."""
        row = self.db.execute("SELECT received_at FROM events WHERE node_id=? AND event_id=?",
                              (node, event["event_id"])).fetchone()
        return parse_ts(row[0] if row else event["timestamp"])

    def node_status(self, now: datetime, stale_after: timedelta = timedelta(minutes=15), *,
                    arrived_by: datetime | None = None) -> list[dict[str, Any]]:
        """Every node seen in the stored events, with what its supervisor last reported about itself.
        All report fields are None for a node that never reported: unknown is not the same as off.
        `conflict`: two installs seem to use the node id, judged on arrival times against `arrived_by`
        (default `now`; a caller whose `now` is data time passes the wall clock)."""
        out = []
        forgotten = self.forgotten_nodes()
        for (node,) in self.db.execute("SELECT DISTINCT node_id FROM events ORDER BY node_id").fetchall():
            if node in forgotten:
                continue
            event = self._current_report(node)
            meta = event.get("metadata", {}) if event else {}
            out.append({"node_id": node, "reported": event["timestamp"] if event else None,
                        "stale": now - self._heard(node, event) > stale_after if event else None,
                        "conflict": self.node_conflict(node, arrived_by or now),
                        **conforming("node.status", meta)})
        return out

    def vehicles_present(self, now: datetime, max_age: timedelta = timedelta(days=7),
                         synthetic: bool | None = None, zones: Zones | None = None) -> int:
        """Entries with no matching exit. A failed camera's vehicles are unknown until it recovers;
        after a node restart earlier entries are dropped for good (their exits will never come), as
        are entries older than `max_age`. `zones`: see `_with_health`."""
        only, names = _with_health(zones)
        rows = self.db.execute(
            f"SELECT node_id, sensor_id, event_type, {self.storage.jval('body', 'metadata.track_id')},"
            f" {self.storage.jval('body', 'metadata.state')}, {self.storage.jval('body', 'metadata.started')} "
            "FROM events "
            f"WHERE ts>=?{_only(synthetic)} AND event_type IN "
            f"('vision.vehicle.entered','vision.vehicle.exited','sensor.health'){only} "
            # at one instant: health, then exits, then entries (a zone change is an exit plus an entry)
            "ORDER BY ts, CASE event_type WHEN 'sensor.health' THEN 0 WHEN 'vision.vehicle.exited' THEN 1 "
            "ELSE 2 END", (sort_key(format_ts(now - max_age)), *names))
        inside: dict[tuple[str, str], set[str]] = {}  # (node, camera) -> tracks present
        failed: set[tuple[str, str]] = set()
        forgotten = self.forgotten_nodes()
        for node, sensor, kind, track, state, started in rows:
            if node in forgotten:
                continue
            camera = (node, sensor)
            if kind == "vision.vehicle.entered":
                inside.setdefault(camera, set()).add(track)
            elif kind == "vision.vehicle.exited":
                inside.get(camera, set()).discard(track)
            elif started:
                inside.pop(camera, None)
            if state in ("failed", "disabled"):  # a brief fault ('degraded') changes nothing
                failed.add(camera)
            else:
                failed.discard(camera)
        return sum(len(tracks) for camera, tracks in inside.items() if camera not in failed)

    def sweep_readings(self, since: str) -> list[tuple[dict, str]]:
        """(event, when it arrived) of the `rf.sweep` readings that arrived from `since` on, in the order of arrival."""
        rows = self.db.execute("SELECT body, received_at FROM events WHERE substr(received_at, 1, 19)>=? "
                               "AND event_type='rf.sweep' ORDER BY received_at", (since[:19],)).fetchall()
        return [(json.loads(body), received) for body, received in rows]

    def synthetic_counts(self, since: str, prefix: str = "vision.", *, exclude: tuple[str, ...] = (),
                         zones: Zones | None = None) -> dict[str, int]:
        """How many stored events of a type prefix from `since` on are real and how many simulated. `exclude`, `zones`:
        as for `events`."""
        q, args = "SELECT synthetic, COUNT(*) FROM events WHERE ts>=?", [sort_key(since)]
        if prefix:  # a range on the type, which its index serves
            q += " AND event_type>=? AND event_type<?"
            args += [prefix, prefix[:-1] + chr(ord(prefix[-1]) + 1)]
        only, names = _without(exclude, zones)
        q, args = q + only, args + names
        rows = self.db.execute(q + " GROUP BY synthetic", args).fetchall()
        counts = {int(k): int(n) for k, n in rows}
        return {"real": counts.get(0, 0), "simulated": counts.get(1, 0)}

    def storage_stats(self) -> dict:
        # Count both sources in one pass over the covering index, in the same snapshot.
        totals, sources = {}, []
        for kind, total, simulated in self.db.execute(
                "SELECT event_type, COUNT(*), SUM(synthetic) FROM events GROUP BY event_type ORDER BY 1"):
            totals[kind] = total
            if total > simulated:
                sources.append((kind, False, total - simulated))
            if simulated:
                sources.append((kind, True, simulated))
        size, reusable = self.storage.size_bytes(), self.storage.reusable_bytes()
        return {"database_bytes": size, "used_bytes": size - (reusable or 0), "reusable_bytes": reusable,
                "free_disk_bytes": self.storage.free_bytes(),
                "events_by_type": totals, "events_by_source": sources,
                "audit_records": self.db.execute("SELECT COUNT(*) FROM audit").fetchone()[0]}

    def latest_ts(self) -> str | None:
        return self.db.execute("SELECT MAX(ts) FROM events").fetchone()[0]

    def close(self) -> None:
        self.storage.close()

    # -- retention and deletion --------------------------------------------
    def _truncate_wal(self) -> None:
        self.storage.scrub_journal()

    def _truncate_wal_after_delete(self) -> None:
        """SQLite refuses a checkpoint at once, without waiting, while another process runs one, as core's ingest does
        after every few hundred events. The deleted rows would then stay in the WAL: ask again, waiting for locks and
        readers no longer than SCRUB_WAIT_S in total (writing the pages back takes what the disk needs). If the WAL is
        still in use then, a thread goes on asking, so the rows do not have to stay until the next hourly sweep."""
        if self.storage.name != "sqlite":
            return self._truncate_wal()
        until = time.monotonic() + SCRUB_WAIT_S
        (before,) = self.db.execute("PRAGMA busy_timeout").fetchone()
        try:
            while (left := until - time.monotonic()) > 0:
                # a checkpoint waits for the whole busy timeout, so the last one must not start with all of it
                self.db.execute(f"PRAGMA busy_timeout={int(left * 1000) + 1}")
                if not self.db.execute("PRAGMA wal_checkpoint(TRUNCATE)").fetchone()[0]:
                    return
                time.sleep(0.01)
        finally:
            self.db.execute(f"PRAGMA busy_timeout={before}")
        log.warning("the write-ahead log is in use: rows just deleted stay in it until a later truncation")
        path = self.db.execute("PRAGMA database_list").fetchone()[2]
        threading.Thread(target=_keep_truncating, args=(path,), name="wal-truncate", daemon=True).start()

    @staticmethod
    def _sweep_where(cat: str, days: int, now: datetime) -> tuple[str, tuple]:
        """The rows the sweep removes for one category: the one definition, used by the sweep and by its preview.
        Health and status reports age from when core received them: a node that boots with no clock stamps 1970,
        and the needs-attention list must not lose such a node to the sweep. So do the reports of a camera's zones, or a
        masked zone would come back to viewers with the report that said so gone (alertrules.py)."""
        when = now - timedelta(days=days)
        # Repeat retention in each branch so SQLite can seek both partial indexes.
        return ("((retention=? AND ts<? AND event_type NOT IN ('sensor.health', 'node.status') "
                "AND event_type NOT IN ('sensor.zones', 'sensor.lines', 'sensor.adapter')) OR "
                "(retention=? AND substr(received_at, 1, 19)<? AND event_type IN ('sensor.health', 'node.status')) OR "
                "(event_type IN ('sensor.zones', 'sensor.lines', 'sensor.adapter') AND retention=? "
                "AND substr(received_at, 1, 19)<?))",
                (cat, sort_key(format_ts(when)), *(cat, format_ts(when)[:19]) * 2))

    def retention_preview(self, days: dict[str, int], now: datetime) -> dict[str, int]:
        """How many events a sweep run now with these retention days would remove, per category. Changes nothing."""
        out = {}
        for cat, n in days.items():
            where, args = self._sweep_where(cat, n, now)
            out[cat] = self.db.execute(f"SELECT COUNT(*) FROM events WHERE {where}", args).fetchone()[0]
        return out

    @contextmanager
    def _delete_cache(self) -> Iterator[None]:
        """Wrap the transaction and the WAL truncation: changed pages stay cached until the commit, and freeing the
        cache between the two would leave deleted rows in the WAL for longer."""
        if self.storage.name != "sqlite":
            yield
            return
        (before,) = self.db.execute("PRAGMA cache_size").fetchone()
        self.db.execute(f"PRAGMA cache_size=-{DELETE_CACHE_KIB}")
        try:
            yield
        finally:
            self.db.execute(f"PRAGMA cache_size={before}")

    def _delete_matching(self, filters: list[tuple[str, tuple]]) -> int:
        """Delete the events that match one of `filters` (which must not overlap), in the transaction of the caller,
        which commits or rolls back everything here together: SQLite's DDL is transactional.

        On SQLite the rollup is corrected in one statement per filter, without the trigger: a trigger runs once for
        every deleted event of any type and makes SQLite collect the rows first. The trigger is only ever missing
        under the write lock, so no other connection can delete without it. PostgreSQL's lock would not keep ingest
        out, and dropping a trigger there blocks readers, so its trigger stays."""
        if self.storage.name != "sqlite":
            return sum(self.db.execute(f"DELETE FROM events WHERE {where}", args).rowcount for where, args in filters)
        self.storage.begin_write("audit")
        filters = [(where, args) for where, args in filters
                   if self.db.execute(f"SELECT 1 FROM events WHERE {where} LIMIT 1", args).fetchone()]
        if not filters:  # the usual hourly sweep: leave the schema alone
            return 0
        removed = 0
        self.db.execute("DROP TRIGGER IF EXISTS rollup_weather_remove")  # never executescript: it commits
        for where, args in filters:
            self.db.execute(_rollup_subtract(where), args)
            removed += self.db.execute(f"DELETE FROM events WHERE {where}", args).rowcount
        self.db.execute("DELETE FROM rollup_weather WHERE observations <= 0")
        self.db.execute(ROLLUP_REMOVE)
        return removed

    def apply_retention(self, now: datetime) -> int:
        policy = self.retention.days
        filters = [self._sweep_where(cat, days, now) for cat, days in policy.items()]
        with self._delete_cache():
            with self.db:
                removed = 0
                self.storage.begin_write("audit")
                # SQLite can clear whole b-trees with secure_delete enabled. Prove there is no
                # survivor under the same writer lock, including rows with unknown categories.
                # PostgreSQL's advisory lock would not exclude ingest, so always filter there.
                with self._noting_gone(filters):
                    if self.storage.name == "sqlite" and policy.keys() == DEFAULT_RETENTION.keys():
                        predicate = " OR ".join(where for where, _ in filters)
                        params = tuple(value for _, args in filters for value in args)
                        survivor = self.db.execute(f"SELECT 1 FROM events WHERE NOT ({predicate}) LIMIT 1",
                                                   params).fetchone()
                        if not survivor and self.db.execute("SELECT 1 FROM events LIMIT 1").fetchone():
                            # DDL is transactional here. Never use executescript (implicit commit).
                            self.db.execute("DROP TRIGGER rollup_weather_remove")
                            removed = self.db.execute("DELETE FROM events").rowcount
                            self.db.execute("DELETE FROM rollup_weather")
                            self.db.execute(ROLLUP_REMOVE)
                            filters = []
                    removed += self._delete_matching(filters)
                # a late copy of a withdrawn device's events would be swept by its own retention, so the notice
                # can go too
                self.db.execute("DELETE FROM presence_withdrawals WHERE ts<?", (sort_key(format_ts(
                    now - timedelta(days=policy["short"] + 1))),))
                self.db.execute("DELETE FROM node_commands WHERE state!='pending' AND issued<?", (sort_key(format_ts(
                    now - timedelta(days=policy["standard"]))),))
                self.db.execute("DELETE FROM node_command_meta WHERE NOT EXISTS (SELECT 1 FROM node_commands c "
                                "WHERE c.node_id=node_command_meta.node_id AND c.seq=node_command_meta.seq)")
            if removed:
                self.audit(now, "retention.sweep", {"removed": removed})
            self._prune_audit(now)
            self._truncate_wal_after_delete()
        workfiles.clear(workfiles.parent_of(self.db_path))  # copies of what may just have been deleted
        return removed

    def delete_events(self, now: datetime, actor: str, *, since: str, until: str,
                      prefix: str = "", simulated_only: bool = False) -> int:
        """`simulated_only`: real events of the range are kept, and so are the notices of withdrawn devices."""
        from . import countcheck  # it is built on this module
        where = "ts>=? AND ts<?" + (" AND synthetic=1" if simulated_only else "")
        args = [sort_key(since), sort_key(until)]
        # the record does not repeat a prefix, so it says if no health or status report can be among what was deleted:
        # else the alert history could not tell a silence from a deletion (`problems.py`)
        # `health`: the same for health reports alone, which are all that a viewer's history is made from
        out_of_reach = {} if any(t.startswith(prefix) for t in ("sensor.health", "node.status")) else {"reports": False}
        if not out_of_reach and not "sensor.health".startswith(prefix):
            out_of_reach = {"health": False}
        # and which of the known types begin with it, so that the counts of the others stay known (`coverage.py`)
        reached = sorted(t for t in {*EVENT_TYPES, *RETENTION_CAP} if t.startswith(prefix))
        if prefix:
            where += " AND substr(event_type,1,?)=?"
            args.extend((len(prefix), prefix))
            if prefix.isascii() and prefix.isprintable():
                # Give the type index a literal range, even for prefixes containing % or _.
                where += " AND event_type>=? AND event_type<?"
                args.extend((prefix, prefix[:-1] + chr(ord(prefix[-1]) + 1)))
        with self._delete_cache():
            with self.db:
                self.storage.begin_write("audit")
                if simulated_only and "reports" not in out_of_reach:  # real reports are kept: was there any other?
                    health, status = (self.db.execute(f"SELECT 1 FROM events WHERE {where} AND event_type=? LIMIT 1",
                                                      (*args, t)).fetchone() for t in ("sensor.health", "node.status"))
                    if not health:
                        out_of_reach = {"health": False} if status else {"reports": False}
                with self._noting_gone([(where, tuple(args))]):
                    removed = self._delete_matching([(where, tuple(args))])
                if "presence.enrolled_device".startswith(prefix) and not simulated_only:
                    self.db.execute("DELETE FROM presence_withdrawals WHERE ts>=? AND ts<?",
                                    (sort_key(since), sort_key(until)))
                countcheck.drop(self, since=since, until=until, prefix=prefix, simulated_only=simulated_only)
                self._audit_row(now, "data.deleted", {"by": actor, "since": since, "until": until,
                                                      "prefix": prefix if prefix in EVENT_TYPES else bool(prefix),
                                                      "removed": removed, **out_of_reach,
                                                      **({"types": reached} if reached and prefix and
                                                         prefix not in EVENT_TYPES else {}),
                                                      **({"simulated_only": True} if simulated_only else {})})
            self._truncate_wal_after_delete()
        workfiles.clear(workfiles.parent_of(self.db_path))
        return removed
