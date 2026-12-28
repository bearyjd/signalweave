"""Reconcile every event of a window of an installed Pi node with core, by event id (experimental).

Run it on the computer that runs the server's containers, with SSH access to the node:

    python scripts/pi_reconcile.py --host user@<pi> --node <node> --container <core container> window --hours 24
    python scripts/pi_reconcile.py ... watch --seconds 259200 --interval 900
    python scripts/pi_reconcile.py ... restarts --count 10

`window` looks once at the last hours. `watch` looks again and again while a run goes on: the node keeps only its
newest 10,000 finished rows, so a long or busy run cannot be checked at the end. `restarts` restarts the node's
service that many times and then reconciles what was spooled meanwhile; it is the only one that changes anything.

For each row of the node's spool: what core answered (the `outcome` column), and whether core holds the event or
recorded why it refused it. Also: events core holds that the spool never had, rows still waiting, losses the node
counted, its starts, and stretches without any event. Both databases are opened read-only and no payload is read
from either except the counters of `node.status`, so no position, address, serial number or secret can be printed.
Event ids are printed only in the generated form (else a hash). SQLite core only: a server set to PostgreSQL is
refused.

Exit status: 0 every event is accounted for, which does not say that the run was unbroken (see `gaps`,
`starts_reported` and `unclean_starts`); 1 something is unexplained or was lost; 3 it cannot be decided (rows still
waiting, the window reaches past what is still stored, a deletion could explain what is missing, the node's loss
counts were reset or its service is not active); 2 it could not be run.
What a node never spooled (held in memory when a process died, dropped by the privacy filter) cannot be
seen except through the node's own counters.
"""
from __future__ import annotations

import argparse
import json
import re
import subprocess
import sys
import time
from collections import Counter
from datetime import datetime, timezone
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent))
from pi_install import check_node  # noqa: E402

# Run on the node with `python3 -I -`. Never selects `payload`.
EDGE_PROBE = """
import contextlib, json, sqlite3, subprocess, sys, time
from pathlib import Path
node = sys.argv[1]
root = Path.home() / ".local/share/signalweave" / node
db = sqlite3.connect((root / "spool.db").as_uri() + "?mode=ro", uri=True, timeout=10)
out = {"rows": db.execute("SELECT seq, event_id, sent, outcome, published_at FROM spool ORDER BY seq").fetchall(),
       "now": time.time(), "sqlite": sqlite3.sqlite_version, "losses": None, "starts": [], "aside": [],
       "service": {}}
with contextlib.suppress(OSError, ValueError, KeyError):
    kept = json.loads((root / "spool.db.losses").read_bytes()[:128])
    out["losses"] = {"lost": int(kept["lost"]), "damaged": int(kept["damaged"]),
                     "instance": int(kept.get("instance", 0))}
with contextlib.suppress(OSError, ValueError, KeyError, TypeError):
    for r in json.loads((root / "spool.db.restarts").read_text())["starts"]:
        out["starts"].append({"at": str(r["at"]), "clean": bool(r["clean"])})
for p in root.glob("spool.db.damaged-*"):
    if p.name.rsplit("-", 1)[1].isdigit():
        out["aside"].append(p.stat().st_mtime)
with contextlib.suppress(OSError, subprocess.SubprocessError):
    said = subprocess.run(["systemctl", "--user", "show", "-p", "ActiveState", "-p", "NRestarts",
                           "signalweave-edge-" + node + ".service"], capture_output=True, text=True, timeout=20)
    out["service"] = dict(line.split("=", 1) for line in said.stdout.splitlines() if "=" in line)
print(json.dumps(out))
"""

# Run in core's container. stdin: {"ids": [...], "window_s": n, "audit_s": n}. argv: node, database ("": the one
# core is set to).
CORE_PROBE = """
import hashlib, json, os, re, sqlite3, sys
from datetime import datetime, timedelta, timezone
node, path = sys.argv[1], sys.argv[2]
ask = json.load(sys.stdin)
target = os.environ.get("SW_DB_PATH", "")
if target.lower().startswith(("postgres://", "postgresql://")):  # a SQLite file there is a stale one
    print(json.dumps({"postgres": True}))
    sys.exit(0)
path = path or target or "/data/core.db"
db = sqlite3.connect("file:" + path + "?mode=ro", uri=True, timeout=30)
db.execute("BEGIN")  # one state for every read
now = datetime.now(timezone.utc)
def ago(seconds):
    return (now - timedelta(seconds=seconds)).strftime("%Y-%m-%dT%H:%M:%S")
since, audit_since = ago(ask["window_s"]), ago(ask["audit_s"])
ids = ask["ids"]
stored = []
for i in range(0, len(ids), 400):
    batch = ids[i:i + 400]
    q = "SELECT event_id FROM events WHERE node_id=? AND event_id IN (" + ",".join("?" * len(batch)) + ")"
    stored += [r[0] for r in db.execute(q, [node, *batch])]
def ref(i):  # as core's audit names an event
    return i if re.fullmatch(r"(audit-)?[0-9a-f]{32}", i) else "sha256:" + hashlib.sha256(i.encode()).hexdigest()[:16]
wanted = {ref(i): i for i in ids}
rejected, consent, turned_away = {}, False, {}
for kind, at, detail in db.execute("SELECT kind, at, detail FROM audit WHERE kind LIKE 'reject.%' "
                                   "OR kind LIKE 'defer.%'"):
    d = json.loads(detail)
    if d.get("event_id") in wanted:
        rejected[wanted[d["event_id"]]] = kind
    if node in (d.get("node"), d.get("source")) and at >= audit_since:
        turned_away[kind] = turned_away.get(kind, 0) + 1
        consent = consent or kind == "reject.consent_ended"
deleting = dict(db.execute(
    "SELECT kind, count(*) FROM audit WHERE at >= ? AND kind IN ('data.deleted', 'privacy.forgotten', "
    "'presence.withdrawn', 'retention.sweep', 'retention.changed', 'retention.level', 'retention.shortened') "
    "GROUP BY kind", (audit_since,)).fetchall())
STATUS = ("started", "events_lost", "spool_damaged", "spool_held", "spool_fault", "instance")
def status(body):
    m = json.loads(body).get("metadata", {})
    return {k: m.get(k) for k in STATUS}
events = [[i, ts, kind, status(body) if kind == "node.status" else None] for i, ts, kind, body in db.execute(
    "SELECT event_id, ts, event_type, CASE WHEN event_type='node.status' THEN body END FROM events "
    "WHERE node_id=? AND received_at >= ?", (node, since))]
before = db.execute("SELECT body FROM events WHERE node_id=? AND event_type='node.status' AND received_at < ? "
                    "ORDER BY received_at DESC LIMIT 1", (node, since)).fetchone()
print(json.dumps({"stored": stored, "rejected": rejected, "consent_ended": consent, "turned_away": turned_away,
                  "deleting": deleting, "events": events, "before": status(before[0]) if before else None}))
"""

HOST = re.compile(r"(?:[a-z_][a-z0-9_-]*@)?[A-Za-z0-9][A-Za-z0-9.-]*")
NAME = re.compile(r"[A-Za-z0-9][A-Za-z0-9_.-]*")
GENERATED = re.compile(r"(audit-)?[0-9a-f]{32}")
SHOWN = 20  # unexplained ids and gaps that are listed; all are counted
LAST_TRIES = 10  # of each read that closes a run, 30 s apart


class CannotRun(Exception):
    """Its text is fixed: nothing of a command, its output or an address."""


def execute(argv: list[str], data: str) -> str:
    """The one place that starts a process. stderr is dropped: ssh and the engine name hosts and paths in it."""
    return subprocess.run(argv, input=data, capture_output=True, text=True, timeout=180, check=True).stdout


class Link:
    def __init__(self, host: str, node: str, container: str, *, engine: str = "podman", db: str = "",
                 run=execute):
        check_node(node)
        if not HOST.fullmatch(host):
            raise CannotRun("--host takes a name or address, or user@name")
        if not NAME.fullmatch(container):
            raise CannotRun("that is no container name")
        self.node, self.run = node, run
        self.ssh = ["ssh", "-o", "BatchMode=yes", "-o", "ConnectTimeout=10", host]
        self.core_argv = [engine, "exec", "-i", container, "python", "-c", CORE_PROBE, node, db]

    def _call(self, argv: list[str], data: str, what: str) -> str:
        try:
            return self.run(argv, data)
        except (OSError, subprocess.SubprocessError):
            raise CannotRun(f"{what} failed") from None

    def _json(self, argv: list[str], data: str, what: str) -> dict:
        try:
            return json.loads(self._call(argv, data, what))
        except ValueError:
            raise CannotRun(f"{what} gave no answer that can be read") from None

    def edge(self) -> dict:
        return self._json([*self.ssh, f"python3 -I - {self.node}"], EDGE_PROBE, "reading the node over SSH")

    def core(self, ids: list[str], window_s: float, audit_s: float | None = None) -> dict:
        """`window_s`: how far back events are listed; `audit_s`: deletions and refusals (the same if not given)."""
        ask = {"ids": ids, "window_s": window_s, "audit_s": window_s if audit_s is None else audit_s}
        out = self._json(self.core_argv, json.dumps(ask), "reading core's database")
        if out.get("postgres"):
            raise CannotRun("core is set to PostgreSQL, and this script reads SQLite only")
        return out

    def restart(self) -> None:
        self._call([*self.ssh, f"systemctl --user restart signalweave-edge-{self.node}.service"], "",
                   "restarting the node's service")


def top(rows: list) -> int:
    return rows[-1][0] if rows else 0


def last_window(edge: dict, window_s: float) -> tuple[list, bool]:
    """The rows published in the last `window_s` by the node's clock, everything after the first of them, and whatever
    still waits. The second value: the spool still reaches back to the start of the window."""
    rows, cut = edge["rows"], edge["now"] - window_s
    first = next((r[0] for r in rows if r[2] and (r[4] or 0) >= cut), None)
    chosen = [r for r in rows if not r[2] or first is not None and r[0] >= first]
    # trimming takes the oldest finished rows: a finished one before the window shows that none in it were taken, and
    # that the spool is as old as the window (the first row of a new spool shows neither)
    return chosen, first is None or any(r[2] and r[0] < first for r in rows)


def after_row(edge: dict, anchor: tuple[int, str | None]) -> tuple[list, bool]:
    """The rows after `anchor` (seq, event id). The second value: the anchor is still there, so none are gone."""
    seq, event_id = anchor
    rows = edge["rows"]
    covered = any(r[0] == seq and r[1] == event_id for r in rows) if seq else not rows or rows[0][0] == 1
    return [r for r in rows if r[0] > seq], covered


def shown_id(event_id: str) -> str:
    if GENERATED.fullmatch(event_id):
        return event_id
    import hashlib
    return "sha256:" + hashlib.sha256(event_id.encode()).hexdigest()[:16]


class Tally:
    def __init__(self) -> None:
        self.counts: Counter = Counter()
        self.reasons: Counter = Counter()
        self.unexplained: dict[str, str] = {}  # id -> what is wrong
        self.incomplete: set[str] = set()

    def rows(self, rows: list, core: dict, window_s: float) -> None:
        stored, refused = set(core["stored"]), core["rejected"]
        deleting = set(core["deleting"]) - ({"retention.sweep"} if window_s <= 86400 else set())
        for seq, event_id, sent, outcome, _ in rows:
            self.counts["spooled"] += 1
            self.counts["stored"] += event_id in stored
            if not sent:
                self.counts["pending"] += 1
                continue
            self.counts[outcome if outcome in ("accepted", "duplicate", "rejected") else "no_answer"] += 1
            if outcome == "rejected":
                if event_id in refused:
                    self.reasons[refused[event_id]] += 1
                elif core["consent_ended"]:  # core notes these once an hour for a sensor, without an id
                    self.reasons["reject.consent_ended (event not named)"] += 1
                    self.incomplete.add("core refused events after an ended consent without naming them")
                else:
                    self.unexplained[event_id] = f"row {seq}: rejected, and core recorded no reason"
            elif event_id not in stored:
                if deleting:
                    self.counts["missing_maybe_deleted"] += 1
                    self.incomplete.add("events are missing from core, and data was deleted there since the window "
                                        "began, which could explain it")
                else:
                    self.unexplained[event_id] = (f"row {seq}: LOST, answered "
                                                  f"{outcome if outcome else 'nothing'} and not in core")

    def foreign(self, core: dict, all_ids: set, covered: bool) -> None:
        """Events that core received from the node in the window and that the spool never had."""
        for event_id, _, kind, _ in core["events"]:
            if event_id not in all_ids:
                if covered:
                    self.unexplained[event_id] = f"in core, never in the spool ({kind})"
                else:
                    self.counts["in_core_not_in_spool"] += 1


def gaps(events: list, window_s: float, gap_s: float, end: float) -> list[tuple[str, int]]:
    """(from, seconds) of the stretches longer than `gap_s` without any event, by the events' own times."""
    def at(text):
        return datetime.fromisoformat(text.replace("Z", "+00:00")).timestamp()

    times = sorted(t for t in (at(e[1]) for e in events) if t >= end - window_s)
    marks = [end - window_s, *times, end]
    return [(datetime.fromtimestamp(a, timezone.utc).isoformat(timespec="seconds"), round(b - a))
            for a, b in zip(marks, marks[1:], strict=False) if b - a > gap_s]


def starts_in(core: dict, old: frozenset = frozenset()) -> int:
    """The start reports core holds, without those the spool already had when a run began."""
    return sum(1 for e in core["events"] if e[2] == "node.status" and e[3]["started"] and e[0] not in old)


def loss_rises(chain: list[tuple[int, int, int]]) -> tuple[int, int, bool]:
    """(events lost, spools damaged, reset) over successive (lost, damaged, install) totals of the node. A total that
    fell, or is another install's, was counted from zero again: all of it is new, and what came before it is unknown."""
    rises, reset = [0, 0], False
    last, install = chain[0], chain[0][2]
    for now in chain[1:]:
        other = bool(now[2] and install and now[2] != install)
        for i in (0, 1):
            fell = other or now[i] < last[i]
            rises[i] += now[i] if fell else now[i] - last[i]
            reset |= fell
        last, install = now, now[2] or install
    return rises[0], rises[1], reset


def report(tally: Tally, core: dict, edge: dict, window_s: float, covered: bool, *, losses_before: dict | None,
           gap_s: float, restarts_asked: int = 0, old: frozenset = frozenset()) -> dict:
    """`core`: a look at the whole window. `losses_before`: the node's totals when it began, if they are known.
    `old`: the ids the spool had when a run began."""
    statuses = sorted((e for e in core["events"] if e[2] == "node.status"), key=lambda e: e[1])
    starts = starts_in(core, old)
    cut = edge["now"] - window_s
    # an unclean run ended when the next one started (the last one is the running process: not clean until it stops)
    unclean = sum(1 for run, after in zip(edge["starts"], edge["starts"][1:], strict=False) if not run["clean"]
                  and datetime.fromisoformat(after["at"].replace("Z", "+00:00")).timestamp() >= cut)
    incomplete = set(tally.incomplete)
    if not covered:
        incomplete.add("the window reaches back past what the spool still holds")
    if edge["service"].get("ActiveState") != "active":
        incomplete.add("the node's service is not active, or its state cannot be read")
    if tally.counts["pending"]:
        incomplete.add("rows are still waiting for core's answer")
    if not tally.counts["spooled"]:
        incomplete.add("nothing was spooled in the window")
    if statuses and (statuses[-1][3]["spool_held"] or statuses[-1][3]["spool_fault"] not in (None, "ok")):
        incomplete.add("the node's last report says that its spool has a fault or holds events in memory")
    def totals(m: dict) -> tuple[int, int, int]:
        return int(m.get("events_lost") or 0), int(m.get("spool_damaged") or 0), int(m.get("instance") or 0)

    def kept(m: dict) -> tuple[int, int, int]:
        return m["lost"], m["damaged"], m.get("instance", 0)

    reports = [totals(e[3]) for e in statuses if losses_before is None or e[0] not in old]
    if losses_before:
        before = kept(losses_before)
    elif core["before"]:
        before = totals(core["before"])
    else:
        before = reports[0] if reports else None
    lost = damaged = None
    if edge["losses"] is None or before is None:
        incomplete.add("the node's loss counts cannot be compared")
    else:
        lost, damaged, reset = loss_rises([before, *reports, kept(edge["losses"])])
        if reset:
            incomplete.add("the node's loss counts were reset in the window: what was lost before that is unknown")
    if any(t >= cut for t in edge["aside"]):
        incomplete.add("a damaged spool was set aside in the window: its rows are not in this one")
    failures = [f"{shown_id(i)} {why}" for i, why in tally.unexplained.items()]
    if (lost or 0) > 0:
        failures.insert(0, f"the node counted {lost} events lost")
    if (damaged or 0) > 0:
        failures.insert(0, f"the node set aside {damaged} damaged spool files")
    if restarts_asked and starts != restarts_asked:
        failures.insert(0, f"{restarts_asked} restarts, but core holds {starts} start reports")
    quiet = gaps(core["events"], window_s, gap_s, edge["now"])
    return {
        "verdict": "unexplained" if failures else "cannot_be_decided" if incomplete else "all_accounted_for",
        "window_s": round(window_s),
        **{k: tally.counts[k] for k in ("spooled", "accepted", "duplicate", "rejected", "no_answer", "pending",
                                        "stored", "missing_maybe_deleted", "in_core_not_in_spool")},
        "rejected_by_reason": dict(tally.reasons),
        "turned_away_by_core": core["turned_away"],
        "deletions_in_core": core["deleting"],
        "events_lost": lost, "spool_damaged": damaged,
        "starts_reported": starts, "unclean_starts": unclean,
        "service_state": edge["service"].get("ActiveState"), 
        "service_auto_restarts_since_manual_start": edge["service"].get("NRestarts"),
        "gaps": len(quiet), "longest_gaps": sorted(quiet, key=lambda g: -g[1])[:SHOWN],
        "node_sqlite": edge["sqlite"],
        "unexplained": len(failures), "unexplained_list": failures[:SHOWN],
        "incomplete": sorted(incomplete),
    }


def collect(link: Link, pick, settle_s: float, window_s, *, audit_s=None, sleep=time.sleep, clock=time.monotonic):
    """Choose rows, wait for core to answer those, then read core, then the spool again (so that whatever core holds
    is in the second copy). `window_s`, `audit_s`: functions, asked when core is read."""
    edge = link.edge()
    upto, deadline = top(edge["rows"]), clock() + settle_s
    while True:
        chosen, covered = pick(edge)
        chosen = [r for r in chosen if r[0] <= upto]
        if all(r[2] for r in chosen) or clock() >= deadline:
            break
        sleep(2)
        edge = link.edge()
    core = link.core([r[1] for r in chosen], window_s(), audit_s() if audit_s else None)
    return chosen, covered, link.edge(), core


def window(link: Link, window_s: float, *, settle_s: float, gap_s: float, **timing) -> dict:
    cut: list[float] = []

    def pick(edge):
        cut[:] = cut or [edge["now"] - window_s]
        return last_window(edge, edge["now"] - cut[0])

    rows, covered, edge, core = collect(link, pick, settle_s, lambda: window_s, **timing)
    tally = Tally()
    tally.rows(rows, core, window_s)
    tally.foreign(core, {r[1] for r in edge["rows"]}, covered)
    return report(tally, core, edge, window_s, covered, losses_before=None, gap_s=gap_s)


def baseline(link: Link) -> tuple[tuple[int, str | None], frozenset, dict | None]:
    """Where a run begins: the last row before the first one that still waits (so that no waiting row is left out),
    the ids the spool has, and the node's loss totals."""
    edge = link.edge()
    rows = edge["rows"]
    done = next((i for i, r in enumerate(rows) if not r[2]), len(rows))
    anchor = (rows[done - 1][0], rows[done - 1][1]) if done else (0, None)
    return anchor, frozenset(r[1] for r in rows), edge["losses"]


def persist(work, say, sleep):
    """`work` only reads. It closes a run that may have taken days, so one failure does not throw that away."""
    for _ in range(LAST_TRIES - 1):
        try:
            return work()
        except CannotRun as exc:
            say(str(exc))
            sleep(30)
    return work()


def restarts(link: Link, count: int, *, pause_s: float, start_timeout_s: float, settle_s: float, gap_s: float,
             say=lambda text: None, sleep=time.sleep, clock=time.monotonic) -> dict:
    """Restart the node `count` times, each after core has the start report of the one before; then reconcile."""
    began = clock()
    anchor, old, losses = baseline(link)
    link.core([], 1)  # before anything is restarted: core must be readable
    tally, asked = Tally(), count

    def elapsed():
        return clock() - began + 5

    for n in range(1, count + 1):
        issued, read, started = True, False, n - 1
        try:
            link.restart()
        except CannotRun as exc:  # it may have been done all the same: wait for the report
            say(str(exc))
            issued = False
        deadline = clock() + start_timeout_s
        while True:
            try:
                started = starts_in(link.core([], elapsed()), old)
                read = True
            except CannotRun as exc:
                say(str(exc))
            if started >= n:
                break
            if clock() >= deadline:
                say(f"restart {n}: no start report in {start_timeout_s:.0f} s, so no further restarts")
                break
            sleep(5)
        say(f"restart {n} of {count}: {started} start reports in core")
        if started < n:
            if not issued or not read:  # nothing shows that the node failed to report a start
                asked = n if issued else n - 1
                tally.incomplete.add(f"restart {n} of {count} could not be " +
                                     ("checked" if issued else "made") + ", so no further ones were made")
            break
        sleep(pause_s)
    rows, covered, edge, core = persist(
        lambda: collect(link, lambda e: after_row(e, anchor), settle_s, elapsed, sleep=sleep, clock=clock), say, sleep)
    span = elapsed()
    tally.rows(rows, core, span)
    tally.foreign(core, {r[1] for r in edge["rows"]}, covered)
    return report(tally, core, edge, span, covered, losses_before=losses, gap_s=gap_s, restarts_asked=asked,
                  old=old)


def watch(link: Link, seconds: float, *, interval_s: float, settle_s: float, gap_s: float, say=lambda text: None,
          sleep=time.sleep, clock=time.monotonic) -> dict:
    """Reconcile in rounds while the run goes on. A round checks the rows that core has answered; those still waiting
    are kept for a later round. A round that cannot reach the node or core is skipped: the next one starts at the same
    row, and says so if that row is gone by then."""
    began = looked = clock()
    anchor, old, losses = baseline(link)
    link.core([], 1)  # a server that cannot be read is found now, not at the end
    tally, covered, failed, again = Tally(), True, 0, LAST_TRIES
    waiting: set[int] = set()  # rows up to the anchor that core has not answered yet

    def pick(edge):
        new, whole = after_row(edge, anchor)
        held = [r for r in edge["rows"] if r[0] in waiting]
        return held + new, whole and len(held) == len(waiting)

    def run_s():  # deletions and refusals: since the run began, because a row may be checked long after it was made
        return clock() - began + 60

    while True:
        sleep(max(0.0, min(interval_s, seconds - (clock() - began))))
        last = clock() - began >= seconds
        try:
            edge = link.edge()
            chosen, whole = pick(edge)
            if last:
                chosen, whole, edge, core = collect(link, pick, settle_s, lambda since=looked: clock() - since + 60,
                                                    audit_s=run_s, sleep=sleep, clock=clock)
                checked = chosen
            else:
                checked = [r for r in chosen if r[2]]
                core = link.core([r[1] for r in checked], clock() - looked + 60, run_s())
                edge = link.edge()
            tally.rows(checked, core, clock() - began)
            tally.foreign(core, {r[1] for r in edge["rows"]}, whole)
            covered &= whole
            looked = clock()
            waiting = {r[0] for r in chosen if not r[2]}
            if chosen and chosen[-1][0] > anchor[0]:
                anchor = (chosen[-1][0], chosen[-1][1])
            say(f"checked {tally.counts['spooled']} rows, unexplained {len(tally.unexplained)}, "
                f"spool reaches back: {'yes' if covered else 'NO'}")
        except CannotRun as exc:
            failed += 1
            say(str(exc))
            if not last:
                continue
            again -= 1  # the end of a long run is not thrown away for one failure
            if not again:
                raise
            sleep(30)
            continue
        if last:
            break
    span = clock() - began + 5
    final = persist(lambda: link.core([], span), say, sleep)
    out = report(tally, final, edge, span, covered, losses_before=losses, gap_s=gap_s, old=old)
    out["rounds_that_failed"] = failed
    return out


EXIT = {"all_accounted_for": 0, "unexplained": 1, "cannot_be_decided": 3}


def parser() -> argparse.ArgumentParser:
    ap = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    ap.add_argument("--host", required=True, help="the Pi, as for ssh: user@address")
    ap.add_argument("--node", required=True, help="the node's id")
    ap.add_argument("--container", required=True, help="core's container on this computer (podman ps)")
    ap.add_argument("--engine", choices=("podman", "docker"), default="podman")
    ap.add_argument("--db", default="", help="core's database inside the container (default: what core is set to)")
    ap.add_argument("--settle", type=float, default=120, help="how long to wait for waiting rows, seconds")
    ap.add_argument("--gap", type=float, default=420,
                    help="report stretches without any event longer than this, seconds (a node reports every 300)")
    sub = ap.add_subparsers(dest="action", required=True)
    sub.add_parser("window", help="the last hours (read-only)").add_argument("--hours", type=float, default=24)
    w = sub.add_parser("watch", help="from now on, in rounds (read-only)")
    w.add_argument("--seconds", type=float, required=True)
    w.add_argument("--interval", type=float, default=900)
    r = sub.add_parser("restarts", help="restart the node's service, then reconcile")
    r.add_argument("--count", type=int, default=10)
    r.add_argument("--pause", type=float, default=60, help="seconds to run between restarts")
    r.add_argument("--start-timeout", type=float, default=300)
    return ap


def main(argv: list[str] | None = None, *, run=execute) -> int:
    ap = parser()
    a = ap.parse_args(argv)
    if a.action == "window" and not 0 < a.hours <= 24 * 90 or a.action == "restarts" and not 1 <= a.count <= 100 \
            or a.action == "watch" and not (a.seconds > 0 and 10 <= a.interval <= 3600):
        ap.error("--hours up to 2160, --count 1 to 100, --interval 10 to 3600")

    def say(text):
        print(text, file=sys.stderr, flush=True)

    try:
        link = Link(a.host, a.node, a.container, engine=a.engine, db=a.db, run=run)
        if a.action == "window":
            out = window(link, a.hours * 3600, settle_s=a.settle, gap_s=a.gap)
        elif a.action == "watch":
            out = watch(link, a.seconds, interval_s=a.interval, settle_s=a.settle, gap_s=a.gap, say=say)
        else:
            out = restarts(link, a.count, pause_s=a.pause, start_timeout_s=a.start_timeout, settle_s=a.settle,
                           gap_s=a.gap, say=say)
    except CannotRun as exc:
        say(f"Not done: {exc}")
        return 2
    except ValueError:
        say("Not done: a value is not usable (the node's id?)")
        return 2
    print(json.dumps(out, indent=2))
    return EXIT[out["verdict"]]


if __name__ == "__main__":
    sys.exit(main())
