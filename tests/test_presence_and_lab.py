import json
import random
from datetime import datetime, timedelta, timezone

import pytest
from signalweave_adapter_env.presence import Enrollments, PresenceAdapter
from signalweave_events import validate_event
from signalweave_events.privacy import violation
from signalweave_lab.consent import ConsentStore
from signalweave_lab.experiments import collision_probability, impossible_pairs, observed_collisions, report
from signalweave_lab.fixtures import (
    ble_random,
    ble_type,
    imei,
    imsi,
    is_locally_administered,
    luhn_digit,
    mac_randomised,
)

T0 = datetime(2026, 1, 5, tzinfo=timezone.utc)
MINE, STRANGER = "02:11:22:33:44:55", "02:de:ad:be:ef:00"


def row(mac, state="REACHABLE", confirmed=1, ip="192.168.1.9"):
    return f"{ip} dev eth0 lladdr {mac}  ref 1 used 5/{confirmed}/5probes 1 {state} \n"


def at(s):
    return T0 + timedelta(seconds=s)


def adapter(tmp_path, nudged=None, **config):
    return PresenceAdapter("pres", "n", {"enrollments": str(tmp_path / "e.json"), "table": str(tmp_path / "arp"),
                                         "away_after_s": 120, **config},
                           nudge=(nudged if nudged is not None else []).append)


def enroll(tmp_path, ref="kitchen-tablet", mac=MINE):
    Enrollments(str(tmp_path / "e.json")).add(ref, mac, "J. Doe, 2026-01-01")


def test_presence_reports_enrolled_devices_only(tmp_path):
    enroll(tmp_path, mac=MINE.upper().replace(":", "-"))
    enr, table, nudged = tmp_path / "e.json", tmp_path / "arp", []
    assert MINE not in enr.read_text() and oct(enr.stat().st_mode & 0o777) == "0o600"
    table.write_text(row(MINE) + row(STRANGER, ip="192.168.1.66"))
    a = adapter(tmp_path, nudged)
    [home] = a.poll(at(0))
    assert home.metadata == {"enrollment_ref": "kitchen-tablet", "present": True}
    assert validate_event(home.to_dict()) == [] and violation(home.to_dict()) is None
    assert STRANGER not in json.dumps([home.to_dict(), list(a._seen), a._state]) and nudged == []


def test_a_cached_entry_is_not_proof_of_presence(tmp_path):
    enroll(tmp_path)
    table, nudged = tmp_path / "arp", []
    table.write_text(row(MINE))
    a = adapter(tmp_path, nudged)
    assert a.poll(at(0))[0].metadata["present"] is True
    # the phone left: the entry lingers as STALE, last confirmed long ago
    table.write_text(row(MINE, "STALE", 900) + row(STRANGER, "STALE", 900, ip="192.168.1.66"))
    assert a.poll(at(60)) == []
    [gone] = a.poll(at(200))
    assert gone.metadata["present"] is False and nudged == ["192.168.1.9"] * 2  # never the stranger


def test_after_a_restart_an_absent_device_is_reported_away_once(tmp_path):
    enroll(tmp_path)
    (tmp_path / "arp").write_text("")
    a = adapter(tmp_path)
    assert a.poll(at(0)) == [] and a.poll(at(60)) == []  # not enough evidence yet
    [away] = a.poll(at(150))
    assert away.metadata["present"] is False and a.poll(at(200)) == []


def test_withdrawal_applies_at_once_and_erases_history_in_core(tmp_path):
    from signalweave_core import CoreService

    enroll(tmp_path, "phone")
    (tmp_path / "arp").write_text(row(MINE))
    a, core = adapter(tmp_path), CoreService()
    for e in a.poll(at(0)):
        core.ingest(json.dumps(e.to_dict()), at(0))
    Enrollments(str(tmp_path / "e.json")).remove("phone")
    notices = a.poll(at(60))
    assert [n.metadata.get("withdrawn") for n in notices] == [True]
    for e in notices:
        assert core.ingest(json.dumps(e.to_dict()), at(60)) == "accepted"
    assert [e["metadata"].get("withdrawn") for e in core.events("presence.enrolled_device")] == [True]
    assert core.audit_log()[-1][1] == "presence.withdrawn" and a.poll(at(120)) == []


@pytest.mark.parametrize("ref,mac,consent", [("aa:bb:cc:dd:ee:ff", MINE, "x"), ("phone", MINE, " "),
                                             ("phone", "nonsense", "x")])
def test_enrollment_needs_a_label_a_valid_address_and_consent(tmp_path, ref, mac, consent):
    with pytest.raises(ValueError):
        Enrollments(str(tmp_path / "e.json")).add(ref, mac, consent)


def test_lab_collects_only_under_current_consent_and_withdrawal_deletes(tmp_path):
    s = ConsentStore(str(tmp_path / "lab.db"))
    with pytest.raises(PermissionError):
        s.record("p1", "identifier-stability", "mac", "x", T0)
    s.enroll("p1", ["identifier-stability"], consent_version="v1", days=10, now=T0)
    s.record("p1", "identifier-stability", "mac", mac_randomised(random.Random(1)), T0)
    for purpose, when in (("collision-spoofing", T0), ("identifier-stability", T0 + timedelta(days=11))):
        with pytest.raises(PermissionError):
            s.record("p1", purpose, "mac", "x", when)
    assert len(s.export("p1")) == 1
    s.withdraw("p1")
    assert s.export("p1") == []
    s.enroll("p2", ["identifier-stability"], consent_version="v1", days=1, now=T0)
    assert s.purge_expired(T0 + timedelta(days=2)) == 1


def test_synthetic_identifiers_are_from_non_assignable_ranges():
    rng = random.Random(0)
    assert all(is_locally_administered(mac_randomised(rng)) for _ in range(50))
    for kind in ("random_static", "resolvable_private", "non_resolvable_private"):
        assert ble_type(ble_random(rng, kind)) == kind
    n = imei(rng)
    assert n.startswith("00") and len(n) == 15 and luhn_digit(n[:-1]) == n[-1]
    assert imsi(rng).startswith("00101") and len(imsi(rng)) == 15
    assert luhn_digit("7992739871") == "3"


def test_experiment_maths_and_report():
    rng = random.Random(2)
    assert abs(observed_collisions(16, 300, 800, rng) - collision_probability(16, 300)) < 0.06
    assert impossible_pairs([("a", 0, 0), ("a", 10, 100), ("b", 0, 0), ("b", 1, 500)]) == {"b"}
    assert "flagged 1, the honest one not flagged" in report()
