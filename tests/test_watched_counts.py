"""Coverage of the event list, the first-run counts and the history choices, and two metrics (ADR-0029). Made up."""
import pytest

pytest.importorskip("fastapi")
from coverage_site import Site
from fastapi.testclient import TestClient
from signalweave_api.auth import AuthStore
from test_coverage_shown import BAND, served  # noqa: F401  (the fixture)
from test_place_limits import GATE, PW, H, limit, query
from test_place_limits import site as placed  # noqa: F401  (the fixture)


def header(site, role="admin", **params):
    return site.get("/api/events", role, coverage="header", **params).headers.get("x-signalweave-coverage")


def metrics(site, name):
    return [line for line in site.get("/metrics").text.splitlines() if line.startswith(name)]


def test_nothing_changes_unless_it_is_asked_for(served: Site):  # noqa: F811
    served.running(5)
    served.at(5)
    assert "x-signalweave-coverage" not in served.get("/api/events").headers
    assert "coverage_24h" not in served.get("/api/first-run").json()
    assert "coverage" not in served.get("/api/history/choices", day="2026-12-01").json()


@pytest.mark.parametrize("role", ["admin", "viewer"])
def test_the_three_answers_say_what_was_watched(served: Site, role):  # noqa: F811
    served.running(30)
    served.car(29)
    served.at(48)
    state, since, watched, length = header(served, role, prefix="vision.").split("; ")
    assert since.startswith("since=") and state != "watched"
    assert 0 <= int(watched.removeprefix("watched_s=")) < int(length.removeprefix("length_s="))
    first = served.get("/api/first-run", role, coverage="state").json()["coverage_24h"]
    assert first["state"] != "watched" and first["length_s"] == 24 * 3600
    day = served.get("/api/history/choices", role, coverage="state", day="2026-12-01").json()["coverage"]
    assert set(day) == {"state", "watched_s", "length_s"}


def test_a_list_without_events_is_about_the_last_day_and_an_unknown_kind_gets_no_word(served: Site):  # noqa: F811
    served.running(5)
    served.at(48)
    assert header(served, type="weather.sample").endswith("length_s=86400")
    assert header(served, type="nothing.like.it") is None
    assert header(served, prefix="sensor.") is None


def test_the_metrics_say_setup_changes_and_how_long_the_radios_listened(served: Site):  # noqa: F811
    served.running(30)
    served.at(30)
    assert metrics(served, "signalweave_radio_coverage_seconds{") == []
    assert metrics(served, "signalweave_camera_setup_changes ") == ["signalweave_camera_setup_changes 0"]
    served.describe(29, "Gate")
    served.beats(0, 30, sensor="sdr")
    served.put("rf.band_power", 29, BAND, sensor="sdr")
    served.look(30)
    [changes] = metrics(served, "signalweave_camera_setup_changes ")
    assert int(changes.split()[-1]) > 0
    radio = metrics(served, "signalweave_radio_coverage_seconds{")
    assert len(radio) == 3 and sum(int(line.split()[-1]) for line in radio) == 24 * 3600


@pytest.mark.parametrize("says", [None, "reed"])
def test_a_silent_sensor_that_is_not_known_to_be_a_radio_is_not_in_the_radio_metric(served: Site, says):  # noqa: F811
    served.running(30)
    served.beats(0, 20, sensor="door")
    if says:
        served.put("sensor.adapter", 0, {"adapter": says, "version": "1.0", "synthetic": False}, sensor="door")
    served.at(30)
    assert metrics(served, "signalweave_radio_coverage_seconds{") == []
    served.beats(0, 30, sensor="sdr")
    served.put("rf.band_power", 29, BAND, sensor="sdr")
    radio = metrics(served, "signalweave_radio_coverage_seconds{")
    assert radio[0] == 'signalweave_radio_coverage_seconds{state="watched"} 86400'


def test_an_unfiltered_list_has_a_word_and_none_from_an_event_stamped_ahead(served: Site):  # noqa: F811
    for hour in (1, 2, 3):
        served.health(hour)
    served.at(4)
    assert "; since=2026-12-01T01:00:00" in header(served)
    served.car(4.5, came=4)  # a node whose clock runs half an hour fast
    assert header(served, prefix="vision.") is None
    assert header(served) is not None


def test_a_limited_account_is_told_of_its_places_only(placed):  # noqa: F811
    site = placed
    site.report(30, "Gate", "Yard")
    site.visit(5, "Yard", "t0")
    site.visit(4, "Gate", "t1")
    AuthStore(site.auth).set_user("guest", PW, "viewer", limited=True)
    limit(site, GATE, name="guest")
    guest = TestClient(site.app, base_url="http://localhost")
    assert guest.post("/api/login", json={"username": "guest", "password": PW}, headers=H).status_code == 200

    def since(client):
        answer = client.get("/api/events?coverage=header")
        assert answer.status_code == 200
        return answer.headers["x-signalweave-coverage"].split("; ")[1]
    assert since(guest) == f"since={guest.get('/api/events').json()[0]['timestamp']}"
    assert since(guest) != since(site.client("viewer"))  # the older visit is of a place that was not given
    first = guest.get("/api/first-run?coverage=state").json()["coverage_24h"]
    day = guest.get(f"/api/history/choices?{query(site)}&coverage=state").json()["coverage"]
    assert set(first) == set(day) == {"state", "watched_s", "length_s"}
