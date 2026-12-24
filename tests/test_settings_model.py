"""Random orders of settings commands, with a real core and a real node (ADR-0010, ADR-0031). Synthetic, no broker.

The rules, once everything is answered:
- each sensor is as the last command that was carried out says, in the order in which they were given;
- a command ran out only if its time was over, was refused only for a reason, and disappeared only for an "off" (a later
  one, or one that says the same);
- a choice that the node crashed with three times is given up, and only such a one, but never one that is not real for
  an installed sensor that is.
Each seed is one run; the seed is in the name of the test that fails."""
import json
import random
from datetime import timedelta

import pytest
from signalweave_core import CoreService
from signalweave_core import mqtt_ingest as mi
from signalweave_core import privacy_surface as ps
from signalweave_core.service import StillWaiting, TooManyCommands, Unrevertable, sort_key
from signalweave_events import format_ts, parse_ts
from signalweave_events.commands import sign, starts_real
from test_sensor_options import (  # noqa: F401 (stand_ins is a fixture)
    BASE,
    KEY,
    OPTIONS,
    REAL_CAM,
    SIMULATED,
    SQUARE,
    Rig,
    stand_ins,
)

SENSORS = ("porch-cam", "porch-gps", "porch-wx")
CHOICES = {"porch-cam": ("installed", "front", "back", "simulated"), "porch-gps": ("installed", "gpsd"),
           "porch-wx": ("installed", "absent")}


class World:
    def __init__(self, seed, path):
        self.rng = rng = random.Random(seed)
        self.real = rng.random() < 0.5  # whether the installed camera is
        self.text = (REAL_CAM if self.real else BASE) + OPTIONS + SIMULATED
        self.path, self.core, self.rig = path, CoreService(":memory:"), Rig(path, self.text)
        self.applied, self.fell, self.crashes = {}, {}, {}  # seq -> when; sensor -> when; sensor -> since it was chosen
        self.steps, self.wrong, self.checked = 0, [], set()
        self.watch()
        (path / "porch.key").write_bytes(KEY)
        self.down, self.up = [], []  # commands on their way to the node, answers and reports on their way to core
        self.away = rng.random() < 0.5
        self.want = {}  # (kind, sensor) or ("zones", sensor, choice) -> [(the command that said it, what it said)]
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
        if rng.random() < 0.5:
            self.push({"options": {"porch-cam": rng.choice(CHOICES["porch-cam"][1:])}})
        self.away = away

    @property
    def now(self):
        return self.rig.now

    # -- what people do --
    def change(self):
        rng, settings = self.rng, {}
        if rng.random() < 0.15:
            return {"zones": {"porch-cam": [{"name": f"z{rng.randrange(1000)}", "polygon": SQUARE}]}}
        if rng.random() < 0.25:
            sensor = rng.choice(SENSORS)
            settings["options"] = {sensor: rng.choice(CHOICES[sensor])}
        rest = [s for s in SENSORS if s not in settings.get("options", {})]
        if not settings or rng.random() < 0.3:
            off = rng.random() < 0.3
            settings["adapters"] = {s: {"enabled": not off and rng.random() < 0.6}
                                    for s in rng.sample(rest, rng.randint(1, len(rest)))}
        if rng.random() < 0.1:  # the node refuses all of it
            settings.setdefault("adapters", {})["porch-ghost"] = {"enabled": rng.random() < 0.3}
        return settings

    def push(self, settings=None):
        settings = settings or self.change()
        if real := self.core.real_choices("porch", settings):
            settings["real"] = real
        try:
            self.said(self.core.queue_command("porch", settings, self.now, "ann"), settings)
        except (StillWaiting, TooManyCommands):
            pass

    def said(self, seq, settings):
        for sensor, change in settings.get("adapters", {}).items():
            self.want.setdefault(("adapters", sensor), []).append((seq, change["enabled"]))
        for sensor, name in settings.get("options", {}).items():
            self.want.setdefault(("options", sensor), []).append((seq, name))
        for sensor, zones in settings.get("zones", {}).items():
            (raw,) = self.core.db.execute("SELECT settings FROM node_commands WHERE seq=?", (seq,)).fetchone()
            choice = json.loads(raw).get("zones_for", {}).get(sensor, "installed")
            self.want.setdefault(("zones", sensor, choice), []).append((seq, zones))

    def watch(self):
        """Judge each answer of the node by what it knows at that moment."""
        node = self.rig.node
        apply, state = node._apply_settings, node.remote.state

        def real(choice):
            return starts_real(choice.name, choice.adapter, choice.synthetic)

        def judged(settings, now, events, seq=0):
            here = {s: state.running(s) for s in SENSORS}
            fits = ("porch-ghost" not in settings.get("adapters", {})
                    and all(settings.get("zones_for", {}).get(s, "installed") == here[s]
                            for s in settings.get("zones", {}))
                    and set(settings.get("real", ())) == {  # if core has no list just now, it takes all for real
                        s for s, n in settings.get("options", {}).items() if real(node.options.choices(s)[n])})
            answer = apply(settings, now, events, seq)
            if answer != (("applied", None) if fits else ("rejected", "invalid_setting")):
                self.wrong.append((settings, here, answer))
            if answer[0] == "applied":
                self.steps += 1
                self.applied[seq] = self.steps
                self.crashes.update({s: 0 for s, n in settings.get("options", {}).items() if n != here[s]})
            return answer
        node._apply_settings = judged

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
                self.said(record["seq"], {"adapters": {sensor: {"enabled": False}}})

    def publish(self, lost):
        sent = []
        mi.publish_commands(self.core, self.path, lambda _t, raw: sent.append(raw), self.now)
        for raw in sent:
            if not self.away and self.rng.random() >= lost:
                self.down += [raw] * self.rng.choice((1, 1, 1, 2))

    def node(self, seconds):
        self.rig.clock += seconds
        self.rig.mono += seconds
        if self.rig.mono >= 1800 and not self.away:  # it has run for long: what was before is forgiven
            self.crashes.clear()
        if not self.away:
            self.rig.t.commands += self.down
            self.down = []
            self.up += self.rig.tick(0)

    def restart(self):
        clean, clock = self.rng.random() < 0.3, self.rig.clock
        if clean:
            self.rig.node.stop(self.now)
        before = {s: (c["name"], c["state"]) for s, c in self.rig.node.remote.state.options.items()}
        self.rig = Rig(self.path, self.text)
        self.rig.clock = clock
        self.watch()
        self.steps += 1
        for sensor, (name, state) in before.items():
            if not clean:
                self.crashes[sensor] = self.crashes.get(sensor, 0) + 1
            if (state == "trying" and self.crashes.get(sensor, 0) >= 3
                    and not (self.real and name == "simulated")):
                self.fell[sensor], name, state = self.steps, "installed", "fallback"
            assert self.rig.node.remote.state.running(sensor) == ("installed" if state == "fallback" else name)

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
        elif what < 0.86:
            for _ in range(rng.choice((1, 3, 4, 4))):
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
    def outcome(self, seq, value, kind, sensor):
        """Which row the command ended as, or None: an "off" of the sensor took its place."""
        chain = [seq]
        while self.commands[chain[-1]]["result"] == "replaced":
            following = self.again.get(chain[-1])
            if following is None or sensor not in self.commands[following]["settings"].get(kind, {}):
                assert any((other > seq or not value) and other != seq and not on
                           for other, on in self.want.get(("adapters", sensor), [])), (
                    f"{kind} of {sensor} in {seq} was dropped")
                return None
            chain.append(following)
        return chain

    def check(self):
        core, node = self.core, self.rig.node
        assert not self.wrong and core.verify_audit()
        self.commands = {c["seq"]: c for c in core.commands(1000)}
        self.again = {d["again"]: d["seq"] for _, kind, d in core.audit_log() if kind == "node.command.queued" and
                      "again" in d}
        ended = {k.split("/")[1] for k, r in ps._records(core).items() if r["state"] == "expired"}
        for sensor in ended:
            assert sensor in node.disabled, f"the consent of {sensor} has ended"
        for (kind, sensor, *choice), said in self.want.items():
            if sensor == "porch-ghost" or kind == "adapters" and sensor in ended:
                continue
            for seq, value in reversed(said):  # noqa: B007 (used after the loop)
                chain = self.outcome(seq, value, kind, sensor)
                if chain is None:
                    continue
                last = self.commands[chain[-1]]
                assert last["state"] != "pending" and last["reason"] != "failed"
                if last["state"] == "applied":
                    break
                if last["state"] == "expired" and last["actor"] != ps.STOP_ACTOR:  # that one may be withdrawn
                    assert last["expires"] <= sort_key(format_ts(self.now))
                    assert last["expires"] >= sort_key(format_ts(parse_ts(last["issued"]) + timedelta(hours=1)))
            else:
                continue  # nothing about it was carried out
            state = node.remote.state
            if kind == "adapters":
                now = sensor not in node.disabled
            elif kind == "options":
                now = state.running(sensor)
                if max(self.applied[n] for n in chain if n in self.applied) < self.fell.get(sensor, 0):
                    value = "installed"
            elif choice == ["installed"]:
                now = state.zones[sensor]
            else:
                now = state.option_zones[sensor][choice[0]]["zones"]
            assert now == value, f"{kind} {sensor} {choice}"
            self.checked.add(kind)
            if kind == "zones" and choice == [state.running(sensor)]:
                shown = {name for a in node.adapters if a.sensor_id == sensor for name, _ in a.describe_zones()}
                assert value[0]["name"] in shown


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
    core.due_commands(rig.now)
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


def result(core, seq):
    return next(c for c in core.commands(100) if c["seq"] == seq)["result"]


@pytest.mark.parametrize("more", [{}, {"wx": False}])
def test_an_off_that_is_refused_as_a_whole_takes_no_earlier_off_with_it(more, pair):
    core, rig, path = pair
    core.queue_command("porch", adapters(cam=False, **more), rig.now, "ann")
    seq = core.queue_command("porch", adapters(cam=False, ghost=False), rig.now, "ann")  # one the node has not any more
    assert finish(core, rig, path) == {"cam", *more} and result(core, seq) == "refused"


def test_the_same_off_again_takes_the_place_of_the_one_before(pair):
    core, rig, _ = pair
    for settings in (adapters(cam=False), adapters(cam=False), *[adapters(cam=False, ghost=False)] * 3):
        core.queue_command("porch", settings, rig.now, "ann")
    # what would be refused with the later one is not kept, what may be carried out without it is
    assert [c["settings"] for c in core.commands() if c["state"] == "pending"] == [
        adapters(cam=False), adapters(cam=False, ghost=False)]


def test_an_off_is_not_given_up_for_an_equal_one_whose_time_ends_sooner(pair):
    core, rig, path = pair
    core.queue_command("porch", adapters(cam=False), rig.now, "ann")
    rig.clock += 1800
    core.queue_command("porch", adapters(cam=False, wx=False), rig.now, "ann")  # the first now follows this one
    core.queue_command("porch", adapters(gps=False), rig.now, "ann")
    rig.clock += 2700  # the time of the first is over, the node is there again
    assert finish(core, rig, path) == {"cam", "wx", "gps"}


ZONES = {"zones": {"porch-cam": [{"name": "drive", "polygon": SQUARE}]}}


def test_zones_that_wait_stay_when_an_off_of_another_sensor_goes_ahead_of_them(pair):
    core, rig, path = pair
    core.queue_command("porch", {**ZONES, **adapters(gps=True)}, rig.now, "ann")
    core.queue_command("porch", adapters(gps=False), rig.now, "ann")
    (left,) = [c for c in core.commands() if c["state"] == "pending" and c["settings"] != adapters(gps=False)]
    assert left["settings"] == {**ZONES, "zones_for": {"porch-cam": "installed"}}
    assert finish(core, rig, path) == {"gps"}
    assert "drive" in [name for name, _ in rig.sensor("cam").describe_zones()]


def answered(core, rig, seq, how="applied"):
    core.ingest(json.dumps(rig.node._command_result(rig.now, seq, how, None).to_dict()), rig.now)


def test_an_on_that_was_carried_out_ends_an_older_off_that_was_lost(pair):
    core, rig, _ = pair
    first = core.queue_command("porch", adapters(cam=False, wx=False), rig.now, "ann")
    second = core.queue_command("porch", adapters(cam=True), rig.now, "ann")
    core.mark_published("porch", second, rig.now)
    answered(core, rig, second)
    assert [c["settings"] for c in core.due_commands(rig.now)] == [adapters(wx=False)]
    assert result(core, first) == "replaced"


@pytest.mark.parametrize("how", ["applied", "rejected"])
def test_a_lost_command_of_the_released_version_holds_nothing_up(how, pair):
    core, rig, _ = pair
    first = int(rig.now.timestamp()) - 9
    for n, settings in enumerate((adapters(wx=True), adapters(gps=True))):  # both were sent, the second was answered
        core.db.execute("INSERT INTO node_commands VALUES (?,?,?,?,?,'ann',?,NULL,?)", (
            first + n, "porch", json.dumps(settings), sort_key(format_ts(rig.now)),
            sort_key(format_ts(rig.now + timedelta(hours=1))), ("pending", how)[n], format_ts(rig.now)))
    core.db.commit()
    (due,) = core.due_commands(rig.now)
    assert due["settings"] == adapters(wx=True) and due["seq"] > first + 1
    assert core.due_commands(rig.now) == [due]  # once is enough


def test_what_core_refused_itself_overtakes_nothing(pair):
    core, rig, _ = pair
    first = core.queue_command("porch", adapters(wx=True), rig.now, "ann")
    core.fail_command("porch", core.queue_command("porch", adapters(gps=True), rig.now, "ann"), "too_large", rig.now)
    assert [c["seq"] for c in core.due_commands(rig.now)] == [first]


def test_a_crash_of_core_right_after_an_answer_leaves_nothing_out_of_order(tmp_path, pair):
    _, rig, path = pair
    core = CoreService(str(tmp_path / "core.db"))
    core.queue_command("porch", adapters(cam=True, gps=False), rig.now, "ann")
    second = core.queue_command("porch", adapters(cam=False, wx=True), rig.now, "ann")
    answered(core, rig, second)
    core.close()  # nothing else was written
    core = CoreService(str(tmp_path / "core.db"))
    assert [c["settings"] for c in core.due_commands(rig.now)] == [adapters(gps=False)]
    core.close()


# -- zones belong to one choice ----------------------------------------------------------------------------
def choose(core, rig, path, name, **said):
    if name in ("front", "back"):
        said["real"] = ["porch-cam"]
    core.queue_command("porch", {"options": {"porch-cam": name}, **said}, rig.now, "ann")
    finish(core, rig, path)
    assert rig.node.remote.state.running("porch-cam") == name


def left_by_itself(rig, path):
    state = rig.node.remote.state
    state.options["porch-cam"]["state"] = "trying"
    state.save()
    again = Rig(path, prior=3)
    again.clock, again.node.command_clock = rig.clock, rig.node.command_clock
    assert again.node.remote.state.running("porch-cam") == "installed"
    return again


def test_a_revert_does_not_bring_the_zones_of_another_camera(pair):
    core, rig, path = pair
    choose(core, rig, path, "front")
    before = {"zones": {"porch-cam": [{"name": "lawn", "polygon": SQUARE}]}}
    seq = core.queue_command("porch", ZONES, rig.now, "ann", previous=before)
    finish(core, rig, path)
    assert core.revert_blocker("porch", seq) is None and core.commanded_settings("porch")["zones"] == ZONES["zones"]
    late = left_by_itself(rig, path)
    back = core.revert_command("porch", seq, rig.now, "ann")  # core does not know it yet: the node refuses
    finish(core, late, path)
    assert result(core, back) == "refused" and not late.node.remote.state.zones
    assert core.revert_blocker("porch", seq) == "other_choice"
    with pytest.raises(Unrevertable, match="something else now"):
        core.revert_command("porch", seq, late.now, "ann")
    assert core.commanded_settings("porch")["zones"] == {}  # nor are they what an installed camera had before a push
    choose(core, late, path, "front")
    assert core.revert_blocker("porch", seq) == "superseded"


def test_zones_that_wait_while_the_node_leaves_the_choice_are_refused(pair):
    core, rig, path = pair
    choose(core, rig, path, "front")
    seq = core.queue_command("porch", ZONES, rig.now, "ann")
    late = left_by_itself(rig, path)
    finish(core, late, path)
    assert result(core, seq) == "refused"
    assert "drive" not in [name for name, _ in late.sensor("cam").describe_zones()]


def test_zones_of_a_server_that_knows_no_choices_are_for_what_is_installed(pair):
    core, rig, path = pair
    assert rig.tick(zones_for={}, **ZONES)[-1]["metadata"]["reason"] == "invalid_setting"  # an empty list says nothing
    choose(core, rig, path, "front")
    rig.node.remote.state.last_seq += 1
    for name in ("front", "installed"):
        real = {"real": ["porch-cam"]} if name == "front" else {}
        rig.node._apply_settings({"options": {"porch-cam": name}, **real}, rig.now, [])
        assert rig.node._apply_settings(ZONES, rig.now, [])[0] == ("applied" if name == "installed" else "rejected")
