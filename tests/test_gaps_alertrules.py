"""What `scripts/mutants_new_modules.py alertrules` found that no test noticed once those of the delivery and of the
coverage were among its tests: old quiet hours, the edge between two messages, and the hours of the history."""
from datetime import timedelta
from zoneinfo import ZoneInfo

from coverage_site import Site as Watched
from coverage_site import at, stamp
from signalweave_core.alertrules import AlertRules
from test_alert_delivery import CAR, RULE, site  # noqa: F401 - the fixture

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


def test_a_match_is_told_once_whenever_core_looks(site):  # noqa: F811
    """Core tells what came up to 12 seconds ago, and the next message begins there: what came at that very moment is in
    one of the two."""
    site.use(RULE)
    for seconds in (11, 12, 13):
        site.now += timedelta(hours=1)
        site.store(**CAR)
        sent = site.after(seconds=seconds) + site.after(hours=1) + site.after(hours=1)
        assert [m["alerts"][0]["count"] for m in sent] == [1], seconds


def test_the_history_gives_a_viewer_the_times_of_a_dark_view_by_the_hour_of_the_site():
    """The end of a dark view is when somebody switched a light on."""
    watched = Watched()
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
    watched.core.close()
