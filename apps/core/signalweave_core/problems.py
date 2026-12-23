"""System problems that are over, read back from the stored reports (for the alert history, ADR-0027).

The needs-attention list keeps a problem only while it stands. What is left of an earlier one is in the events: the bad
reports a sensor sent, and the stretches in which nothing came. This replays them with the list's own thresholds and
wording, by core's receipt clock. It is a reading of what is stored, not a log of what the list showed:

* Only failed or degraded sensors and silence can be read back. Other problems are listed while they stand.
* A stretch in which no node reported can also mean that core was off, so it is one item that says so.
* Silence is not concluded from data that is gone: a gap that touches a deleted range is left out, and nothing is read
  from before the time from which on every report is still stored (`readable_from`). Healthy reports expire long before
  reports of a fault, so what is left from earlier looks like one long fault or silence. A node's status reports expire
  first of all: from then back a node counts as silent only if one of its sensors should have reported.
* A forgotten node is not listed, but its reports still show that the server was receiving.
* A problem that began before `since` counts from its first report after it.
* A viewer's list is read from the sensors' health reports alone: when a status report came is for operators, and the
  end of a silence would tell it. So a node whose sensors are all quiet is listed as that, whether or not it was off.
* What maintenance covered from the moment it would have been raised to its end is left out (from the audit log).
"""
from __future__ import annotations

import json
from bisect import bisect_right
from datetime import datetime, timedelta, timezone
from itertools import accumulate
from typing import Any, Iterable

from signalweave_events import format_ts, parse_ts
from signalweave_events.privacy import redact

from .attention import TEXT, Thresholds, _health_cause, issue_id
from .service import DEFAULT_RETENTION, CoreService

NOTHING_CAME = "No node's reports were received. Either the server was not receiving, or every node was silent."
# a viewer is not told that there were status reports, so not that there were none either
NODE_QUIET = "No sensor of this node was reporting."
ALL_QUIET = "No sensor of any node was reporting. Either the server was not receiving, or every sensor was silent."
BAD = ("failed", "degraded")  # a sensor that fails says so once and is then not heard until it recovers
REPORTS = ("sensor.health", "node.status")
Span = tuple[datetime, datetime]
EDGE = timedelta(hours=1)  # a deleted range is in event time, a gap in receipt time
FIRST, LAST = datetime(1900, 1, 1, tzinfo=timezone.utc), datetime(9000, 1, 1, tzinfo=timezone.utc)


def _us(at: datetime) -> int:
    return (at - FIRST) // timedelta(microseconds=1)


class _Spans:
    """Spans in any order, to ask how much of another they cover without looking at each: a site that drops out often
    has as many gaps of each node as of the server. Where spans overlap each other, each counts."""

    def __init__(self, spans: Iterable[Span]):
        spans = [(_us(s), _us(e)) for s, e in spans if s < e]
        self._ends = [(at, [0, *accumulate(at)]) for at in (sorted(s for s, _ in spans), sorted(e for _, e in spans))]

    def _before(self, at: int) -> int:
        """How much of the spans lies before `at`."""
        started, ended = (n * at - total[n] for times, total in self._ends for n in (bisect_right(times, at),))
        return started - ended

    def overlap(self, span: Span) -> timedelta:
        a, b = map(_us, span)
        return timedelta(microseconds=self._before(b) - self._before(a) if a < b else 0)


def readable_from(core: CoreService, since: datetime, now: datetime) -> tuple[datetime, datetime]:
    """From when on no health report, and no status report, can have expired: `since` or later. The audit log counts
    too, because it tells which ranges were deleted."""
    days = core.retention.days
    health = max(since, now - timedelta(days=min(days["standard"], days["long"], days["audit"])))
    status = max(health, now - timedelta(days=days["short"]))
    if core.db.execute("SELECT 1 FROM audit WHERE kind='retention.changed' AND at>=? LIMIT 1",
                       (format_ts(since)[:19],)).fetchone():
        # a shorter setting may have been in force and removed more: trust only what follows the oldest one left
        def oldest(category: str) -> datetime:
            (at,) = core.db.execute("SELECT MIN(substr(received_at, 1, 19)) FROM events WHERE retention=? AND "
                                    "event_type IN ('sensor.health', 'node.status')", (category,)).fetchone()
            return parse_ts(f"{at}Z") if at else now
        health = max(health, oldest("standard"))
        if core._audit_anchor():  # records were pruned
            health = max(health, parse_ts(core.db.execute("SELECT at FROM audit ORDER BY id LIMIT 1").fetchone()[0]))
        status = max(health, status, oldest("short"))
        # reports of faults are kept for longer and are rare, so the oldest one left says nothing of those that a sweep
        # took while the setting was shorter
        long = None
        for at, kind, detail in core.db.execute("SELECT at, kind, detail FROM audit WHERE kind IN "
                                                "('retention.changed', 'retention.sweep') ORDER BY id"):
            if kind == "retention.changed":
                long = json.loads(detail)["days"].get("long")
            elif long:
                health = max(health, parse_ts(at) - timedelta(days=long))
        status = max(health, status)
    return health, status


def _audited(core: CoreService, since: datetime,
             viewer: bool) -> tuple[dict[tuple[str, str], list[Span]], list[Span], list[Span]]:
    """(maintenance of each node or sensor, ranges in which real events were deleted, ranges in which only simulated
    ones were) as the audit log has them. Maintenance lasts a day at most, so one that began earlier is over. `viewer`:
    only the ranges that may have held a health report."""
    maint: dict[tuple[str, str], list[Span]] = {}
    gone: list[Span] = []
    only_simulated: list[Span] = []
    for at, kind, detail in core.db.execute(
            "SELECT at, kind, detail FROM audit WHERE kind IN ('attention.maintenance_started', "
            "'attention.maintenance_ended', 'data.deleted') AND at>=? ORDER BY id",
            (format_ts(since - timedelta(days=1))[:19],)):
        d, when = json.loads(detail), parse_ts(at)
        if kind == "data.deleted":
            # `reports`: whether it could reach them. Records without it: a prefix that is no whole type is not named
            if not d.get("reports", isinstance(d["prefix"], bool) or d["prefix"] in REPORTS):
                continue
            if viewer and (d["prefix"] == "node.status" or not d.get("health", True)):
                continue
            start, end = max(parse_ts(d["since"]), FIRST), min(parse_ts(d["until"]), LAST)
            (only_simulated if d.get("simulated_only") else gone).append((start - EDGE, end + EDGE))
            continue
        spans = maint.setdefault((d["node"], d["sensor"] or ""), [])
        if spans and spans[-1][1] > when:  # ended early, or set again
            spans[-1] = (spans[-1][0], when)
        if kind == "attention.maintenance_started":
            spans.append((when, when + timedelta(minutes=d["minutes"])))
    return maint, gone, only_simulated


def past_problems(core: CoreService, since: datetime, now: datetime, standing: list[dict], *,
                  viewer: bool = False) -> list[dict[str, Any]]:
    """Problems raised from `since` on that are over, in the shape of the list's issues, with `until`. `standing`: the
    issues on the list, which are not repeated (those without a time are not compared). `viewer`: nothing in it
    depends on a status report."""
    th = Thresholds()
    stale, flap = timedelta(seconds=th.stale_after_s), th.flap_gap_s
    forgotten = core.forgotten_nodes()
    since, statuses_from = readable_from(core, since, now)
    if viewer:
        statuses_from = LAST  # as if all had expired
    maint, deleted, only_simulated = _audited(core, since, viewer)
    # what real reports show stands when only simulated ones were deleted
    gone, gone_real = _Spans(deleted + only_simulated), _Spans(deleted)
    still = {i["id"]: parse_ts(i["first_seen"]) for i in standing if i["first_seen"]}
    out: list[dict[str, Any]] = []

    def add(node: str, sensor: str, cause: str, raised: datetime, span: Span, synthetic: bool,
            text: str | None = None) -> None:
        iid = issue_id(node, sensor, cause)
        if iid in still and still[iid] <= span[1]:
            return
        if any(s <= raised and span[1] <= e for scope in ((node, ""), (node, sensor))
               for s, e in maint.get((redact(scope[0])[:64], scope[1]), [])):
            return
        severity, fixed, _ = TEXT[cause]
        out.append({"node": node or None, "sensor": sensor or None, "cause": cause, "severity": severity,
                    "first_seen": format_ts(span[0]), "until": format_ts(span[1]), "text": text or fixed,
                    "ignored": False, "simulated": synthetic})

    state, error = core.storage.jval("body", "metadata.state"), core.storage.jval("body", "metadata.error")
    kinds = ", ".join(f"'{k}'" for k in DEFAULT_RETENTION)  # names the index on receipt time
    # receipts, each with whether a silence after it means something: another report was due and would be stored
    heard: dict[str, list[tuple[datetime, bool]]] = {}
    everyone: list[tuple[datetime, bool]] = []
    # sensors of the listed nodes that were neither bad nor switched off when last heard: these keep reporting
    up: dict[str, set[str]] = {}
    simulated: dict[str, bool] = {}
    reports: dict[tuple[str, str], list[tuple]] = {}
    for node, sensor, kind, received, st, err, synthetic in core.db.execute(
            f"SELECT node_id, sensor_id, event_type, received_at, {state}, {error}, synthetic FROM events "
            f"WHERE retention IN ({kinds}) AND substr(received_at, 1, 19)>=? "
            "AND event_type IN ('sensor.health', 'node.status') ORDER BY rowid", (format_ts(since)[:19],)):
        if viewer and kind == "node.status":
            continue
        at = parse_ts(received)
        if node not in forgotten:
            mine = up.setdefault(node, set())
            if kind == "sensor.health":
                reports.setdefault((node, sensor), []).append((at, st, err, bool(synthetic)))
                (mine.discard if st in BAD or st == "disabled" else mine.add)(sensor)
            simulated[node] = bool(synthetic)
            heard.setdefault(node, []).append((at, at >= statuses_from or bool(mine)))
        everyone.append((at, bool(up) if at >= statuses_from else any(up.values())))
    for node in heard:
        if own := [r[-1][3] for (n, _), r in reports.items() if n == node]:
            simulated[node] = all(own)

    # silence, of a node and of all of them
    def gaps(times: list[tuple[datetime, bool]]) -> list[Span]:
        return [(a, b) for (a, due), (b, _) in zip(times, times[1:], strict=False) if due and b - a > stale]
    # a simulated node may have reported in a gap where such reports were deleted: then it is of the others, not of all
    others = _Spans(only_simulated)
    nothing = [g for g in gaps(sorted(everyone, key=lambda r: r[0])) if not others.overlap(g)]
    silent = {node: gaps(times) for node, times in heard.items()}
    unheard, quiet_in = _Spans(nothing), {node: _Spans(spans) for node, spans in silent.items()}
    for a, b in nothing:
        if not gone.overlap((a, b)):
            add("", "", "ingest_silent", a + stale, (a + stale, b), all(simulated.values()),
                ALL_QUIET if viewer else NOTHING_CAME)
    for node, spans in silent.items():
        for a, b in spans:
            if (b - a) - unheard.overlap((a, b)) > stale and not (
                    gone if simulated[node] else gone_real).overlap((a, b)):
                add(node, "", "node_offline", a + stale, (a + stale, b), simulated[node],
                    NODE_QUIET if viewer else None)

    for (node, sensor), rows in reports.items():
        episode: dict[str, Any] | None = None

        def close(ep: dict[str, Any] | None, node: str = node, sensor: str = sensor) -> None:
            if ep and ep["raised"]:
                add(node, sensor, ep["cause"], ep["raised"], (ep["since"], ep["end"]), ep["synthetic"])

        before = None
        for at, st, err, synthetic in rows:
            if before:
                was, bad = before[0], before[1] in BAD
                span = max(0.0, (at - was).total_seconds())
                if episode and bad:
                    need = th.raise_after_s.get(episode["cause"], 0.0)
                    if not episode["raised"] and episode["bad_s"] + span >= need:
                        episode["raised"] = was + timedelta(seconds=max(0.0, need - episode["bad_s"]))
                    episode["bad_s"] += span
                    episode["end"] = max(at, was)
                elif episode:
                    episode["ok_s"] += span
                    if episode["ok_s"] >= flap:
                        close(episode)
                        episode = None
                quiet = timedelta(seconds=span)
                if (not bad and before[1] != "disabled" and quiet > stale
                        and not (gone if synthetic or before[2] else gone_real).overlap((was, at))
                        and quiet - quiet_in[node].overlap((was, at)) > stale):
                    add(node, sensor, "no_data", was + stale, (was + stale, at), synthetic)
            if st in BAD:
                if episode is None:
                    episode = {"since": at, "bad_s": 0.0, "raised": None, "end": at}
                episode.update(ok_s=0.0, cause=_health_cause(st, err), synthetic=synthetic)
            before = (at, st, synthetic)
        if before and before[1] not in BAD:  # else it still stands, and the list speaks for it
            close(episode)
    return out
