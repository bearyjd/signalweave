"""The "needs attention" list: what is wrong, derived from data core already stores.

Nothing here is a new event. A detector reads the latest sensor health, the supervisor's `node.status`, settings
commands and a few audit records, and names each problem with a cause from the closed list
`signalweave_events.privacy.ATTENTION_CAUSES`. The text an operator reads is one fixed sentence and one fix step per
cause (TEXT below); no error string, exception message or anything else a node wrote reaches the output.

A problem is raised only after it has lasted `raise_after_s[cause]`, and cleared only after it has been gone for
`clear_after_s`, so a flapping sensor is one issue. Flap rule (sensor health): reports that are bad (failed or
degraded) form one episode while the ok stretches between them are shorter than `flap_gap_s`; the issue is raised once
the bad time inside the episode adds up to `raise_after_s`, so a sensor that is bad 240 s in every 300 s is raised, one
short blip is not. A node that has been seen stays offline until it reports again, and a sensor that is
on the list stays there until it reports ok again: silence beyond `sensor_window_days` (which only decides which
sensors are looked at when none is listed yet and whose last report was not bad; a sensor removed for good is
ignored by an admin), or pruned
`node.status` or events, does not make it healthy. Raised issues are rows of
`attention_issues`, which is what makes an issue id stable across polls and restarts. While a node is offline one
`node_offline` item stands for everything else on that node; once it reports again the item is hidden at once and does
not suppress or count anything. Ignoring an issue (admin) is stored too, and ends when its time is up or its cause
clears.

MAINTENANCE is not ignore. An admin marks a node, or one sensor of it, as "in maintenance" for 15 minutes to 24 hours
(default 4 hours; `MAINTENANCE_MINUTES`) because it is being taken offline on purpose. Ignore is about one raised issue
that stands and is acknowledged; maintenance is about a target, whatever it raises, and it ends by itself at a time that
is stored. While it lasts the panel lists the target as "In maintenance until <time>" (fixed text) and leaves out what
the target raises (counted in `held`), for the causes in `MAINTAINABLE` (not `node_conflict`, `clock_suspect`,
`server_clock`, `ingest_silent`: a second install, a wrong clock and a server-wide cause are not made by taking a node
down). The state machine is not told: issues are raised, held and cleared exactly as without it, so when the time ends
(or the admin ends it) what still stands is shown at once, with its true `first_seen`, and nothing was cleared by it.
A node in maintenance is left out of the grouping of rule 5 (its silence is not evidence about the server) and out of
the "checking" count (rule 3); both are read when the list runs. Privacy drops are not on this list at all.

Time bases (the one rule for this module; every comparison below follows it):

* ORDER is the order of arrival at core (`rowid`), never an event timestamp. A node's clock may step either way, so a
  report stamped earlier can be the newer one. "Latest report", "newest run", "which report is current" all mean the
  last to arrive.
* DURATIONS are measured on core's receipt clock: `events.received_at` (the `now` core was given when it stored the
  event), `audit.at`, and the list's own stored times (`first_seen`, `clear_since`, ignore expiry), all against the
  list's `now`, which is `reference()`: the same clock. Never a node's event timestamp, never a difference between
  two nodes' timestamps, and never the wall clock directly. Every elapsed time is `_age`, the one function (see its
  docstring and the table below): a time that is ahead of `now` is never silently "zero seconds ago".
* Core's own gaps. The receipt clock cannot tell a node that went quiet from core not having been looking (a restart
  after downtime, a suspend, a clock set forward or back by `core_gap_s` or more, receipts that are ahead of `now`).
  Each evaluation stores the time it ran; when the next one finds that more than `core_gap_s` away, or finds new
  receipts ahead of `now`, the list notes `resume` (that time) and the last arrival so far. A gap may delay RAISING a
  silence item (silence of a node or a sensor is counted from `resume` for everything that arrived before the gap, so
  a gap invents no `node_offline` or `no_data`, and one stale bad report is not raised the moment core is back:
  `_seen`); it never ends, holds or hides one (rules 1 to 3 below). Durations the list stored (`first_seen`,
  `clear_since`, an ignore's expiry, `resume`) are rebased by `_observe` when core's own clock steps (rule 4).

EVERY TIME THE LIST KEEPS OR READS (time fact -> base -> rebased where). Two rules cover the table: a time lives in
exactly one of two places, and only `_rebase` moves a stored time; only `_age` turns a time into an age.

  time fact                               base                   rebased / read where
  first_seen, clear_since (issues)        list `now`, stored     `_rebase`: back step: both; forward gap: clear_since
  attention_ignored.at, .expires          list `now`, stored     `_rebase` (back step); expiry read in `_plan`
  attention_maintenance.at, .expires      list `now`, stored     `_rebase` (back step); expiry read by `_maintained`
                                                                (a forward gap leaves it: its time is up)
  `resume` (end of the last gap)          list `now`, stored     `_rebase` (back step), returned to `_observe`
  `alive` (when the list last ran)        list `now`, stored     set to `now` each run: the step is measured against it
  `stamps`: audit.at of a deferral        core receipt clock     copied by `_import_stamps`, moved by `_rebase`; the
    record, node_commands.issued          of then                record's own column is NEVER read for an age (T1)
  events.received_at (arrivals)           core receipt clock     not moved: arrivals before a gap or a step of more than
                                                                `core_gap_s` count from `resume` (`_seen`); a smaller
                                                                step makes `_age` zero (the silence starts later by at
                                                                most the step); the grouping of rule 5 compares arrival
                                                                times only on one side of a gap
  Condition.since, window starts          derived from the above computed afresh each run from the rows above
  service.node_conflict receipts          core receipt clock     not moved (service.py): receipts ahead of `now` are
                                                                left out, so a conflict is raised again only once new
                                                                reports arrive after a step back; a raised one stands
                                                                (rule 2)
  audit stamps of attention.ignored etc.  wall clock             written only, never read
  attention_forgotten.at                  list `now`, stored     never read for an age here: a forgotten node returns
                                                                when it sends something. Not moved: the outage count
                                                                (`core.forgotten_since`, coverage.py) ends a
                                                                forgotten camera's outage there, capped at `now`, so a
                                                                step back cannot extend it and a step forward ends it
                                                                early by at most the step

A new time fact must be added to this table, to `_rebase` (or be derived from a row that is), and to
scripts/attention_mutants.py (a mutant that leaves it out), and tests/test_attention_fuzz.py (family 5) must move it.
A deferral record names the newest row (`after_row`) of its moment; if retention empties the events table, the row
numbers start again from 1 and such a record can stand one `clock_window_s` too long (bounded, not modelled).

RULES (the design; each is tested in tests/test_attention_resume.py and modelled in tests/test_attention_fuzz.py):

1. ABSENCE OF EVIDENCE IS NEVER EVIDENCE OF RECOVERY. Only a positive report (an ok health, a status heartbeat that is
   newer by arrival order, an accepted command) may start a clear hold or clear an item. Silence, a gap in core, a
   restart or a clock step may never raise-by-absence, clear, hold, suppress or hide an item that was derived from
   silence.
2. A silence item (`SILENCE`: node_offline, no_data, ingest_silent) and node_conflict remember a WITNESS when raised
   (`WITNESS_KEY`): the arrival number (`rowid`) of what the node or sensor last sent. It is "reported since" only when
   something with a higher number has arrived. `_plan` is the one place that moves an item towards clearing, and it
   skips any such item that has not reported since (`_reported`): no time, gap or step can reach the clear hold of
   one. A row without a witness (an older database) keeps the old rule.
3. After core resumes (rule 4's gap), the list is not "clear" about what it has not observed: `report()["checking"]`
   holds until every known node (and its sensors) has reported again (arrival number above the gap's) or a full
   `stale_after_s` has been observed since `resume`, whichever is first. It lists nothing by itself and hides
   nothing: items already raised stay, and `status` is `attention` if any is active, else `checking`, else `clear`.
4. A step of core's own clock is a step in stored times, not a duration: after a step back of more than a second every
   stored time is moved by the step, so that elapsed time is preserved (a hold started 5 minutes before a 50 minute
   step back keeps the 5 minutes it had, it does not wait out the step as well); after a forward gap of `core_gap_s`
   or more only the clear holds move forward, so that time core did not observe does not count towards clearing. A
   forward gap leaves `first_seen` and an ignore's expiry alone (the ignore's time is up, which is the visible
   direction).
5. Several nodes that go silent in the same short window (`together_s`; at least 2, and at least `together_fraction`
   of the nodes heard from in the last `recent_s`) are one server-side item, `ingest_silent`, with the broker and
   core as its one fix step; those nodes are "silent, probably because of this": hidden with a visible count under it,
   not each told to check their power. THE SAME SILENCE GIVES THE SAME ANSWER whether or not the list was running
   when it began: nodes whose last arrivals (their real receipt times, not `resume`) are within `together_s` of each
   other, from before a gap in core, and that have still said nothing a full window after it, are grouped the same way
   (arrivals are compared only with others on the same side of the gap; the item counts from the end of the gap).
   Why the server item and not a neutral sentence on each node: two or more nodes quiet at once and still quiet
   after core is back is more likely one cause upstream of them (broker, core, the network to the server) than several
   independent power losses, and a wrong "check each node's power" sends an operator on a round of sites, while the
   server item costs one look at the broker; the fix step is one, and it is the same as in a run without a gap. A
   node that reports after the gap is not silent and is no part of it. The item has the members as its witness: when
   one of them reports, it goes into its
   hold, which keeps the others hidden under it, and they show their own `node_offline` after it. Core's own ingest
   health is not an input: core stores no signal for a broker that is down (docs/DEPLOYMENT.md says so).

* An event timestamp is read nowhere in this module; it is a claim by the node. The one way a node's clock reaches the
  list is core deferring events stamped too far ahead (the `defer.future_timestamp` audit record): `clock_suspect`.

A node whose events core is deferring for a far-future clock is reporting, with a clock that is wrong, so its item is
`clock_suspect`, and it is not also labelled `node_offline` (the fix for that is a clock, not power): while that record
is recent (`clock_window_s`) the silence stays stored as `node_offline` but is merged into the `clock_suspect` item,
which then stands for the node's sensors with a count, as `node_offline` does. When the records stop (the node went
quiet for good), `node_offline` shows.

Judgement, not measurement: the default times and the backlog limit below are choices, not tuned values.
"""
from __future__ import annotations

import hashlib
import json
from dataclasses import dataclass, field
from datetime import datetime, timedelta
from typing import Any, NamedTuple

from signalweave_events import format_ts, parse_ts
from signalweave_events.privacy import ATTENTION_CAUSES, ATTENTION_SEVERITIES, STATE_UNREADABLE, conforming, redact
from signalweave_sdk import seconds_since

from . import cameras

DOC = "docs/DEPLOYMENT.md, section Needs attention"

# cause -> (severity, what is wrong, the one thing to do). Fixed text: it never includes a value from an event.
TEXT: dict[str, tuple[str, str, str]] = {
    "node_offline": ("error", "This node has stopped reporting.",
                     "Check that the node is powered and on the network, then that its edge service is running."),
    "node_conflict": ("error", "Two installs seem to be using this node name.",
                      "Give each install its own node id, as described in " + DOC + "."),
    "failed": ("error", "This sensor has failed and is not producing data.",
               "Restart the edge service on the node; if it fails again, see " + DOC + "."),
    "adapter_error": ("error", "This sensor's adapter reported an error.",
                      "Restart the edge service on the node; if it fails again, see " + DOC + "."),
    "device_missing": ("error", "The device this sensor needs cannot be found.",
                       "Check that the device is plugged in and shows up on the node, or that the file the sensor "
                       "reads exists, then restart the edge service."),
    "device_unreachable": ("error", "This sensor cannot reach its device or source.",
                           "Check the device's cable and power, or that its network address can be reached from the "
                           "node; if it stays this way, see " + DOC + "."),
    "permission_denied": ("error", "This sensor is not allowed to open its device.",
                          "Give the edge service's user access to the device, as described in " + DOC + "."),
    "picture_frozen": ("error", "This camera keeps sending the same picture.",
                       "Unplug the camera and plug it in again, or restart it if it is on the network; then restart "
                       "the edge service if it stays."),
    "state_unreadable": ("error", "The node could not read its saved settings, so it switched this sensor off.",
                         "In Admin, under Sensors and their adapters, press Enable to switch it on again, or Keep off "
                         "if it is to stay off. Then check its zones and what is chosen for it: they are lost too."),
    "degraded": ("warning", "This sensor is failing some of its readings.",
                 "Wait a few minutes; if it stays, check its device and cabling."),
    "no_data": ("warning", "This sensor has gone quiet.",
                "Check that its device is connected and the edge service on the node is running."),
    "clock_suspect": ("warning", "This node's clock seems to be wrong, so core is holding back its events.",
                      "Set the node's clock (enable time synchronisation) and restart the edge service."),
    "delivery_backlog": ("warning", "This node is holding events that it cannot deliver.",
                         "Check the network between the node and the server, and that the broker is running."),
    "push_refused": ("warning", "This node did not accept the last settings change.",
                     "Check that remote settings are on for the node, as described in " + DOC + "."),
    "server_clock": ("warning", "Several nodes' events are being held back as stamped in the future, so core's own "
                                "clock is probably the one that is wrong.",
                     "On the server, check the date and time (enable time synchronisation) and restart core; the "
                     "nodes' clocks are probably right."),
    "ingest_silent": ("error", "Several nodes stopped reporting at about the same time, so the cause is probably on "
                               "the server, not at each node.",
                      "On the server, check that the broker and core are running (podman ps; podman logs on each), and "
                      "restart what is not, as described in docs/DEPLOYMENT.md, section When a node does not report."),
}
assert set(TEXT) == ATTENTION_CAUSES and {v[0] for v in TEXT.values()} <= ATTENTION_SEVERITIES

# exception class names that a sensor.health event can carry (never a message), by what they mean
PERMISSION_ERRORS = frozenset({"PermissionError"})
MISSING_ERRORS = frozenset({"FileNotFoundError", "NotADirectoryError", "NoSuchDeviceError", "DeviceNotFoundError"})
# the link to the device or stream is down (a camera that cannot be opened, a gpsd that does not answer): a restart of
# the edge service does not fix an unplugged or unreachable device, so it is not an `adapter_error`
# (not a bare OSError: the edge sends only the class name, and that is also a full disk or an I/O error)
UNREACHABLE_ERRORS = frozenset({"ConnectionError", "TimeoutError", "ConnectionRefusedError",
                                "ConnectionResetError", "ConnectionAbortedError", "BrokenPipeError"})
FROZEN_ERRORS = frozenset({"PictureFrozen"})  # adapters/vision: the same picture again and again (ADR-0032)
# With one node there is no second one to compare: its silence may be the server's (the broker or core)
ONLY_NODE_FIX = ("Only one node reports, so the cause may be on the server: check that the broker and core are running "
                 "(podman ps; podman logs on each). If they are, check that the node is powered and on the network, "
                 "then that its edge service is running.")
# likewise a lone node's clock item: core's clock may be the one that is behind, and one node cannot tell the two apart
ONLY_NODE_CLOCK_FIX = (TEXT["clock_suspect"][2] + " Only one node reports, so if its clock is right, core's may be "
                       "behind: on the server, check the date and time (enable time synchronisation) and restart core.")
# severity order of the list
_ORDER = {"error": 0, "warning": 1}
IGNORE_HOURS = (1, 24, 168)
# maintenance: (shortest, longest, default) in minutes. The shortest is the silence that makes a node offline
# (`stale_after_s`, 15 minutes): a shorter one would end before the list could have said anything; the longest is a day,
# a stretch an operator can see through (a power cut, a move, a swap), a tenth of ignore's week and far inside the
# sensor window of 7 days; longer needs setting again, which is audited.
MAINTENANCE_MINUTES = (15, 1440, 240)
MAINTENANCE_TEXT = "In maintenance until "  # + the time, to the minute, UTC


def maintenance_text(until: datetime) -> str:
    return MAINTENANCE_TEXT + format_ts(until)[:16] + "Z."


# what taking a node down does not explain: never left off the list by maintenance
NOT_MAINTAINABLE = frozenset({"node_conflict", "clock_suspect", "server_clock", "ingest_silent"})
MAINTAINABLE = ATTENTION_CAUSES - NOT_MAINTAINABLE
EVALUATED_S = 60.0  # `current` trusts what an evaluation stored this recently (core runs one every 30 s)
_STEP_TOLERANCE_S = 1.0  # a stored time this far ahead of the list is not "now" any more (see `_age`)
STATE_KEY = "attention_alive"  # row of `settings`: when the list last ran, and the last gap (see "Core's own gaps")
STAMPS_KEY = "attention_stamps"  # row of `settings`: core's records and commands that the list reads a time from, as of
# when it first saw them ("audit:<id>", "cmd:<node>:<seq>" -> time): the list's own copy, which `_rebase` moves
WITNESS_KEY = "attention_witness"  # row of `settings`: issue id -> what had arrived when it was raised (rule 2)
SILENCE = frozenset({"node_offline", "no_data", "ingest_silent"})  # derived from silence: only a report ends them
NEEDS_REPORT = SILENCE | {"node_conflict"}  # (rule 2) the causes `_plan` never moves towards clearing by absence

CLOSED = "state!='pending' AND COALESCE(reason, '')!='replaced'"  # a replaced command was not the node's to answer
# The fix step of a push_refused item by the reason the command was refused (node.command reasons and core's own).
# A reason that is not here, or none (a command that ran out of time with remote settings off), gets TEXT's step.
PUSH_FIX: dict[str, str] = {
    "invalid_setting": "Send a change this node supports (check the sensor names and values), as described in "
                       + DOC + ".",
    "unsupported": "Send a change this node supports: that sensor cannot be changed remotely, as described in "
                   + DOC + ".",
    "expired": "Set the node's clock (enable time synchronisation), then send the change again.",
    "failed": "Read the edge service's log on the node once for the error, then send the change again.",
    "too_large": "Send the change in parts, one camera at a time, or with fewer points.",
    "no_key": "Give core the node's command key, as described in " + DOC + ", then send the change again.",
}


@dataclass(frozen=True)
class Thresholds:
    stale_after_s: float = 900.0  # silence that is "no data" or "node offline" (as sensor_status and node_status)
    clear_after_s: float = 600.0  # gone this long before an issue ends
    # lasting this long before it is raised; causes not listed are raised at once (they are already debounced:
    # a node is offline only after 15 minutes of silence, a sensor fails only after repeated failures)
    raise_after_s: dict[str, float] = field(default_factory=lambda: {
        "degraded": 300.0, "delivery_backlog": 300.0, "adapter_error": 60.0, "device_missing": 60.0,
        "device_unreachable": 60.0, "permission_denied": 60.0, "failed": 60.0,
        "picture_frozen": 60.0})
    backlog: int = 100  # events waiting in the node's spool
    sensor_window_days: int = 7  # a sensor with no health report for longer is gone, not broken
    clock_window_s: float = 900.0  # how long a deferred future timestamp counts (core notes one every 5 minutes)
    command_window_s: float = 86400.0  # how long a refused settings command counts
    flap_gap_s: float = 300.0  # an ok stretch shorter than this does not end a run of bad reports (flap rule)
    core_gap_s: float = 300.0  # evaluations this far apart (either way) are a gap in core, not silence of the nodes
    step_s: float = 1.0  # a step back of core's clock by more than this moves the stored times (rule 4)
    together_s: float = 300.0  # nodes that went silent within this of each other went silent together (rule 5)
    together_fraction: float = 0.5  # ... and are a server-side item when they are this share of the live nodes
    recent_s: float = 86400.0  # a node heard from within this counts as a live node for that share


@dataclass(frozen=True)
class Condition:
    node: str
    sensor: str  # "" for the node itself
    cause: str
    since: datetime
    bad_s: float | None = None  # bad time inside the episode, when that is not just now - since (flap rule)
    witness: dict | None = None  # for a cause in NEEDS_REPORT: what had arrived (see `_witness`)


def reference(core: Any, wall: datetime) -> datetime:
    """The time base of the list: wall-clock `wall`, unless a lab core's receipt clock runs over an hour ahead of it
    (simulated data stored with a simulated `now`), when it is the receipt time of the newest arrival. A production
    core is always on `wall`: a receipt ahead of it means core's clock was wrong and has been put right, and the list
    must not follow it (the gap rule handles that). It is never taken from a node's event timestamp, so one node's wrong
    clock cannot move it. Raising, expiring and ignoring all use this one base; it is the clock `events.received_at`
    is on."""
    if core.profile == "production":
        return wall
    row = core.db.execute("SELECT received_at FROM events ORDER BY rowid DESC LIMIT 1").fetchone()
    if row and parse_ts(row[0]) > wall + timedelta(hours=1):
        return parse_ts(row[0])
    return wall


def _age(now: datetime, then: datetime, stored: bool = False) -> float:
    """The ONE function that turns a time into an age (seconds from `then` to `now`, both on the receipt clock).

    A `then` that is ahead of `now` is a time from before a step back of core's clock that nothing moved. What that
    means depends on what kind of time it is, so it is never decided by a silent clamp at a call site:
    * `stored=False`: a receipt (`events.received_at`). The step is at most `core_gap_s` here (a larger one is a gap:
      `_seen` moves every earlier arrival to the end of it), so the age is zero: the node's silence counts from now,
      a delay of at most that step, never a silence that is invented.
    * `stored=True`: a time the list owns (first_seen, clear_since, ignores, resume, `stamps`): `_rebase` moves them
      with every step, so one that is still ahead is unknown, not fresh: it is infinitely old, evidence of nothing."""
    if stored and then > now + timedelta(seconds=_STEP_TOLERANCE_S):
        return float("inf")
    return seconds_since(now, min(then, now))


def issue_id(node: str, sensor: str, cause: str) -> str:
    """Stable: the same node, sensor and cause always give the same id."""
    return hashlib.sha256("\0".join((node, sensor, cause)).encode()).hexdigest()[:16]


def without_node_times(groups: list[dict[str, Any]]) -> list[dict[str, Any]]:
    """The groups of the list for a viewer: `first_seen` is null for what is about a node or the server. It comes from
    when a `node.status` or a settings change arrived, which is for operators. That of a sensor's item comes from its
    own health reports."""
    return [{**g, "issues": [i if i["sensor"] else {**i, "first_seen": None} for i in g["issues"]]} for g in groups]


def _left_off(says: dict) -> bool:
    return (says.get("state"), says.get("error")) == ("disabled", STATE_UNREADABLE)


def _health_cause(state: str, error: str | None) -> str:
    if error in PERMISSION_ERRORS:
        return "permission_denied"
    if error in MISSING_ERRORS:
        return "device_missing"
    if error in UNREACHABLE_ERRORS:
        return "device_unreachable"
    if error in FROZEN_ERRORS:
        return "picture_frozen"
    if error:
        return "adapter_error"
    return "failed" if state == "failed" else "degraded"


class Arrival(NamedTuple):
    """One stored report: when core received it (receipt clock) and its place in arrival order."""
    at: datetime
    meta: dict
    row: int
    event: str = ""  # the event's id (its witness: row numbers are freed when retention removes rows)


class StillReporting(Exception):
    """A node that was heard recently cannot be forgotten."""


class Attention:
    def __init__(self, core: Any, thresholds: Thresholds | None = None):
        self.core = core
        self.db = core.db
        self.th = thresholds or Thresholds()
        self.reported: set[str] = set()  # set by `conditions`: see there
        self.unheard: set[tuple[str, str]] = set()

    # -- detection (read only) ---------------------------------------------------------------------------
    def _nodes(self) -> list[str]:
        """Every node id in the events, found by hopping along the primary key (not a scan of every event)."""
        rows = self.db.execute(
            "WITH RECURSIVE n(x) AS (SELECT MIN(node_id) FROM events UNION ALL "
            "SELECT (SELECT MIN(node_id) FROM events WHERE node_id > n.x) FROM n WHERE x IS NOT NULL) "
            "SELECT x FROM n WHERE x IS NOT NULL").fetchall()
        forgotten = self.core.forgotten_nodes()
        return [r[0] for r in rows if r[0] not in forgotten]

    def _health_sensors(self) -> list[tuple[str, str]]:
        """Every (node, sensor) that has a health report, in order: one index seek per sensor (a loose scan of the
        partial index `ix_events_health`), not a read of every report."""
        out: list[tuple[str, str]] = []
        for node in self._nodes():
            sensor = ""  # sensor ids are never empty
            while True:  # `node_id=? AND sensor_id>?` is what makes the planner take ix_events_health
                row = self.db.execute("SELECT sensor_id FROM events WHERE event_type='sensor.health' AND node_id=? "
                                      "AND sensor_id>? ORDER BY sensor_id LIMIT 1", (node, sensor)).fetchone()
                if row is None:
                    break
                sensor = row[0]
                out.append((node, sensor))
        return out

    def _sensors(self, since: datetime) -> dict[str, list[str]]:
        """Sensors that reported health since `since` (receipt clock; to the second, as the text is not fixed width).
        The newest report of a sensor to arrive nearly always answers; only if that one is older (a sensor gone
        quiet, or core's clock stepped back) are its other reports looked at."""
        mark = format_ts(since)[:19]
        out: dict[str, list[str]] = {}
        for node, sensor in self._health_sensors():
            newest = self.db.execute(
                "SELECT substr(received_at, 1, 19) FROM events WHERE event_type='sensor.health' AND node_id=? AND "
                "sensor_id=? ORDER BY rowid DESC LIMIT 1", (node, sensor)).fetchone()
            if newest[0] >= mark or self.db.execute(
                    "SELECT 1 FROM events WHERE event_type='sensor.health' AND node_id=? AND sensor_id=? AND "
                    "substr(received_at, 1, 19) >= ? LIMIT 1", (node, sensor, mark)).fetchone():
                out.setdefault(node, []).append(sensor)
        return out

    def _listed_sensors(self) -> dict[str, set[str]]:
        """Sensors with a stored issue. A sensor that failed or went quiet and has not reported since stays on the
        list however long ago that was, as a node does: an edge sends health only when the state changes, so a sensor
        that has been dead for a week has one old report and the window must not turn it into 'all clear'."""
        out: dict[str, set[str]] = {}
        for node, sensor in self.db.execute("SELECT node_id, sensor_id FROM attention_issues WHERE sensor_id!=''"):
            out.setdefault(node, set()).add(sensor)
        return out

    def _bad_sensors(self) -> dict[str, set[str]]:
        """Sensors whose newest health report (by arrival) is failed or degraded, however old it is. One that never
        reached the list (an upgrade, a restored database, core away for over a week) must not read as healthy."""
        out: dict[str, set[str]] = {}
        for node, sensor in self._health_sensors():
            (body,) = self.db.execute(
                "SELECT body FROM events WHERE event_type='sensor.health' AND node_id=? AND sensor_id=? "
                "ORDER BY rowid DESC LIMIT 1", (node, sensor)).fetchone()
            says = conforming("sensor.health", json.loads(body).get("metadata", {}))
            if says.get("state") in ("failed", "degraded") or _left_off(says):
                out.setdefault(node, set()).add(sensor)
        return out

    def _health_run(self, node: str, sensor: str, since: datetime | None) -> list[Arrival]:
        """This sensor's latest health reports, last to arrive first (not by their timestamps)."""
        sql = ("SELECT rowid, received_at, body, event_id FROM events WHERE event_type='sensor.health' AND "
               "node_id=? AND sensor_id=?")
        args: tuple = (node, sensor)
        if since is not None:
            sql, args = sql + " AND substr(received_at, 1, 19) >= ?", (*args, format_ts(since)[:19])
        rows = self.db.execute(sql + " ORDER BY rowid DESC LIMIT 50", args).fetchall()
        return [Arrival(parse_ts(at), conforming("sensor.health", json.loads(body).get("metadata", {})), row, event)
                for row, at, body, event in rows]

    def _status_head(self, node: str) -> Arrival | None:
        """The last `node.status` of the node's supervisor to arrive (whatever its stamp)."""
        row = self.db.execute(
            "SELECT rowid, received_at, event_id FROM events WHERE node_id=? AND sensor_id=? AND "
            "event_type='node.status' ORDER BY rowid DESC LIMIT 1", (node, f"{node}-supervisor")).fetchone()
        if row is None:
            return None
        return Arrival(parse_ts(row[1]), {}, row[0], row[2])

    def _backlog_since(self, node: str, newest: datetime, gap: tuple) -> datetime:
        """When core received the first of the current run of reports (last to arrive first, the last 48) whose
        backlog is over the limit; a report from before a gap in core counts from the end of the gap."""
        since = newest
        for row, received, body in self.db.execute(
                "SELECT rowid, received_at, body FROM events WHERE node_id=? AND sensor_id=? AND "
                "event_type='node.status' ORDER BY rowid DESC LIMIT 48", (node, f"{node}-supervisor")):
            if (conforming("node.status", json.loads(body).get("metadata", {}))["spool_backlog"] or 0) \
                    < self.th.backlog:
                break
            since = self._seen(Arrival(parse_ts(received), {}, row), gap)
        return since

    def _clock_nodes(self, now: datetime) -> dict[str, datetime]:
        """Nodes whose events core recently deferred for a timestamp far ahead (core records one every 5 minutes for
        as long as it goes on), with the newest such record. The record's time is core's receipt clock. A node that
        has had an event stored since the record (a later arrival, by `rowid`: the record says which was the newest
        when it was written) has its clock right again and is not listed."""
        out: dict[str, datetime] = {}
        seen: set = set()
        stamps = self._stamps()
        forgotten = {redact(n)[:64] for n in self.core.forgotten_nodes()}
        for rid, detail in self.core.db.execute(
                "SELECT id, detail FROM audit WHERE kind='defer.future_timestamp' ORDER BY id DESC LIMIT 200"):
            d = json.loads(detail)
            node = d.get("node")
            if node in seen or node in forgotten:
                continue  # only the newest record of a node says anything
            seen.add(node)
            stamp = stamps.get(f"audit:{rid}")  # the list's copy of the record's time (`_observe`), never the record's
            when = parse_ts(stamp) if stamp else now
            if _age(now, when, stored=True) <= self.th.clock_window_s \
                    and not self._stored_since(node, d.get("after_row")):
                out[node] = when
        return out

    def _stored_since(self, node: str, after_row: Any) -> bool:
        """Has core stored an event of the node (as the audit record spells it) after arrival number `after_row`?"""
        if not isinstance(after_row, int):
            return False  # a record that does not say: it stands until it ages out
        return any(redact(n)[:64] == node for (n,) in self.db.execute(
            "SELECT DISTINCT node_id FROM events WHERE rowid>?", (after_row,)))

    def _last_event(self, node: str) -> Arrival | None:
        """The last thing core received from the node."""
        row = self.db.execute("SELECT rowid, received_at, event_id FROM events WHERE rowid=(SELECT MAX(rowid) FROM "
                              "events WHERE node_id=?)", (node,)).fetchone()
        return Arrival(parse_ts(row[1]), {}, row[0], row[2]) if row else None

    # -- core's own gaps ------------------------------------------------------------------------------------
    def _state(self) -> tuple[datetime | None, datetime | None, int]:
        """(when the list last ran, the last gap's resume time, the last arrival that gap covers)."""
        row = self.db.execute("SELECT value FROM settings WHERE key=?", (STATE_KEY,)).fetchone()
        if not row:
            return None, None, 0
        d = json.loads(row[0])
        return (parse_ts(d["alive"]), parse_ts(d["resume"]) if d["resume"] else None, int(d["row"]))

    def _observe(self, now: datetime) -> None:
        """Note that the list runs at `now`, and whether core has been away: the previous run is more than
        `core_gap_s` from `now` (either way), or receipts that arrived since the last gap are ahead of `now`. A step of
        core's own clock moves the stored times (rule 4)."""
        alive, resume, last_row = self._state()
        top, newest = self.db.execute("SELECT COALESCE(MAX(rowid), 0), (SELECT received_at FROM events WHERE rowid="
                                      "(SELECT MAX(rowid) FROM events)) FROM events").fetchone()
        last_row = min(last_row, top)  # rows that were removed free their numbers
        step = (now - alive).total_seconds() if alive is not None else 0.0
        if step < -self.th.step_s or step > self.th.core_gap_s:
            resume = self._rebase(timedelta(seconds=step), resume)
        self._import_stamps(now)
        gap = alive is not None and abs(step) > self.th.core_gap_s
        ahead = top > last_row and newest is not None and (parse_ts(newest) - now).total_seconds() > self.th.core_gap_s
        if gap or ahead:
            resume, last_row = now, top
        self._store(now, resume, last_row)

    def _rebase(self, step: timedelta, resume: datetime | None) -> datetime | None:
        """Rule 4, and the ONLY place a time the list keeps is moved: core's clock moved by `step` between two
        evaluations. Backwards: every stored time moves with it, so no stored time is ahead of now and what was elapsed
        stays elapsed. Forwards (a gap): only the clear holds move, so the time core was not looking does not count
        towards a clear. Returns the moved `resume`. See "Every time the list keeps" in the module docs."""
        back = step < timedelta(0)
        with self.db:
            self.core.storage.begin_write("attention")
            for iid, first, since in self.db.execute(
                    "SELECT issue_id, first_seen, clear_since FROM attention_issues").fetchall():
                self.db.execute("UPDATE attention_issues SET first_seen=?, clear_since=? WHERE issue_id=?", (
                    format_ts(parse_ts(first) + step) if back else first,
                    format_ts(parse_ts(since) + step) if since is not None else None, iid))
            if back:
                for iid, made, expires in self.db.execute(
                        "SELECT issue_id, at, expires FROM attention_ignored").fetchall():
                    self.db.execute("UPDATE attention_ignored SET at=?, expires=? WHERE issue_id=?",
                                    (format_ts(parse_ts(made) + step), format_ts(parse_ts(expires) + step), iid))
                for node, sensor, made, expires in self.db.execute(
                        "SELECT node_id, sensor_id, at, expires FROM attention_maintenance").fetchall():
                    self.db.execute("UPDATE attention_maintenance SET at=?, expires=? WHERE node_id=? AND sensor_id=?",
                                    (format_ts(parse_ts(made) + step), format_ts(parse_ts(expires) + step),
                                     node, sensor))
                moved = {k: format_ts(parse_ts(v) + step) for k, v in self._stamps().items()}
                self.db.execute(self.core.storage.upsert_setting_sql, (STAMPS_KEY, json.dumps(moved, sort_keys=True)))
        return resume + step if back and resume is not None else resume

    # -- core's records the list reads a time from -----------------------------------------------------------
    def _stamps(self) -> dict[str, str]:
        row = self.db.execute("SELECT value FROM settings WHERE key=?", (STAMPS_KEY,)).fetchone()
        return json.loads(row[0]) if row else {}

    def _import_stamps(self, now: datetime) -> None:
        """Take a copy of the time of every record the list reads one from (the deferral records of a clock far ahead,
        and the newest settled command of each node), so that `_rebase` can move it with core's clock like the list's
        own times. A record's own time is never read again after this. One that is ahead of `now` when first seen
        was written before a step back that the list did not see: it is counted from now (it ends one window from
        now), never as fresh for as long as the step is long. Copies of records that are gone are dropped."""
        old, new = self._stamps(), {}
        limit = now + timedelta(seconds=_STEP_TOLERANCE_S)

        def keep(key: str, then: str) -> None:
            when = old.get(key)
            new[key] = when if when else format_ts(parse_ts(then) if parse_ts(then) <= limit else now)

        for rid, at in self.db.execute(
                "SELECT id, at FROM audit WHERE kind='defer.future_timestamp' ORDER BY id DESC LIMIT 200"):
            keep(f"audit:{rid}", at)
        for node, seq, issued in self.db.execute(
                f"SELECT node_id, seq, issued FROM node_commands c WHERE {CLOSED} "
                "AND seq=(SELECT MAX(seq) FROM node_commands WHERE node_id=c.node_id "
                f"AND {CLOSED})"):
            keep(f"cmd:{node}:{seq}", issued)
        if new != old:
            with self.db:
                self.core.storage.begin_write("attention")
                self.db.execute(self.core.storage.upsert_setting_sql, (STAMPS_KEY, json.dumps(new, sort_keys=True)))

    # -- witnesses (rule 2) ---------------------------------------------------------------------------------
    def _witnesses(self) -> dict[str, dict]:
        row = self.db.execute("SELECT value FROM settings WHERE key=?", (WITNESS_KEY,)).fetchone()
        return json.loads(row[0]) if row else {}

    def _put_witnesses(self, witnesses: dict[str, dict]) -> None:
        self.db.execute(self.core.storage.upsert_setting_sql, (WITNESS_KEY, json.dumps(witnesses, sort_keys=True)))

    def _store(self, alive: datetime, resume: datetime | None, last_row: int) -> None:
        value = json.dumps({"alive": format_ts(alive), "resume": format_ts(resume) if resume else None,
                            "row": last_row})
        with self.db:
            self.core.storage.begin_write("attention")
            self.db.execute(self.core.storage.upsert_setting_sql, (STATE_KEY, value))

    def note_alive(self, now: datetime) -> None:
        """Record that the list ran at `now` without evaluating it: for a caller that stands in for the runs of a
        long stretch (core runs it every 30 s), so that the stretch is not taken for a gap."""
        _, resume, last_row = self._state()
        self._store(now, resume, last_row)

    def _seen(self, arrival: Arrival, gap: tuple | None = None) -> datetime:
        """When the arrival counts as received for measuring time (silence, and how long something has been wrong):
        a gap in core moves everything that arrived before it to the end of the gap (no one can say what the nodes
        did meanwhile). `gap` is `(resume, last_row)`, read once per evaluation."""
        resume, last_row = gap if gap is not None else self._state()[1:]
        return resume if resume is not None and arrival.row <= last_row else arrival.at

    def _rebased(self, arrival: Arrival, gap: tuple) -> bool:
        """Does `_seen` move the arrival to the end of a gap in core (it came before the gap)?"""
        return gap[0] is not None and arrival.row <= gap[1]

    def conditions(self, now: datetime, arrived_by: datetime | None = None) -> list[Condition]:
        """What is wrong at `now` (the list's receipt clock). `arrived_by` is accepted and ignored: receipts are
        stamped on the same clock as `now`. Also sets `self.reported` (the stored items in NEEDS_REPORT whose node
        or sensor has reported since they were raised) and `self.unheard` ((node, sensor or "") not heard from
        since core resumed, inside the window after it): see "Rules" 2 and 3."""
        th, core = self.th, self.core
        out: list[Condition] = []
        window = now - timedelta(days=th.sensor_window_days)
        gap = self._state()[1:]
        resumed = gap[0] is not None and _age(now, gap[0]) <= th.stale_after_s  # inside the window after a gap
        sensors = self._sensors(window)
        listed = self._listed_sensors()  # a sensor that is already on the list is not dropped by the window
        for node, names in self._bad_sensors().items():  # nor is one whose last word was bad, listed or not
            listed.setdefault(node, set()).update(names)
        for node, names in listed.items():
            sensors[node] = sorted(set(sensors.get(node, [])) | names)
        clocks = self._clock_nodes(now)
        maint = self._maintained(now)
        nodes = self._nodes()
        head_of: dict[str, Arrival] = {}  # node -> its last status
        silent: list[tuple[str, datetime, bool]] = []  # (node, last arrival, before a gap) of silent nodes (rule 5)
        live = 0  # nodes heard from within `recent_s`
        pending: set[tuple[str, str]] = set()  # (node, sensor or ""): not heard since a gap, window not over
        for node in nodes:
            head = self._status_head(node)  # when it arrived: this is all that is read from it for time
            report = core._current_report(node)  # what it says: a late retry of an older report must not win
            meta = conforming("node.status", report.get("metadata", {})) if report else {}
            runs = {s: self._health_run(node, s, None if s in listed.get(node, ()) else window)
                    for s in sensors.get(node, [])}
            # the receipt of the node's last arrival (not a stamp, nor the largest receipt time: core's clock may step)
            seen = [r[0] for r in runs.values() if r] + ([head] if head else [])
            newest = max(seen, key=lambda a: a.row) if seen else self._last_event(node)
            last = self._seen(newest, gap) if newest else None
            if newest:
                if _age(now, last) <= th.recent_s:
                    live += 1
                if resumed and self._rebased(newest, gap) and (node, "") not in maint:
                    pending.add((node, ""))
            if head:
                head_of[node] = head
            if last is not None and _age(now, last) > th.stale_after_s:
                out.append(Condition(node, "", "node_offline", last + timedelta(seconds=th.stale_after_s),
                                     witness=self._life_mark(node)))
                if redact(node)[:64] not in clocks and (node, "") not in maint:
                    # a node that went quiet before a gap in core is grouped by when it really last arrived (rule 5)
                    rebased = self._rebased(newest, gap)
                    silent.append((node, newest.at if rebased else last, rebased))
            if head and core.node_conflict(node, now):
                out.append(Condition(node, "", "node_conflict", head.at, witness=self._mark(head)))
            if redact(node)[:64] in clocks:
                out.append(Condition(node, "", "clock_suspect", clocks[redact(node)[:64]]))
            if head and (meta.get("spool_backlog") or 0) >= th.backlog:
                since = self._backlog_since(node, self._seen(head, gap), gap)
                out.append(Condition(node, "", "delivery_backlog", since))
            elif not head:  # its status reports were pruned: it has not reported a low backlog since
                out += [c for c in self._carried(node, "") if c.cause == "delivery_backlog"]
            out += self._push_conditions(node, meta, now)
            for sensor, run in runs.items():
                if run:
                    out += self._sensor_conditions(node, sensor, run, now, gap)
                    if resumed and run[0].meta["state"] not in ("failed", "degraded", "disabled") \
                            and self._rebased(run[0], gap) and (node, "") not in maint and (node, sensor) not in maint:
                        pending.add((node, sensor))
                else:  # its health events were pruned: it has not reported ok since, so the item stands
                    out += self._carried(node, sensor)
        known = {redact(n)[:64] for n in nodes}
        for node, when in clocks.items():  # deferred, never stored: core knows the node only by this record
            if node not in known:
                out.append(Condition(node, "", "clock_suspect", when))
        for node, first in self._gone_nodes(set(nodes)):  # every event of it was pruned: it has not reported since
            out.append(Condition(node, "", "node_offline", first))
            # what was raised for it stands too (its count under the node's item does not fall because rows were pruned)
            for sensor, cause in self.db.execute("SELECT sensor_id, cause FROM attention_issues WHERE node_id=? AND "
                                                 "(sensor_id!='' OR cause='delivery_backlog')", (node,)).fetchall():
                out += [c for c in self._carried(node, sensor) if c.cause == cause]
        ingest = self._together(silent, live, gap)
        if ingest:
            out.append(ingest)
        # several nodes deferred at once: core's own clock is behind (one node's clock is wrong by itself, not several)
        every = known | set(clocks) | {n for n, _ in self._gone_nodes(set(nodes))}
        if len(clocks) >= 2 and len(clocks) >= th.together_fraction * len(every):
            out.append(Condition("", "", "server_clock", min(clocks.values())))
        self.reported = self._reported(head_of)
        self.unheard = pending
        return out

    def _together(self, silent: list[tuple[str, datetime, bool]], live: int, gap: tuple) -> Condition | None:
        """Rule 5: the largest group of silent nodes whose last signs of life are within `together_s` of each other,
        when it has at least 2 nodes and at least `together_fraction` of the live nodes, and at least one of them is
        newly silent (has no `node_offline` item yet): a group that is already on the list as separate items, as the
        nodes left after the server item has ended, is not raised again."""
        th = self.th
        listed = {n for (n,) in self.db.execute("SELECT node_id FROM attention_issues WHERE cause='node_offline'")}
        best: list[tuple[str, datetime, bool]] = []
        for _, start, before in silent:  # arrivals are compared only within one side of the gap: one clock reading
            group = [x for x in silent if x[2] == before
                     and timedelta(0) <= x[1] - start <= timedelta(seconds=th.together_s)]
            if len(group) > len(best):
                best = group
        if len(best) < 2 or len(best) < th.together_fraction * live or all(x[0] in listed for x in best):
            return None
        # a group from before a gap was silent, as far as the list can say, from the end of the gap (as `_seen`)
        since = (gap[0] if best[0][2] else min(x[1] for x in best)) + timedelta(seconds=th.stale_after_s)
        members = sorted(x[0] for x in best)
        return Condition("", "", "ingest_silent", since,
                         witness={"nodes": members, "marks": {n: self._life_mark(n) for n in members}})

    @staticmethod
    def _mark(arrival: Arrival) -> dict:
        """What identifies an arrival later: its number, and its id (the number is reused once retention has
        removed the rows above it)."""
        return {"row": arrival.row, "event": arrival.event}

    def _life_mark(self, node: str) -> dict | None:
        """The node's last health or status report to arrive, whatever its age: what a node must have sent more of
        to have reported since (not the window of `conditions`, which only decides what the silence rule looks at)."""
        best = None
        for kind in ("sensor.health", "node.status"):
            row = self.db.execute("SELECT rowid, event_id FROM events WHERE rowid=(SELECT MAX(rowid) FROM events "
                                  "WHERE node_id=? AND event_type=?)", (node, kind)).fetchone()
            if row and (best is None or row[0] > best[0]):
                best = row
        if best is None:  # a node that has only ever sent other things
            last = self._last_event(node)
            return self._mark(last) if last else None
        return {"row": best[0], "event": best[1]}

    def _sensor_mark(self, node: str, sensor: str) -> dict | None:
        row = self.db.execute("SELECT rowid, event_id FROM events WHERE rowid=(SELECT MAX(rowid) FROM events WHERE "
                              "node_id=? AND sensor_id=? AND event_type='sensor.health')", (node, sensor)).fetchone()
        return {"row": row[0], "event": row[1]} if row else None

    def _after(self, node: str, mark: dict | None, was: dict) -> bool:
        """Has `node` sent something that arrived after the one `was` names? `mark` is its latest now: a higher
        number, or the marked event is gone (retention removes the oldest first, so what is left came after it)."""
        if mark is None:
            return False
        if mark["row"] > was["row"]:
            return True
        return self.db.execute("SELECT 1 FROM events WHERE node_id=? AND event_id=?",
                               (node, was["event"])).fetchone() is None

    def _reported(self, head_of: dict[str, Arrival]) -> set[str]:
        """Rule 2: the stored items in NEEDS_REPORT whose node or sensor has sent something since the item was raised
        (by arrival, never by a time). An item with no witness (stored before witnesses) counts as reported: the old
        rule applies to it."""
        witnesses, out = self._witnesses(), set()
        rows = self.db.execute("SELECT issue_id, node_id, sensor_id, cause FROM attention_issues WHERE cause IN "
                               "('node_offline', 'no_data', 'ingest_silent', 'node_conflict')").fetchall()
        for iid, node, sensor, cause in rows:
            w = witnesses.get(iid)
            if w is None:
                out.add(iid)
            elif cause == "node_offline":
                if self._after(node, self._life_mark(node), w):
                    out.add(iid)
            elif cause == "no_data":
                if self._after(node, self._sensor_mark(node, sensor), w):
                    out.add(iid)
            elif cause == "node_conflict":
                head = head_of.get(node)
                if head and self._after(node, self._mark(head), w):
                    out.add(iid)
            elif any(self._after(n, self._life_mark(n), mark) for n, mark in w["marks"].items()):  # a member reported
                out.add(iid)
        return out

    def _pending(self) -> set[str]:
        """Rule 3: the nodes the list cannot yet speak for: nothing heard from them (or from a sensor of theirs) since
        core resumed, and nothing on the list about it (as the list stands after this evaluation)."""
        stored = {(n, s, c) for n, s, c in self.db.execute("SELECT node_id, sensor_id, cause FROM attention_issues")}
        return {n for n, s in self.unheard if (n, "", "node_offline") not in stored and (n, s, "no_data") not in stored
                and (n, "", "clock_suspect") not in stored}

    def _carried(self, node: str, sensor: str) -> list[Condition]:
        """The sensor items already raised (and not in a clear hold) for a sensor that has no stored health left."""
        return [Condition(node, sensor, cause, parse_ts(first)) for cause, first in self.db.execute(
            "SELECT cause, first_seen FROM attention_issues WHERE node_id=? AND sensor_id=? AND clear_since IS NULL",
            (node, sensor))]

    def _gone_nodes(self, present: set[str]) -> list[tuple[str, datetime]]:
        return [(n, parse_ts(f)) for n, f in self.db.execute(
            "SELECT node_id, first_seen FROM attention_issues WHERE cause='node_offline'") if n not in present]

    def _sensor_conditions(self, node: str, sensor: str, run: list[Arrival], now: datetime, gap: tuple):
        latest = run[0]  # the last report to arrive
        state = latest.meta["state"]
        if state in ("failed", "degraded"):
            cause = _health_cause(state, latest.meta["error"])
            since, bad_s = self._episode(run, now, gap)
            return [Condition(node, sensor, cause, since, bad_s)]
        seen = self._seen(latest, gap)
        if _left_off(latest.meta):  # until a person switched it: the node says it with each report
            for report in run:
                if not _left_off(report.meta):
                    break
                seen = self._seen(report, gap)
            return [Condition(node, sensor, "state_unreadable", seen)]
        if state != "disabled" and _age(now, seen) > self.th.stale_after_s:  # a heartbeat that stopped
            return [Condition(node, sensor, "no_data", seen + timedelta(seconds=self.th.stale_after_s),
                              witness=self._mark(latest))]
        return []

    def _episode(self, run: list[Arrival], now: datetime, gap: tuple) -> tuple[datetime, float]:
        """The flap rule. `run` is last-arrived first and starts with a bad report. Walk back over it: a bad report
        counts for the time until the next report (or now); ok time is a gap, and a gap of `flap_gap_s` or more ends
        the episode. Reports from before a gap in core count from the end of the gap, so the gap is not bad time.
        Returns when the episode began (receipt clock) and how long it was bad."""
        since, bad_s, gap_s, until = self._seen(run[0], gap), 0.0, 0.0, now
        for report in run:
            seen = self._seen(report, gap)
            span = max(0.0, (until - seen).total_seconds())  # a receipt clock that stepped back adds nothing
            until = min(until, seen)
            if report.meta["state"] in ("failed", "degraded"):
                bad_s += span
                gap_s = 0.0
                since = seen
            else:
                gap_s += span
                if gap_s >= self.th.flap_gap_s:
                    break
        return since, bad_s

    def _push_conditions(self, node: str, meta: dict, now: datetime) -> list[Condition]:
        # the newest command is the highest `seq` (it rises with every command), not the latest `issued`
        row = self.db.execute(f"SELECT state, seq FROM node_commands WHERE node_id=? AND {CLOSED} "
                              "ORDER BY seq DESC LIMIT 1", (node,)).fetchone()
        if not row:
            return []
        state, stamp = row[0], self._stamps().get(f"cmd:{node}:{row[1]}")
        issued = parse_ts(stamp) if stamp else now  # the list's copy of `issued` (`_observe`), never the column
        if _age(now, issued, stored=True) > self.th.command_window_s:
            return []
        if state == "rejected" or (state == "expired" and meta.get("remote_settings") is False):
            return [Condition(node, "", "push_refused", issued)]
        return []

    def _push_reason(self, node: str) -> str | None:
        """Why the command that stands for the node's `push_refused` item was refused (the stored reason, a closed
        word; none for a command that ran out of time). That is the newest command that raises the item: a rejected
        one, or an expired one while the node reports remote settings off (see `_push_conditions`). Not the newest
        command: an item that is in its clear hold because a later change was accepted still needs its own fix."""
        report = self.core._current_report(node)
        off = conforming("node.status", report.get("metadata", {})).get("remote_settings") is False if report else False
        states = "('rejected', 'expired')" if off else "('rejected')"
        row = self.db.execute(f"SELECT state, reason FROM node_commands WHERE node_id=? AND state IN {states} "
                              "ORDER BY seq DESC LIMIT 1", (node,)).fetchone()
        return row[1] if row and row[0] == "rejected" else None

    # -- state machine ---------------------------------------------------------------------------------
    def _plan(self, now: datetime, wanted: dict[str, Condition]) -> tuple[list, list, list, list, list]:
        """What to change so the stored issues match `wanted`: (raise, touch, reset, drop, expired)."""
        stored = {r[0]: r for r in self.db.execute(
            "SELECT issue_id, node_id, sensor_id, cause, first_seen, clear_since FROM attention_issues")}
        reported = getattr(self, "reported", set())
        raise_, touch, reset, drop = [], [], [], []
        for iid, c in wanted.items():
            if iid in stored:
                if stored[iid][5] is not None:
                    reset.append(iid)  # it came back before the hold ran out: still the same issue
            elif (c.bad_s if c.bad_s is not None else _age(now, c.since)) >= self.th.raise_after_s.get(c.cause, 0.0):
                raise_.append(c)
        for iid, row in stored.items():
            if iid in wanted:
                continue
            if row[3] in NEEDS_REPORT and iid not in reported:
                continue  # rule 2: it has not been reported on since it was raised, so nothing can clear it
            if row[5] is None:
                touch.append(iid)
            # not seconds_since: it answers inf for a clock step back, which would end the hold at once
            elif (now - parse_ts(row[5])).total_seconds() >= self.th.clear_after_s:  # signed: a step back holds
                drop.append(iid)
        # compared as times, not as text: format_ts drops trailing zeros, so the text of two times is not in order
        expired = [r[0] for r in self.db.execute("SELECT issue_id, expires FROM attention_ignored")
                   if parse_ts(r[1]) <= now]
        return raise_, touch, reset, drop, expired

    def evaluate(self, now: datetime, arrived_by: datetime | None = None) -> None:
        """Move the stored issues to match the data at `now`. Writes only when something changes.

        Core's loop and an API request can both get here. The stored rows are read again once the write lock is
        held, so the one that loses the race finds the issue already raised and does not insert it twice."""
        self._observe(now)
        self._end_expired_maintenance(now)
        wanted = {issue_id(c.node, c.sensor, c.cause): c for c in self.conditions(now, arrived_by)}
        if not any(self._plan(now, wanted)) and not self._witness_changes(wanted):
            return
        with self.db:
            self.core.storage.begin_write("attention")
            wanted = self._without_forgotten(wanted)  # a forget may have landed since the conditions were read
            raise_, touch, reset, drop, expired = self._plan(now, wanted)
            for c in raise_:
                self.db.execute("INSERT INTO attention_issues VALUES (?,?,?,?,?,?,NULL)",
                                (issue_id(c.node, c.sensor, c.cause), c.node, c.sensor, c.cause,
                                 TEXT[c.cause][0], format_ts(min(c.since, now))))
            for iid in touch:
                self.db.execute("UPDATE attention_issues SET clear_since=? WHERE issue_id=?", (format_ts(now), iid))
            for iid in reset:
                self.db.execute("UPDATE attention_issues SET clear_since=NULL WHERE issue_id=?", (iid,))
            for iid in drop:
                self.db.execute("DELETE FROM attention_issues WHERE issue_id=?", (iid,))
                self.db.execute("DELETE FROM attention_ignored WHERE issue_id=?", (iid,))  # the cause cleared
            for iid in expired:
                self.db.execute("DELETE FROM attention_ignored WHERE issue_id=?", (iid,))
            witnesses = self._witnesses()
            raised = {issue_id(c.node, c.sensor, c.cause) for c in raise_}
            changed = self._witness_changes(wanted, raised)
            for iid in drop:
                witnesses.pop(iid, None)
            witnesses.update(changed)
            self._put_witnesses({k: v for k, v in witnesses.items() if k not in drop})

    def _without_forgotten(self, wanted: dict[str, Condition]) -> dict[str, Condition]:
        forgotten = self.core.forgotten_nodes()
        out = {}
        for iid, c in wanted.items():
            if c.node in forgotten:
                continue
            if c.cause == "ingest_silent" and c.witness:
                left = [n for n in c.witness["nodes"] if n not in forgotten]
                if not left:
                    continue
                marks = {n: m for n, m in c.witness["marks"].items() if n not in forgotten}
                c = Condition(c.node, c.sensor, c.cause, c.since, c.bad_s, witness={"nodes": left, "marks": marks})
            out[iid] = c
        return out

    def _witness_changes(self, wanted: dict[str, Condition], raising: set[str] = frozenset()) -> dict[str, dict]:
        """The witnesses to store: for an item that is wanted now on its own evidence (rule 2), what had arrived."""
        witnesses = self._witnesses()
        stored = {r[0] for r in self.db.execute("SELECT issue_id FROM attention_issues")} | set(raising)
        return {iid: c.witness for iid, c in wanted.items()
                if c.witness is not None and iid in stored and witnesses.get(iid) != c.witness}

    # -- what the API returns ----------------------------------------------------------------------------
    def current(self, now: datetime, *, evaluate: bool = True) -> list[dict[str, Any]]:
        """The groups of `report`, for a reader that polls (saved alerts). Core evaluates the list twice a minute, so
        this reads what it stored, and evaluates only when that has not happened lately (core is down: the silence of
        every node must still show) or was at another reading of the clock. `evaluate`: as in `report`."""
        alive = self._state()[0]
        if evaluate and (alive is None or not 0 <= (now - alive).total_seconds() <= EVALUATED_S):
            self.evaluate(now)
        return self._listing(now)[0]

    def report(self, now: datetime, arrived_by: datetime | None = None, *, evaluate: bool = True) -> dict[str, Any]:
        """`evaluate=False`: the list as it was last stored, for a store that takes no writes (ADR-0025). Core stores
        nothing then, so the silence of a node is not evidence about the node, and nothing new is raised from it."""
        if evaluate:
            self.evaluate(now, arrived_by)
        groups, maint, held_by, nodes_seen = self._listing(now)
        shown = [i for g in groups for i in g["issues"]]
        active = [i for i in shown if not i["ignored"]]
        checking = self._checking()
        # `ignored`: nothing new, but an item that was ignored still stands. Never `clear` while one is listed.
        status = "attention" if active else "checking" if checking else "ignored" if shown else "clear"
        return {"status": status, "generated": format_ts(now),
                "checking": checking,
                "maintenance": [{"node": n, "sensor": sn or None, "until": format_ts(until), "by": by,
                                 "held": held_by.get((n, sn), 0), "text": maintenance_text(until)}
                                for (n, sn), (by, until) in sorted(maint.items())],
                "counts": {"error": sum(i["severity"] == "error" for i in active),
                           "warning": sum(i["severity"] == "warning" for i in active),
                           "ignored": len(shown) - len(active),
                           "suppressed": sum(g["suppressed"] for g in groups),
                           "maintenance": len(maint)},
                "nodes_seen": nodes_seen,
                "nodes": groups}

    def _listing(self, now: datetime) -> tuple[list[dict[str, Any]], dict, dict, int]:
        """The stored issues as shown: (groups by node, what is in maintenance, what that holds back, nodes seen)."""
        ignored = {r[0]: r[1:] for r in self.db.execute("SELECT issue_id, actor, expires FROM attention_ignored")}
        rows = self.db.execute("SELECT issue_id, node_id, sensor_id, cause, severity, first_seen FROM attention_issues "
                               "ORDER BY node_id, sensor_id, cause").fetchall()
        # only a node that is still silent stands for its sensors: a node_offline row in its clear hold means the node
        # reports again (rule 2: nothing else puts it there), so it neither hides the sensors' own items nor counts them
        # as suppressed. A silent node whose clock is the reason (a clock_suspect row that is not in its hold) shows
        # clock_suspect, not node_offline. A silent node that went silent together with others stands under the server
        # item (`ingest_silent`, held or not: rule 5) and its rows are counted there.
        held = {r[0] for r in self.db.execute("SELECT issue_id FROM attention_issues WHERE clear_since IS NOT NULL")}
        offline = {r[1] for r in rows if r[3] == "node_offline" and r[0] not in held}
        clock = {r[1] for r in rows if r[3] == "clock_suspect" and r[0] not in held}
        witnesses = self._witnesses()
        under_server = {n for r in rows if r[3] == "ingest_silent" for n in witnesses.get(r[0], {}).get("nodes", [])}
        # their clock items stand under core's clock item while it is on the list (not in its hold)
        under_clock = clock if any(r[3] == "server_clock" and r[0] not in held for r in rows) else set()
        nodes_seen = len({r[1] for r in rows if r[1]} | set(self._nodes()))
        by_node: dict[str, dict[str, Any]] = {}

        def group(node: str) -> dict[str, Any]:
            return by_node.setdefault(node, {"node": node or None, "suppressed": 0, "issues": []})

        for iid, node, sensor, cause, severity, first in rows:
            if cause == "node_offline" and (iid in held or node in clock):
                continue
            if cause == "clock_suspect" and iid not in held and node in under_clock:
                group("")["suppressed"] += 1
                continue
            if node in offline and not (cause == "clock_suspect" and iid not in held):
                if node in under_server or node in under_clock:
                    group("")["suppressed"] += 1
                    continue
                if cause != "node_offline":
                    group(node)["suppressed"] += 1
                    continue
            _, text, fix = TEXT[cause]
            if cause == "node_offline" and nodes_seen == 1:
                fix = ONLY_NODE_FIX
            if cause == "clock_suspect" and nodes_seen == 1:
                fix = ONLY_NODE_CLOCK_FIX
            if cause == "push_refused":
                fix = PUSH_FIX.get(self._push_reason(node), fix)
            group(node)["issues"].append({
                "id": iid, "node": node or None, "sensor": sensor or None, "cause": cause, "severity": severity,
                "first_seen": first, "text": text, "fix": fix, "ignored": iid in ignored,
                "ignored_until": ignored[iid][1] if iid in ignored else None})
        maint = self._maintained(now)
        held_by = self._leave_out_maintained(by_node, maint)
        groups = []
        for g in by_node.values():
            g["issues"].sort(key=lambda i: (_ORDER[i["severity"]], i["sensor"] or "", i["cause"]))
            groups.append(g)
        groups.sort(key=lambda g: (min((_ORDER[i["severity"]] for i in g["issues"] if not i["ignored"]), default=2),
                                   g["node"] or ""))
        return groups, maint, held_by, nodes_seen

    def silent_nodes(self) -> set[str]:
        """Nodes that stand as `node_offline` now (not in a clear hold, so not reporting again): what a node's last
        report says about itself is stale for them. A read of stored rows; call `report` or `evaluate` first."""
        return {r[0] for r in self.db.execute(
            "SELECT node_id FROM attention_issues WHERE cause='node_offline' AND clear_since IS NULL")}

    def _leave_out_maintained(self, by_node: dict[str, dict[str, Any]], maint: dict) -> dict[tuple[str, str], int]:
        """Take what is in maintenance out of the groups (they are only a view: stored issues are untouched). Returns
        how many each maintenance holds. A node's maintenance holds its sensors' items too, and the count of what stood
        under its silence; a sensor's holds that sensor's items. Causes in NOT_MAINTAINABLE always stay."""
        held: dict[tuple[str, str], int] = {}
        for key, g in list(by_node.items()):
            node = g["node"] or ""
            if not node:
                continue
            keep = []
            for i in g["issues"]:
                sensor = i["sensor"] or ""
                scope = (node, "") if (node, "") in maint else (node, sensor) if sensor and (node, sensor) in maint \
                    else None
                if scope is None or i["cause"] in NOT_MAINTAINABLE:
                    keep.append(i)
                else:
                    held[scope] = held.get(scope, 0) + 1
            g["issues"] = keep
            # what stood under the node's silence has no item over it any more
            if (node, "") in maint and g["suppressed"] and not any(
                    i["cause"] in ("node_offline", "clock_suspect") for i in keep):
                held[node, ""] = held.get((node, ""), 0) + g["suppressed"]
                g["suppressed"] = 0
            if not g["issues"] and not g["suppressed"]:
                del by_node[key]
        return held

    def _checking(self) -> dict[str, Any] | None:
        """Rule 3: after a gap in core, until every known node has reported or a full silence window has been
        observed. Fixed wording; the only value in it is a count and the time the list can say more."""
        resume = self._state()[1]
        pending = self._pending()
        if resume is None or not pending:
            return None
        until = resume + timedelta(seconds=self.th.stale_after_s)
        n = len(pending)
        return {"nodes": n, "until": format_ts(until),
                "text": f"Core was away or its clock changed, so it cannot yet say all is well: {n} node"
                        f"{'' if n == 1 else 's'} not heard from since. It can say more by {format_ts(until)[11:19]}Z."}

    # -- maintenance (admin) ----------------------------------------------------------------------------
    def _maintained(self, now: datetime) -> dict[tuple[str, str], tuple[str, datetime]]:
        """(node, sensor or "") -> (who, until) of the maintenance that is on at `now`. A time that is not later than
        `now`, or is further ahead than the longest maintenance (a stored time nothing moved), is not on."""
        top = now + timedelta(minutes=MAINTENANCE_MINUTES[1], seconds=_STEP_TOLERANCE_S)
        out = {}
        for node, sensor, actor, expires in self.db.execute(
                "SELECT node_id, sensor_id, actor, expires FROM attention_maintenance"):
            until = parse_ts(expires)
            if now < until <= top:
                out[node, sensor] = (actor, until)
        return out

    def _end_expired_maintenance(self, now: datetime) -> None:
        """Forget maintenance that is over (the stored issues were never touched by it, so nothing else is needed)."""
        on = self._maintained(now)
        stale = [(n, s) for n, s in self.db.execute("SELECT node_id, sensor_id FROM attention_maintenance")
                 if (n, s) not in on]
        if stale:
            with self.db:
                self.core.storage.begin_write("attention")
                for n, s in stale:
                    self.db.execute("DELETE FROM attention_maintenance WHERE node_id=? AND sensor_id=?", (n, s))

    def maintain(self, node: str, sensor: str, minutes: int, now: datetime, actor: str,
                 wall: datetime | None = None) -> datetime:
        """Put a node (`sensor` "") or one of its sensors in maintenance for `minutes` (setting it again replaces the
        time). KeyError: no such node or sensor in what core has stored; ValueError: minutes outside the bounds.
        `now` is the list's time base; the audit record is stamped `wall` (default `now`)."""
        low, high, _ = MAINTENANCE_MINUTES
        if type(minutes) is not int or not low <= minutes <= high:
            raise ValueError(f"minutes must be a whole number from {low} to {high}")
        known = self.db.execute("SELECT 1 FROM events WHERE node_id=? LIMIT 1", (node,)).fetchone() \
            or self.db.execute("SELECT 1 FROM attention_issues WHERE node_id=? LIMIT 1", (node,)).fetchone()
        if not node or not known:
            raise KeyError(node)
        if sensor and not (self.db.execute("SELECT 1 FROM events WHERE node_id=? AND event_type='sensor.health' "
                                           "AND sensor_id=? LIMIT 1", (node, sensor)).fetchone()
                           or self.db.execute("SELECT 1 FROM attention_issues WHERE node_id=? AND sensor_id=? LIMIT 1",
                                              (node, sensor)).fetchone()):
            raise KeyError(sensor)
        until = now + timedelta(minutes=minutes)
        with self.db:
            self.core.storage.begin_write("attention")
            self.db.execute("DELETE FROM attention_maintenance WHERE node_id=? AND sensor_id=?", (node, sensor))
            self.db.execute("INSERT INTO attention_maintenance VALUES (?,?,?,?,?)",
                            (node, sensor, actor, format_ts(now), format_ts(until)))
        self.core.audit(wall or now, "attention.maintenance_started",
                        {"by": actor, "node": redact(node)[:64], "sensor": sensor or None, "minutes": minutes})
        return until

    def end_maintenance(self, node: str, sensor: str, now: datetime, actor: str) -> bool:
        """End it early. False if it was not on. `now` stamps the audit record: the wall clock."""
        with self.db:
            self.core.storage.begin_write("attention")
            removed = self.db.execute("DELETE FROM attention_maintenance WHERE node_id=? AND sensor_id=?",
                                      (node, sensor)).rowcount
        if removed:
            self.core.audit(now, "attention.maintenance_ended",
                            {"by": actor, "node": redact(node)[:64], "sensor": sensor or None})
        return bool(removed)

    def maintenance(self, now: datetime) -> list[dict[str, Any]]:
        return [{"node": n, "sensor": s or None, "by": by, "until": format_ts(until),
                 "text": maintenance_text(until)}
                for (n, s), (by, until) in sorted(self._maintained(now).items())]

    # -- forget a node (admin, ADR-0024) ----------------------------------------------------------------
    def forget(self, node: str, now: datetime, actor: str, wall: datetime | None = None) -> None:
        """Leave a silent node out of the list and the node views until it sends something again. Its events stay
        and its broker login is untouched. KeyError: core knows no such node; StillReporting: it was heard within
        `stale_after_s`. `now` is the list's time base; the audit record is stamped `wall` (default `now`)."""
        from . import countcheck  # it is built on this module
        with self.db:
            self.core.storage.begin_write("attention")
            last = self._last_event(node)
            if not node or not (last or self.db.execute(
                    "SELECT 1 FROM attention_issues WHERE node_id=?", (node,)).fetchone()):
                raise KeyError(node)
            if last and _age(now, last.at) <= self.th.stale_after_s \
                    or self.core.turned_away_since(node, now - timedelta(seconds=self.th.stale_after_s)):
                raise StillReporting(node)
            gone = [r[0] for r in self.db.execute("SELECT issue_id FROM attention_issues WHERE node_id=?", (node,))]
            witnesses = self._witnesses()
            # a server item stands for the nodes that went silent together: it no longer counts this one
            for iid, cause in self.db.execute("SELECT issue_id, cause FROM attention_issues").fetchall():
                was = witnesses.get(iid)
                if cause == "ingest_silent" and was and node in was.get("nodes", []):
                    was["nodes"] = [n for n in was["nodes"] if n != node]
                    was.get("marks", {}).pop(node, None)
                    if not was["nodes"]:
                        gone.append(iid)
            for iid in gone:
                witnesses.pop(iid, None)
                self.db.execute("DELETE FROM attention_issues WHERE issue_id=?", (iid,))
                self.db.execute("DELETE FROM attention_ignored WHERE issue_id=?", (iid,))
            self._put_witnesses(witnesses)
            self.db.execute("DELETE FROM attention_maintenance WHERE node_id=?", (node,))
            self.db.execute("DELETE FROM attention_forgotten WHERE node_id=?", (node,))
            self.db.execute("INSERT INTO attention_forgotten VALUES (?,?,?)", (node, actor, format_ts(now)))
            self.core.storage.begin_write("audit")
            self.core._audit_row(wall or now, "node.forgotten", {"by": actor, "node": redact(node)[:64]})
            cameras.node_forgotten(self.core, node, now)
            dropped = countcheck.node_forgotten(self.core, node)
        if dropped:
            self.core._truncate_wal_after_delete()

    def restore(self, node: str, now: datetime, actor: str) -> bool:
        """List a forgotten node again. False if it was not forgotten. `now` stamps the audit record."""
        with self.db:
            self.core.storage.begin_write("attention")
            removed = self.db.execute("DELETE FROM attention_forgotten WHERE node_id=?", (node,)).rowcount
            if removed:
                self.core.storage.begin_write("audit")
                self.core._audit_row(now, "node.restored", {"by": actor, "node": redact(node)[:64]})
                cameras.node_returned(self.core, node, now)
        return bool(removed)

    def forgotten(self) -> list[dict[str, Any]]:
        return [{"node": n, "by": by, "since": since} for n, by, since in self.db.execute(
            "SELECT node_id, actor, at FROM attention_forgotten ORDER BY node_id")]

    # -- ignore (admin) ---------------------------------------------------------------------------------
    def _raised(self, iid: str) -> tuple | None:
        return self.db.execute("SELECT node_id, sensor_id, cause FROM attention_issues WHERE issue_id=?",
                               (iid,)).fetchone()

    def ignore(self, iid: str, hours: int, now: datetime, actor: str, wall: datetime | None = None) -> datetime:
        """Stop showing an issue for `hours` hours or until its cause clears. KeyError: no such issue now.
        `now` is the list's time base (`reference`), used to store and to expire the ignore; the audit record is
        stamped `wall` (default `now`)."""
        if hours not in IGNORE_HOURS:
            raise ValueError("hours must be one of " + ", ".join(map(str, IGNORE_HOURS)))
        row = self._raised(iid)
        if row is None:
            raise KeyError(iid)
        until = now + timedelta(hours=hours)
        with self.db:
            self.core.storage.begin_write("attention")
            self.db.execute("DELETE FROM attention_ignored WHERE issue_id=?", (iid,))
            self.db.execute("INSERT INTO attention_ignored VALUES (?,?,?,?)",
                            (iid, actor, format_ts(now), format_ts(until)))
        self.core.audit(wall or now, "attention.ignored", {"by": actor, "node": redact(row[0])[:64],
                                                   "sensor": row[1] or None, "cause": row[2], "hours": hours})
        return until

    def unignore(self, iid: str, now: datetime, actor: str) -> bool:
        """`now` stamps the audit record: the wall clock."""
        row = self._raised(iid)
        if row is None:
            raise KeyError(iid)
        with self.db:
            self.core.storage.begin_write("attention")
            removed = self.db.execute("DELETE FROM attention_ignored WHERE issue_id=?", (iid,)).rowcount
        if removed:
            self.core.audit(now, "attention.unignored", {"by": actor, "node": redact(row[0])[:64],
                                                         "sensor": row[1] or None, "cause": row[2]})
        return bool(removed)
