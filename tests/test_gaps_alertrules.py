"""What `scripts/mutants_new_modules.py alertrules` found that no test noticed once those of the delivery and of the
coverage were among its tests: old quiet hours, the edge between two messages, and the hours of the history."""
from datetime import timedelta
from zoneinfo import ZoneInfo

import pytest
from coverage_site import Site as Watched
from coverage_site import at, stamp
from signalweave_core import CoreService, delivery
from signalweave_core.alertrules import COOLDOWNS, LATE_H, QUIET_KEPT, AlertRules
from test_alert_delivery import CAR, NOW, RULE, site  # noqa: F401 - the fixture

QUIET = {"start": 12 * 60, "end": 13 * 60}
KOLKATA = ZoneInfo("Asia/Kolkata")  # its hours begin at half past


def test_a_problem_that_stood_before_an_update_keeps_its_key():
    """The keys are stored with the settings of the delivery: with another one a standing problem is told again."""
    core = CoreService()
    core.db.execute("INSERT INTO attention_issues VALUES ('0123456789abcdef', 'pi', 'pi-cam', 'sensor_failed', "
                    "'error', '2026-03-11T12:00:00.000000Z', NULL)")
    assert AlertRules(core).problems_stored() == {"0123456789abcdef": "af0128367cc13641"}
    core.close()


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


def test_quiet_hours_are_kept_longer_than_any_message_looks_back():
    assert timedelta(minutes=max(COOLDOWNS)) <= delivery.LONGEST
    arrived = 2 * delivery.LONGEST + 2 * delivery.SETTLE
    back = delivery.LONGEST + timedelta(seconds=delivery.RETRY_MAX_S)  # since the last try without an answer
    assert back + arrived + timedelta(hours=LATE_H) <= QUIET_KEPT


def test_quiet_hours_are_remembered_for_as_long_as_a_message_looks_back(site):  # noqa: F811
    site.use(RULE)
    site.rules.set_quiet({"start": 12 * 60, "end": 12 * 60 + 1}, NOW, "op")
    site.rules.set_quiet(None, NOW + timedelta(seconds=15), "op")
    site.now = NOW + timedelta(hours=24, seconds=10)
    site.store(at=NOW + timedelta(seconds=10), **CAR)  # happened in them and arrived a day late; core did not look
    site.now = NOW + timedelta(hours=48, seconds=16)
    site.rules.set_quiet({"start": 60, "end": 120}, site.now, "op")
    assert site.after(seconds=1) == []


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


def test_what_arrived_in_quiet_hours_stays_there_when_they_are_changed(site):  # noqa: F811
    site.use(RULE)
    site.rules.set_quiet({"start": 13 * 60, "end": 14 * 60}, site.now, "op")
    site.now += timedelta(minutes=70)
    site.store(at=NOW + timedelta(minutes=50), **CAR)  # it happened before them
    site.now += timedelta(minutes=5)
    site.rules.set_quiet(None, site.now, "op")
    site.now += timedelta(seconds=1)
    site.store(**CAR)
    [message] = site.after(minutes=1)
    assert message["alerts"][0]["count"] == 1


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
