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


def test_a_forgotten_cameras_open_outage_ends_at_its_last_report():
    beats = [{"event_type": "sensor.health", "node_id": n, "sensor_id": f"{n}-cam", "metadata": {"state": "ok"},
              "timestamp": "2026-03-01T12:00:00Z"} for n in ("n1", "n2")]
    later = at(3 * 86400)
    assert len(incomplete_days(beats, now=later)) == 5
    assert incomplete_days(beats, now=later, retired={"n1", "n2"}) == {"2026-03-01", "2026-03-05"}  # its day, today
    kept = outages(beats, now=later, retired={"n1", "n2"})
    assert [(a, b) for _, _, a, b in kept] == [(a, a) for _, _, a, _ in kept]


def test_a_forgotten_nodes_presence_and_vehicles_are_not_current(core):
    att = gone(core)
    put(core, "n2", "cam", "vision.vehicle.entered", at(10),
        {"track_id": "t1", "direction": "left", "category": "car", "color": "red", "dwell_s": 0})
    assert core.vehicles_present(at(3600)) == 1
    att.forget("n2", at(3600), "admin")
    assert core.vehicles_present(at(3600)) == 0
