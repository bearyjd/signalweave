"""Owner location source changes under the synthetic replay clock."""
import json

import pytest
from signalweave_sim.gps_fallback import Rehearsal, fix, replay


def step(run, primary=None, **phone):
    return run.step(primary, fix(run.at + 10, **phone), paired=True, enabled=True)


def test_disagreement_and_stable_handback():
    result = replay()
    assert result["provenance"]["synthetic"] and not result["hardware_tested"]
    assert [item["status"] for item in result["timeline"]] == [
        "gpsd", "unavailable", "phone", "phone", "phone", "disagreement",
        "phone", "phone", "handover", "gpsd", "gpsd",
    ]
    assert result["gap_mark_unlocated"] and not result["review_reasons"]
    assert result == replay()
    assert not any(key in json.dumps(result) for key in ('"lat"', '"lon"', "0.001", "TPV"))


@pytest.mark.parametrize(("paired", "enabled"), [(False, False), (True, False), (False, True), (1, True)])
def test_unapproved_phone_cannot_vote_or_supply_location(paired, enabled):
    run = Rehearsal()
    assert run.step(fix(10), fix(10, lon=1), paired=paired, enabled=enabled) == "gpsd"
    for at in (20, 30, 40):
        assert run.step(None, fix(at), paired=paired, enabled=enabled) == "unavailable"
    assert not run.trip.covered


@pytest.mark.parametrize("bad", [fix(10), fix(40), fix(30, eph=31), fix(30, mode=1), fix(30, lon=1)])
def test_bad_or_replayed_phone_fix_cannot_restore_coverage(bad):
    run = Rehearsal()
    step(run, fix(10))
    step(run)
    assert run.step(None, bad, paired=True, enabled=True) == "unavailable"
    assert not run.trip.covered


def test_pause_and_revocation_break_dwell():
    run = Rehearsal()
    assert step(run, fix(10)) == "gpsd"
    assert step(run) == "unavailable"
    assert step(run) == "phone"
    assert run.trip.stopped == 30
    assert run.step(fix(40), fix(40), paired=True, enabled=False) == "revoked"
    assert not run.trip.covered and run.trip.stopped is None
    assert step(run, fix(50)) == "gpsd"
    assert run.trip.stopped == 50
    assert run.trip.control(51, "pause")
    assert step(run, fix(60)) == "inactive"
    assert not run.trip.covered
    assert run.trip.control(61, "resume")
    assert step(run) == "unavailable"
    assert step(run) == "phone"
    assert run.trip.stopped == 80 and not run.trip.ended


def test_refuses_non_synthetic_data():
    with pytest.raises(ValueError, match="synthetic fixes required"):
        step(Rehearsal(), fix(10, provenance={"synthetic": False}))


def test_replayed_primary_cannot_advance_handback_or_bridge_motion():
    run = Rehearsal()
    assert step(run, fix(10)) == "gpsd"
    assert step(run) == "unavailable"
    assert step(run) == "phone"
    assert step(run, fix(40)) == "phone"
    assert step(run, fix(40)) == "phone"
    assert step(run, fix(60)) == "phone"
    assert step(run, fix(70)) == "phone"
    assert step(run, fix(80)) == "handover"
    assert not run.trip.covered and run.trip.stopped is None
    assert step(run, fix(90)) == "gpsd"
    assert run.trip.stopped == 90 and run.trip.segment == 1
