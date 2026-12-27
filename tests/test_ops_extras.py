"""W11: operations metrics, the Home Assistant bundle, baseline drift, the learned RF baseline, restart-loop advisory.
Synthetic or generated numbers only; the RF baseline is experimental and makes no claim about hardware."""
import hashlib
import json
import re
from datetime import date, datetime, timedelta, timezone
from pathlib import Path
from zoneinfo import ZoneInfo

import pytest
from signalweave_analytics import baseline_drift, unusual_bands
from signalweave_core import CoreService, advisories, homeassistant, opsmetrics
from signalweave_events import make_event
from signalweave_events.privacy import ADVISORY_CAUSES, ATTENTION_CAUSES, EVENT_TYPES, FORBIDDEN_KEYS

ROOT = Path(__file__).resolve().parent.parent
LAST = date(2026, 12, 17)


def series(history_level, recent_level, *, history_days=42, recent_days=14, end=LAST):
    """{day: count}: a flat history, then a different level for the last `recent_days`."""
    cut = end - timedelta(days=recent_days - 1)
    out = {}
    for i in range(history_days + recent_days):
        day = end - timedelta(days=i)
        out[day.isoformat()] = recent_level if day >= cut else history_level
    return out


# -- baseline drift -------------------------------------------------------------------------------------
def test_a_steady_site_is_not_drift():
    assert baseline_drift(series(10, 10))["status"] == "steady"


@pytest.mark.parametrize("recent, direction", [(25, "higher"), (3, "lower")])
def test_a_changed_site_is_drift_with_fixed_text(recent, direction):
    r = baseline_drift(series(10, recent))
    assert r["status"] == "drift" and r["direction"] == direction
    assert r["text"].startswith("The usual-hours baseline may be out of date")
    assert r["actual"] == recent * 14 and r["expected"] == 140


def test_not_enough_history_is_not_a_guess():
    assert baseline_drift(series(10, 25))["status"] == "drift"
    assert baseline_drift(series(10, 25, history_days=20))["status"] == "not_enough_data"
    assert baseline_drift({})["status"] == "not_enough_data"


def test_one_loud_week_is_not_drift():
    s = series(10, 10)
    for i in range(7, 14):  # only the older of the two recent weeks is high
        s[(LAST - timedelta(days=i)).isoformat()] = 30
    assert baseline_drift(s)["status"] == "steady"


def test_a_quiet_street_is_not_drifting_by_a_few_arrivals():
    assert baseline_drift(series(0, 1))["status"] == "steady"  # 14 against 0: below the minimum difference


def test_gap_days_count_on_neither_side():
    s = series(10, 25)
    gap = {(LAST - timedelta(days=i)).isoformat() for i in range(0, 14)}  # the whole recent window is a gap
    assert baseline_drift(s, gap)["status"] == "not_enough_data"
    some = {(LAST - timedelta(days=i)).isoformat() for i in (0, 1, 2)}
    assert baseline_drift(s, some)["status"] == "drift"


def test_a_daylight_saving_week_changes_nothing():
    # calendar dates, not 24 h blocks: the same result around a clock change as on any other dates
    end = date(2026, 11, 3)  # the US fall-back was 2026-11-01
    assert baseline_drift(series(10, 10, end=end))["status"] == "steady"
    assert baseline_drift(series(10, 25, end=end))["status"] == "drift"


# -- the learned RF baseline ----------------------------------------------------------------------------
NOW = datetime(2026, 12, 18, 14, 20, tzinfo=timezone.utc)


def rf(when, power, band="band-a", node="n1"):
    return {"event_type": "rf.band_power", "node_id": node, "sensor_id": "rf", "timestamp": when.isoformat(),
            "metadata": {"band": band, "power_dbm": power, "noise_floor_dbm": -100.0, "occupancy": 0.1}}


def history(days_n=10, power=-70.0, *, hour=14):
    out = []
    for d in range(1, days_n + 1):
        for m in (10, 30, 50):
            out.append(rf(NOW.replace(hour=hour, minute=m) - timedelta(days=d), power + (d % 3) * 0.5))
    return out


def recent(power, n=4):
    return [rf(NOW - timedelta(minutes=5 * (i + 1)), power) for i in range(n)]


def test_a_louder_band_is_one_plain_card():
    r = unusual_bands(history() + recent(-55.0), NOW)
    assert r["status"] == "unusual" and r["experimental"] is True
    (item,) = r["items"]
    assert item["direction"] == "louder" and item["delta_db"] in (14, 15) and item["node"] == "n1"
    assert item["text"] == f"Band band-a is about {item['delta_db']} dB louder than usual for this hour (UTC)."


def test_a_quieter_band_and_a_usual_one():
    assert unusual_bands(history() + recent(-85.0), NOW)["items"][0]["direction"] == "quieter"
    assert unusual_bands(history() + recent(-69.0), NOW)["status"] == "usual"


def test_too_little_history_or_too_few_readings_is_not_a_guess():
    assert unusual_bands(history(3) + recent(-40.0), NOW)["status"] == "not_enough_data"
    assert unusual_bands(history() + recent(-40.0, n=2), NOW)["status"] == "not_enough_data"
    assert unusual_bands([], NOW)["status"] == "not_enough_data"


def test_a_reading_from_the_future_or_another_hour_is_not_evidence():
    ahead = [rf(NOW + timedelta(minutes=30 + i), -30.0) for i in range(5)]
    assert unusual_bands(history() + ahead, NOW)["status"] == "not_enough_data"
    other_hour = history(hour=3) + recent(-40.0)
    assert unusual_bands(other_hour, NOW)["status"] == "not_enough_data"


def test_the_baseline_reads_only_summary_numbers_and_never_a_transmitter():
    e = rf(NOW, -60.0)
    assert set(EVENT_TYPES["rf.band_power"]) == {"band", "center_hz", "bandwidth_hz", "noise_floor_dbm", "power_dbm",
                                                "occupancy", "moving"}  # `moving`: a yes or no of the node itself
    assert not (set(e["metadata"]) & set(FORBIDDEN_KEYS))
    src = (ROOT / "packages/analytics/signalweave_analytics/rf_baseline.py").read_text()
    assert "rf.spectrum" not in src and "bins_dbm" not in src  # no samples, no payload


# -- advisories -----------------------------------------------------------------------------------------
def status(node, count, wait=20.0):
    return {"node_id": node, "restarts_recent": count, "restart_backoff_s": wait}


def test_restart_loop_threshold_and_quiet_nodes():
    got = advisories.restart_loops([status("a", 1), status("b", 2), status("c", 5, 300.0), status("d", None)], {"c"})
    assert [(i["node"], i["cause"]) for i in got] == [("b", "restart_loop")]
    assert "2 times" in got[0]["text"] and "20 seconds" in got[0]["text"]
    assert got[0]["severity"] == "warning" and got[0]["id"] == advisories.advisory_id("b", "restart_loop")


def test_a_bool_or_text_is_not_a_count():
    assert advisories.restart_loops([status("a", True), status("b", "9")], set()) == []


def test_the_causes_are_closed_and_documented():
    assert ADVISORY_CAUSES == {"baseline_drift", "restart_loop", "cert_expiring", "events_lost", "spool_damaged",
                               "node_storage", "server_storage", "disk_low", "alert_delivery", "alert_mail",
                               "view_blocked", "view_moved"}
    assert not ADVISORY_CAUSES & ATTENTION_CAUSES
    doc = (ROOT / "docs/EVENT-SCHEMA.md").read_text()
    for cause in ADVISORY_CAUSES:
        assert f"`{cause}`" in doc
    for key in ("restarts_recent", "restart_backoff_s"):
        assert key in EVENT_TYPES["node.status"] and key in doc


# -- metrics --------------------------------------------------------------------------------------------
def report(**kw):
    base = {"status": "attention", "counts": {"error": 1, "warning": 1, "ignored": 2, "suppressed": 3,
                                              "maintenance": 1},
            "maintenance": [{"node": "n2", "sensor": None, "held": 4}],
            "nodes": [{"node": "n1", "issues": [
                {"cause": "failed", "ignored": False}, {"cause": "degraded", "ignored": False},
                {"cause": "no_data", "ignored": True}]},
                {"node": None, "issues": [{"cause": "ingest_silent", "ignored": False}]}]}
    return base | kw


def test_metric_lines_use_fixed_names_and_closed_labels():
    adv = [{"node": "n1", "cause": "restart_loop"}, {"node": None, "cause": "baseline_drift"}]
    progress = {"features": [{"id": "anomaly_baseline", "status": "ready"},
                             {"id": "hour_of_week", "status": "collecting"}]}
    out = opsmetrics.lines(report(), progress, adv, {"n1": 2})
    assert 'signalweave_attention_status{state="attention"} 1' in out
    assert 'signalweave_attention_status{state="clear"} 0' in out
    assert 'signalweave_attention_items{node="n1",cause="failed"} 1' in out
    assert 'signalweave_attention_items{node="server",cause="ingest_silent"} 1' in out
    assert not any('cause="no_data"' in line for line in out)  # ignored: counted in its own total
    assert "signalweave_attention_ignored 2" in out and "signalweave_attention_held 4" in out
    assert 'signalweave_maintenance_targets{node="n2"} 1' in out
    assert "signalweave_learning_anomaly_baseline_ready 1" in out
    assert "signalweave_learning_rain_comparison_ready 0" in out
    assert 'signalweave_advisories{node="server",cause="baseline_drift"} 1' in out
    assert 'signalweave_rf_unusual_bands{node="n1"} 2' in out
    shape = re.compile(r'^signalweave_[a-z_]+(\{(node|state)="[^"\\]*"(,cause="[a-z_]+")?\})? \d+$')
    assert all(shape.match(line) for line in out), [line for line in out if not shape.match(line)]


def test_a_hostile_node_name_cannot_break_the_exposition():
    assert opsmetrics.label('a"b\\c\nd') == 'a\\"b\\\\c\\nd'
    out = opsmetrics.lines(report(nodes=[{"node": 'x"} 1\nevil 9', "issues": [{"cause": "failed", "ignored": False}]}]),
                           None, [])
    assert not any(line.startswith("evil") for line in out) and all("\n" not in line for line in out)


def test_an_unknown_cause_never_becomes_a_label():
    out = opsmetrics.lines(report(nodes=[{"node": "n1", "issues": [{"cause": "free text here", "ignored": False}]}]),
                           None, [{"node": "n1", "cause": "made up"}])
    assert not any("free text" in line or "made up" in line for line in out)


# -- Home Assistant -------------------------------------------------------------------------------------
def say(core, node, sensor, kind, when, meta, synthetic=True):
    e = make_event(sensor_id=sensor, node_id=node, event_type=kind, when=when, adapter="a", synthetic=synthetic,
                   event_id=hashlib.sha256(repr((node, sensor, kind, when)).encode()).hexdigest()[:32], metadata=meta)
    assert core.ingest(json.dumps(e.to_dict()), when) == "accepted"


def test_home_assistant_gets_the_new_states_and_discovery(tmp_path):
    now = datetime.now(timezone.utc)
    core = CoreService(str(tmp_path / "c.db"), profile="production")
    say(core, "n1", "n1-supervisor", "node.status", now - timedelta(minutes=1),
        {"remote_settings": False, "commands_refused": 0, "restarts_recent": 3, "restart_backoff_s": 40.0})
    say(core, "n1", "cam", "sensor.health", now - timedelta(minutes=2), {"state": "failed", "error": "PermissionError"})
    msgs = dict(homeassistant.messages(core, now, ZoneInfo("UTC")))
    assert msgs["signalweave/v1/state/restart_loops"] == "1"
    assert msgs["signalweave/v1/state/attention_errors"] == "1"
    assert msgs["signalweave/v1/state/needs_attention"] == "ON"
    for key in homeassistant.ATTENTION_SENSORS:
        cfg = json.loads(msgs[f"homeassistant/sensor/signalweave_{key}/config"])
        assert cfg["state_topic"] == f"signalweave/v1/state/{key}" and cfg["unique_id"] == f"signalweave_{key}"
    problem = json.loads(msgs["homeassistant/binary_sensor/signalweave_needs_attention/config"])
    assert problem["device_class"] == "problem"
    assert not any("PermissionError" in v or "n1" in v for k, v in msgs.items() if "/state/" in k)  # numbers only
    core.close()


def test_home_assistant_is_off_when_nothing_is_wrong(tmp_path):
    now = datetime.now(timezone.utc)
    core = CoreService(str(tmp_path / "c.db"), profile="production")
    say(core, "n1", "cam", "sensor.health", now - timedelta(minutes=2), {"state": "ok"})
    msgs = dict(homeassistant.messages(core, now, ZoneInfo("UTC")))
    assert msgs["signalweave/v1/state/needs_attention"] == "OFF" and msgs["signalweave/v1/state/restart_loops"] == "0"
    core.close()


# -- review fixes -----------------------------------------------------------------------------------------
def test_drift_from_data_that_ended_long_ago_is_not_this_fortnight():
    s = series(10, 25)
    assert baseline_drift(s, today=LAST + timedelta(days=1))["status"] == "drift"
    assert baseline_drift(s, today=LAST + timedelta(days=2))["status"] == "drift"
    assert baseline_drift(s, today=LAST + timedelta(days=40))["status"] == "not_enough_data"


@pytest.mark.parametrize("exc", [FileNotFoundError, PermissionError, OSError])
def test_an_unreadable_edge_config_is_retried_not_a_permanent_stop(monkeypatch, tmp_path, exc):
    from signalweave_edge import main as edge_main

    def boom(*_a, **_k):
        raise exc("not ready")
    monkeypatch.setattr(edge_main, "load", boom)
    monkeypatch.setenv("SW_SPOOL_PATH", ":memory:")
    monkeypatch.setattr("sys.argv", ["x", str(tmp_path / "missing.toml")])
    with pytest.raises(SystemExit) as e:
        edge_main.main()
    assert e.value.code not in (0, 78)


def test_a_bad_edge_config_is_still_a_permanent_stop(monkeypatch, tmp_path):
    from signalweave_edge import main as edge_main
    bad = tmp_path / "bad.toml"
    bad.write_text("this is = = not toml")
    monkeypatch.setenv("SW_SPOOL_PATH", ":memory:")
    monkeypatch.setattr("sys.argv", ["x", str(bad)])
    with pytest.raises(SystemExit) as e:
        edge_main.main()
    assert e.value.code == 78


def test_maintenance_on_one_sensor_does_not_hide_the_nodes_restart_loop(tmp_path):
    from signalweave_core.attention import Attention
    from signalweave_core.attention import reference as attention_reference
    now = datetime.now(timezone.utc)
    core = CoreService(str(tmp_path / "c.db"), profile="production")
    say(core, "n1", "n1-supervisor", "node.status", now - timedelta(minutes=1),
        {"remote_settings": False, "commands_refused": 0, "restarts_recent": 3, "restart_backoff_s": 40.0})
    say(core, "n1", "cam", "sensor.health", now - timedelta(minutes=2), {"state": "ok"})
    att = Attention(core)
    att.maintain("n1", "cam", 60, attention_reference(core, now), "admin", now)
    msgs = dict(homeassistant.messages(core, now, ZoneInfo("UTC")))
    assert msgs["signalweave/v1/state/restart_loops"] == "1"
    core.close()


def test_the_rf_window_across_an_hour_boundary_uses_each_readings_own_hour():
    now = datetime(2026, 12, 18, 10, 20, tzinfo=timezone.utc)
    ev = []
    for d in range(1, 15):
        for m in (5, 25, 45):
            ev.append(rf(now.replace(hour=9, minute=m) - timedelta(days=d), -60.0))
            ev.append(rf(now.replace(hour=10, minute=m) - timedelta(days=d), -40.0))
    ev += [rf(now.replace(minute=m), -40.0) for m in (2, 8, 14)]  # exactly the usual level for hour 10
    assert unusual_bands(ev, now)["status"] == "usual"


def test_flagged_readings_are_not_baseline_evidence():
    def flagged(e, *flags):
        e["quality"] = {"score": 0.5, "flags": list(flags)}
        return e
    now = datetime(2026, 12, 18, 14, 20, tzinfo=timezone.utc)
    old = [flagged(e, "uncalibrated") for e in history(9, -60.0)]
    new = [flagged(e, "overflow") for e in recent(-40.0)]
    assert unusual_bands(old + new, now)["status"] != "unusual"
    # a rate_suspect newest hour against a clean history is no evidence either
    new2 = [flagged(e, "rate_suspect") for e in recent(-40.0)]
    assert unusual_bands(history(10, -60.0) + new2, now)["status"] == "not_enough_data"
    # an uncalibrated history is not compared with calibrated readings
    assert unusual_bands(old + recent(-40.0), now)["status"] == "not_enough_data"


# -- the "needs attention" signals agree with the dashboard while an advisory stands ------------------------
def test_prometheus_is_not_clear_while_an_advisory_stands():
    adv = [{"node": "n1", "cause": "restart_loop"}]
    for status in ("clear", "ignored"):
        out = opsmetrics.lines(report(status=status, nodes=[]), None, adv)
        assert 'signalweave_attention_status{state="advisory"} 1' in out
        assert 'signalweave_attention_status{state="clear"} 0' in out
        assert 'signalweave_attention_status{state="ignored"} 0' in out
    out = opsmetrics.lines(report(status="clear", nodes=[]), None, [])  # nothing standing: clear stays clear
    assert 'signalweave_attention_status{state="clear"} 1' in out
    assert 'signalweave_attention_status{state="advisory"} 0' in out
    out = opsmetrics.lines(report(status="attention"), None, adv)  # a problem outranks an advisory
    assert 'signalweave_attention_status{state="attention"} 1' in out
    assert 'signalweave_attention_status{state="advisory"} 0' in out
    out = opsmetrics.lines(report(status="checking", nodes=[]), None, adv)  # checking is never turned into clear
    assert 'signalweave_attention_status{state="checking"} 1' in out
    assert 'signalweave_attention_status{state="advisory"} 0' in out


def test_home_assistant_is_on_during_a_restart_loop_and_has_an_advisory_count(tmp_path):
    now = datetime.now(timezone.utc)
    core = CoreService(str(tmp_path / "c.db"), profile="production")
    say(core, "n1", "n1-supervisor", "node.status", now - timedelta(minutes=1),
        {"remote_settings": False, "commands_refused": 0, "restarts_recent": 3, "restart_backoff_s": 40.0})
    msgs = dict(homeassistant.messages(core, now, ZoneInfo("UTC")))
    assert msgs["signalweave/v1/state/attention_errors"] == "0"
    assert msgs["signalweave/v1/state/attention_warnings"] == "0"
    assert msgs["signalweave/v1/state/advisories"] == "1"
    assert msgs["signalweave/v1/state/needs_attention"] == "ON"  # as the dashboard's "Worth a look"
    cfg = json.loads(msgs["homeassistant/sensor/signalweave_advisories/config"])
    assert cfg["state_topic"] == "signalweave/v1/state/advisories"
    core.close()


def test_home_assistant_counts_the_drift_advisory(tmp_path, monkeypatch):
    now = datetime.now(timezone.utc)
    core = CoreService(str(tmp_path / "c.db"), profile="production")
    say(core, "n1", "cam", "sensor.health", now - timedelta(minutes=2), {"state": "ok"})
    drift = {"status": "drift", "direction": "higher", "text": "t", "fix": "f"}
    monkeypatch.setattr(homeassistant, "drift_for", lambda core, now, tz: drift)
    msgs = dict(homeassistant.messages(core, now, ZoneInfo("UTC")))
    assert msgs["signalweave/v1/state/advisories"] == "1" and msgs["signalweave/v1/state/needs_attention"] == "ON"
    monkeypatch.setattr(homeassistant, "drift_for", lambda core, now, tz: {"status": "steady"})
    msgs = dict(homeassistant.messages(core, now, ZoneInfo("UTC")))
    assert msgs["signalweave/v1/state/advisories"] == "0" and msgs["signalweave/v1/state/needs_attention"] == "OFF"
    core.close()


def test_home_assistant_drift_failure_leaves_the_rest_working(tmp_path, monkeypatch):
    now = datetime.now(timezone.utc)
    core = CoreService(str(tmp_path / "c.db"), profile="production")
    def boom(*a):
        raise RuntimeError("x")
    monkeypatch.setattr(homeassistant, "baseline_drift", boom)
    msgs = dict(homeassistant.messages(core, now, ZoneInfo("UTC")))
    assert msgs["signalweave/v1/state/advisories"] == "0" and "signalweave/v1/state/arrivals_today" in msgs
    core.close()


def test_the_broker_does_not_keep_an_old_state_for_a_home_assistant_that_starts_later(tmp_path):
    """Seen with Home Assistant 2026.12.3: it showed the retained values of a core that had long stopped as new."""
    from signalweave_core.mqtt_ingest import publish_states
    now, sent = datetime.now(timezone.utc), {}

    class Client:
        def publish(self, topic, body, qos, retain, properties=None):
            assert qos == 1 and retain
            sent[topic] = body, getattr(properties, "MessageExpiryInterval", None)
    core = CoreService(str(tmp_path / "c.db"), profile="production")
    say(core, "n1", "door", "presence.enrolled_device", now, {"enrollment_ref": "ann", "present": True},
        synthetic=False)
    publish_states(Client(), homeassistant.messages(core, now, ZoneInfo("UTC")))
    configs = {t: json.loads(body) for t, (body, _) in sent.items() if t.startswith("homeassistant/")}
    assert len(configs) == 12 and all(sent[t][1] is None for t in configs)  # an entity does not go
    for conf in configs.values():
        kept = sent[conf["state_topic"]][1]
        if "expire_after" in conf:
            assert 120 < kept < conf["expire_after"]  # longer than two rounds of core
        else:
            assert conf["device_class"] == "presence" and kept is None
    core.close()
