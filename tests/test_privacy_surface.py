"""The privacy surface: retention levels, expiring consent, forgetting. Synthetic events only."""
import json
from datetime import datetime, timedelta, timezone

import pytest
from signalweave_core import CoreService
from signalweave_core import privacy_surface as ps
from signalweave_events import format_ts, make_event

T0 = datetime(2026, 3, 2, 12, tzinfo=timezone.utc)
_n = [0]
WX = {"temp_c": 1.0, "raining": False}


def put(core, node, sensor, kind, when, meta, zone=None, received=None):
    _n[0] += 1
    e = make_event(sensor_id=sensor, node_id=node, event_type=kind, when=when, adapter="synthetic", synthetic=True,
                   event_id=f"ps-{_n[0]:08d}", metadata=meta, zone=zone)
    assert core.ingest(json.dumps(e.to_dict()), received or when) == "accepted"


def describe(core, node, sensor, adapter="gps", when=T0):
    put(core, node, sensor, "sensor.adapter", when, {"adapter": adapter, "version": "1", "synthetic": True,
                                                     "requires_hardware": False})


def count(core, where="1=1"):
    return core.db.execute(f"SELECT COUNT(*) FROM events WHERE {where}").fetchone()[0]


@pytest.fixture
def core():
    c = CoreService(":memory:", profile="production")
    ps.clock(c, T0 - timedelta(minutes=1), advance=True)  # a first reading; the next one in step confirms it
    yield c
    c.close()


NOW = format_ts(T0)  # when a count that is confirmed at T0 was made


def lower(core, level, now):
    """Lowering needs the dry-run count and a confirmation, like forget."""
    expect = ps.level_preview(core, level, now)["count"]
    return ps.set_retention_level(core, level, now, "ann", confirm=True, expect=expect, as_of=format_ts(now))


def d(days=0, hours=0, minutes=0):
    return T0 + timedelta(days=days, hours=hours, minutes=minutes)


# -- levels ------------------------------------------------------------------------------------------
def test_levels_are_closed_and_standard_is_the_default(core):
    assert set(ps.LEVELS) == {"minimal", "standard", "extended"}
    assert ps.retention_level(core) == "standard"
    for name, days in ps.LEVELS.items():
        assert days["ephemeral"] == 1 and days["audit"] >= 30 and set(days) == set(core.retention.days), name


def test_set_level_audited_and_unknown_refused(core):
    out = lower(core, "minimal", T0)
    assert out["applies"] == "next sweep" and ps.retention_level(core) == "minimal"
    kinds = [k for _, k, _ in core.audit_log()]
    assert "retention.changed" in kinds and "retention.level" in kinds and core.verify_audit()
    with pytest.raises(ValueError):
        ps.set_retention_level(core, "forever", T0, "ann")
    assert ps.retention_level(core) == "minimal"
    core.set_retention({"short": 9}, T0, "ann")
    assert ps.retention_level(core) == "custom"


def test_level_applies_at_next_sweep_and_never_restores(core):
    put(core, "n", "s", "sensor.health", d(-20), {"state": "ok"}, received=d(-20))
    put(core, "n", "w", "weather.observation", d(-20), {"temp_c": 1.0})
    before = count(core)
    lower(core, "minimal", T0)  # standard data is now kept 30 days
    assert count(core) == before  # nothing happens until the sweep
    core.set_retention({"standard": 10}, T0, "ann")
    core.apply_retention(T0)
    after_short = count(core)
    assert after_short < before  # the shorter setting deleted data
    ps.set_retention_level(core, "extended", T0, "ann")  # longer again: gone is gone
    core.apply_retention(T0 + timedelta(days=1))
    assert count(core) <= after_short


# -- the statement -----------------------------------------------------------------------------------
def test_statement_follows_the_real_settings(core):
    s = ps.statement(core, T0, "production")
    text = " ".join(i["text"] for i in s["items"])
    assert "Standard data is kept for 90 days" in text and "Device addresses, plates and faces are not stored" in text
    lower(core, "minimal", T0)
    s = ps.statement(core, T0, "production")
    assert s["level"] == "minimal" and "Standard data is kept for 30 days" in " ".join(i["text"] for i in s["items"])
    assert "lab profile" in " ".join(i["text"] for i in ps.statement(core, T0, "lab")["items"])


def test_statement_admits_the_camera_preview_when_one_is_configured(core):
    off = " ".join(i["text"] for i in ps.statement(core, T0, "production")["items"])
    assert "preview" not in off.lower()
    on = ps.statement(core, T0, "production", preview=True)["items"]
    text = " ".join(i["text"] for i in on)
    assert "Device addresses, plates and faces are not stored" not in text
    assert "latest camera preview frame" in text and "People outside the masks" in text
    assert any(i["id"] == "preview" for i in on)


# -- consent -----------------------------------------------------------------------------------------
def test_consent_grant_needs_a_known_sensor_and_closed_days(core):
    describe(core, "n1", "gps1")
    with pytest.raises(ValueError):
        ps.set_consent(core, "n1", "nope", 30, T0, "ann")
    for bad in (0, 31, True):
        with pytest.raises(ValueError):
            ps.set_consent(core, "n1", "gps1", bad, T0, "ann")
    out = ps.set_consent(core, "n1", "gps1", 30, T0, "ann")
    assert out["ends"] == format_ts(T0 + timedelta(days=30))
    assert any(k == "consent.granted" for _, k, _ in core.audit_log())
    view = ps.consents_view(core, T0)
    assert view["consents"][0]["state"] == "active" and view["without_deadline"] == []
    assert "ends 2026-04-01" in " ".join(i["text"] for i in ps.statement(core, T0, "production")["items"])


def test_suggestions_for_consent_like_sensors_without_deadline(core):
    describe(core, "n1", "gps1", "gps")
    describe(core, "n1", "env1", "weather")
    assert ps.consents_view(core, T0)["without_deadline"] == [{"node_id": "n1", "sensor_id": "gps1"}]


def test_expiry_queues_a_stop_once_then_waits_and_confirms(core):
    describe(core, "n1", "gps1")
    ps.set_consent(core, "n1", "gps1", 30, T0, "ann")
    assert ps.consent_sweep(core, d(29)) == 0
    assert ps.consent_sweep(core, d(30, minutes=1)) == 1
    view = ps.consents_view(core, d(30, minutes=1))["consents"][0]
    assert view["state"] == "expired" and view["remaining_s"] == 0
    cmds = core.commands()
    assert len(cmds) == 1 and cmds[0]["settings"] == {"adapters": {"gps1": {"enabled": False}}}
    assert ps.consent_sweep(core, d(30, minutes=2)) == 0  # still pending: not queued twice
    core.db.execute("UPDATE node_commands SET state='applied'")
    ps.consent_sweep(core, d(30, minutes=3))
    kinds = [k for _, k, _ in core.audit_log()]
    assert kinds.count("consent.expired") == 1 and "consent.stopped" in kinds
    assert ps.consents_view(core, d(31))["consents"][0]["stopped"] is True
    assert ps.consent_sweep(core, d(32)) == 0 and core.verify_audit()


def test_a_stop_that_failed_is_retried_but_not_in_a_tight_loop(core):
    describe(core, "n1", "gps1")
    ps.set_consent(core, "n1", "gps1", 30, T0, "ann")
    assert ps.consent_sweep(core, d(31)) == 1
    core.db.execute("UPDATE node_commands SET state='rejected'")
    assert ps.consent_sweep(core, d(31, minutes=1)) == 0
    assert ps.consent_sweep(core, d(31, minutes=11)) == 1


def test_renewal_is_explicit_and_does_not_switch_collection_on(core):
    describe(core, "n1", "gps1")
    ps.set_consent(core, "n1", "gps1", 30, T0, "ann")
    ps.consent_sweep(core, d(31))
    n_cmds = len(core.commands())
    ps.set_consent(core, "n1", "gps1", 90, d(32), "bob")
    view = ps.consents_view(core, d(32))["consents"][0]
    assert view["state"] == "active" and view["ends"] == format_ts(d(32) + timedelta(days=90))
    assert len(core.commands()) == n_cmds  # no enable command
    assert [k for _, k, _ in core.audit_log()].count("consent.renewed") == 1
    assert ps.consent_sweep(core, d(60)) == 0


def test_clear_consent(core):
    describe(core, "n1", "gps1")
    ps.set_consent(core, "n1", "gps1", 30, T0, "ann")
    ps.clear_consent(core, "n1", "gps1", T0, "ann")
    assert ps.consents_view(core, T0)["consents"] == [] and ps.consent_sweep(core, d(60)) == 0
    with pytest.raises(ValueError):
        ps.clear_consent(core, "n1", "gps1", T0, "ann")


# -- clock steps -------------------------------------------------------------------------------------
def test_clock_set_back_does_not_revive_or_stretch_consent(core):
    describe(core, "n1", "gps1")
    ps.set_consent(core, "n1", "gps1", 30, T0, "ann")
    ps.consent_sweep(core, d(29))
    ps.consent_sweep(core, d(30, minutes=1))  # expires
    assert ps.consent_sweep(core, d(10)) == 0  # clock stepped back 20 days
    assert ps.consents_view(core, d(10))["consents"][0]["state"] == "expired"


def test_active_consent_not_stretched_by_a_small_step_back(core):
    describe(core, "n1", "gps1")
    ps.set_consent(core, "n1", "gps1", 30, T0, "ann")
    for day in range(1, 30):
        ps.consent_sweep(core, d(day))
    ps.consent_sweep(core, d(28))  # stepped back 1 day: the consent clock holds at day 29
    assert ps.consents_view(core, d(28))["consents"][0]["remaining_s"] == 86400
    assert ps.consent_sweep(core, d(30, minutes=1)) == 1


def test_a_wild_forward_step_expires_safely_and_renews_from_the_restored_clock(core):
    describe(core, "n1", "gps1")
    ps.set_consent(core, "n1", "gps1", 30, T0, "ann")
    ps.consent_sweep(core, d(1))
    assert ps.consent_sweep(core, d(3650)) == 1  # a clock reading ten years ahead: expired, the safe side
    ps.consent_sweep(core, d(2))  # clock restored
    ps.set_consent(core, "n1", "gps1", 30, d(2), "ann")
    view = ps.consents_view(core, d(2))["consents"][0]
    assert view["state"] == "active" and view["ends"] == format_ts(d(32))  # not a decade away


def test_long_downtime_expires_on_return(core):
    describe(core, "n1", "gps1")
    ps.set_consent(core, "n1", "gps1", 30, T0, "ann")
    ps.consent_sweep(core, d(5))
    assert ps.consents_view(core, d(120))["consents"][0]["remaining_s"] == 0
    assert ps.consent_sweep(core, d(120)) == 1  # the core was off for months


def test_dst_has_no_part_in_it_because_everything_is_utc(core):
    describe(core, "n1", "gps1")
    spring = datetime(2026, 3, 8, 6, 30, tzinfo=timezone.utc)
    ps.set_consent(core, "n1", "gps1", 30, spring, "ann")
    ends = ps.consents_view(core, spring)["consents"][0]["ends"]
    assert ends == "2026-04-07T06:30:00Z"


# -- forget ------------------------------------------------------------------------------------------
def seed(core):
    for i in range(6):
        put(core, "n1", "cam1", "weather.observation", d(hours=i), WX, zone="yard" if i % 2 else "gate")
    for i in range(4):
        put(core, "n1", "gps1", "weather.observation", d(hours=i), WX)
    put(core, "n1", "cam1", "audit.privacy_drop", d(hours=1),
        {"reason": "identifier_blocked", "dropped_event_type": "wireless.identifier_observed"})
    return count(core)


def test_dry_run_changes_nothing_not_even_the_audit_log(core):
    total = seed(core)
    audit_before = core.audit_log()
    out = ps.forget_count(core, sensor="cam1")
    assert out["count"] == 6 and out["by_type"] == {"weather.observation": 6}
    assert count(core) == total and core.audit_log() == audit_before


def test_forget_by_sensor_zone_and_range_really_deletes(core):
    total = seed(core)
    n = ps.forget(core, d(2), "ann", expect=3, sensor="cam1", zone="yard")
    assert n == 3 and count(core) == total - 3
    assert count(core, "sensor_id='cam1' AND zone='yard'") == 0 and count(core, "sensor_id='cam1' AND zone='gate'") == 3
    since, until = format_ts(d(hours=0)), format_ts(d(hours=2))
    expect = ps.forget_count(core, since=since, until=until)["count"]
    assert ps.forget(core, d(2), "ann", expect=expect, since=since, until=until) == expect
    early = "SELECT COUNT(*) FROM events WHERE ts<? AND event_type NOT LIKE 'audit.%'"
    assert core.db.execute(early, ("2026-03-02T14",)).fetchone()[0] == 0


def test_forget_keeps_the_audit_stage_events_and_the_chain(core):
    seed(core)
    ps.forget(core, d(2), "ann", expect=ps.forget_count(core, sensor="cam1")["count"], sensor="cam1")
    assert count(core, "event_type='audit.privacy_drop'") == 1
    kinds = [k for _, k, _ in core.audit_log()]
    assert kinds.count("privacy.forgotten") == 1 and core.verify_audit()
    detail = [x for _, k, x in core.audit_log() if k == "privacy.forgotten"][0]
    assert detail == {"by": "ann", "since": None, "until": None, "sensor": "cam1", "zone": None, "removed": 6}


def test_forget_refuses_a_stale_count_and_an_empty_filter(core):
    seed(core)
    expect = ps.forget_count(core, sensor="gps1")["count"]
    put(core, "n1", "gps1", "weather.observation", d(hours=9), WX)
    total = count(core)
    with pytest.raises(ps.ForgetChanged):
        ps.forget(core, d(2), "ann", expect=expect, sensor="gps1")
    assert count(core) == total
    for bad in ({}, {"sensor": "bad sensor!"}, {"zone": "x" * 40}):
        with pytest.raises(ValueError):
            ps.forget_count(core, **bad)


def test_forget_updates_rollups(core):
    put(core, "n1", "w1", "weather.observation", d(hours=1), {"temp_c": 1.0, "raining": True})
    ps.forget(core, d(2), "ann", expect=1, sensor="w1")
    assert core.verify_rollups()


# -- review fixes ------------------------------------------------------------------------------------
def test_statement_claims_stopped_only_once_the_node_applied_the_stop(core):
    describe(core, "n1", "gps1")
    ps.set_consent(core, "n1", "gps1", 30, T0, "ann")
    assert ps.consent_sweep(core, d(31)) == 1  # queued, not applied
    text = [i["text"] for i in ps.statement(core, d(31), "production")["items"] if i["id"] == "consent"][0]
    assert "is stopped" not in text and "waiting" in text
    core.db.execute("UPDATE node_commands SET state='applied'")
    ps.consent_sweep(core, d(31, minutes=1))
    text = [i["text"] for i in ps.statement(core, d(31, minutes=1), "production")["items"] if i["id"] == "consent"][0]
    assert "collection is stopped" in text


def test_guard_works_again_after_a_gap_longer_than_a_week(core):
    describe(core, "n1", "gps1")
    ps.set_consent(core, "n1", "gps1", 30, T0, "ann")
    ps.consent_sweep(core, d(1))
    ps.consent_sweep(core, d(10))  # the core was off for 9 days: this reading is not yet trusted
    ps.consent_sweep(core, d(11))  # a second reading in step confirms it
    ps.consent_sweep(core, d(11, hours=1))
    view = ps.consents_view(core, d(2))["consents"][0]  # clock set back 9 days
    assert view["remaining_s"] == 18 * 86400 + 23 * 3600  # judged from day 11 (hour 1), not day 2


def test_one_wild_forward_reading_still_does_not_hold_the_clock(core):
    describe(core, "n1", "gps1")
    ps.set_consent(core, "n1", "gps1", 30, T0, "ann")
    ps.consent_sweep(core, d(1))
    ps.consent_sweep(core, d(3650))
    ps.consent_sweep(core, d(2))
    ps.consent_sweep(core, d(3))
    assert ps.consents_view(core, d(3))["consents"][0]["state"] == "expired"  # latch from the wild reading
    ps.set_consent(core, "n1", "gps1", 30, d(3), "ann")
    assert ps.consents_view(core, d(3))["consents"][0]["ends"] == format_ts(d(33))


# -- second review round -----------------------------------------------------------------------------
def test_forget_leaves_the_records_monitoring_and_sensor_lists_read(core):
    describe(core, "n1", "cam1", adapter="camera")
    for i in range(3):
        put(core, "n1", "cam1", "sensor.health", d(hours=i), {"state": "ok"})
    put(core, "n1", "cam1", "weather.observation", d(hours=1), WX)
    since = format_ts(d(hours=-1))
    assert ps.forget_count(core, since=since)["by_type"] == {"weather.observation": 1}
    ps.forget(core, d(5), "ann", expect=1, since=since)
    assert count(core, "event_type='sensor.health'") == 3 and ("n1", "cam1") in ps.known_sensors(core)
    ps.set_consent(core, "n1", "cam1", 30, d(5), "ann")


def test_forget_by_range_matches_receipt_time_too(core):
    old = datetime(1970, 1, 2, tzinfo=timezone.utc)
    put(core, "n1", "w1", "weather.observation", old, WX, received=d(hours=1))  # a node with a wrong clock
    put(core, "n1", "w1", "weather.observation", d(hours=1), WX)
    put(core, "n1", "w1", "weather.observation", old, WX, received=old)  # old in both senses
    since = format_ts(d(hours=-1))
    assert ps.forget_count(core, since=since, sensor="w1")["count"] == 2
    ps.forget(core, d(5), "ann", expect=2, since=since, sensor="w1")
    assert count(core) == 1


def test_a_long_forward_step_cannot_set_a_consent_deadline(core):
    describe(core, "n1", "gps1")
    ps.set_consent(core, "n1", "gps1", 30, T0, "ann")
    ps.consent_sweep(core, d(1))
    with pytest.raises(ValueError):
        ps.set_consent(core, "n1", "gps1", 30, d(400), "ann")  # one wild reading: not trusted
    ps.consent_sweep(core, d(2))  # the clock is back
    out = ps.set_consent(core, "n1", "gps1", 30, d(2), "ann")
    assert out["ends"] == format_ts(d(32))
    # a real long gap: the first reading is refused, the second (in step) is accepted
    with pytest.raises(ValueError):
        ps.set_consent(core, "n1", "gps1", 30, d(60), "ann")
    out = ps.set_consent(core, "n1", "gps1", 30, d(60, hours=1), "ann")
    assert out["ends"] == format_ts(d(90, hours=1))


def test_a_sensor_switched_back_on_after_the_stop_is_stopped_again(core):
    describe(core, "n1", "gps1")
    ps.set_consent(core, "n1", "gps1", 30, T0, "ann")
    ps.consent_sweep(core, d(31))
    core.db.execute("UPDATE node_commands SET state='applied'")
    ps.consent_sweep(core, d(31, minutes=1))
    assert ps.consents_view(core, d(31, minutes=1))["consents"][0]["stopped"] is True
    put(core, "n1", "gps1", "sensor.health", d(31, minutes=2), {"state": "disabled"})
    assert ps.consent_sweep(core, d(31, minutes=3)) == 0  # still off: nothing to do
    put(core, "n1", "gps1", "sensor.health", d(32), {"state": "ok"})  # an admin switched it on, consent not renewed
    assert ps.consent_sweep(core, d(32, minutes=1)) == 1  # the stop is sent again
    text = [i["text"] for i in ps.statement(core, d(32, minutes=1), "production")["items"] if i["id"] == "consent"][0]
    assert "collection is stopped" not in text


# -- third review round ------------------------------------------------------------------------------
def test_a_first_reading_alone_cannot_set_a_deadline():
    c = CoreService(":memory:", profile="production")
    describe(c, "n1", "gps1")
    with pytest.raises(ValueError):  # a brand-new install: nothing to compare the reading with
        ps.set_consent(c, "n1", "gps1", 30, T0, "ann")
    out = ps.set_consent(c, "n1", "gps1", 30, T0 + timedelta(minutes=1), "ann")  # a second reading in step
    assert out["ends"] == format_ts(T0 + timedelta(minutes=1, days=30))
    c.close()


def test_a_wild_first_reading_does_not_build_a_decade_long_consent():
    c = CoreService(":memory:", profile="production")
    describe(c, "n1", "gps1")
    ps.clock(c, T0 + timedelta(days=3650), advance=True)  # the very first reading is ten years ahead
    with pytest.raises(ValueError):
        ps.set_consent(c, "n1", "gps1", 30, T0, "ann")  # the clock is back: still nothing confirmed
    out = ps.set_consent(c, "n1", "gps1", 30, T0 + timedelta(minutes=1), "ann")
    assert out["ends"] == format_ts(T0 + timedelta(minutes=1, days=30))
    c.close()


def test_a_forward_step_inside_the_window_does_not_lengthen_a_later_deadline(core):
    describe(core, "n1", "gps1")
    ps.consent_sweep(core, d(6))  # a reading six days ahead is within the window and is kept
    out = ps.set_consent(core, "n1", "gps1", 30, d(1), "ann")  # the clock is back at day 1
    assert out["ends"] == format_ts(d(31))  # from the wall clock, not from the highest reading
    assert ps.consent_sweep(core, d(31, minutes=1)) == 1


def test_renewal_cancels_a_stop_that_is_still_pending(core):
    describe(core, "n1", "gps1")
    ps.set_consent(core, "n1", "gps1", 30, T0, "ann")
    assert ps.consent_sweep(core, d(31)) == 1
    assert [c["seq"] for c in core.due_commands(d(31, minutes=1))] != []
    ps.set_consent(core, "n1", "gps1", 90, d(31, minutes=2), "bob")
    assert core.due_commands(d(31, minutes=3)) == []  # never published again
    assert core.db.execute("SELECT COUNT(*) FROM node_commands WHERE state='pending'").fetchone()[0] == 0
    assert ps.consent_sweep(core, d(31, minutes=30)) == 0 and core.verify_audit()
    assert any(k == "node.command.result" for _, k, _ in core.audit_log())


def test_clearing_a_deadline_cancels_a_pending_stop_too(core):
    describe(core, "n1", "gps1")
    ps.set_consent(core, "n1", "gps1", 30, T0, "ann")
    ps.consent_sweep(core, d(31))
    ps.clear_consent(core, "n1", "gps1", d(31, minutes=1), "ann")
    assert core.db.execute("SELECT COUNT(*) FROM node_commands WHERE state='pending'").fetchone()[0] == 0


def _event(core, when, received, sensor="gps1", kind="weather.observation"):
    _n[0] += 1
    e = make_event(sensor_id=sensor, node_id="n1", event_type=kind, when=when, adapter="synthetic", synthetic=True,
                   event_id=f"ps-{_n[0]:08d}", metadata=WX if kind == "weather.observation" else {"state": "ok"})
    return core.ingest(json.dumps(e.to_dict()), received)


def test_core_stops_storing_after_the_deadline_whether_or_not_the_node_obeys(core):
    describe(core, "n1", "gps1")
    ps.set_consent(core, "n1", "gps1", 30, T0, "ann")
    assert _event(core, d(29), d(29)) == "accepted"
    # before the sweep has run, and with no stop applied: the deadline alone ends it
    assert _event(core, d(30, minutes=1), d(30, minutes=1)) == "rejected"
    ps.consent_sweep(core, d(30, minutes=2))
    stored = count(core, "event_type='weather.observation'")
    assert _event(core, d(31), d(31)) == "rejected"  # the node never applied the stop
    assert _event(core, d(10), d(31)) == "rejected"  # a backlog (or a forged old stamp) arriving late
    assert count(core, "event_type='weather.observation'") == stored
    assert _event(core, d(31), d(31), sensor="env1") == "accepted"  # another sensor is untouched
    # monitoring records still arrive, so the stop can be confirmed and the panel can show the node
    assert _event(core, d(31), d(31), kind="sensor.health") == "accepted"
    kinds = [k for _, k, _ in core.audit_log()]
    assert kinds.count("reject.consent_ended") == 2 and core.verify_audit()  # one note an hour


def test_renewal_lets_the_sensor_store_again_and_a_set_back_clock_does_not(core):
    describe(core, "n1", "gps1")
    ps.set_consent(core, "n1", "gps1", 30, T0, "ann")
    ps.consent_sweep(core, d(31))
    assert _event(core, d(10), d(10)) == "rejected"  # the wall clock set back: the latest time seen still rules
    ps.set_consent(core, "n1", "gps1", 30, d(31, minutes=5), "ann")
    assert _event(core, d(31, minutes=6), d(31, minutes=6)) == "accepted"


def _presence(core, when, received, **meta):
    _n[0] += 1
    e = make_event(sensor_id="pres1", node_id="n1", event_type="presence.enrolled_device", when=when,
                   adapter="synthetic", synthetic=True, event_id=f"ps-{_n[0]:08d}",
                   metadata={"enrollment_ref": "phone", "present": True, **meta})
    return core.ingest(json.dumps(e.to_dict()), received)


def test_a_withdrawal_is_honoured_after_the_presence_consent_has_ended(core):
    describe(core, "n1", "pres1", "presence")
    ps.set_consent(core, "n1", "pres1", 30, T0, "ann")
    assert _presence(core, d(1), d(1)) == "accepted"
    ps.consent_sweep(core, d(31))
    assert _presence(core, d(31), d(31)) == "rejected"  # ordinary presence data stays refused
    assert _presence(core, d(31, minutes=1), d(31, minutes=1), present=False, withdrawn=True) == "accepted"
    assert count(core, "event_type='presence.enrolled_device' AND body NOT LIKE '%\"withdrawn\": true%'") == 0
    assert core.db.execute("SELECT COUNT(*) FROM presence_withdrawals").fetchone()[0] == 1
    assert _presence(core, d(2), d(31, minutes=2)) == "rejected"  # a late copy from before the withdrawal


def test_a_node_that_never_accepts_the_stop_is_not_asked_forever(core):
    describe(core, "n1", "gps1")
    ps.set_consent(core, "n1", "gps1", 30, T0, "ann")
    queued, now = 0, d(31)
    for _ in range(3 * 24 * 6):  # three days, a sweep every 10 minutes
        core.db.execute("UPDATE node_commands SET state='rejected'")
        queued += ps.consent_sweep(core, now)
        now += timedelta(minutes=10)
    assert queued == ps.MAX_STOP_ATTEMPTS
    assert core.db.execute("SELECT COUNT(*) FROM node_commands").fetchone()[0] == ps.MAX_STOP_ATTEMPTS
    view = ps.consents_view(core, now)["consents"][0]
    assert view["stop_failed"] is True and view["stopped"] is False
    assert any("did not accept the stop" in i["text"] for i in ps.statement(core, now, "production")["items"])
    # the waits grow, so the cap is reached over hours and not minutes
    ps.set_consent(core, "n1", "gps1", 30, now, "ann")
    assert ps.consents_view(core, now)["consents"][0].get("stop_failed") is False


def test_expired_consent_reads_as_ended_without_the_sweep(core):
    describe(core, "n1", "gps1")
    ps.set_consent(core, "n1", "gps1", 30, T0, "ann")
    late = T0 + timedelta(days=40)  # no consent_sweep has run
    v = ps.consents_view(core, late)["consents"][0]
    assert v["state"] == "expired" and v["remaining_s"] == 0.0 and not v["stop_failed"]
    text = " ".join(i["text"] for i in ps.statement(core, late, "production")["items"])
    assert "ends 2026" not in text and "ended 2026-04-01" in text and "stores nothing new" in text


# -- one commit: a change and its audit record --------------------------------------------------------
class AuditDown(Exception):
    pass


def break_audit(core):
    def fail(*_a, **_k):
        raise AuditDown("audit down")
    core._audit_row = fail
    core.audit = fail  # the old two-step code reached the log through this


def state(core):
    return (core.db.execute("SELECT key, value FROM settings WHERE key IN ('consents', 'retention_days') ORDER BY key")
            .fetchall(), count(core), core.db.execute("SELECT state FROM node_commands ORDER BY seq").fetchall())


def test_a_failed_audit_undoes_a_consent_grant(core):
    describe(core, "n1", "gps1")
    before = state(core)
    break_audit(core)
    with pytest.raises(AuditDown):
        ps.set_consent(core, "n1", "gps1", 30, T0, "ann")
    assert state(core) == before and "n1/gps1" not in ps._records(core)


def test_a_failed_audit_undoes_a_renewal_of_an_expired_consent_and_keeps_its_stop(core):
    describe(core, "n1", "gps1")
    ps.set_consent(core, "n1", "gps1", 30, T0, "ann")
    assert ps.consent_sweep(core, d(31)) == 1
    before = state(core)
    break_audit(core)
    with pytest.raises(AuditDown):
        ps.set_consent(core, "n1", "gps1", 90, d(31, minutes=2), "bob")
    after = state(core)
    assert after == before  # still expired, and the pending stop was not closed
    assert ps._records(core)["n1/gps1"]["state"] == "expired"
    assert core.db.execute("SELECT COUNT(*) FROM node_commands WHERE state='pending'").fetchone()[0] == 1


@pytest.mark.parametrize("expire_first", [False, True])  # True: a stop is pending too, closed in the same commit
def test_a_failed_audit_undoes_clearing_a_deadline(core, expire_first):
    describe(core, "n1", "gps1")
    ps.set_consent(core, "n1", "gps1", 30, T0, "ann")
    if expire_first:
        ps.consent_sweep(core, d(31))
    before = state(core)
    break_audit(core)
    with pytest.raises(AuditDown):
        ps.clear_consent(core, "n1", "gps1", d(31, minutes=1), "ann")
    assert state(core) == before and "n1/gps1" in ps._records(core)


def test_a_failed_audit_undoes_the_expiry_state_change(core):
    describe(core, "n1", "gps1")
    ps.set_consent(core, "n1", "gps1", 30, T0, "ann")
    before = state(core)
    break_audit(core)
    with pytest.raises(AuditDown):
        ps.consent_sweep(core, d(31))
    assert state(core)[0] == before[0] and ps._records(core)["n1/gps1"]["state"] == "active"


def test_a_failed_audit_undoes_a_retention_level_change(core):
    before = state(core)
    break_audit(core)
    with pytest.raises(AuditDown):
        ps.set_retention_level(core, "extended", T0, "ann")
    assert state(core) == before and ps.retention_level(core) == "standard"
    with pytest.raises(AuditDown):
        core.set_retention({"short": 9}, T0, "ann")
    assert ps.retention_level(core) == "standard"


def test_a_failed_audit_deletes_nothing_when_forgetting(core):
    seed(core)
    before = state(core)
    break_audit(core)
    with pytest.raises(AuditDown):
        ps.forget(core, d(2), "ann", expect=6, sensor="cam1")
    assert state(core) == before and count(core, "sensor_id='cam1' AND event_type='weather.observation'") == 6


def test_an_audit_row_failing_midway_leaves_no_half_written_record(core):
    """The real insert fails (not a stand-in): the table refuses the row, and the deletion is undone."""
    seed(core)
    before = state(core)
    import sqlite3
    if type(core.db).__module__.startswith("sqlite3"):
        refuse, allow, error = ("CREATE TRIGGER no_audit BEFORE INSERT ON audit "
                                "BEGIN SELECT RAISE(ABORT, 'locked'); END",
                                "DROP TRIGGER no_audit", sqlite3.DatabaseError)
    else:  # PostgreSQL: a trigger function that raises
        import psycopg
        core.db.execute("CREATE FUNCTION no_audit_fn() RETURNS trigger AS $$ BEGIN RAISE EXCEPTION 'locked'; END $$ "
                        "LANGUAGE plpgsql")
        refuse, allow, error = ("CREATE TRIGGER no_audit BEFORE INSERT ON audit EXECUTE FUNCTION no_audit_fn()",
                                "DROP TRIGGER no_audit ON audit; DROP FUNCTION no_audit_fn()", psycopg.Error)
    core.db.execute(refuse)
    core.db.commit()
    with pytest.raises(error):
        ps.forget(core, d(2), "ann", expect=6, sensor="cam1")
    assert state(core) == before
    core.db.execute(allow)
    core.db.commit()
    assert ps.forget(core, d(2), "ann", expect=6, sensor="cam1") == 6 and core.verify_audit()


def test_mutations_write_their_audit_record_before_the_commit_not_after():
    """Mutant check: swapping a mutation back to `change; commit; c.audit(...)` fails this. The privacy-surface
    mutations may not call the committing `audit` at all: they use `_audit_row` inside their own transaction."""
    import inspect
    for fn in (ps.set_consent, ps.clear_consent, ps.consent_sweep, ps.forget, ps.set_retention_level,
               ps.change_retention, ps._cancel_stop):
        src = inspect.getsource(fn)
        assert "c.audit(" not in src, fn.__name__
    for fn in (ps.set_consent, ps.clear_consent, ps.forget):
        src = inspect.getsource(fn)
        assert src.index("_audit_row(") > src.index("with c.db:"), fn.__name__
        # the record is written inside the `with` block: its line is indented deeper than the `with`
        line = next(ln for ln in src.splitlines() if "_audit_row(" in ln)
        assert len(line) - len(line.lstrip()) >= 8, fn.__name__


# -- lowering the retention level ---------------------------------------------------------------------
def aged(core):
    """Events from 60 days ago (kept by standard, 30-day 'standard' retention of minimal would delete them)."""
    for i in range(4):
        put(core, "n1", "w1", "weather.observation", T0 - timedelta(days=60, hours=i), WX,
            received=T0 - timedelta(days=60))


def test_lowering_the_level_shows_a_count_from_the_sweep_code_and_needs_confirmation(core):
    aged(core)
    total = count(core)
    pre = ps.level_preview(core, "minimal", T0)
    assert pre["lowers"] and pre["count"] == total and sum(pre["by_category"].values()) == total
    # the same rule as the sweep: switch to the level by hand and sweep on a copy of the clock
    assert count(core) == total and core.audit_log() == core.audit_log()
    with pytest.raises(ps.LevelNeedsConfirm) as err:
        ps.set_retention_level(core, "minimal", T0, "ann")
    assert err.value.preview["count"] == total and ps.retention_level(core) == "standard"
    with pytest.raises(ps.ForgetChanged):
        ps.set_retention_level(core, "minimal", T0, "ann", confirm=True, expect=total - 1, as_of=NOW)
    assert ps.retention_level(core) == "standard"
    out = ps.set_retention_level(core, "minimal", T0, "ann", confirm=True, expect=total, as_of=NOW)
    assert out["lowers"] and out["to_delete"] == total and count(core) == total  # nothing deleted until the sweep
    assert core.apply_retention(T0) == total  # the preview was exactly what the sweep removed
    lvl = [x for _, k, x in core.audit_log() if k == "retention.level"][-1]
    assert lvl["lowers"] is True and lvl["to_delete"] == total


def test_raising_the_level_needs_no_confirmation_and_deletes_nothing(core):
    aged(core)
    out = ps.set_retention_level(core, "extended", T0, "ann")
    assert out["lowers"] is False and out["to_delete"] == 0 and ps.retention_level(core) == "extended"


def test_lowering_with_nothing_to_delete_still_needs_the_confirmation(core):
    with pytest.raises(ps.LevelNeedsConfirm):
        ps.set_retention_level(core, "minimal", T0, "ann")
    assert ps.set_retention_level(core, "minimal", T0, "ann", confirm=True, expect=0, as_of=NOW)["to_delete"] == 0


def test_the_preview_changes_nothing(core):
    aged(core)
    audit_before, total = core.audit_log(), count(core)
    ps.level_preview(core, "minimal", T0)
    assert core.audit_log() == audit_before and count(core) == total and ps.retention_level(core) == "standard"


def test_forget_keeps_the_withdrawal_notice_so_a_late_copy_is_still_refused(core):
    describe(core, "n1", "pres1", "presence")
    ps.set_consent(core, "n1", "pres1", 30, T0, "ann")
    ps.consent_sweep(core, d(31))
    assert _presence(core, d(31, minutes=1), d(31, minutes=1), present=False, withdrawn=True) == "accepted"
    since, until = format_ts(d(30)), format_ts(d(33))
    n = ps.forget_count(core, since=since, until=until)["count"]
    ps.forget(core, d(32), "ann", expect=n, since=since, until=until)
    assert core.db.execute("SELECT COUNT(*) FROM presence_withdrawals").fetchone()[0] == 1
    assert _presence(core, d(2), d(32)) == "rejected"


def test_an_expired_consent_can_be_renewed_after_the_adapter_record_is_swept(core):
    describe(core, "n1", "gps0")
    ps.set_consent(core, "n1", "gps0", 30, T0, "ann")
    ps.consent_sweep(core, d(31))
    core.apply_retention(d(45))
    for step in (0, 1):  # a long jump is confirmed by a second reading in step
        ps.clock(core, d(45, minutes=step), advance=True)
    assert ("n1", "gps0") not in ps.known_sensors(core)
    assert ps.consents_view(core, d(45))["consents"][0]["state"] == "expired"
    ps.set_consent(core, "n1", "gps0", 30, d(45, minutes=2), "ann")
    assert ps.consents_view(core, d(45, minutes=2))["consents"][0]["state"] == "active"
    with pytest.raises(ValueError):
        ps.set_consent(core, "n9", "nope", 30, d(45, minutes=2), "ann")


# -- the same rule for single categories ----------------------------------------------------------------
def test_shortening_one_category_is_counted_by_the_sweep_rule_and_needs_that_count(core):
    aged(core)
    pre = ps.retention_change_preview(core, {"standard": 30, "long": 900}, T0)
    assert pre["lowers"] and pre["shorter"] == ["standard"] and pre["by_category"] == {"standard": 4}
    assert core.retention.days["standard"] == 90
    with pytest.raises(ps.LevelNeedsConfirm, match="keeping data for less time"):
        ps.change_retention(core, {"standard": 30}, T0, "ann")
    with pytest.raises(ps.ForgetChanged, match="now 4"):
        ps.change_retention(core, {"standard": 30}, T0, "ann", confirm=True, expect=3, as_of=NOW)
    assert core.retention.days["standard"] == 90 and not [k for _, k, _ in core.audit_log() if "retention" in k]
    out = ps.change_retention(core, {"standard": 30}, T0, "ann", confirm=True, expect=4, as_of=NOW)
    assert out["to_delete"] == 4 and out["days"]["standard"] == 30 and out["days"]["long"] == 730
    assert core.apply_retention(T0) == 4
    assert [x for _, k, x in core.audit_log() if k == "retention.shortened"] == [
        {"by": "ann", "categories": ["standard"], "to_delete": 4}]


def test_keeping_data_for_longer_needs_no_count(core):
    out = ps.change_retention(core, {"standard": 91}, T0, "ann")
    assert out["lowers"] is False and core.retention.days["standard"] == 91
    assert "retention.shortened" not in [k for _, k, _ in core.audit_log()]


def test_shortening_the_audit_log_counts_its_records_and_the_sweep_removes_as_many(core):
    for i in range(5):
        core.audit(T0 - timedelta(days=200 - i), "auth.login", {"user": "ann"})
    core.audit(T0, "auth.login", {"user": "ann"})
    pre = ps.retention_change_preview(core, {"audit": 100}, T0)
    assert pre["by_category"] == {"audit": 5}
    ps.change_retention(core, {"audit": 100}, T0, "ann", confirm=True, expect=5, as_of=NOW)
    core.apply_retention(T0)
    assert [x for _, k, x in core.audit_log() if k == "audit.pruned"] == [{"removed": 5}] and core.verify_audit()


def test_a_count_stays_valid_while_events_pass_their_age_limit_but_not_when_the_data_changes(core):
    """On a busy server an event reaches the limit every few seconds: a count repeated for a later time would then
    never be the one that was confirmed. The count is repeated for the time of the preview."""
    def at_the_limit(i):
        put(core, "n1", "w1", "weather.observation", T0 - timedelta(days=30, seconds=-5 * i), WX,
            received=T0 - timedelta(days=30, seconds=-5 * i))
    for i in range(-3, 10):
        at_the_limit(i)
    pre = ps.retention_change_preview(core, {"standard": 30}, T0)
    later = T0 + timedelta(seconds=20)
    assert ps.retention_change_preview(core, {"standard": 30}, later)["count"] > pre["count"] == 3
    with pytest.raises(ps.ForgetChanged, match="now 7"):
        ps.change_retention(core, {"standard": 30}, later, "ann", confirm=True, expect=pre["count"],
                            as_of=format_ts(later))
    at_the_limit(-4)  # a late event: the data did change
    with pytest.raises(ps.ForgetChanged):
        ps.change_retention(core, {"standard": 30}, later, "ann", confirm=True, expect=3, as_of=pre["as_of"])
    assert ps.change_retention(core, {"standard": 30}, later, "ann", confirm=True, expect=4,
                               as_of=pre["as_of"])["to_delete"] == 4


def test_a_count_without_its_time_is_not_accepted_for_keeping_data_for_less_time(core):
    aged(core)
    for change in (lambda **kw: ps.change_retention(core, {"standard": 30}, T0, "ann", **kw),
                   lambda **kw: ps.set_retention_level(core, "minimal", T0, "ann", **kw)):
        with pytest.raises(ps.ForgetChanged, match="as_of"):
            change(confirm=True, expect=4)  # the right count, of nobody knows when
    assert ps.retention_level(core) == "standard" and not core.audit_log()
    ps.change_retention(core, {"standard": 91}, T0, "ann")  # keeping it for longer needs none


@pytest.mark.parametrize("off", [timedelta(minutes=-16), timedelta(seconds=1)])
def test_an_old_count_or_one_from_the_future_is_not_accepted(core, off):
    with pytest.raises(ps.ForgetChanged, match="count again"):
        ps.set_retention_level(core, "minimal", T0, "ann", confirm=True, expect=0, as_of=format_ts(T0 + off))
    assert ps.retention_level(core) == "standard"


def test_a_failed_audit_undoes_a_retention_change(core):
    before = state(core)
    break_audit(core)
    with pytest.raises(AuditDown):
        ps.change_retention(core, {"standard": 30}, T0, "ann", confirm=True, expect=0, as_of=NOW)
    assert state(core) == before and core.retention.days["standard"] == 90


def test_true_is_not_a_number_of_days(core):
    with pytest.raises(ValueError, match="invalid retention"):
        core.set_retention({"standard": True}, T0, "ann")
