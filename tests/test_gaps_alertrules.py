"""What `scripts/mutants_new_modules.py alertrules` found that no test noticed once those of the delivery and of the
coverage were among its tests: old quiet hours, the edge between two messages, and the hours of the history."""
from datetime import timedelta
from zoneinfo import ZoneInfo

import pytest
from coverage_site import Site as Watched
from coverage_site import at, stamp
from signalweave_core import delivery
from signalweave_core.alertrules import AlertRules
from test_alert_delivery import CAR, NOW, RULE, save, site  # noqa: F401 - the fixture

QUIET = {"start": 12 * 60, "end": 13 * 60}
KOLKATA = ZoneInfo("Asia/Kolkata")  # its hours begin at half past


def test_what_was_in_quiet_hours_stays_there_through_several_changes(site):  # noqa: F811
    site.use(RULE)
    site.rules.set_quiet({"start": 12 * 60, "end": 13 * 60}, site.now, "op")
    site.now += timedelta(minutes=70)  # 13:10
    site.rules.set_quiet({"start": 22 * 60, "end": 23 * 60}, site.now, "op")
    site.now += timedelta(hours=1)
    site.rules.set_quiet(None, site.now, "op")
    site.now += timedelta(minutes=1)
    site.store(at=site.now - timedelta(minutes=100), **CAR)  # happened at 12:31, and arrives only now
    assert site.after(minutes=1) == []
    site.store(at=site.now - timedelta(minutes=50), **CAR)  # at 13:22, when it was not quiet
    [message] = site.after(minutes=1)
    assert message["alerts"][0]["count"] == 1


@pytest.mark.parametrize("changes, sent", [(50, 0), (51, 1)])
def test_the_latest_fifty_changes_of_the_quiet_hours_are_remembered(site, changes, sent):  # noqa: F811
    """After more than 50, what happened in the forgotten quiet hours and arrives late is sent. That is accepted: the
    row must not grow without end, nobody changes them so often, and an alert too many is better than one too few."""
    site.use(RULE)
    site.rules.set_quiet(QUIET, site.now, "op")
    site.now += timedelta(minutes=70)  # 13:10
    for k in range(changes):
        site.rules.set_quiet({"start": 60, "end": 120} if k % 2 else None, site.now, "op")
        site.now += timedelta(seconds=30)
    site.store(at=NOW + timedelta(minutes=31), **CAR)
    assert len(site.after(minutes=1)) == sent


def test_quiet_hours_are_remembered_for_as_long_as_a_message_looks_back(site):  # noqa: F811
    site.use(RULE)
    site.rules.set_quiet({"start": 12 * 60, "end": 12 * 60 + 1}, NOW, "op")
    site.rules.set_quiet(None, NOW + timedelta(seconds=15), "op")
    site.now = NOW + timedelta(hours=24, seconds=10)
    site.store(at=NOW + timedelta(seconds=10), **CAR)  # happened in them and arrived a day late; core did not look
    site.now = NOW + timedelta(hours=48, seconds=16)
    site.rules.set_quiet({"start": 60, "end": 120}, site.now, "op")
    assert site.after(seconds=1) == []


def test_a_change_with_a_clock_that_is_ahead_does_not_forget_quiet_hours(site):  # noqa: F811
    site.use(RULE)
    site.rules.set_quiet(QUIET, NOW, "op")
    site.rules.set_quiet(None, NOW + timedelta(minutes=70), "op")
    site.rules.set_quiet({"start": 60, "end": 120}, NOW + timedelta(hours=60), "op")
    site.now += timedelta(minutes=80)  # the clock is right again
    site.store(at=NOW + timedelta(minutes=31), **CAR)
    assert site.after(minutes=1) == []


@pytest.mark.parametrize("seconds, counts", [(11, [1, 1]), (12, [1, 1]), (13, [2])])
def test_a_match_is_told_once_whenever_core_looks(site, seconds, counts):  # noqa: F811
    """Core tells what came more than 12 seconds ago, and the next message begins there: what came at that very moment
    is in the next one, neither lost nor told twice."""
    site.use(RULE)
    site.now += timedelta(hours=1)
    site.store(**CAR)
    site.now += timedelta(minutes=1)
    site.store(**CAR)
    sent = site.after(seconds=seconds) + site.after(hours=1) + site.after(hours=1)
    assert [m["alerts"][0]["count"] for m in sent] == counts


# -- quiet hours that are changed while core's clock is wrong ----------------------------------------------------------
class Clock:
    """`site` with a time that goes on, and a clock of core that is `off` by some hours. A node, whose clock is right,
    reports its health with everything that is done, unless it is `silent`."""

    def __init__(self, site, *, silent=False):  # noqa: F811
        self.site, self.silent, self.off = site, silent, 0.0
        site.use(RULE)

    def at(self, hours, *, off=None):
        """`hours` after noon."""
        self.true = NOW + timedelta(hours=hours)
        self.off = self.off if off is None else off
        self.site.now = self.true + timedelta(hours=self.off)
        if not self.silent and self.off >= 0:  # core puts off what is stamped ahead of its clock
            self.site.store("sensor.health", at=self.true - timedelta(seconds=1), state="ok")
        return self

    def quiet(self, *hours):
        value = {"start": hours[0] * 60, "end": hours[1] * 60} if hours else None
        self.site.rules.set_quiet(value, self.site.now, "op")

    def car(self, hours=None):
        """One that passed at `hours`, or now, and arrives now."""
        self.site.store(at=self.true if hours is None else NOW + timedelta(hours=hours), **CAR)

    def told(self, hours=None):
        """How many cars core tells of a little later, or at `hours`."""
        if hours is not None:
            self.at(hours)
        return sum(m["alerts"][0]["count"] for m in self.site.after(seconds=30) + self.site.after(seconds=600))


def placed(site):  # noqa: F811
    held = delivery._load(site.core, delivery.DELIVERY_KEY)
    return [held["placed"].get(until, {}).get("at", "open") for until, _ in held["quiet"]]


@pytest.mark.parametrize("silent", [False, True], ids=["", "no report near the change"])
def test_quiet_hours_switched_on_with_the_clock_ahead_hold_the_next_night(site, silent):  # noqa: F811
    c = Clock(site, silent=silent)
    c.at(1, off=24).quiet(22, 6)
    c.at(2, off=0).car()
    assert c.told() == 1
    for hour in (10.5, 12, 13, 15, 17.5):  # until 05:30, and the wrong stamp says 13:00 of that day
        c.at(hour).car()
        assert c.told() == 0
    c.at(26).car(12)  # nor what was kept back until that time has come
    assert c.told() == 0
    c.car()
    assert c.told() == 1


@pytest.mark.parametrize("silent", [False, True], ids=["", "no report near the change"])
def test_changes_with_the_clock_ahead_two_days_apart(site, silent):  # noqa: F811
    c = Clock(site, silent=silent)
    c.at(0).quiet(12, 13)
    c.at(1, off=71.5).quiet()  # stamped with 12:30, three days on
    c.at(50).quiet(3, 4)
    c.at(51, off=0)
    assert c.told() == 0
    c.at(72.5 - 5 / 3600).car()  # just before that time comes
    assert c.told() == 1


def test_each_of_several_changes_with_the_clock_ahead_counts_for_its_time(site):  # noqa: F811
    c = Clock(site)
    c.at(0.5, off=30).quiet(12, 20)
    c.at(2).quiet()
    c.at(3).quiet(14, 15)
    c.at(4, off=0)
    c.car(0.4)  # not quiet yet
    assert c.told() == 1
    c.at(5)
    c.car(1)  # 13:00, in the first
    c.car(2.9)  # 14:54, between the two
    assert c.told() == 1
    c.at(6)
    c.car(2.95)
    c.car(1.5)
    assert c.told() == 1
    c.at(33.9)  # nor does it change once the wrong times have come
    c.car(12.5)
    assert c.told() == 1
    c.at(35.5)
    c.car(26.5)  # 14:30
    c.car(27.5)
    assert c.told() == 1


def test_a_clock_that_is_put_right_in_steps(site):  # noqa: F811
    c = Clock(site)
    c.at(0).quiet(12, 13)
    c.at(1.5, off=30).quiet()
    for hour, off in ((2, 29), (2.1, 10), (2.2, 0)):
        c.at(hour, off=off)
        c.told()
    c.at(3)
    c.car(0.5)
    assert c.told() == 0
    c.at(24.6).car()
    assert c.told() == 1
    assert placed(site)[-1] == "2026-03-11T13:29:59Z"  # as near as the reports tell


def test_core_was_off_when_the_clock_was_put_right(site):  # noqa: F811
    c = Clock(site)
    c.at(0).quiet(12, 13)
    c.at(0.4, off=30).quiet()
    site.sender._drop()
    c.at(0.9, off=0)
    site.restart()
    c.car(0.5)
    c.car(0.3)
    assert c.told() == 1


@pytest.mark.parametrize("looks", [True, False])
def test_a_clock_that_is_wrongly_set_back_for_a_while_changes_nothing(site, looks):  # noqa: F811
    c = Clock(site)
    c.at(0).quiet(12, 14)
    c.at(1).quiet()
    c.at(1.1, off=-3)
    if looks:
        c.told()
        assert placed(site) == ["2026-03-11T12:00:00Z", "2026-03-11T13:00:00Z"]  # the stamps were right
    c.at(2, off=0)
    c.car(0.9)
    c.car(1.05)
    assert c.told() == 1


@pytest.mark.parametrize("hours, says", [(48, "open"), (48.01, None)])
def test_a_stamp_two_days_before_another_that_did_not_come_yet(site, hours, says):  # noqa: F811
    c = Clock(site, silent=True)
    c.at(1, off=80).quiet(12, 13)
    c.at(1 + hours).quiet()
    c.at(50, off=0)
    site.after()
    assert placed(site) == [says, "open"]


def test_a_change_is_left_open_while_nothing_tells_which_clock_is_right(site):  # noqa: F811
    c = Clock(site, silent=True)
    c.at(0).quiet(12, 14)
    c.at(1).quiet()
    c.at(1.1, off=-3)
    c.told()
    assert placed(site) == ["open", "open"]
    c.at(2, off=0).car(0.9)
    assert c.told() == 0


def test_what_came_before_a_change_does_not_tell_that_the_clock_is_right_now(site):  # noqa: F811
    """The clock is set back by a few minutes, to a time at which something came when it was still right."""
    c = Clock(site, silent=True)
    c.at(0).quiet(12, 14)
    site.store("sensor.health", at=c.true, state="ok")
    c.at(0.27).quiet()  # nothing came in the quarter of an hour before
    c.at(0.28, off=-0.2)
    c.told()
    assert placed(site)[-1] == "open"


def test_two_changes_with_one_stamp(site):  # noqa: F811
    """The first tells what held before, the last what holds from then on."""
    c = Clock(site)
    c.at(0).quiet(12, 14)
    c.at(1, off=30).quiet()
    c.quiet(20, 21)
    c.at(1.2, off=0)
    c.car(0.5)
    c.car(1.1)  # 13:06
    assert c.told() == 1


@pytest.mark.parametrize("older", [False, True])
def test_what_arrived_in_quiet_hours_stays_there_when_they_are_changed(site, older):  # noqa: F811
    c = Clock(site)
    c.at(0.9).quiet(13, 14)
    c.at(1.2).car(0.8)  # it happened before them
    c.at(1.5).quiet()
    if older:  # these were noted by an older version
        held = delivery._load(site.core, delivery.DELIVERY_KEY)
        del held["placed"]
        delivery._store(site.core, delivery.DELIVERY_KEY, held)
        site.core.db.commit()
    c.at(1.6).car(1.55)
    assert c.told() == 1


@pytest.mark.parametrize("before, after", [((22, 23), (1, 2)), ((), (22, 23))])
def test_an_arrival_is_judged_by_the_time_it_was(site, before, after):  # noqa: F811
    """What came while the clock was ahead is told when its stamp comes. What the wrong clock read then says nothing."""
    c = Clock(site)
    if before:
        c.at(0).quiet(*before)
    c.at(1.2, off=9.3).car()  # stamped with 22:30, and the newest event when they are changed
    c.quiet(*after)
    c.at(1.4, off=0)
    assert c.told() == 0
    assert c.told(11.1) == 1


def test_what_arrived_before_the_clock_went_wrong_is_judged_by_what_it_read(site):  # noqa: F811
    c = Clock(site)
    c.at(0.9).quiet(13, 15)
    c.at(1.2).car(0.8)
    c.at(2, off=9.5).quiet()
    c.at(2.2, off=0)
    assert c.told() == 0
    c.car(0.8)
    assert c.told() == 1


def test_what_arrives_after_a_change_is_not_judged_by_what_held_before_it(site):  # noqa: F811
    c = Clock(site)
    c.at(0).quiet(12, 23)
    c.at(1, off=9).quiet()
    c.at(1.2, off=0).car()
    assert c.told() == 1  # it arrived before the time the change is stamped with, but has a later number


@pytest.mark.parametrize("off, minutes, says", [
    (30, 15, "2026-03-11T13:00:00Z"), (30, 15.1, None), (1 / 60, 1, "open"), (61 / 3600, 1, "2026-03-11T13:00:00Z")])
def test_how_near_a_report_must_be_and_how_far_off_the_clock(site, off, minutes, says):  # noqa: F811
    c = Clock(site, silent=True)
    c.at(1 - minutes / 60, off=off)
    site.store("sensor.health", at=c.true, state="ok")
    site.store("sensor.health", at=c.true - timedelta(hours=3), state="ok")  # waited on its way
    c.at(1).quiet(20, 21)
    c.at(1 + 1e-6, off=0)
    site.store("sensor.health", at=c.true, state="ok")
    site.after()
    assert placed(site) == [says]


def test_the_settings_of_an_older_version_and_of_this_one(site):  # noqa: F811
    c = Clock(site)
    c.at(0).quiet(12, 14)
    c.at(1, off=30).quiet()
    held = delivery._load(site.core, delivery.DELIVERY_KEY)
    assert all(len(entry) == 2 for entry in held["quiet"])  # an older version reads these, and nothing else of it
    assert set(held.pop("placed")) == {until for until, _ in held["quiet"]}
    delivery._store(site.core, delivery.DELIVERY_KEY, held)
    site.core.db.commit()
    c.at(1.1, off=0).car(0.5)
    assert c.told() == 0
    save(site.settings, site.now, format="text")
    assert placed(site) == ["open", "2026-03-11T12:59:59Z"]


def test_a_change_that_is_made_while_another_is_placed_is_kept(site):  # noqa: F811
    c = Clock(site)
    c.at(1, off=30).quiet(20, 21)
    c.at(1.1, off=0)
    storage, made = site.sender.core.storage, []
    lock = storage.begin_write

    def begin_write(what):
        if not made:
            made.append(1)
            c.quiet()  # just before the sender has the lock
        lock(what)
    storage.begin_write = begin_write
    site.after()
    assert made and len(placed(site)) == 2 and placed(site)[0] == "2026-03-11T12:59:59Z"


def test_only_changes_that_are_remembered_are_placed(site):  # noqa: F811
    c = Clock(site, silent=True)
    for k in range(60):
        c.at(k / 100).quiet(*((1, 2) if k % 2 else ()) or (3, 4))
    held = delivery._load(site.core, delivery.DELIVERY_KEY)
    assert set(held["placed"]) == {until for until, _ in held["quiet"]} and len(held["quiet"]) == 50


def test_the_history_gives_a_viewer_the_times_of_a_dark_view_by_the_hour_of_the_site():
    """The end of a dark view is when somebody switched a light on."""
    watched = Watched()
    try:
        watched.beats(0, 24, started=True)
        for hour in range(24):
            watched.describe(hour, "Drive")
        watched.look(24)
        watched.put("sensor.view", 10.4, {"view": "dark", "for_s": 360})  # from 10:18
        watched.put("sensor.view", 11.2, {"view": "ok", "for_s": 0})
        rules = AlertRules(watched.core)
        rules.save(RULE, at(24), at(24), "ann")

        def told(viewer):
            seen = rules.past(at(0), at(24), KOLKATA, viewer=viewer, hidden=("presence.",))["coverage"]
            return [(n["from"], n["to"], n["what"]) for n in seen["notes"]], "notes_by_hour" in seen
        assert told(viewer=False) == ([(stamp(10.3), stamp(11.2), "dark")], False)
        assert told(viewer=True) == ([(stamp(9.5), stamp(11.5), "dark")], True)
    finally:
        watched.core.close()
