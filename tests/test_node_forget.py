"""Forget a node (ADR-0024): an offline node an admin no longer wants to see. Its events are kept, and anything it
sends brings it back. Every event here is synthetic."""
import json

import pytest
from signalweave_analytics import incomplete_days, outages
from signalweave_core import CoreService
from signalweave_core.attention import Attention, StillReporting
from signalweave_events import format_ts, make_event
from test_attention_maintenance import at, causes, health, put, report, status, world


@pytest.fixture
def core():
    c = CoreService(profile="production")
    yield c
    c.close()


def event(node, when, eid):
    return json.dumps(make_event(
        sensor_id=f"{node}-supervisor", node_id=node, event_type="node.status", when=when, adapter="synthetic",
        synthetic=True, event_id=eid, metadata={"remote_settings": True, "commands_refused": 0}).to_dict())


def nodes_of(out):
    return {g["node"] for g in out["nodes"]}


def gone(core):
    """n2 has been silent for an hour; n1 reports. n2 stands as offline."""
    world(core)
    att = Attention(core)
    for s in range(0, 3601, 300):
        status(core, "n1", s)
        health(core, "n1", "cam", s)
        health(core, "n1", "gps", s)
        out = report(att, s)
    assert ("n2", None, "node_offline") in causes(out)
    return att


def test_forgetting_removes_the_node_from_every_view_and_keeps_its_events(core):
    att = gone(core)
    kept = core.db.execute("SELECT COUNT(*) FROM events WHERE node_id='n2'").fetchone()[0]
    att.forget("n2", at(3600), "admin")
    out = report(att, 3630)
    assert "n2" not in nodes_of(out) and out["nodes_seen"] == 1
    assert [n["node_id"] for n in core.node_status(at(3630))] == ["n1"]
    assert {v["node_id"] for v in core.sensor_status(at(3630)).values()} == {"n1"}
    assert core.db.execute("SELECT COUNT(*) FROM events WHERE node_id='n2'").fetchone()[0] == kept
    assert [r["node"] for r in att.forgotten()] == ["n2"]
    kinds = [r[0] for r in core.db.execute("SELECT kind FROM audit")]
    assert kinds.count("node.forgotten") == 1 and core.verify_audit()


def test_a_report_brings_it_back(core):
    att = gone(core)
    att.forget("n2", at(3600), "admin")
    status(core, "n2", 3700)
    assert att.forgotten() == []
    assert {n["node_id"] for n in core.node_status(at(3700))} == {"n1", "n2"}
    assert core.db.execute("SELECT COUNT(*) FROM audit WHERE kind='node.returned'").fetchone()[0] == 1
    for t in range(3900, 5101, 300):
        status(core, "n1", t)
        out = report(att, t)
    assert "n2" in nodes_of(out)  # silent again: listed again


def test_a_redelivery_an_early_stamp_or_a_refused_message_also_bring_it_back(core):
    att = gone(core)
    first = event("n2", at(1), "nf-redeliver")
    assert core.ingest(first, at(1)) == "accepted"
    att.forget("n2", at(3600), "admin")
    assert core.ingest(first, at(3700)) == "duplicate"
    assert att.forgotten() == []

    att.forget("n2", at(7000), "admin")
    assert core.ingest(event("n2", at(90_000), "nf-future"), at(7100)) == "deferred"  # its clock is far ahead
    assert att.forgotten() == []

    att.forget("n2", at(11_000), "admin")
    assert core.ingest(b"not json", at(11_100), source_node="n2") == "rejected"
    assert att.forgotten() == []


def test_another_nodes_message_does_not_bring_it_back(core):
    att = gone(core)
    att.forget("n2", at(3600), "admin")
    assert core.ingest(event("n2", at(3700), "nf-forged"), at(3700), source_node="n1") == "rejected"
    status(core, "n1", 3800)
    assert [r["node"] for r in att.forgotten()] == ["n2"]


def test_a_node_that_is_still_reporting_is_refused(core):
    att = gone(core)
    with pytest.raises(StillReporting):
        att.forget("n1", at(3600), "admin")
    assert att.forgotten() == []


def test_an_unknown_node_is_refused(core):
    att = gone(core)
    with pytest.raises(KeyError):
        att.forget("nobody", at(3600), "admin")


def test_forgetting_drops_its_ignore_and_maintenance_rows(core):
    att = gone(core)
    iid = next(i["id"] for g in report(att, 3600)["nodes"] for i in g["issues"] if i["node"] == "n2")
    att.ignore(iid, 24, at(3600), "admin")
    att.maintain("n2", "", 60, at(3600), "admin")
    att.forget("n2", at(3600), "admin")
    for table in ("attention_issues", "attention_ignored", "attention_maintenance"):
        sql = f"SELECT COUNT(*) FROM {table}" + ("" if table == "attention_ignored" else " WHERE node_id='n2'")
        assert core.db.execute(sql).fetchone()[0] == 0, table


def test_restore_lists_it_again(core):
    att = gone(core)
    att.forget("n2", at(3600), "admin")
    assert att.restore("n2", at(3601), "admin") is True
    assert att.restore("n2", at(3602), "admin") is False
    assert ("n2", None, "node_offline") in causes(report(att, 3660))


def test_a_node_known_only_by_a_deferral_record_can_be_forgotten(core):
    att = gone(core)
    core.ingest(event("n3", at(90_000), "nf-deferred"), at(3600))
    assert "n3" in nodes_of(report(att, 3630))
    core.ingest(event("n3", at(90_000), "nf-deferred"), at(3640))
    att.forget("n3", at(8000), "admin")
    assert "n3" not in nodes_of(report(att, 8030))


def test_a_server_item_no_longer_counts_a_forgotten_node(core):
    for n in ("n1", "n2", "n3"):
        status(core, n, 0)
    att = Attention(core)
    for s in range(0, 3601, 300):
        out = report(att, s)
    assert any(i["cause"] == "ingest_silent" for g in out["nodes"] for i in g["issues"])
    for n in ("n1", "n2", "n3"):
        att.forget(n, at(3600), "admin")
    out = report(att, 3660)
    assert out["nodes"] == [] and out["nodes_seen"] == 0, format_ts(at(3660))


def test_an_evaluation_that_overlaps_a_forget_does_not_bring_the_node_back(core, monkeypatch):
    att = gone(core)
    real = Attention.conditions

    def then_forget(self, *a, **k):
        found = real(self, *a, **k)
        monkeypatch.setattr(Attention, "conditions", real)
        Attention(core).forget("n2", at(3600), "admin")
        return found

    monkeypatch.setattr(Attention, "conditions", then_forget)
    att.evaluate(at(3630))
    assert core.db.execute("SELECT COUNT(*) FROM attention_issues WHERE node_id='n2'").fetchone()[0] == 0
    assert "n2" not in nodes_of(report(att, 5400))


def test_a_forget_that_lands_while_an_event_is_stored_is_undone(core, monkeypatch):
    att = gone(core)
    real = core._consent_ended

    def then_forget(d, now):
        monkeypatch.setattr(core, "_consent_ended", real)
        att.forget("n2", at(3600), "admin")
        return real(d, now)

    monkeypatch.setattr(core, "_consent_ended", then_forget)
    status(core, "n2", 3700)
    assert att.forgotten() == []


def test_a_node_core_is_putting_off_or_refusing_is_not_silent(core):
    att = gone(core)
    core.ingest(event("n2", at(90_000), "nf-ahead"), at(3590))
    with pytest.raises(StillReporting):
        att.forget("n2", at(3600), "admin", wall=at(3600))
    with pytest.raises(StillReporting):  # the records are on the list's time base, not the wall clock of the audit
        att.forget("n2", at(3600), "admin", wall=at(10 * 86400))


def test_a_forgotten_cameras_dead_days_stay_incomplete_and_the_days_after_do_not():
    beats = [{"event_type": "sensor.health", "node_id": n, "sensor_id": f"{n}-cam", "metadata": {"state": "ok"},
              "timestamp": "2026-03-01T12:00:00Z"} for n in ("n1", "n2")]
    later = at(5 * 86400)  # 2026-03-07
    forgot = {"n1": at(86400), "n2": at(86400)}  # 2026-03-03: it was down on the 1st, 2nd and 3rd
    assert len(incomplete_days(beats, now=later)) == 7
    assert incomplete_days(beats, now=later, retired=forgot) == {"2026-03-01", "2026-03-02", "2026-03-03",
                                                                  "2026-03-07"}  # and today, which is not over
    assert {b for _, _, _, b in outages(beats, now=later, retired=forgot)} == {at(86400)}
    assert {b for _, _, _, b in outages(beats, now=at(3600), retired={"n1": later})} == {at(3600)}  # never past now


def test_a_forgotten_camera_still_failing_is_down_until_the_forget():
    fail = [{"event_type": "sensor.health", "node_id": "n1", "sensor_id": "n1-cam", "metadata": {"state": "failed"},
             "timestamp": "2026-03-01T12:00:00Z"}]
    kept = outages(fail, now=at(5 * 86400), retired={"n1": at(86400)})
    assert sorted(b for _, _, _, b in kept)[-1] == at(86400)
    assert "2026-03-02" in incomplete_days(fail, now=at(5 * 86400), retired={"n1": at(86400)})
    assert "2026-03-05" not in incomplete_days(fail, now=at(5 * 86400), retired={"n1": at(86400)})


def test_core_says_when_each_node_was_forgotten(core):
    att = gone(core)
    att.forget("n2", at(3600), "admin")
    assert core.forgotten_since() == {"n2": at(3600)}


def test_a_forgotten_nodes_presence_and_vehicles_are_not_current(core):
    att = gone(core)
    put(core, "n2", "cam", "vision.vehicle.entered", at(10),
        {"track_id": "t1", "direction": "left", "category": "car", "color": "red", "dwell_s": 0})
    assert core.vehicles_present(at(3600)) == 1
    att.forget("n2", at(3600), "admin")
    assert core.vehicles_present(at(3600)) == 0


def test_home_assistant_clears_a_forgotten_nodes_presence_and_restores_it(core):
    from zoneinfo import ZoneInfo

    from signalweave_core import homeassistant
    att = gone(core)
    e = make_event(sensor_id="p1", node_id="n2", event_type="presence.enrolled_device", when=at(5), adapter="ble",
                   synthetic=False, event_id="nf-presence", metadata={"enrollment_ref": "tablet", "present": True})
    assert core.ingest(json.dumps(e.to_dict()), at(5)) == "accepted"

    def topics():
        return {t: m for t, m in homeassistant.messages(core, at(3600), ZoneInfo("UTC")) if "presence_tablet" in t
                or t.endswith("/presence/tablet")}
    assert set(topics().values()) >= {"ON"}
    att.forget("n2", at(3600), "admin")
    assert topics() and set(topics().values()) == {""}
    att.restore("n2", at(3600), "admin")
    assert "ON" in topics().values()


def test_a_report_stored_while_a_forget_is_deciding_brings_the_node_back(tmp_path):
    """Two connections, as the API and the ingest worker have. The forget has looked for the node's last event and
    not seen the report, which is stored before the forget commits: the report must still win. On PostgreSQL the
    report's insert does not wait for the forget, so its second look must."""
    import threading
    path = str(tmp_path / "core.db")
    setup = CoreService(path, profile="production")
    gone(setup)
    setup.close()
    looked, go, errors = threading.Event(), threading.Event(), []

    def forgetting():
        try:
            c = CoreService(path, profile="production")
            att = Attention(c)
            real = att._last_event

            def then_wait(node):
                last = real(node)
                looked.set()
                go.wait(10)
                return last
            att._last_event = then_wait
            att.forget("n2", at(3600), "admin")
            c.close()
        except Exception as exc:  # noqa: BLE001 - reported below
            errors.append(exc)

    def reporting():
        try:
            c = CoreService(path, profile="production")
            status(c, "n2", 3590)
            c.close()
        except Exception as exc:  # noqa: BLE001 - reported below
            errors.append(exc)

    first = threading.Thread(target=forgetting)
    first.start()
    assert looked.wait(10)
    second = threading.Thread(target=reporting)
    second.start()
    second.join(1.0)  # it stores the report, then waits for the forget (or, wrongly, is done)
    go.set()
    first.join(20)
    second.join(20)
    assert not errors
    after = CoreService(path, profile="production")
    assert after.forgotten_nodes() == set()
    after.close()


def test_a_forgotten_nodes_wrong_clock_does_not_count_toward_the_servers(core):
    """With a clock window longer than the silence a forget needs, a forgotten node's old deferral is still in the
    window: it must not make two wrong clocks, which would blame core's own."""
    from signalweave_core.attention import Thresholds
    world(core)
    status(core, "n3", 0)
    att = Attention(core, Thresholds(clock_window_s=3600))
    for node in ("n2", "n3"):
        core.ingest(event(node, at(100_000), f"clock-{node}"), at(100))
    for s in range(300, 901, 300):
        status(core, "n1", s)
        health(core, "n1", "cam", s)
        health(core, "n1", "gps", s)
        out = report(att, s)
    assert (None, None, "server_clock") in causes(out)
    status(core, "n1", 1200)
    att.forget("n2", at(1200), "admin")
    for s in range(1200, 2101, 300):  # a server item ends only after `clear_after_s` without its cause
        status(core, "n1", s)
        health(core, "n1", "cam", s)
        health(core, "n1", "gps", s)
        out = report(att, s)
    assert (None, None, "server_clock") not in causes(out) and ("n3", None, "clock_suspect") in causes(out)


def test_a_server_item_left_with_only_forgotten_nodes_is_dropped(core):
    from signalweave_core.attention import Condition
    att = gone(core)
    att.forget("n2", at(3600), "admin")
    wanted = {"srv": Condition("", "", "ingest_silent", at(0), witness={"nodes": ["n2"], "marks": {"n2": None}}),
              "both": Condition("", "", "ingest_silent", at(0),
                                witness={"nodes": ["n1", "n2"], "marks": {"n1": None, "n2": None}})}
    kept = att._without_forgotten(wanted)
    assert list(kept) == ["both"] and kept["both"].witness == {"nodes": ["n1"], "marks": {"n1": None}}


def test_a_forgotten_node_does_not_clear_a_device_a_live_node_still_reports(core):
    from zoneinfo import ZoneInfo

    from signalweave_core import homeassistant
    att = gone(core)
    for node, when, present in (("n1", 0, True), ("n2", 100, False)):  # n2's word is newer, then n2 is forgotten
        e = make_event(sensor_id="p1", node_id=node, event_type="presence.enrolled_device", when=at(when),
                       adapter="ble", synthetic=False, event_id=f"nf-shared-{node}",
                       metadata={"enrollment_ref": "phone", "present": present})
        assert core.ingest(json.dumps(e.to_dict()), at(when)) == "accepted"
    att.forget("n2", at(3600), "admin")
    sent = dict(homeassistant.messages(core, at(3600), ZoneInfo("UTC")))
    assert sent["signalweave/v1/state/presence/phone"] == "ON"
    assert sent["homeassistant/binary_sensor/signalweave_presence_phone/config"] != ""


def test_a_withdrawal_stays_in_force_after_its_node_is_forgotten(core):
    from zoneinfo import ZoneInfo

    from signalweave_core import homeassistant
    att = gone(core)
    for node, when, meta in (("n1", 0, {"present": True}), ("n2", 100, {"present": False, "withdrawn": True})):
        e = make_event(sensor_id="p1", node_id=node, event_type="presence.enrolled_device", when=at(when),
                       adapter="ble", synthetic=False, event_id=f"nf-withdrawn-{node}",
                       metadata={"enrollment_ref": "phone", **meta})
        assert core.ingest(json.dumps(e.to_dict()), at(when)) == "accepted"
    att.forget("n2", at(3600), "admin")
    sent = dict(homeassistant.messages(core, at(3600), ZoneInfo("UTC")))
    assert sent["signalweave/v1/state/presence/phone"] == ""
    assert sent["homeassistant/binary_sensor/signalweave_presence_phone/config"] == ""
