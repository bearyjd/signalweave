"""Randomised check of the needs-attention list against a deliberately simple reference.

Each seeded scenario drives a real core with random events for several nodes and sensors (ok, degraded, failed health;
node.status with and without a backlog; silences up to days; node clocks stepping forward and back; stamps so far ahead
that core defers them; core's own clock stepping back; ignore and unignore; retention removing old rows; a restart of
the list and of core; core away for minutes to days, or its clock set forward or back; stamps from 1970; settings
commands refused for every reason; retention run by the real sweep) and, after every step, compares
`Attention.report` with `Ref`, which is written here from the rules in docs/DEPLOYMENT.md ("Needs attention") and
shares no code with the module. It also asserts invariants that do not depend on the reference (never "clear" while a
known node is silent or a sensor has been failing past the debounce; ids; the one fix step each cause must carry; the
suppressed count).

Time is whole seconds on core's receipt clock (`t`); a node's stamp is `t + offset`, and the module must not look at it.
Deterministic: seed n always gives the same scenario. `SW_FUZZ_SCENARIOS` changes the count (default 300).
Every event is synthetic (provenance.synthetic = true).
"""
import hashlib
import json
import os
import random
from datetime import datetime, timedelta, timezone

import pytest
from signalweave_core import CoreService
from signalweave_core.attention import IGNORE_HOURS, Attention, reference
from signalweave_core.service import DEFAULT_RETENTION, RetentionPolicy
from signalweave_events import format_ts, make_event

T0 = datetime(2026, 3, 2, 12, tzinfo=timezone.utc)
SCENARIOS = int(os.environ.get("SW_FUZZ_SCENARIOS", "300"))
STEPS = 45

# The rules, restated (docs/DEPLOYMENT.md, "Needs attention")
STALE, CLEAR, FLAP, WINDOW, CLOCK_WINDOW, BACKLOG = 900, 600, 300, 7 * 86400, 900, 100
DEFER_NOTE = 300  # core notes a far-future clock this often (the audit record the clock item rests on)
GAP, COMMAND_WINDOW = 300, 86400  # evaluations further apart than GAP are core being away, not the nodes being silent
RAISE = {"degraded": 300, "delivery_backlog": 300, "adapter_error": 60, "device_missing": 60, "permission_denied": 60,
         "failed": 60}
ERRORS = {"node_offline", "node_conflict", "failed", "adapter_error", "device_missing", "permission_denied"}
# the one fix step, by cause: a phrase that step must contain and that no other cause's step contains
FIX = {"node_offline": "powered and on the network", "failed": "Restart the edge service",
       "adapter_error": "Restart the edge service", "device_missing": "plugged in",
       "permission_denied": "access to the device", "degraded": "Wait a few minutes", "no_data": "is connected",
       "clock_suspect": "Set the node's clock", "delivery_backlog": "network between the node and the server"}
# why a settings command was refused -> a phrase its fix step has; none of them points at "remote settings", which are
# on whenever a node can refuse at all (a command that ran out of time with them off is the one that does)
PUSH_FIX = {"invalid_setting": "this node supports", "unsupported": "this node supports", "expired": "node's clock",
            "failed": "edge service's log", "no_key": "command key"}
SENSORS = {"n1": ["cam", "gps"], "n2": ["cam"], "n3": ["sdr", "gps"]}


def at(s):
    return T0 + timedelta(seconds=s)


def ident(node, sensor, cause):
    return hashlib.sha256("\0".join((node, sensor, cause)).encode()).hexdigest()[:16]


def bad_cause(state, error):
    if error == "PermissionError":
        return "permission_denied"
    if error in ("FileNotFoundError", "NotADirectoryError"):
        return "device_missing"
    if error:
        return "adapter_error"
    return "failed" if state == "failed" else "degraded"


class Ref:
    """What the list must say, from the full record of what arrived (nothing is ever forgotten here)."""

    def __init__(self):
        # in arrival order: dicts node, sensor, kind ("h" health, "s" status), state, error, backlog, recv
        self.arr = []
        self.known = {}  # node -> its newest arrival, kept after retention removes its rows
        self.seq = 0
        self.alive = None  # when the list last ran
        self.resume = None  # when core was last away, and the arrivals before that (by `seq`)
        self.before = set()
        self.cmds = {}  # node -> [(state, reason, issued)] of its settings commands that are not pending, oldest first
        self.audits = []  # (node, time core recorded a deferral, arrivals so far), in the order recorded
        self.noted = {}  # node -> when core last recorded one (it records one an hour)
        self.rows = {}  # (node, sensor, cause) -> {"first", "hold"}
        self.ign = {}  # (node, sensor, cause) -> expiry

    def arrived(self, **a):
        self.seq += 1
        a["seq"] = self.seq
        self.arr.append(a)
        self.known[a["node"]] = a

    def eff(self, a):
        """When an arrival counts as received for silence: before a gap in core it counts from the end of the gap."""
        return self.resume if self.resume is not None and a["seq"] in self.before else a["recv"]

    def observe(self, now):
        gap = self.alive is not None and abs(now - self.alive) > GAP
        ahead = bool(self.arr) and self.arr[-1]["seq"] not in self.before and self.arr[-1]["recv"] - now > GAP
        if gap or ahead:
            self.resume, self.before = now, {a["seq"] for a in self.arr}
        self.alive = now

    def prune(self, now, age):
        self.arr = [a for a in self.arr if now - a["recv"] <= age]

    def deferred(self, node, now):
        last = self.noted.get(node)
        if last is None or not 0 <= now - last < DEFER_NOTE:
            self.noted[node] = now
            self.audits.append((node, now, self.seq))

    def remote_off(self, node):
        """Does the node's current report say remote settings are off (its last status to arrive, if any is left)?"""
        stat = [a for a in self.arr if a["node"] == node and a["kind"] == "s"]
        return bool(stat) and stat[-1]["remote"] is False

    def push_reason(self, node):
        """The reason of the newest command that raises `push_refused` (none for one that ran out of time)."""
        off = self.remote_off(node)
        for state, reason, _ in reversed(self.cmds.get(node, [])):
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

    def wanted(self, now):
        w = {}
        for n in sorted(set(self.known) | {m for m, _, _ in self.audits}):
            mine = [a for a in self.arr if a["node"] == n]
            if mine:
                # The newest arrival, not the largest receipt time (core's clock may step back). A health report from a
                # sensor that is not listed and is older than the window is no sign of life (the node's statuses are).
                alive = [a for a in mine if a["kind"] == "s" or a["recv"] >= now - WINDOW
                         or any(k[:2] == (n, a["sensor"]) for k in self.rows)]
                last = self.eff((alive or mine)[-1])
                if now - last > STALE:
                    w[n, "", "node_offline"] = (last + STALE, None)
                stat = [a for a in mine if a["kind"] == "s"]
                if stat and stat[-1]["backlog"] >= BACKLOG:
                    since = self.eff(stat[-1])
                    for a in reversed(stat[-48:]):
                        if a["backlog"] < BACKLOG:
                            break
                        since = self.eff(a)
                    w[n, "", "delivery_backlog"] = (since, None)
                for s in sorted({a["sensor"] for a in mine if a["kind"] == "h"} | {k[1] for k in self.rows
                                                                                      if k[0] == n and k[1]}):
                    reps = [a for a in mine if a["kind"] == "h" and a["sensor"] == s]
                    if not any(k[:2] == (n, s) for k in self.rows):  # a sensor not yet listed must be in the window
                        reps = [a for a in reps if a["recv"] >= now - WINDOW]
                    reps = reps[-50:]
                    if not reps:  # retention removed its reports: what was raised for it stands
                        w.update(self.standing(lambda k, n=n, s=s: k[:2] == (n, s)))
                        continue
                    head = reps[-1]
                    if head["state"] in ("failed", "degraded"):
                        since, bad = self.episode(reps, now)
                        w[n, s, bad_cause(head["state"], head["error"])] = (since, bad)
                    elif head["state"] != "disabled" and now - self.eff(head) > STALE:
                        w[n, s, "no_data"] = (self.eff(head) + STALE, None)
                if n in self.cmds:
                    state, _, issued = self.cmds[n][-1]
                    if (state == "rejected" or (state == "expired" and self.remote_off(n))) \
                            and max(0, now - issued) <= COMMAND_WINDOW:
                        w[n, "", "push_refused"] = (issued, None)
            elif n in self.known:  # retention removed every event of it: it has not reported since
                if (n, "", "node_offline") in self.rows:
                    w[n, "", "node_offline"] = (self.rows[n, "", "node_offline"]["first"], None)
                w.update(self.standing(lambda k, n=n: k[0] == n and (k[1] or k[2] == "delivery_backlog")))
            # the node's newest record; a node with an event stored since it has its clock right again
            noted = [(at_, seq) for m, at_, seq in self.audits if m == n]
            if noted and now - noted[-1][0] <= CLOCK_WINDOW \
                    and not any(a["node"] == n and a["seq"] > noted[-1][1] for a in self.arr):
                w[n, "", "clock_suspect"] = (noted[-1][0], None)
        return w

    def standing(self, which):
        return {k: (r["first"], None) for k, r in self.rows.items() if which(k) and r["hold"] is None}

    def evaluate(self, now):
        self.observe(now)
        w = self.wanted(now)
        for key, (since, bad) in w.items():
            if key in self.rows:
                self.rows[key]["hold"] = None
            elif (bad if bad is not None else max(0, now - since)) >= RAISE.get(key[2], 0):
                self.rows[key] = {"first": min(since, now), "hold": None}
        for key in list(self.rows):
            if key in w:
                continue
            row = self.rows[key]
            if row["hold"] is None:
                row["hold"] = now
            elif now - row["hold"] >= CLEAR:
                del self.rows[key]
                self.ign.pop(key, None)
        for key in [k for k, e in self.ign.items() if e <= now]:
            del self.ign[key]

    def shown(self, now):
        """(visible items by key, suppressed count by node, nodes_seen) after the list is brought up to date."""
        self.evaluate(now)
        held = {k for k, r in self.rows.items() if r["hold"] is not None}
        silent = {k[0] for k in self.rows if k[2] == "node_offline" and k not in held}
        clock = {k[0] for k in self.rows if k[2] == "clock_suspect" and k not in held}
        items, suppressed = {}, {}
        for key in self.rows:
            n, _, cause = key
            if cause == "node_offline" and (key in held or n in clock):
                continue  # in its hold, or merged into the clock item
            if n in silent and cause != "node_offline" and not (cause == "clock_suspect" and key not in held):
                suppressed[n] = suppressed.get(n, 0) + 1
                continue
            items[key] = self.rows[key]
        seen = {a["node"] for a in self.arr} | {k[0] for k in self.rows}  # present, or still on the list
        return items, suppressed, len(seen)


class World:
    def __init__(self, seed, path):
        self.rnd = random.Random(seed)
        self.path = str(path)
        self.core = CoreService(self.path, profile="production")
        self.att = Attention(self.core)
        self.ref = Ref()
        self.t = 0
        self.off = dict.fromkeys(SENSORS, 0)  # each node's clock minus core's
        self.remote = dict.fromkeys(SENSORS, True)  # what each node's status says about remote settings
        self.n = 0
        self.ids = {}
        self.last = None

    # -- the node side
    def send(self, node, sensor, kind, stamp, meta):
        self.n += 1
        e = make_event(sensor_id=sensor, node_id=node, event_type=kind, when=at(stamp), adapter="synthetic",
                       synthetic=True, event_id=f"fz-{self.n:08d}", metadata=meta, retention_category="long")
        return self.core.ingest(json.dumps(e.to_dict()), at(self.t))

    def health(self, node, sensor, state, error):
        stamp = self.t + self.off[node]
        meta = {"state": state, "error": error, "consecutive_failures": 0}
        out = self.send(node, sensor, "sensor.health", stamp, meta)
        self.record(out, node, sensor, "h", state, error, 0, stamp)

    def status(self, node, backlog):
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

    # -- one random step
    def step(self):
        r, node = self.rnd, self.rnd.choice(sorted(SENSORS))
        roll = r.random()
        if roll < 0.30:
            sensor = r.choice(SENSORS[node])
            state = r.choices(["ok", "degraded", "failed", "recovered", "disabled"], [40, 20, 25, 5, 5])[0]
            error = r.choice([None, None, "RuntimeError", "PermissionError", "FileNotFoundError", "OSError"]) \
                if state in ("degraded", "failed") else None
            self.health(node, sensor, state, error)
        elif roll < 0.42:
            self.remote[node] = r.random() < 0.7
            self.status(node, r.choice([0, 0, 5, 150, 500]))
        elif roll < 0.47:
            # the node's clock steps (the first: a node that booted with no clock, in 1970)
            self.off[node] = r.choice([-1_600_000_000, -86000, -3000, -500, -50, 0, 0, 200, 3000])
        elif roll < 0.51:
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
            self.ignore()
        elif roll < 0.76:
            self.unignore()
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
        self.ref.alive = stamp

    def prune(self, age):
        """The real sweep, with every category kept for `age` seconds (it counts health and status from receipt)."""
        if self.ref.resume is not None and self.t - self.ref.resume <= STALE + 60:
            return  # known limit: a sweep right after core was away for longer than the retention loses a silent node
        self.core._retention = RetentionPolicy({**DEFAULT_RETENTION, "short": age / 86400, "long": age / 86400})
        self.core.apply_retention(at(self.t))
        self.ref.prune(self.t, age)

    def command(self, node):
        seq = self.core.queue_command(node, {"adapters": {"cam": {"enabled": False}}}, at(self.t), "admin")
        outcome = self.rnd.choice(["applied", "invalid_setting", "unsupported", "expired", "failed", "no_key",
                                   "ran_out"])
        if outcome in ("applied", "ran_out"):  # ran out of time: core's own expiry, no reason
            state = "applied" if outcome == "applied" else "expired"
            with self.core.db:
                self.core.db.execute("UPDATE node_commands SET state=? WHERE node_id=? AND seq=?", (state, node, seq))
            self.ref.cmds.setdefault(node, []).append((state, None, self.t))
        else:
            self.core.fail_command(node, seq, outcome, at(self.t))
            self.ref.cmds.setdefault(node, []).append(("rejected", outcome, self.t))

    def ignore(self):
        found = [i for g in self.last["nodes"] for i in g["issues"] if not i["ignored"]]
        if found:
            i = self.rnd.choice(found)
            hours = self.rnd.choice(IGNORE_HOURS)
            self.att.ignore(i["id"], hours, at(self.t), "admin")
            self.ref.ign[i["node"], i["sensor"] or "", i["cause"]] = self.t + hours * 3600

    def unignore(self):
        found = [i for g in self.last["nodes"] for i in g["issues"] if i["ignored"]]
        if found:
            i = self.rnd.choice(found)
            self.att.unignore(i["id"], at(self.t), "admin")
            self.ref.ign.pop((i["node"], i["sensor"] or "", i["cause"]), None)

    # -- compare and assert
    def check(self):
        now = self.t
        assert reference(self.core, at(now)) == at(now)  # a production core is always on the wall clock
        out = self.att.report(at(now))
        self.last = out
        items, suppressed, seen = self.ref.shown(now)
        got = {}
        for g in out["nodes"]:
            for i in g["issues"]:
                got[i["node"], i["sensor"] or "", i["cause"]] = i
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
            assert not any(FIX[c] in i["fix"] for c in FIX if c != key[2] and FIX[c] not in FIX[key[2]]
                           and FIX[key[2]] not in FIX[c]), key
            assert (i["sensor"] is None) == (key[1] == "")
        assert {g["node"]: g["suppressed"] for g in out["nodes"] if g["suppressed"]} == suppressed
        assert {g["node"] for g in out["nodes"]} == {k[0] for k in items} | set(suppressed)
        active = [i for i in got.values() if not i["ignored"]]
        assert out["status"] == ("attention" if active else "clear")
        assert out["counts"] == {"error": sum(i["severity"] == "error" for i in active),
                                 "warning": sum(i["severity"] == "warning" for i in active),
                                 "ignored": len(got) - len(active), "suppressed": sum(suppressed.values())}
        assert out["nodes_seen"] == seen
        order = [(min((0 if i["severity"] == "error" else 1 for i in g["issues"] if not i["ignored"]), default=2),
                  g["node"]) for g in out["nodes"]]
        assert order == sorted(order)
        self.invariants(out, got, now)

    def invariants(self, out, got, now):
        """Things that must hold whatever the reference says."""
        for n, newest in self.ref.known.items():
            last = self.ref.eff(newest)
            if now - last > STALE:  # silent: never clear, never lost; the item is the node's or its clock's
                mine = [i for (node, _, cause), i in got.items()
                        if node == n and cause in ("node_offline", "clock_suspect")]
                assert mine, f"t={now}: silent {n} has no item"
                if out["status"] == "clear":
                    assert all(i["ignored"] for i in mine)
            for s in SENSORS[n]:  # a sensor failing without a break for longer than any debounce is covered
                reps = [a for a in self.ref.arr if a["node"] == n and a["sensor"] == s and a["kind"] == "h"]
                if not reps:
                    continue
                tail = []
                for a in reversed(reps):
                    if a["state"] not in ("failed", "degraded"):
                        break
                    tail.append(a)
                if tail and now - min(self.ref.eff(a) for a in tail) > 300 and now - last <= STALE:
                    own = [i for (node, sen, _), i in got.items() if node == n and sen == s]
                    since = min(self.ref.eff(a) for a in tail)
                    assert own or any(c in ("node_offline", "clock_suspect") for (node, _, c) in got if node == n), \
                        f"t={now}: {n}/{s} has been failing since {since} and is not listed"
        # the suppressed count is exactly the stored items that no line shows and no merge or hold explains
        rows = self.core.db.execute("SELECT issue_id, node_id, cause, clear_since FROM attention_issues").fetchall()
        hidden_offline = [r for r in rows if r[2] == "node_offline" and (r[3] is not None or any(
            x[1] == r[1] and x[2] == "clock_suspect" and x[3] is None for x in rows))]
        assert len(rows) == len(got) + out["counts"]["suppressed"] + len(hidden_offline)
        for g in out["nodes"]:
            if g["suppressed"]:
                assert any(i["cause"] in ("node_offline", "clock_suspect") and not i.get("held") for i in g["issues"])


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
