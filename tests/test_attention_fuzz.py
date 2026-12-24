"""Randomised check of the needs-attention list against a deliberately simple reference.

Each seeded scenario drives a real core with random events for five nodes and their sensors (ok, degraded, failed
health; node.status with and without a backlog; silences up to days; node clocks stepping forward and back; stamps so
far ahead that core defers them; core's own clock stepping back; ignore and unignore; retention removing old rows; a
restart of the list and of core; core away for minutes to days, or its clock set forward or back; stamps from 1970;
settings commands refused for every reason; retention run by the real sweep). Seed n % 6 picks a family of extra moves:
0 none, 1 outages (power lost at several nodes, or the broker down for all, with every node's heartbeat in between),
2 core away (restarted after 7 minutes to 2 days, or suspended), 3 core's clock stepped either way by 1 minute to
2 days, 4 all of them, 5 core's clock stepped in the middle of every kind of fault (power lost, a node's clock far
ahead, the broker down, a backlog, a refused command, an ignore, retention, a restart). After every step it compares
`Attention.report` with `Ref`, which is written here from ONE PRINCIPLE, not from the module's code: absence of
evidence is never evidence of recovery (see `Ref`). It also asserts
invariants that do not depend on the reference, from what the World itself sent: a node that was listed as silent and
sent nothing is still listed (alone, or under the server item); the list is never "clear" about a node not heard from
since core resumed, inside the window; no stored time is ahead of core's clock; never "clear" while a known node is
silent or a sensor has been failing past the debounce; ids; the one fix step each cause must carry; the suppressed
count.

Time is whole seconds on core's receipt clock (`t`); a node's stamp is `t + offset`, and the module must not look at it.
Deterministic: seed n always gives the same scenario. `SW_FUZZ_SCENARIOS` changes the count (default 360).
Every event is synthetic (provenance.synthetic = true).
"""
import hashlib
import json
import os
import random
from datetime import datetime, timedelta, timezone

import pytest
from signalweave_core import CoreService
from signalweave_core.attention import IGNORE_HOURS, MAINTENANCE_MINUTES, Attention, reference
from signalweave_core.service import DEFAULT_RETENTION, RetentionPolicy
from signalweave_events import format_ts, make_event, parse_ts

T0 = datetime(2026, 3, 2, 12, tzinfo=timezone.utc)
SCENARIOS = int(os.environ.get("SW_FUZZ_SCENARIOS", "360"))
STEPS = 45

# The rules, restated (docs/DEPLOYMENT.md, "Needs attention")
STALE, CLEAR, FLAP, WINDOW, CLOCK_WINDOW, BACKLOG = 900, 600, 300, 7 * 86400, 900, 100
DEFER_NOTE = 300  # core notes a far-future clock this often (the audit record the clock item rests on)
GAP, COMMAND_WINDOW = 300, 86400  # evaluations further apart than GAP are core being away, not the nodes being silent
STEP, TOGETHER, FRACTION, RECENT = 1, 300, 0.5, 86400  # a step back beyond this is a step; nodes silent within TOGETHER
SILENT = {"node_offline", "no_data", "ingest_silent"}  # only a report from the node ends these
RAISE = {"degraded": 300, "delivery_backlog": 300, "adapter_error": 60, "device_missing": 60, "permission_denied": 60,
         "device_unreachable": 60, "failed": 60, "picture_frozen": 60}
ERRORS = {"node_offline", "node_conflict", "failed", "adapter_error", "device_missing", "permission_denied",
          "device_unreachable", "ingest_silent", "picture_frozen"}
NOT_HELD = {"node_conflict", "clock_suspect", "server_clock", "ingest_silent"}  # maintenance never holds these back
SERVER_FIX = "broker and core are running"  # also in the fix of a node's silence when it is the only node there is
# the one fix step, by cause: a phrase that step must contain and that no other cause's step contains
FIX = {"node_offline": "powered and on the network", "failed": "Restart the edge service",
       "adapter_error": "Restart the edge service", "device_missing": "plugged in",
       "permission_denied": "access to the device", "device_unreachable": "cable and power",
       "picture_frozen": "Unplug the camera", "degraded": "Wait a few minutes", "no_data": "is connected",
       "clock_suspect": "Set the node's clock", "delivery_backlog": "network between the node and the server",
       "ingest_silent": SERVER_FIX, "server_clock": "check the date and time"}
# why a settings command was refused -> a phrase its fix step has; none of them points at "remote settings", which are
# on whenever a node can refuse at all (a command that ran out of time with them off is the one that does)
PUSH_FIX = {"invalid_setting": "this node supports", "unsupported": "this node supports", "expired": "node's clock",
            "failed": "edge service's log", "no_key": "command key"}
SENSORS = {"n1": ["cam", "gps"], "n2": ["cam"], "n3": ["sdr", "gps"], "n4": ["cam"], "n5": ["gps"]}


def at(s):
    return T0 + timedelta(seconds=s)


def ident(node, sensor, cause):
    return hashlib.sha256("\0".join((node, sensor, cause)).encode()).hexdigest()[:16]


def bad_cause(state, error):
    if error == "PermissionError":
        return "permission_denied"
    if error in ("FileNotFoundError", "NotADirectoryError"):
        return "device_missing"
    if error in ("ConnectionError", "TimeoutError", "ConnectionRefusedError"):  # not a bare OSError: a full disk too
        return "device_unreachable"  # a restart of the edge does not fix an unplugged or unreachable device
    if error == "PictureFrozen":
        return "picture_frozen"
    if error:
        return "adapter_error"
    return "failed" if state == "failed" else "degraded"


class Ref:
    """What the list must say, from the full record of what arrived (nothing is ever forgotten here).

    Written from one principle, not from the module's code: ABSENCE OF EVIDENCE IS NEVER EVIDENCE OF RECOVERY.
    * A node or sensor that went silent stays on the list until something from it ARRIVES (arrival order, never a
      time): the row remembers the arrival it was raised on (`wit`), and a row with no news since is never moved
      towards clearing, whatever core did meanwhile.
    * Core's own time is not observed time. A hold counts only seconds the list watched (`held`: a sum of the
      intervals between runs, where an interval across a step or a gap counts for nothing); a step back moves what
      was stored with it. Silence of a node is judged from when core resumed looking.
    * After core was away, the list says "checking" for every node it has not heard from since, for one silence window.
    * Nodes that went silent together are one server item.
    """

    def __init__(self):
        # in arrival order: dicts node, sensor, kind ("h" health, "s" status), state, error, backlog, recv
        self.arr = []
        self.known = {}  # node -> its newest arrival, kept after retention removes its rows
        self.seq = 0
        self.alive = None  # when the list last ran
        self.resume = None  # when core was last away, and the arrivals before that (by `seq`)
        self.before = set()
        self.cmds = {}  # node -> [[state, reason, issued, seen]] of its settings commands that are not pending
        self.audits = []  # [node, time core recorded a deferral, arrivals so far, seen], in the order recorded
        # `seen`: the list has run since the record. A time core wrote is on core's clock of then: the list takes a
        # copy when it first sees the record (a record ahead of its clock is counted from now), and a step back of
        # core's clock moves the copies with it, as it moves every time the list keeps. Ref reads no other time
        # of a record.
        self.noted = {}  # node -> when core last recorded one (it records one an hour)
        self.rows = {}  # (node, sensor, cause) -> {"first", "held": seconds watched in the clear hold or None, "wit"}
        self.ign = {}  # (node, sensor, cause) -> expiry
        self.maint = {}  # (node, sensor or "") -> expiry of a maintenance (a stored time: a step back moves it)
        self.unheard = set()  # (node, sensor or ""): not heard from since core resumed, within the window
        self.pending = set()  # the nodes the list could not speak for after its last run

    def arrived(self, **a):
        self.seq += 1
        a["seq"] = self.seq
        self.arr.append(a)
        self.known[a["node"]] = a

    def eff(self, a):
        """When an arrival counts as received for silence: before a gap in core it counts from the end of the gap."""
        return self.resume if self.resume is not None and a["seq"] in self.before else a["recv"]

    def rebased(self, a):
        return self.resume is not None and a["seq"] in self.before

    def tick(self, now, stand_in=False):
        """The list runs at `now`. `stand_in`: it stands for the 30 s runs of a stretch that was not evaluated."""
        dt = 0 if self.alive is None else now - self.alive
        back = not stand_in and dt < -STEP
        counted = dt if stand_in or (not back and dt <= GAP) else 0  # time core did not watch counts for nothing
        for r in self.rows.values():
            if r["held"] is not None:
                r["held"] += counted
            if back:
                r["first"] += dt
        if back:
            for a in self.audits:
                if a[3]:
                    a[1] += dt
            for cmds in self.cmds.values():
                for c in cmds:
                    if c[3]:
                        c[2] += dt
            self.ign = {k: e + dt for k, e in self.ign.items()}
            self.maint = {k: e + dt for k, e in self.maint.items()}
            if self.resume is not None:
                self.resume += dt
        if not stand_in:
            for a in self.audits:
                a[3], a[1] = True, (a[1] if a[3] or a[1] <= now + STEP else now)
            for cmds in self.cmds.values():
                for c in cmds:
                    c[3], c[2] = True, (c[2] if c[3] or c[2] <= now + STEP else now)
            ahead = bool(self.arr) and self.arr[-1]["seq"] not in self.before and self.arr[-1]["recv"] - now > GAP
            if (self.alive is not None and abs(dt) > GAP) or ahead:
                self.resume, self.before = now, {a["seq"] for a in self.arr}
        self.alive = now

    def prune(self, now, age):
        self.arr = [a for a in self.arr if now - a["recv"] <= age]

    def deferred(self, node, now):
        last = self.noted.get(node)
        if last is None or not 0 <= now - last < DEFER_NOTE:
            self.noted[node] = now
            self.audits.append([node, now, self.seq, False])

    def remote_off(self, node):
        """Does the node's current report say remote settings are off (its last status to arrive, if any is left)?"""
        stat = [a for a in self.arr if a["node"] == node and a["kind"] == "s"]
        return bool(stat) and stat[-1]["remote"] is False

    def push_reason(self, node):
        """The reason of the newest command that raises `push_refused` (none for one that ran out of time)."""
        off = self.remote_off(node)
        for state, reason, _, _ in reversed(self.cmds.get(node, [])):
            if state == "rejected" or (state == "expired" and off):
                return reason
        return None

    def episode(self, reps, now):
        since, bad, gap, until = self.eff(reps[-1]), 0, 0, now
        for a in reversed(reps):
            span = max(0, until - self.eff(a))  # reports from before a gap in core count from its end
            until = min(until, self.eff(a))
            if a["state"] in ("failed", "degraded"):
                bad, gap, since = bad + span, 0, self.eff(a)
            else:
                gap += span
                if gap >= FLAP:
                    break
        return since, bad

    def maxseq(self, n):
        """The last arrival of the node, whatever its age: what it must send more of to have reported since."""
        return max((a["seq"] for a in self.arr if a["node"] == n), default=None)

    def last_bad(self, n, s):
        """Is the newest health report of the sensor, whatever its age, failed or degraded?"""
        reps = [a for a in self.arr if a["node"] == n and a["kind"] == "h" and a["sensor"] == s]
        return bool(reps) and reps[-1]["state"] in ("failed", "degraded")

    def life(self, n, now):
        """The arrival that counts as the node's last sign of life: its newest. A health report from a sensor that is
        not listed and is older than the window is no sign of life (the node's statuses are)."""
        mine = [a for a in self.arr if a["node"] == n]
        alive = [a for a in mine if a["kind"] == "s" or a["recv"] >= now - WINDOW
                 or any(k[:2] == (n, a["sensor"]) for k in self.rows) or self.last_bad(n, a["sensor"])]
        return (alive or mine)[-1] if mine else None

    def wanted(self, now):
        w, silent, live, pend = {}, [], 0, set()
        clock = {n for n in set(self.known) | {a[0] for a in self.audits} if self.clock_item(n, now)}
        resumed = self.resume is not None and now - self.resume <= STALE
        for n in sorted(set(self.known) | {a[0] for a in self.audits}):
            mine = [a for a in self.arr if a["node"] == n]
            if mine:
                newest = self.life(n, now)
                last = self.eff(newest)
                if now - last <= RECENT:
                    live += 1
                if resumed and self.rebased(newest) and not self.maintained(n, "", now):
                    pend.add((n, ""))
                if now - last > STALE:
                    w[n, "", "node_offline"] = (last + STALE, None, self.maxseq(n))
                    if n not in clock and not self.maintained(n, "", now):  # a node in maintenance is no evidence
                        # a node that went quiet before a gap is grouped by its real last arrival
                        silent.append((n, newest["recv"] if self.rebased(newest) else last, self.rebased(newest)))
                stat = [a for a in mine if a["kind"] == "s"]
                if stat and stat[-1]["backlog"] >= BACKLOG:
                    since = self.eff(stat[-1])
                    for a in reversed(stat[-48:]):
                        if a["backlog"] < BACKLOG:
                            break
                        since = self.eff(a)
                    w[n, "", "delivery_backlog"] = (since, None, None)
                elif not stat:  # retention removed its statuses: nothing has said the backlog is gone
                    w.update(self.standing(lambda k, n=n: k == (n, "", "delivery_backlog")))
                for s in sorted({a["sensor"] for a in mine if a["kind"] == "h"} | {k[1] for k in self.rows
                                                                                      if k[0] == n and k[1]}):
                    reps = [a for a in mine if a["kind"] == "h" and a["sensor"] == s]
                    if not any(k[:2] == (n, s) for k in self.rows) and not self.last_bad(n, s):
                        # a sensor not yet listed, whose last word was not bad, must be in the window
                        reps = [a for a in reps if a["recv"] >= now - WINDOW]
                    reps = reps[-50:]
                    if not reps:  # retention removed its reports: what was raised for it stands
                        w.update(self.standing(lambda k, n=n, s=s: k[:2] == (n, s)))
                        continue
                    head = reps[-1]
                    if head["state"] in ("failed", "degraded"):
                        since, bad = self.episode(reps, now)
                        w[n, s, bad_cause(head["state"], head["error"])] = (since, bad, None)
                    elif head["state"] != "disabled" and now - self.eff(head) > STALE:
                        w[n, s, "no_data"] = (self.eff(head) + STALE, None, head["seq"])
                    if resumed and head["state"] not in ("failed", "degraded", "disabled") and self.rebased(head) \
                            and not self.maintained(n, "", now) and not self.maintained(n, s, now):
                        pend.add((n, s))
                if n in self.cmds:
                    state, _, issued, _ = self.cmds[n][-1]
                    if (state == "rejected" or (state == "expired" and self.remote_off(n))) \
                            and now - issued <= COMMAND_WINDOW:
                        w[n, "", "push_refused"] = (issued, None, None)
            elif n in self.known:  # retention removed every event of it: it has not reported since
                if (n, "", "node_offline") in self.rows:
                    w[n, "", "node_offline"] = (self.rows[n, "", "node_offline"]["first"], None, None)
                w.update(self.standing(lambda k, n=n: k[0] == n and (k[1] or k[2] == "delivery_backlog")))
            # the node's newest record; a node with an event stored since it has its clock right again
            noted = [(a[1], a[2]) for a in self.audits if a[0] == n]
            if noted and now - noted[-1][0] <= CLOCK_WINDOW \
                    and not any(a["node"] == n and a["seq"] > noted[-1][1] for a in self.arr):
                w[n, "", "clock_suspect"] = (noted[-1][0], None, None)
        server = self.together(silent, live)
        if server:
            w["", "", "ingest_silent"] = server
        if len(clock) >= 2 and len(clock) >= FRACTION * len(set(self.known) | clock):
            # several nodes deferred at once: core's own clock is behind, not each node's clock wrong
            w["", "", "server_clock"] = (min(w[n, "", "clock_suspect"][0] for n in clock), None, None)
        self.unheard = pend
        return w

    def maintained(self, n, sensor, now):
        return self.maint.get((n, sensor), float("-inf")) > now

    def clock_item(self, n, now):
        noted = [(a[1], a[2]) for a in self.audits if a[0] == n]
        return bool(noted) and now - noted[-1][0] <= CLOCK_WINDOW \
            and not any(a["node"] == n and a["seq"] > noted[-1][1] for a in self.arr)

    def together(self, silent, live):
        """Silent nodes whose last signs of life lie within TOGETHER of each other, at least 2 and at least half of the
        live nodes, and not all of them already listed on their own (then they are not newly silent)."""
        best = []
        for _, start, before in silent:  # arrivals are compared only within one side of a gap in core
            group = [x for x in silent if x[2] == before and 0 <= x[1] - start <= TOGETHER]
            if len(group) > len(best):
                best = group
        if len(best) < 2 or len(best) < FRACTION * live \
                or all((x[0], "", "node_offline") in self.rows for x in best):
            return None
        # from before a gap: silent, as far as the list can say, from the end of the gap
        return ((self.resume if best[0][2] else min(x[1] for x in best)) + STALE, None, sorted(x[0] for x in best))

    def standing(self, which):
        return {k: (r["first"], None, None) for k, r in self.rows.items() if which(k) and r["held"] is None}

    def evaluate(self, now):
        self.tick(now)
        w = self.wanted(now)
        for key, (since, bad, wit) in w.items():
            if key in self.rows:
                self.rows[key]["held"] = None
                if wit is not None:
                    self.rows[key]["wit"] = wit
                    if key[2] == "ingest_silent":
                        self.rows[key]["seqs"] = {m: self.maxseq(m) for m in wit}
            elif (bad if bad is not None else max(0, now - since)) >= RAISE.get(key[2], 0):
                self.rows[key] = {"first": min(since, now), "held": None, "wit": wit}
                if key[2] == "ingest_silent":
                    self.rows[key]["seqs"] = {m: self.maxseq(m) for m in wit}
        for key in list(self.rows):
            if key in w:
                continue
            row = self.rows[key]
            if key[2] in SILENT and not self.reported_now(key, row, now):
                continue  # nothing has arrived from it: absence of news clears nothing
            if row["held"] is None:
                row["held"] = 0
            elif row["held"] >= CLEAR:
                del self.rows[key]
                self.ign.pop(key, None)
        for key in [k for k, e in self.ign.items() if e <= now]:
            del self.ign[key]
        # unheard, and nothing about it on the list as it now stands
        self.pending = {n for n, s in self.unheard if (n, "", "node_offline") not in self.rows
                        and (n, s, "no_data") not in self.rows and (n, "", "clock_suspect") not in self.rows}

    def reported_now(self, key, row, now):
        """Has anything arrived from what the row is about since it was raised (by arrival number, not by time)?"""
        n, s, cause = key
        if row["wit"] is None:
            return True
        if cause == "node_offline":
            return (self.maxseq(n) or -1) > row["wit"]
        if cause == "no_data":
            reps = [a for a in self.arr if a["node"] == n and a["kind"] == "h" and a["sensor"] == s]
            return bool(reps) and reps[-1]["seq"] > row["wit"]
        return any((self.maxseq(m) or -1) > row["seqs"][m] for m in row["wit"])

    def shown(self, now):
        """(visible items by key, suppressed count by node, nodes_seen, checking) after the list is brought up to
        date. Suppressed nodes that went silent together are counted under the server item (node "")."""
        self.evaluate(now)
        held = {k for k, r in self.rows.items() if r["held"] is not None}
        silent = {k[0] for k in self.rows if k[2] == "node_offline" and k not in held}
        clock = {k[0] for k in self.rows if k[2] == "clock_suspect" and k not in held}
        under = {m for k, r in self.rows.items() if k[2] == "ingest_silent" for m in r["wit"]}
        if ("", "", "server_clock") in self.rows and ("", "", "server_clock") not in held:
            under_clock = clock  # their clock items stand under core's clock item
        else:
            under_clock = set()
        items, suppressed = {}, {}
        for key in self.rows:
            n, _, cause = key
            if cause == "node_offline" and (key in held or n in clock):
                continue  # in its hold, or merged into the clock item
            if cause == "clock_suspect" and key not in held and n in under_clock:
                suppressed[""] = suppressed.get("", 0) + 1
                continue
            if n in silent and not (cause == "clock_suspect" and key not in held):
                if n in under or n in under_clock:
                    suppressed[""] = suppressed.get("", 0) + 1
                    continue
                if cause != "node_offline":
                    suppressed[n] = suppressed.get(n, 0) + 1
                    continue
            items[key] = self.rows[key]
        seen = {a["node"] for a in self.arr} | {k[0] for k in self.rows if k[0]}  # present, or still on the list
        return items, suppressed, len(seen)


class World:
    def __init__(self, seed, path):
        self.rnd = random.Random(seed)
        # 0 anything; 1 outages of several nodes; 2 core away; 3 core's clock steps; 4 all of it; 5 steps x faults
        self.mode = seed % 6
        self.path = str(path)
        self.core = CoreService(self.path, profile="production")
        self.att = Attention(self.core)
        self.ref = Ref()
        self.t = 0
        self.off = dict.fromkeys(SENSORS, 0)  # each node's clock minus core's
        self.remote = dict.fromkeys(SENSORS, True)  # what each node's status says about remote settings
        self.dead = set()  # nodes that send nothing (power lost), or all of them (the broker is down)
        self.n = 0
        self.ids = {}
        self.last = None
        # what the checks may rely on without the reference: what arrived, and when the list was last watching
        self.arrivals = dict.fromkeys(SENSORS, 0)
        self.heard = {}  # node -> arrivals at the last check
        self.covered = set()  # nodes that had their own silence item at the last check
        self.watched = None  # the time of the last check (or of the stretch stood in for)
        self.disc = None  # when core last resumed (a gap either way, or receipts ahead of its clock)
        self.disc_seen = set()  # nodes heard from since
        self.disc_known = set()  # nodes known when it resumed
        self.top = 0  # arrivals so far

    # -- the node side
    def send(self, node, sensor, kind, stamp, meta):
        self.n += 1
        e = make_event(sensor_id=sensor, node_id=node, event_type=kind, when=at(stamp), adapter="synthetic",
                       synthetic=True, event_id=f"fz-{self.n:08d}", metadata=meta, retention_category="long")
        return self.core.ingest(json.dumps(e.to_dict()), at(self.t))

    def health(self, node, sensor, state, error):
        if node in self.dead:
            return
        stamp = self.t + self.off[node]
        meta = {"state": state, "error": error, "consecutive_failures": 0}
        out = self.send(node, sensor, "sensor.health", stamp, meta)
        self.record(out, node, sensor, "h", state, error, 0, stamp)

    def status(self, node, backlog):
        if node in self.dead:
            return
        stamp = self.t + self.off[node]
        out = self.send(node, f"{node}-supervisor", "node.status", stamp,
                        {"remote_settings": self.remote[node], "commands_refused": 0, "spool_backlog": backlog})
        self.record(out, node, f"{node}-supervisor", "s", None, None, backlog, stamp, self.remote[node])

    def record(self, out, node, sensor, kind, state, error, backlog, stamp, remote=None):
        if stamp > self.t + 3600:
            assert out == "deferred"
            self.ref.deferred(node, self.t)
        else:
            assert out == "accepted"
            self.ref.arrived(node=node, sensor=sensor, kind=kind, state=state, error=error, backlog=backlog,
                             recv=self.t, remote=remote)
            self.arrivals[node] += 1
            self.top += 1

    def heartbeat(self):
        """Every node that is up says it is alive, as an edge does every few minutes."""
        for node in sorted(SENSORS):
            self.status(node, 0)
            for sensor in SENSORS[node]:
                self.health(node, sensor, "ok", None)

    # -- one random step
    def scenario(self):
        """Moves of the scenario families: outages of several nodes, core away, core's clock stepping."""
        r, m, roll = self.rnd, self.mode, self.rnd.random()
        if m == 5:
            return self.steps_with_faults(roll)
        if m in (1, 4) and roll < 0.30:
            self.heartbeat()
        elif m in (1, 4) and roll < 0.40:  # power lost at some nodes, or the broker down for all of them
            self.dead = set(r.sample(sorted(SENSORS), r.choice([1, 2, 2, 3, 5])))
        elif m in (1, 4) and roll < 0.48:
            self.dead = set()
        elif m in (2, 4) and 0.50 <= roll < 0.56:  # core away: restarted after minutes to days, or suspended
            self.core.close()
            self.t += r.choice([400, 700, 1800, 3 * 3600, 86400, 2 * 86400, 9 * 86400])
            self.core = CoreService(self.path, profile="production")
            self.att = Attention(self.core)
            self.ref.noted = {}
        elif m in (2, 4) and 0.56 <= roll < 0.60:
            self.t += r.choice([301, 900, 5000, 172800, 10 * 86400])
        elif m in (3, 4) and 0.70 <= roll < 0.78:  # core's clock is behind: several nodes' stamps look far ahead
            for node in r.sample(sorted(SENSORS), r.choice([2, 3, 5])):
                if node not in self.dead:
                    self.send(node, "cam", "sensor.health", self.t + r.randint(3700, 40000),
                              {"state": "ok", "error": None, "consecutive_failures": 0})
                    self.ref.deferred(node, self.t)
        elif m in (3, 4) and 0.60 <= roll < 0.70:  # core's clock stepped, either way, 1 minute to 2 days
            self.t += r.choice([-1, 1]) * r.choice([60, 200, 600, 3000, 3 * 3600, 86400, 172800])
        else:
            return False
        return True

    def steps_with_faults(self, roll):
        """Family 5: core's clock stepped either way (seconds to two days) in the middle of every kind of fault: power
        lost at a node, a node's clock far ahead (deferred events), the broker down for all, a backlog, a refused
        command, an ignore, the retention sweep, core restarted. Each step is followed by silence, reports, or both."""
        r = self.rnd
        if roll < 0.12:  # a node's clock far ahead: core defers its events, as often as it notes them
            for node in r.sample(sorted(SENSORS), r.choice([1, 1, 2, 5])):
                if node not in self.dead:
                    self.send(node, "cam", "sensor.health", self.t + r.randint(3700, 40000),
                              {"state": "ok", "error": None, "consecutive_failures": 0})
                    self.ref.deferred(node, self.t)
            if r.random() < 0.4:  # core's clock steps back before the list has seen the record
                self.t -= r.choice([600, 3000, 86400])
        elif roll < 0.22:  # power lost at some nodes (or the broker down for all of them), or restored
            self.dead = set(r.sample(sorted(SENSORS), r.choice([0, 1, 2, 5]))) if r.random() < 0.7 else set()
        elif roll < 0.40:  # core's clock steps
            self.t += r.choice([-1, -1, 1]) * r.choice([5, 60, 200, 600, 1500, 3000, 3 * 3600, 86400, 172800])
        elif roll < 0.46:
            node = r.choice(sorted(SENSORS))
            if r.random() < 0.4:  # a refusal, then a change that ran out of time while the node has remote settings off
                self.command(node, r.choice(["invalid_setting", "unsupported", "expired", "failed", "no_key"]))
                self.t += 1
                self.remote[node] = False
                self.status(node, 0)
                self.t += 1
                self.command(node, "ran_out")
            else:
                self.command(node)
            if r.random() < 0.4:  # ... or before it has seen the command
                self.t -= r.choice([600, 3000, 86400])
        elif roll < 0.54:
            self.heartbeat()
        elif roll < 0.58:
            self.status(r.choice(sorted(SENSORS)), r.choice([150, 500]))  # a backlog
        elif roll < 0.62:
            self.ignore() if self.rnd.random() < 0.6 else self.maintain()
        elif roll < 0.66:
            self.prune(r.choice([86400, 2 * 86400]))
        elif roll < 0.70:
            self.core.close()
            self.core = CoreService(self.path, profile="production")
            self.att = Attention(self.core)
            self.ref.noted = {}
        else:
            return False
        return True

    def step(self):
        r, node = self.rnd, self.rnd.choice(sorted(SENSORS))
        if self.mode and self.scenario():
            self.t += r.randint(1, 20)
            return
        roll = r.random()
        if roll < 0.30:
            sensor = r.choice(SENSORS[node])
            state = r.choices(["ok", "degraded", "failed", "recovered", "disabled"], [40, 20, 25, 5, 5])[0]
            error = r.choice([None, None, "RuntimeError", "PermissionError", "FileNotFoundError", "OSError",
                              "ConnectionError", "TimeoutError", "PictureFrozen"]) \
                if state in ("degraded", "failed") else None
            self.health(node, sensor, state, error)
        elif roll < 0.42:
            self.remote[node] = r.random() < 0.7
            self.status(node, r.choice([0, 0, 5, 150, 500]))
        elif roll < 0.47:
            # the node's clock steps (the first: a node that booted with no clock, in 1970)
            self.off[node] = r.choice([-1_600_000_000, -86000, -3000, -500, -50, 0, 0, 200, 3000])
        elif roll < 0.51:
            if node not in self.dead:
                self.send(node, "cam", "sensor.health", self.t + r.randint(3700, 40000),
                          {"state": "ok", "error": None, "consecutive_failures": 0})
                self.ref.deferred(node, self.t)
        elif roll < 0.54:
            self.t -= r.randint(1, 600)  # core's own clock steps back
        elif roll < 0.58:
            self.att = Attention(self.core)  # a restart of the list
        elif roll < 0.60:
            self.core.close()
            self.core = CoreService(self.path, profile="production")  # a restart of core: it forgets what it noted
            self.att = Attention(self.core)
            self.ref.noted = {}
        elif roll < 0.64:
            self.prune(r.choice([86400, 2 * 86400, 3 * 86400]))
        elif roll < 0.72:
            self.ignore() if r.random() < 0.6 else self.maintain()
        elif roll < 0.76:
            self.unignore() if r.random() < 0.6 else self.end_maintenance()
        elif roll < 0.80:
            self.t += r.choice([400, 1000, 5000, 100000])  # core was away, or its clock was set forward
        elif roll < 0.83:
            self.command(node)
        elif roll < 0.85:
            ahead = r.choice([400, 10800])  # core's clock ran ahead while it stored a report, and is then put right
            self.t += ahead
            self.status(node, 0)
            self.t -= ahead
        else:
            self.advance(r.choice([10, 15, 30, 60, 120, 300, 700, 1000, 2000, 5000, 100000, 700000]))
            return
        self.t += self.rnd.randint(1, 20)

    def advance(self, dt):
        if dt > 1500:  # the list is brought up to date every 30 s in a running core: not skipped across a long silence
            for part in (30, 1170, 300):  # the last is the longest debounce: what a gap left bad is raised by then
                self.t += part
                self.check()
            dt -= 1500
        self.t += dt
        stamp = self.t - 30  # a running core has evaluated the list up to just before now
        self.att.note_alive(at(stamp))
        self.ref.tick(stamp, stand_in=True)
        self.watched = stamp

    def prune(self, age):
        """The real sweep, with every category kept for `age` seconds (it counts health and status from receipt)."""
        if self.ref.resume is not None and self.t - self.ref.resume <= STALE + 60:
            return  # known limit: a sweep right after core was away for longer than the retention loses a silent node
        if self.ref.arr and not any(self.t - x["recv"] <= age for x in self.ref.arr):
            return  # known limit: a sweep that empties the events restarts the row numbers, and a deferral record
            # (it names the newest row of its day) then outlives the fix by up to one clock window (attention.py, ORDER)
        self.core._retention = RetentionPolicy({**DEFAULT_RETENTION, "short": age / 86400, "long": age / 86400})
        self.core.apply_retention(at(self.t))
        self.ref.prune(self.t, age)

    def command(self, node, outcome=None):
        seq = self.core.queue_command(node, {"adapters": {"cam": {"enabled": False}}}, at(self.t), "admin")
        outcome = outcome or self.rnd.choice(
            ["applied", "invalid_setting", "unsupported", "expired", "failed", "no_key", "ran_out"])
        if outcome in ("applied", "ran_out"):  # ran out of time: core's own expiry, no reason
            state = "applied" if outcome == "applied" else "expired"
            with self.core.db:
                self.core.db.execute("UPDATE node_commands SET state=? WHERE node_id=? AND seq=?", (state, node, seq))
            self.ref.cmds.setdefault(node, []).append([state, None, self.t, False])
        else:
            self.core.fail_command(node, seq, outcome, at(self.t))
            self.ref.cmds.setdefault(node, []).append(["rejected", outcome, self.t, False])

    def ignore(self):
        found = [i for g in self.last["nodes"] for i in g["issues"] if not i["ignored"]]
        if found:
            i = self.rnd.choice(found)
            hours = self.rnd.choice(IGNORE_HOURS)
            self.att.ignore(i["id"], hours, at(self.t), "admin")
            self.ref.ign[i["node"] or "", i["sensor"] or "", i["cause"]] = self.t + hours * 3600

    def maintain(self):
        node, sensor = self.rnd.choice(sorted(SENSORS)), self.rnd.choice(["", ""] + ["cam", "gps", "sdr"])
        minutes = self.rnd.choice([MAINTENANCE_MINUTES[0], 30, MAINTENANCE_MINUTES[2], MAINTENANCE_MINUTES[1]])
        try:
            self.att.maintain(node, sensor, minutes, at(self.t), "admin")
        except KeyError:  # nothing of it stored (yet, or any more): refused, as the API does
            return
        self.ref.maint[node, sensor] = self.t + minutes * 60

    def end_maintenance(self):
        if self.ref.maint:
            node, sensor = self.rnd.choice(sorted(self.ref.maint))
            self.att.end_maintenance(node, sensor, at(self.t), "admin")
            del self.ref.maint[node, sensor]

    def maint_view(self, items, suppressed, now):
        """What maintenance does to the list (docs/DEPLOYMENT.md): its targets' items leave the list and are counted,
        whatever is not in NOT_HELD; a node's maintenance also takes the count of what stood under its
        silence, unless a silence or clock item of the node stays. Written from the rule, not the module."""
        on = {k: e for k, e in self.ref.maint.items() if e > now}
        held, kept, sup = dict.fromkeys(on, 0), {}, dict(suppressed)
        for key, v in items.items():
            n, sensor, cause = key
            scope = (n, "") if (n, "") in on else (n, sensor) if sensor and (n, sensor) in on else None
            if scope and cause not in NOT_HELD:
                held[scope] += 1
            else:
                kept[key] = v
        for n, sensor in on:
            if sensor == "" and sup.get(n) and not any(k[0] == n and k[2] in ("node_offline", "clock_suspect")
                                                       for k in kept):
                held[n, ""] += sup.pop(n)
        return kept, sup, held, on

    def maintained_now(self, n, now, sensor=None):
        """Is the node (whole), or its sensor, in maintenance at `now` according to the reference?"""
        return self.ref.maintained(n, "", now) or (sensor is not None and self.ref.maintained(n, sensor, now))

    def unignore(self):
        found = [i for g in self.last["nodes"] for i in g["issues"] if i["ignored"]]
        if found:
            i = self.rnd.choice(found)
            self.att.unignore(i["id"], at(self.t), "admin")
            self.ref.ign.pop((i["node"] or "", i["sensor"] or "", i["cause"]), None)

    # -- compare and assert
    def check(self):
        now = self.t
        assert reference(self.core, at(now)) == at(now)  # a production core is always on the wall clock
        self.watch(now)
        out = self.att.report(at(now))
        self.last = out
        items, suppressed, seen = self.ref.shown(now)
        items, suppressed, held, on = self.maint_view(items, suppressed, now)
        assert [(m["node"], m["sensor"] or "", m["until"], m["by"], m["held"]) for m in out["maintenance"]] == \
            [(n, sn, format_ts(at(e)), "admin", held[n, sn]) for (n, sn), e in sorted(on.items())]
        assert all(m["text"].startswith("In maintenance until ") and "\n" not in m["text"] and m["text"].endswith("Z.")
                   for m in out["maintenance"])
        self.held = sum(held.values())
        got = {}
        for g in out["nodes"]:
            for i in g["issues"]:
                got[i["node"] or "", i["sensor"] or "", i["cause"]] = i
        extra, missing = sorted(set(got) - set(items)), sorted(set(items) - set(got))
        assert not extra and not missing, f"t={now}: only in the list {extra}, only in the reference {missing}"
        for key, i in got.items():
            assert i["id"] == ident(*key) and self.ids.setdefault(key, i["id"]) == i["id"]
            assert i["first_seen"] == format_ts(at(items[key]["first"])), (key, i["first_seen"], items[key]["first"])
            assert i["ignored"] == (key in self.ref.ign), key
            if key[2] == "push_refused":
                reason = self.ref.push_reason(key[0])
                if reason is None:  # ran out of time with remote settings off: that is the step
                    assert "remote settings are on" in i["fix"], (key, i["fix"])
                else:
                    assert PUSH_FIX[reason] in i["fix"] and "remote settings" not in i["fix"], (key, i["fix"])
                assert not any(p in i["fix"] for c, p in FIX.items() if c != "clock_suspect"), key
                assert i["severity"] == "warning"
                continue
            assert (i["severity"] == "error") == (key[2] in ERRORS) and FIX[key[2]] in i["fix"], key
            # the only node there is may be silent because of the server: its step says so; with others it does not
            lone = key[2] == "node_offline" and seen == 1
            assert lone == (SERVER_FIX in i["fix"]) or key[2] == "ingest_silent", key
            # likewise a lone node's clock item: its clock may be right and core's behind, so the step names the server
            lone_clock = key[2] == "clock_suspect" and seen == 1
            assert lone_clock == (FIX["server_clock"] in i["fix"]) or key[2] == "server_clock", key
            assert not any(FIX[c] in i["fix"] for c in FIX if c != key[2] and FIX[c] not in FIX[key[2]]
                           and FIX[key[2]] not in FIX[c] and not (lone and c == "ingest_silent")
                           and not (lone_clock and c == "server_clock")), key
            assert (i["sensor"] is None) == (key[1] == "")
            assert (i["node"] is None) == (key[0] == "")
        assert {g["node"] or "": g["suppressed"] for g in out["nodes"] if g["suppressed"]} == suppressed
        assert {g["node"] or "" for g in out["nodes"]} == {k[0] for k in items} | set(suppressed)
        active = [i for i in got.values() if not i["ignored"]]
        pending = self.ref.pending
        # never "clear" while anything stands, ignored or not: an ignored error is still an error
        assert out["status"] == ("attention" if active else "checking" if pending else "ignored" if got else "clear")
        assert (out["checking"] is not None) == bool(pending), (out["checking"], pending)
        if pending:
            until = format_ts(at(self.ref.resume + STALE))
            assert out["checking"]["nodes"] == len(pending) and out["checking"]["until"] == until, out["checking"]
            assert until[11:19] in out["checking"]["text"] and "\n" not in out["checking"]["text"]
        else:
            assert out["checking"] is None
        assert out["counts"] == {"error": sum(i["severity"] == "error" for i in active),
                                 "warning": sum(i["severity"] == "warning" for i in active),
                                 "ignored": len(got) - len(active), "suppressed": sum(suppressed.values()),
                                 "maintenance": len(on)}
        assert out["nodes_seen"] == seen
        order = [(min((0 if i["severity"] == "error" else 1 for i in g["issues"] if not i["ignored"]), default=2),
                  g["node"] or "") for g in out["nodes"]]
        assert order == sorted(order)
        self.invariants(out, got, now)

    def watch(self, now):
        """What the checks know of core's own running without the reference: was the list watching, or away."""
        away = self.watched is not None and abs(now - self.watched) > GAP
        if away:
            stored = {n for (n,) in self.core.db.execute("SELECT DISTINCT node_id FROM events")}  # not all pruned away
            self.disc, self.disc_seen, self.disc_known = now, set(), stored
        self.watched = now

    def invariants(self, out, got, now):
        """Things that must hold whatever the reference says: the principle, from what arrived (never from a time)."""
        own = {n for (n, _, cause) in got if cause in ("node_offline", "clock_suspect") and n}
        server = any(cause in ("ingest_silent", "server_clock") for (_, _, cause) in got)
        for n, count in self.arrivals.items():
            if count == self.heard.get(n):  # nothing arrived from it since the last check
                if n in self.covered and not self.maintained_now(n, now):
                    assert n in own or server, f"t={now}: {n} was silent, sent nothing, and is no longer listed"
            elif n in self.disc_known:
                self.disc_seen.add(n)
        self.heard = dict(self.arrivals)
        self.covered = {n for n in own if n in {k[0] for k in got if k[2] == "node_offline"}}
        if out["status"] == "clear":  # never "all well" about a node not heard from since core resumed
            unheard = self.disc_known - self.disc_seen - {k[0] for k in self.ref.rows} \
                - {n for n in SENSORS if self.maintained_now(n, now)}
            assert self.disc is None or not unheard or now - self.disc > STALE, \
                f"t={now}: clear {unheard} unheard since core resumed at {self.disc}"
        # a stored time is never ahead of the list's own clock (a step back must not leave them in the future)
        stored = self.core.db.execute("SELECT first_seen, clear_since FROM attention_issues").fetchall()
        assert all(v is None or parse_ts(v) <= at(now + STEP) for row in stored for v in row), \
            stored  # a step of <= 1 s is not one
        for n, newest in self.ref.known.items():
            last = self.ref.eff(newest)
            if now - last > STALE:  # silent: never clear, never lost: the node's item, its clock's or the server's
                mine = [i for (node, _, cause), i in got.items()
                        if node == n and cause in ("node_offline", "clock_suspect")]
                assert mine or server or self.reported_since_raise(n) or self.maintained_now(n, now), \
                    f"t={now}: silent {n} has no item"
                assert not mine or out["status"] != "clear"  # even when every item of it is ignored
            for s in SENSORS[n]:  # a sensor failing without a break for longer than any debounce is covered
                reps = [a for a in self.ref.arr if a["node"] == n and a["sensor"] == s and a["kind"] == "h"]
                if not any(k[:2] == (n, s) for k in self.ref.rows) and not self.ref.last_bad(n, s):
                    # a sensor not on the list whose last word was not bad: a week's reports
                    reps = [a for a in reps if a["recv"] >= now - WINDOW]
                if not reps:
                    continue
                tail = []
                for a in reversed(reps):
                    if a["state"] not in ("failed", "degraded"):
                        break
                    tail.append(a)
                if tail and now - min(self.ref.eff(a) for a in tail) > 300 and now - last <= STALE \
                        and not self.maintained_now(n, now, s):
                    own_items = [i for (node, sen, _), i in got.items() if node == n and sen == s]
                    since = min(self.ref.eff(a) for a in tail)
                    assert own_items or any(c in ("node_offline", "clock_suspect") for (node, _, c) in got
                                            if node == n) or server, \
                        f"t={now}: {n}/{s} has been failing since {since} and is not listed"
        # the suppressed count is exactly the stored items that no line shows and no merge or hold explains
        rows = self.core.db.execute("SELECT issue_id, node_id, cause, clear_since FROM attention_issues").fetchall()
        hidden_offline = [r for r in rows if r[2] == "node_offline" and (r[3] is not None or any(
            x[1] == r[1] and x[2] == "clock_suspect" and x[3] is None for x in rows))]
        assert len(rows) == len(got) + out["counts"]["suppressed"] + len(hidden_offline) + self.held
        for g in out["nodes"]:
            if g["suppressed"]:
                assert any(i["cause"] in ("node_offline", "clock_suspect", "ingest_silent", "server_clock")
                           for i in g["issues"])

    def reported_since_raise(self, n):
        """A node can be silent without an item only in its clear hold: it had reported (a hold is only ever started
        by a report) or it has not been silent for the window since the list resumed."""
        return self.ref.rows.get((n, "", "node_offline"), {}).get("held") is not None \
            or self.ref.rebased(self.ref.known[n]) or n in self.ref.pending


@pytest.mark.parametrize("seed", range(SCENARIOS))
def test_the_list_matches_the_reference_after_every_step(seed, tmp_path):
    w = World(seed, tmp_path / "core.db")
    try:
        w.check()
        for _ in range(STEPS):
            w.step()
            w.check()
    finally:
        w.core.close()
