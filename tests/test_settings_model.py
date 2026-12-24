"""Random orders of settings commands, with a real core and a real node (ADR-0010, ADR-0031). Synthetic, no broker.

The rule: once everything is answered, each sensor is as the last person or ended consent left it, unless that command
itself ran out or was refused. Each seed is one run; the seed is in the name of the test that fails."""
import json
import random
from datetime import timedelta

import pytest
from signalweave_core import CoreService
from signalweave_core import mqtt_ingest as mi
from signalweave_core import privacy_surface as ps
from signalweave_core.service import StillWaiting, TooManyCommands, sort_key
from signalweave_events import format_ts
from test_sensor_options import KEY, Rig, stand_ins  # noqa: F401 (a fixture)

SENSORS = ("porch-cam", "porch-gps", "porch-wx")
CHOICES = {"porch-cam": ("installed", "front", "back"), "porch-gps": ("installed", "gpsd"),
           "porch-wx": ("installed", "absent")}


class World:
    def __init__(self, seed, path):
        self.rng = rng = random.Random(seed)
        self.path, self.core, self.rig = path, CoreService(":memory:"), Rig(path)
        (path / "porch.key").write_bytes(KEY)
        self.down, self.up = [], []  # commands on their way to the node, answers and reports on their way to core
        self.away = rng.random() < 0.5
        self.want = {}  # (kind, sensor) -> (the command that said it, what it said); None: either will do
        self.seen_stops = set()
        if rng.random() < 0.4:
            self.released_rows()
        away, self.away = self.away, False
        for _ in range(2):
            self.node(10)
            self.deliver(everything=True)
            ps.consent_sweep(self.core, self.now)
        for sensor in SENSORS[:2]:
            ps.set_consent(self.core, "porch", sensor, 30, self.now, "ann")
        self.away = away

    @property
    def now(self):
        return self.rig.now

    # -- what people do --
    def change(self):
        rng, settings = self.rng, {}
        if rng.random() < 0.12:
            sensor = rng.choice(SENSORS)
            settings["options"] = {sensor: rng.choice(CHOICES[sensor])}
        rest = [s for s in SENSORS if s not in settings.get("options", {})]
        if not settings or rng.random() < 0.3:
            off = rng.random() < 0.3
            settings["adapters"] = {s: {"enabled": not off and rng.random() < 0.6}
                                    for s in rng.sample(rest, rng.randint(1, len(rest)))}
        if rng.random() < 0.05:
            settings.setdefault("adapters", {})["porch-ghost"] = {"enabled": True}  # the node refuses all of it
        return settings

    def push(self):
        settings = self.change()
        if real := self.core.real_choices("porch", settings):
            settings["real"] = real
        try:
            self.said(self.core.queue_command("porch", settings, self.now, "ann"), settings)
        except (StillWaiting, TooManyCommands):
            pass

    def said(self, seq, settings):
        for sensor, change in settings.get("adapters", {}).items():
            self.want["adapters", sensor] = seq, change["enabled"]
            if not change["enabled"]:
                self.want["options", sensor] = None  # an "off" ends a choice that waits
        for sensor, name in settings.get("options", {}).items():
            self.want["options", sensor] = seq, name

    def released_rows(self):
        """What a server of the version before had queued: it sent every row and put none in order."""
        first = int(self.now.timestamp()) - 50
        for seq in range(first, first + self.rng.randint(2, 5)):
            settings = {"adapters": {s: {"enabled": self.rng.random() < 0.5}
                                     for s in self.rng.sample(SENSORS, self.rng.randint(1, 2))}}
            sent = self.rng.random() < 0.5
            with self.core.db:
                self.core.db.execute(
                    "INSERT INTO node_commands VALUES (?,?,?,?,?,'ann','pending',NULL,?)",
                    (seq, "porch", json.dumps(settings), sort_key(format_ts(self.now)),
                     sort_key(format_ts(self.now + timedelta(hours=1))), format_ts(self.now) if sent else None))
            if sent and self.rng.random() < 0.6:
                from signalweave_events.commands import sign
                self.down.append(sign(KEY, {
                    "v": 1, "id": "c" * 32, "node": "porch", "seq": seq, "set": settings,
                    "expires": f"{self.now + timedelta(hours=1):%Y-%m-%dT%H:%M:%SZ}"}))
            self.said(seq, settings)

    def consent(self, what):
        sensor = self.rng.choice(SENSORS[:2])
        records = ps._records(self.core)
        record = records.get(f"porch/{sensor}")
        if what == "end":
            if record:
                record["deadline"] = format_ts(self.now)
                with self.core.db:
                    ps._put(self.core, "consents", records)
        elif what == "clear":
            if record:
                ps.clear_consent(self.core, "porch", sensor, self.now, "ann")
        else:
            ps.set_consent(self.core, "porch", sensor, 30, self.now, "ann")

    # -- what the machines do --
    def sweep(self):
        ps.consent_sweep(self.core, self.now)
        for key, record in ps._records(self.core).items():
            sensor = key.split("/")[1]
            if record.get("seq") and (sensor, record["seq"]) not in self.seen_stops:
                self.seen_stops.add((sensor, record["seq"]))
                self.want["options", sensor] = None
                if (self.want.get(("adapters", sensor)) or (0, True))[1]:
                    self.want["adapters", sensor] = None  # if it is renewed before the stop arrives: on or off

    def publish(self, lost):
        sent = []
        mi.publish_commands(self.core, self.path, lambda _t, raw: sent.append(raw), self.now)
        for raw in sent:
            if not self.away and self.rng.random() >= lost:
                self.down += [raw] * self.rng.choice((1, 1, 1, 2))

    def node(self, seconds):
        self.rig.clock += seconds
        self.rig.mono += seconds
        if not self.away:
            self.rig.t.commands += self.down
            self.down = []
            self.up += self.rig.tick(0)

    def restart(self):
        clock, mono = self.rig.clock, self.rig.mono
        self.rig = Rig(self.path)
        self.rig.clock, self.rig.mono = clock, mono

    def deliver(self, everything=False):
        """A node sends again what was not acknowledged: nothing is lost for good, but it can be late."""
        rng, late = self.rng, []
        if rng.random() < 0.3:
            rng.shuffle(self.up)
        for event in self.up:
            if not everything and rng.random() < 0.3:
                late.append(event)
                continue
            for _ in range(rng.choice((1, 1, 2))):
                self.core.ingest(json.dumps(event), self.now)
        self.up = late

    def step(self):
        rng = self.rng
        what = rng.random()
        if what < 0.45:
            for _ in range(rng.choice((1, 1, 2, 3, 4))):
                self.push()
        elif what < 0.70:
            self.consent(rng.choice(("end", "end", "renew", "clear")))
        elif what < 0.80:
            self.away = not self.away
        elif what < 0.83:
            self.restart()
        if rng.random() < 0.6:
            self.sweep()
        if rng.random() < 0.7:
            self.publish(0.3)
        if len(self.down) > 1 and rng.random() < 0.2:
            rng.shuffle(self.down)
        self.node(rng.choice((1, 5, 31, 31, 31, 31, 400)) if rng.random() < 0.98 else 5000)
        self.deliver()

    def settle(self):
        self.away = False
        quiet = 0
        for _ in range(60):
            self.sweep()
            self.publish(0)
            self.node(31)
            self.deliver(everything=True)
            pending = any(c["state"] == "pending" for c in self.core.commands(1000))
            ended = [k for k, r in ps._records(self.core).items() if r["state"] == "expired" and not r["stopped"]]
            if pending or ended:
                quiet = 0
                if not pending:
                    self.node(ps.RETRY_MAX_S)  # core waits before it sends a stop again
            elif (quiet := quiet + 1) > 11:  # a health report comes every 300 s: is one of them running again?
                return
        raise AssertionError("it does not come to an end")

    # -- the rule --
    def check(self):
        core = self.core
        commands = {c["seq"]: c for c in core.commands(1000)}
        again = {d["again"]: d["seq"] for _, kind, d in core.audit_log() if kind == "node.command.queued" and
                 "again" in d}
        ended = {k.split("/")[1] for k, r in ps._records(core).items() if r["state"] == "expired"}
        for sensor in ended:
            assert sensor in self.rig.node.disabled, f"the consent of {sensor} has ended"
        for (kind, sensor), wanted in self.want.items():
            if wanted is None or sensor == "porch-ghost" or sensor in ended:
                continue
            seq, value = wanted
            while commands[seq]["result"] == "replaced":
                assert seq in again, f"{kind} {sensor}={value} was dropped"
                seq = again[seq]
            assert commands[seq]["state"] != "pending"
            if commands[seq]["state"] != "applied":
                continue  # it ran out, or was refused
            now = (sensor not in self.rig.node.disabled if kind == "adapters"
                   else self.rig.node.remote.state.running(sensor))
            assert now == value, f"{kind} {sensor}={value}"
        assert core.verify_audit()


@pytest.mark.parametrize("seed", range(200))
def test_each_sensor_ends_as_the_last_person_or_ended_consent_left_it(seed, tmp_path):
    world = World(seed, tmp_path)
    for _ in range(world.rng.randint(4, 25)):
        world.step()
    world.settle()
    world.check()


# -- the orders that once ended wrong ----------------------------------------------------------------------
def adapters(**said):
    return {"adapters": {f"porch-{s}": {"enabled": on} for s, on in said.items()}}


def finish(core, rig, path):
    """The node is there again, and everything gets through."""
    for _ in range(12):
        mi.publish_commands(core, path, lambda _t, raw: rig.t.commands.append(raw), rig.now)
        for event in rig.tick(31):
            core.ingest(json.dumps(event), rig.now)
    assert not [c for c in core.commands() if c["state"] == "pending"]
    return {s.removeprefix("porch-") for s in rig.node.disabled}


@pytest.fixture
def pair(tmp_path):
    (tmp_path / "porch.key").write_bytes(KEY)
    rig, core = Rig(tmp_path), CoreService(":memory:")
    for _ in range(2):
        for event in rig.tick():
            core.ingest(json.dumps(event), rig.now)
        ps.consent_sweep(core, rig.now)
    return core, rig, tmp_path


@pytest.mark.parametrize("by", ["ann", "consent-expiry"])
@pytest.mark.parametrize("pushes, off", [
    ([adapters(cam=True), adapters(cam=False, gps=True), adapters(gps=False)], {"cam", "gps"}),
    ([adapters(cam=True), adapters(wx=True), adapters(gps=True, wx=False), adapters(gps=False)], {"wx", "gps"})])
def test_what_is_left_as_an_off_is_not_undone_by_what_was_said_before_it(pushes, off, by, pair):
    core, rig, path = pair
    for settings in pushes:
        core.queue_command("porch", settings, rig.now, by if settings == adapters(gps=False) else "ann")
    assert finish(core, rig, path) == off


@pytest.mark.parametrize("sent", [False, True])
def test_the_rows_of_the_released_version_are_put_in_order(sent, pair):
    core, rig, path = pair
    first = int(rig.now.timestamp()) - 9
    for n, settings in enumerate((adapters(wx=False), adapters(gps=True), adapters(gps=False))):
        core.db.execute("INSERT INTO node_commands VALUES (?,?,?,?,?,'ann','pending',NULL,?)", (
            first + n, "porch", json.dumps(settings), sort_key(format_ts(rig.now)),
            sort_key(format_ts(rig.now + timedelta(hours=1))), format_ts(rig.now) if sent else None))
    core.db.commit()
    assert finish(core, rig, path) == {"wx", "gps"}


def test_a_lost_row_of_the_released_version_does_not_undo_what_the_node_applied_after_it(pair):
    core, rig, path = pair
    first = int(rig.now.timestamp()) - 9
    for n, settings in enumerate((adapters(cam=True, gps=False), adapters(cam=False, wx=True))):
        core.db.execute("INSERT INTO node_commands VALUES (?,?,?,?,?,'ann','pending',NULL,?)", (
            first + n, "porch", json.dumps(settings), sort_key(format_ts(rig.now)),
            sort_key(format_ts(rig.now + timedelta(hours=1))), format_ts(rig.now)))
    core.db.commit()
    core.ingest(json.dumps(rig.node._command_result(rig.now, first + 1, "applied", None).to_dict()), rig.now)
    (left,) = [c for c in core.commands() if c["state"] == "pending"]
    assert left["settings"] == adapters(gps=False)


def end_consent(core, rig, sensor="porch-cam"):
    ps.set_consent(core, "porch", sensor, 30, rig.now, "ann")
    records = ps._records(core)
    records[f"porch/{sensor}"]["deadline"] = format_ts(rig.now)
    with core.db:
        ps._put(core, "consents", records)
    ps.consent_sweep(core, rig.now)


@pytest.mark.parametrize("again", [
    lambda c, now: ps.set_consent(c, "porch", "porch-cam", 30, now, "ann"),
    lambda c, now: ps.clear_consent(c, "porch", "porch-cam", now, "ann")])
@pytest.mark.parametrize("said", [adapters(cam=False), adapters(cam=False, wx=False), adapters(cam=False, wx=True)])
@pytest.mark.parametrize("first", [True, False])
def test_what_a_person_switched_off_stays_off_when_the_consent_is_renewed(first, said, again, pair):
    core, rig, path = pair
    if first:
        core.queue_command("porch", said, rig.now, "ann")
    end_consent(core, rig)
    if not first:
        core.queue_command("porch", said, rig.now, "ann")
    again(core, rig.now)
    assert "cam" in finish(core, rig, path)


@pytest.mark.parametrize("first", [True, False])
@pytest.mark.parametrize("said", [{**adapters(cam=False), "x": "refused"}, {**adapters(cam=False), "x": "expired"}])
def test_an_ended_consent_ends_in_an_off_also_when_that_of_a_person_fails(first, said, pair):
    core, rig, path = pair
    how, settings = said["x"], {"adapters": dict(said["adapters"])}
    if how == "refused":
        settings["adapters"]["porch-ghost"] = {"enabled": False}
    if first:
        core.queue_command("porch", settings, rig.now, "ann")
    end_consent(core, rig)
    if not first:
        core.queue_command("porch", settings, rig.now, "ann")
    if how == "expired":
        rig.clock += 3700
        core.due_commands(rig.now)
    for _ in range(3):
        off = finish(core, rig, path)
        rig.clock += ps.RETRY_MAX_S
        ps.consent_sweep(core, rig.now)
    assert "cam" in off and ps._records(core)["porch/porch-cam"]["stopped"]


def test_a_choice_is_not_given_a_new_hour_each_time_an_off_goes_ahead_of_it(pair):
    core, rig, path = pair
    asked = rig.now
    core.queue_command("porch", {"options": {"porch-cam": "front"}, "real": ["porch-cam"]}, asked, "ann")
    for _ in range(4):
        rig.clock += 1200
        core.queue_command("porch", adapters(gps=False), rig.now, "ann")  # the node is away
        core.due_commands(rig.now)
    choices = [c for c in core.commands() if c["settings"].get("options")]
    assert {c["issued"] for c in choices} == {sort_key(format_ts(asked))}  # nor is it shown as new
    assert {c["state"] for c in choices} == {"expired"} and rig.now - asked == timedelta(minutes=80)
    finish(core, rig, path)
    assert rig.node.remote.state.running("porch-cam") == "installed"


def test_the_states_are_those_that_every_released_version_can_show(pair):
    core, rig, path = pair
    for settings in (adapters(cam=True), adapters(cam=False), adapters(wx=True)):
        core.queue_command("porch", settings, rig.now, "ann")
    core.fail_command("porch", core.commands()[0]["seq"], "too_large", rig.now)
    rows = set(core.db.execute("SELECT state, reason FROM node_commands").fetchall())
    assert rows == {("expired", "replaced"), ("pending", None), ("rejected", "too_large")}
    assert {(c["result"], c["reason"]) for c in core.commands()} == {
        ("replaced", None), ("no_answer", None), ("refused", "too_large")}
