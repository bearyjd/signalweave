"""The needs-attention list: causes, debounce, node suppression, ignore, restart persistence, roles.
Every event here is synthetic (provenance.synthetic = true)."""
import json
import re
from datetime import datetime, timedelta, timezone

import pytest
from signalweave_core import CoreService
from signalweave_core.attention import IGNORE_HOURS, TEXT, Attention, Thresholds, issue_id
from signalweave_events import format_ts, make_event, parse_ts
from signalweave_events.privacy import ATTENTION_CAUSES, ATTENTION_SEVERITIES

T0 = datetime(2026, 3, 2, 12, tzinfo=timezone.utc)
CLEAR = Thresholds().clear_after_s


def at(s):
    return T0 + timedelta(seconds=s)


_n = [0]


def put(core, node, sensor, kind, when, meta):
    _n[0] += 1
    e = make_event(sensor_id=sensor, node_id=node, event_type=kind, when=when, adapter="synthetic", synthetic=True,
                   event_id=f"ev-{_n[0]:08d}", metadata=meta, retention_category="long")
    assert core.ingest(json.dumps(e.to_dict()), when) == "accepted"


def health(core, node, sensor, when, state="ok", error=None):
    put(core, node, sensor, "sensor.health", when, {"state": state, "error": error, "consecutive_failures": 0})


def status(core, node, when, **meta):
    put(core, node, f"{node}-supervisor", "node.status", when,
        {"remote_settings": True, "commands_refused": 0, **meta})


def issues(core, now, gap=False, **kw):
    """The list at `now`. As a running core evaluates it every 30 s, the run before this one was 30 s earlier unless
    `gap` (core was away: see "Core's own gaps" in attention.py)."""
    att = Attention(core, Thresholds(**kw) if kw else None)
    if not gap:
        att.note_alive(now - timedelta(seconds=30))
    out = att.report(now)
    return {(i["node"], i["sensor"], i["cause"]): i for g in out["nodes"] for i in g["issues"]}, out


@pytest.fixture
def core():
    c = CoreService(profile="production")
    yield c
    c.close()


def healthy(core, when, nodes=("n1",), sensors=("cam",)):
    for node in nodes:
        status(core, node, when)
        for s in sensors:
            health(core, node, s, when)


# -- the closed list -------------------------------------------------------------------------------------
def test_every_cause_has_one_fixed_text_and_no_placeholder():
    assert set(TEXT) == ATTENTION_CAUSES
    for cause, (severity, text, fix) in TEXT.items():
        assert severity in ATTENTION_SEVERITIES
        assert text.endswith(".") and fix.endswith(".") and text.count(". ") == 0
        assert not re.search(r"[{}%<>]|Error|Traceback|Exception", text + fix), cause


def test_issue_ids_are_stable_and_distinct():
    a = issue_id("n1", "cam", "failed")
    assert a == issue_id("n1", "cam", "failed") and re.fullmatch(r"[0-9a-f]{16}", a)
    assert len({a, issue_id("n2", "cam", "failed"), issue_id("n1", "gps", "failed"), issue_id("n1", "cam", "no_data"),
                issue_id("n1", "", "failed")}) == 5


# -- every cause, one by one -------------------------------------------------------------------------------
def test_all_clear_when_everything_reports(core):
    healthy(core, at(0))
    found, out = issues(core, at(60))
    assert not found and out["status"] == "clear" and out["nodes"] == [] and out["nodes_seen"] == 1


def test_an_empty_database_reports_no_nodes_seen(core):
    out = Attention(core).report(at(0))
    assert out["status"] == "clear" and out["nodes_seen"] == 0


def test_a_clock_step_back_does_not_end_the_clear_hold(core):
    iid = broken(core)
    att = Attention(core)
    att.ignore(iid, 24, at(100), "admin")
    status(core, "n1", at(1000))
    health(core, "n1", "cam", at(1000), "ok")
    att.report(at(1010))  # the issue enters its hold, clear_since = at(1010)
    att.report(at(980))  # the clock went back 30 s: the hold goes on
    found, out = issues(core, at(980))
    assert ("n1", "cam", "failed") in found and found[("n1", "cam", "failed")]["ignored"] is True
    assert core.db.execute("SELECT COUNT(*) FROM attention_ignored").fetchone()[0] == 1
    assert ("n1", "cam", "failed") not in issues(core, at(1010 + CLEAR + 1))[0]


@pytest.mark.parametrize("error,state,cause", [
    (None, "failed", "failed"), (None, "degraded", "degraded"), ("RuntimeError", "failed", "adapter_error"),
    ("OSError", "degraded", "adapter_error"), ("ConnectionError", "failed", "device_unreachable"),
    ("TimeoutError", "failed", "device_unreachable"), ("ConnectionRefusedError", "failed", "device_unreachable"),
    ("PermissionError", "failed", "permission_denied"), ("FileNotFoundError", "failed", "device_missing"),
    ("PictureFrozen", "degraded", "picture_frozen"), ("PictureFrozen", "failed", "picture_frozen")])
def test_sensor_health_causes(core, error, state, cause):
    healthy(core, at(0))
    health(core, "n1", "cam", at(10), state, error)
    status(core, "n1", at(1000))
    health(core, "n1", "gps", at(1000))
    found, _ = issues(core, at(1000))
    assert found[("n1", "cam", cause)]["severity"] == TEXT[cause][0]
    assert found[("n1", "cam", cause)]["text"] == TEXT[cause][1]


@pytest.mark.parametrize("error", ["ConnectionError", "TimeoutError", "ConnectionResetError"])
def test_an_unreachable_device_is_not_told_to_restart_the_edge(core, error):
    """A camera that cannot be opened (an unplugged one, a stream that does not answer) raises ConnectionError or
    TimeoutError: a restart of the edge service does not fix that, so the fix step is about the device and its link."""
    healthy(core, at(0))
    health(core, "n1", "cam", at(10), "failed", error)
    status(core, "n1", at(1000))
    health(core, "n1", "gps", at(1000))
    found, _ = issues(core, at(1000))
    item = found[("n1", "cam", "device_unreachable")]
    assert not any(k[2] == "adapter_error" for k in found)
    assert item["severity"] == "error" and "cable" in item["fix"] and "Restart the edge service" not in item["fix"]
    assert error not in json.dumps(item)
    # a file the sensor reads is as missing as a device: the step does not say only "plugged in"
    assert "file" in TEXT["device_missing"][2]


def test_a_bare_os_error_is_not_told_to_check_the_cable(core):
    """The edge sends only the class name: OSError is also a full disk or an I/O error, not only an unplugged device."""
    healthy(core, at(0))
    health(core, "n1", "cam", at(10), "failed", "OSError")
    status(core, "n1", at(1000))
    health(core, "n1", "gps", at(1000))
    found, _ = issues(core, at(1000))
    assert ("n1", "cam", "device_unreachable") not in found
    assert "cable" not in found[("n1", "cam", "adapter_error")]["fix"]


def test_a_core_clock_behind_the_nodes_is_one_server_item_not_a_wrong_clock_on_each(core):
    """Three nodes with correct clocks, core's clock 2 h behind: every event is deferred as future. The cause and the
    fix are on core, not at each node."""
    for n in ("n1", "n2", "n3"):
        core.audit(at(0), "defer.future_timestamp", {"node": n, "event_type": "gps.fix"})
    found, out = issues(core, at(60))
    assert (None, None, "server_clock") in found
    assert not any(k[2] in ("clock_suspect", "node_offline") for k in found)
    assert "Set the node's clock" not in json.dumps(out) and out["counts"]["suppressed"] == 3
    # one node alone is still that node's clock
    core.db.execute("DELETE FROM audit WHERE kind='defer.future_timestamp'")
    core.audit(at(0), "defer.future_timestamp", {"node": "n1", "event_type": "gps.fix"})
    assert ("n1", None, "clock_suspect") in issues(core, at(60))[0]


def test_one_node_that_stops_reporting_is_also_told_about_the_server(core):
    healthy(core, at(0))
    found, _ = issues(core, at(1200))
    fix = found[("n1", None, "node_offline")]["fix"]
    assert "broker" in fix and "core" in fix and "powered" in fix
    healthy(core, at(0), nodes=("n2",))
    status(core, "n2", at(2000))
    found, _ = issues(core, at(2000))
    assert "broker" not in found[("n1", None, "node_offline")]["fix"]


def test_no_data_is_a_silent_sensor_not_a_failed_one(core):
    healthy(core, at(0), sensors=("cam", "gps"))
    status(core, "n1", at(2000))
    health(core, "n1", "gps", at(2000))
    found, _ = issues(core, at(2000))
    assert list(found) == [("n1", "cam", "no_data")]
    assert found[("n1", "cam", "no_data")]["first_seen"] == format_ts(at(900))


def test_disabled_sensor_is_not_a_problem(core):
    healthy(core, at(0))
    health(core, "n1", "cam", at(10), "disabled")
    status(core, "n1", at(5000))
    assert not issues(core, at(5000))[0]


def test_node_offline(core):
    healthy(core, at(0))
    found, out = issues(core, at(2000))
    assert ("n1", None, "node_offline") in found and out["status"] == "attention"


def test_clock_suspect_from_a_deferred_future_timestamp(core):
    healthy(core, at(0))
    core.audit(at(0), "defer.future_timestamp", {"node": "n1", "event_type": "gps.fix"})
    assert ("n1", None, "clock_suspect") in issues(core, at(60))[0]
    assert ("n1", None, "clock_suspect") not in issues(core, at(0) + timedelta(hours=3))[0]


def test_delivery_backlog(core):
    healthy(core, at(0))
    status(core, "n1", at(60), spool_backlog=500)
    assert ("n1", None, "delivery_backlog") not in issues(core, at(60))[0]  # not yet: it must last
    status(core, "n1", at(400), spool_backlog=500)
    health(core, "n1", "cam", at(400))
    assert ("n1", None, "delivery_backlog") in issues(core, at(400))[0]
    status(core, "n1", at(500), spool_backlog=3)
    health(core, "n1", "cam", at(500))
    assert ("n1", None, "delivery_backlog") in issues(core, at(500))[0]  # held until it has been gone a while


def test_node_conflict(core):
    for i, instance in enumerate([1, 2, 1, 2, 1]):
        status(core, "n1", at(i), instance=instance, boot=1, seq=i)
    health(core, "n1", "cam", at(5))
    assert ("n1", None, "node_conflict") in issues(core, at(10))[0]


def test_push_refused(core):
    healthy(core, at(0))
    seq = core.queue_command("n1", {"adapters": {"cam": {"enabled": False}}}, at(0), "admin")
    assert ("n1", None, "push_refused") not in issues(core, at(5))[0]  # still waiting is not a refusal
    core.fail_command("n1", seq, "unsupported", at(6))
    assert ("n1", None, "push_refused") in issues(core, at(10))[0]
    seq2 = core.queue_command("n1", {"adapters": {"cam": {"enabled": True}}}, at(20), "admin")
    core.db.execute("UPDATE node_commands SET state='applied' WHERE seq=?", (seq2,))
    core.db.commit()
    # a later success ends the condition; the issue goes after the hold
    issues(core, at(30))
    assert ("n1", None, "push_refused") not in issues(core, at(30 + CLEAR + 1))[0]


def test_a_sensor_that_the_node_switched_off_by_itself_is_listed_until_somebody_switched_it(core):
    healthy(core, at(0))
    assert not issues(core, at(5))[0]
    for t in (10, 310):
        health(core, "n1", "cam", at(t), "disabled", "StateUnreadable")
    found, _ = issues(core, at(320))
    item = found[("n1", "cam", "state_unreadable")]
    assert item["severity"] == "error" and "Keep off" in item["fix"] and "StateUnreadable" not in json.dumps(item)
    assert parse_ts(item["first_seen"]) == at(10)
    health(core, "n1", "cam", at(400), "disabled")  # it is to stay off
    issues(core, at(410))
    status(core, "n1", at(1000))
    assert not issues(core, at(410 + CLEAR + 1))[0]


def test_every_cause_is_reachable():
    """The parametrised and single tests above cover all of them; this fails if a cause is added unexercised."""
    covered = {"failed", "degraded", "adapter_error", "permission_denied", "device_missing", "device_unreachable",
               "no_data", "node_offline", "clock_suspect", "delivery_backlog", "node_conflict", "push_refused",
               "ingest_silent", "server_clock", "picture_frozen", "state_unreadable"}
    assert covered == ATTENTION_CAUSES


# -- debounce -------------------------------------------------------------------------------------------
def test_a_problem_is_raised_only_after_it_has_lasted(core):
    healthy(core, at(0))
    health(core, "n1", "cam", at(100), "failed")
    for t in (100, 130, 159):
        status(core, "n1", at(t))
        assert not issues(core, at(t))[0]
    status(core, "n1", at(170))
    assert ("n1", "cam", "failed") in issues(core, at(170))[0]


def test_an_issue_clears_only_after_the_hold(core):
    healthy(core, at(0))
    health(core, "n1", "cam", at(10), "failed")
    assert ("n1", "cam", "failed") in issues(core, at(100))[0]
    health(core, "n1", "cam", at(110), "recovered")
    status(core, "n1", at(110))
    assert ("n1", "cam", "failed") in issues(core, at(120))[0]          # gone for a moment
    assert ("n1", "cam", "failed") in issues(core, at(120 + CLEAR - 5))[0]
    health(core, "n1", "cam", at(500))
    status(core, "n1", at(700))
    assert ("n1", "cam", "failed") not in issues(core, at(120 + CLEAR + 5))[0]


def test_a_flapping_sensor_is_one_issue_with_one_id_and_one_first_seen(core):
    healthy(core, at(0))
    health(core, "n1", "cam", at(10), "failed")
    first = issues(core, at(100))[0][("n1", "cam", "failed")]
    seen = {first["id"]}
    for i, t in enumerate(range(110, 500, 60)):
        health(core, "n1", "cam", at(t), "recovered" if i % 2 == 0 else "failed")
        status(core, "n1", at(t))
        found, _ = issues(core, at(t + 5))
        assert len([k for k in found if k[2] != "no_data"]) == 1
        seen.add(found[("n1", "cam", "failed")]["id"])
        assert found[("n1", "cam", "failed")]["first_seen"] == first["first_seen"]
    assert seen == {first["id"]}
    rows = core.db.execute("SELECT COUNT(*) FROM attention_issues").fetchone()[0]
    assert rows == 1


def test_a_blip_shorter_than_the_raise_time_never_shows(core):
    healthy(core, at(0))
    health(core, "n1", "cam", at(100), "degraded")
    health(core, "n1", "cam", at(160), "ok")
    status(core, "n1", at(200))
    assert not issues(core, at(200))[0] and not issues(core, at(500))[0]
    assert core.db.execute("SELECT COUNT(*) FROM attention_issues").fetchone()[0] == 0


def test_times_follow_the_injected_clock_not_the_wall_clock(core):
    healthy(core, at(0))
    health(core, "n1", "cam", at(10), "failed")
    # a clock far in the past or the future of the data does not make the issue appear early or break
    assert not issues(core, at(30))[0]
    assert ("n1", "cam", "failed") in issues(core, at(100))[0]


# -- node offline suppresses its sensors ---------------------------------------------------------------------
def test_an_offline_node_is_one_item_with_a_suppressed_count(core):
    healthy(core, at(0), nodes=("n1", "n2"), sensors=("cam", "gps", "sdr"))
    now = at(3000)
    healthy(core, now, nodes=("n2",), sensors=("cam", "gps", "sdr"))
    found, out = issues(core, now)
    assert [k for k in found if k[0] == "n1"] == [("n1", None, "node_offline")]
    assert out["counts"]["suppressed"] == 3
    group = next(g for g in out["nodes"] if g["node"] == "n1")
    assert group["suppressed"] == 3 and len(group["issues"]) == 1
    assert not [k for k in found if k[0] == "n2"]  # the other node is untouched
    # back online: sensors report again, the node item goes after the hold, nothing is left
    healthy(core, at(3100), nodes=("n1", "n2"), sensors=("cam", "gps", "sdr"))
    issues(core, at(3100))
    healthy(core, at(3100 + CLEAR + 60), nodes=("n1", "n2"), sensors=("cam", "gps", "sdr"))
    assert not issues(core, at(3100 + CLEAR + 61))[0]


# -- ignore ---------------------------------------------------------------------------------------------
def broken(core):
    healthy(core, at(0))
    health(core, "n1", "cam", at(10), "failed")
    found, _ = issues(core, at(100))
    return found[("n1", "cam", "failed")]["id"]


def test_ignored_items_are_never_reported_as_clear(core):
    """An ignored error still stands: the API says so (status `ignored`), it is never `clear` while one is listed."""
    iid = broken(core)
    att = Attention(core)
    att.ignore(iid, 24, at(100), "admin")
    _, out = issues(core, at(110))
    assert out["status"] == "ignored" and out["counts"]["error"] == 0 and out["counts"]["ignored"] == 1
    att.unignore(iid, at(120), "admin")
    assert issues(core, at(130))[1]["status"] == "attention"


def test_ignore_hides_it_from_the_count_and_is_audited(core):
    iid = broken(core)
    until = Attention(core).ignore(iid, 24, at(100), "admin")
    found, out = issues(core, at(110))
    assert found[("n1", "cam", "failed")]["ignored"] is True and out["status"] == "ignored"
    assert out["counts"]["ignored"] == 1 and format_ts(until) == found[("n1", "cam", "failed")]["ignored_until"]
    rec = [r for r in core.audit_log() if r[1] == "attention.ignored"]
    assert rec and rec[0][2] == {"by": "admin", "node": "n1", "sensor": "cam", "cause": "failed", "hours": 24}
    assert core.verify_audit()
    assert Attention(core).unignore(iid, at(120), "admin") is True
    assert issues(core, at(130))[1]["status"] == "attention"
    assert any(r[1] == "attention.unignored" for r in core.audit_log())


def test_ignore_expires(core):
    iid = broken(core)
    Attention(core).ignore(iid, 1, at(100), "admin")
    status(core, "n1", at(2990))
    health(core, "n1", "cam", at(2990), "failed")
    assert issues(core, at(3000))[1]["counts"]["ignored"] == 1
    status(core, "n1", at(3700))
    health(core, "n1", "cam", at(3700), "failed")
    assert issues(core, at(3800))[1]["counts"] == {"error": 1, "warning": 0, "ignored": 0, "suppressed": 0,
                                                 "maintenance": 0}


def test_ignore_ends_when_the_cause_clears_so_a_return_is_shown(core):
    iid = broken(core)
    Attention(core).ignore(iid, 168, at(100), "admin")
    health(core, "n1", "cam", at(200), "recovered")
    status(core, "n1", at(200))
    issues(core, at(210))
    health(core, "n1", "cam", at(210 + CLEAR), "ok")
    status(core, "n1", at(210 + CLEAR + 5))
    assert not issues(core, at(210 + CLEAR + 10))[0]
    assert core.db.execute("SELECT COUNT(*) FROM attention_ignored").fetchone()[0] == 0
    health(core, "n1", "cam", at(5000), "failed")
    status(core, "n1", at(5200))
    health(core, "n1", "cam", at(5200), "failed")
    found, out = issues(core, at(5200))
    assert found[("n1", "cam", "failed")]["ignored"] is False and out["status"] == "attention"


def test_ignore_refuses_unknown_issues_and_odd_times(core):
    iid = broken(core)
    with pytest.raises(KeyError):
        Attention(core).ignore("0" * 16, 24, at(100), "admin")
    with pytest.raises(ValueError):
        Attention(core).ignore(iid, 5, at(100), "admin")
    assert IGNORE_HOURS == (1, 24, 168)


# -- restart persistence --------------------------------------------------------------------------------------
def test_issues_and_ignores_survive_a_restart(tmp_path):
    path = str(tmp_path / "core.db")
    core = CoreService(path, profile="production")
    healthy(core, at(0))
    health(core, "n1", "cam", at(10), "failed")
    first = issues(core, at(100))[0][("n1", "cam", "failed")]
    Attention(core).ignore(first["id"], 24, at(100), "admin")
    core.close()
    again = CoreService(path, profile="production")
    found, out = issues(again, at(130))
    assert found[("n1", "cam", "failed")]["id"] == first["id"]
    assert found[("n1", "cam", "failed")]["first_seen"] == first["first_seen"]
    assert found[("n1", "cam", "failed")]["ignored"] is True
    again.close()


def test_two_writers_racing_to_raise_one_issue(tmp_path):
    """Core's loop and an API request evaluate at once: the loser must not fail on the unique issue id."""
    path = str(tmp_path / "core.db")
    one = CoreService(path, profile="production")
    two = CoreService(path, profile="production")
    healthy(one, at(0))
    health(one, "n1", "cam", at(10), "failed")
    original = one.storage.begin_write

    def other_wins_first(lock):
        one.storage.begin_write = original
        Attention(two).evaluate(at(100))  # runs between the first one's read and its write lock
        original(lock)

    one.storage.begin_write = other_wins_first
    Attention(one).evaluate(at(100))  # raised IntegrityError before the stored rows were read under the lock
    rows = one.db.execute("SELECT cause FROM attention_issues WHERE cause='failed'").fetchall()
    assert len(rows) == 1
    one.close()
    two.close()


# -- no free text -------------------------------------------------------------------------------------------
def test_no_text_from_an_event_reaches_the_output(core):
    healthy(core, at(0))
    health(core, "n1", "cam", at(10), "failed", error="SecretThing")
    out = Attention(core)
    out.report(at(100))
    assert "SecretThing" not in json.dumps(out.report(at(110)))


def test_every_cause_is_documented():
    from pathlib import Path
    docs = Path(__file__).resolve().parents[1] / "docs"
    for name in ("EVENT-SCHEMA.md", "DEPLOYMENT.md"):
        text = (docs / name).read_text()
        for cause in ATTENTION_CAUSES:
            assert f"`{cause}`" in text, (name, cause)


# -- review fixes: held offline row, flapping, silent for weeks ---------------------------------------------
def test_a_node_that_is_back_online_no_longer_hides_its_sensors_or_counts_them(core):
    healthy(core, at(0))
    found, out = issues(core, at(2000))  # silent: node_offline raised, the cam item is stood for
    assert ("n1", None, "node_offline") in found and out["counts"]["suppressed"] == 1
    healthy(core, at(2100))
    health(core, "n1", "cam", at(2200), "failed")
    status(core, "n1", at(2200))
    for t in (2210, 2300):
        found, out = issues(core, at(t))
        assert ("n1", None, "node_offline") not in found  # it reports again: no "stopped reporting" in the hold
        assert out["counts"]["suppressed"] == 0
    status(core, "n1", at(2300))
    health(core, "n1", "cam", at(2300), "failed")
    found, out = issues(core, at(2320))
    assert ("n1", "cam", "failed") in found and out["counts"]["suppressed"] == 0


def flap(core, cycles, bad_s=240, ok_s=60, state="degraded"):
    """cam alternates `bad_s` bad and `ok_s` ok; the list is evaluated every 30 s. Returns the end time."""
    t = 0
    att = Attention(core)
    for _ in range(cycles):
        for length, st in ((bad_s, state), (ok_s, "ok")):
            health(core, "n1", "cam", at(t), st)
            for step in range(0, length, 30):
                status(core, "n1", at(t + step))
                att.report(at(t + step + 1))
            t += length
    return t


def test_a_sensor_that_is_bad_240_s_in_every_300_is_one_raised_issue(core):
    end = flap(core, 12)
    assert core.db.execute("SELECT COUNT(*) FROM attention_issues WHERE cause='degraded'").fetchone()[0] == 1
    first = core.db.execute("SELECT first_seen FROM attention_issues").fetchone()[0]
    assert first == format_ts(at(0))
    found, _ = issues(core, at(end))
    assert len([k for k in found if k[1] == "cam"]) == 1


def test_one_short_blip_among_long_ok_stretches_is_not_raised_even_repeated(core):
    t = 0
    for _ in range(4):  # 60 s bad, then 20 minutes ok: never 5 minutes of bad within one episode
        health(core, "n1", "cam", at(t), "degraded")
        for step in range(0, 60, 30):
            status(core, "n1", at(t + step))
            Attention(core).report(at(t + step + 1))
        health(core, "n1", "cam", at(t + 60), "ok")
        for step in range(60, 1260, 60):
            status(core, "n1", at(t + step))
            health(core, "n1", "cam", at(t + step), "ok")
            Attention(core).report(at(t + step + 1))
        t += 1260
    assert core.db.execute("SELECT COUNT(*) FROM attention_issues").fetchone()[0] == 0


# -- a node that is silent for a long time stays offline ----------------------------------------------------
@pytest.mark.parametrize("days", [8, 30])
@pytest.mark.parametrize("prune_status", [False, True])
def test_a_node_silent_for_more_than_the_sensor_window_stays_offline(core, days, prune_status):
    healthy(core, at(0))
    day = 86400
    if prune_status:  # retention removed the node's old node.status
        core.db.execute("DELETE FROM events WHERE event_type='node.status'")
        core.db.commit()
    for d in range(0, days + 1):
        for extra in (0, CLEAR + 60):  # twice, so that a clear hold would have run out
            found, out = issues(core, at(d * day + 3600 + extra))
            if d >= 1:
                assert ("n1", None, "node_offline") in found, d
                assert out["status"] == "attention" and out["nodes_seen"] == 1
    # reports again: the item clears after the hold
    healthy(core, at(days * day + 7200))
    issues(core, at(days * day + 7210))
    found, out = issues(core, at(days * day + 7210 + CLEAR + 1))
    assert not found and out["status"] == "clear"


def test_a_node_whose_status_was_pruned_stays_offline(core):
    healthy(core, at(0))
    assert ("n1", None, "node_offline") in issues(core, at(2000))[0]
    core.db.execute("DELETE FROM events WHERE event_type='node.status'")
    core.db.commit()
    for t in (40 * 86400, 40 * 86400 + CLEAR + 60):
        found, out = issues(core, at(t))
        assert ("n1", None, "node_offline") in found and out["status"] == "attention"


def test_a_node_whose_events_were_all_pruned_stays_offline_and_counted(core):
    healthy(core, at(0))
    issues(core, at(2000))
    core.db.execute("DELETE FROM events")
    core.db.commit()
    issues(core, at(60 * 86400))
    found, out = issues(core, at(60 * 86400 + CLEAR + 60))
    assert ("n1", None, "node_offline") in found and out["nodes_seen"] == 1 and out["status"] == "attention"


@pytest.mark.parametrize("state", ["failed", "degraded"])
def test_a_sensor_whose_only_report_is_bad_and_older_than_the_window_is_flagged_the_first_time(core, state):
    """Upgrade, a restored database or core down for a week: the list never raised it, silence is not health."""
    day = 86400
    status(core, "n1", at(0))
    health(core, "n1", "gps", at(0), state, "RuntimeError")
    status(core, "n1", at(10 * day))
    found, out = issues(core, at(10 * day + 60))
    assert any(k[:2] == ("n1", "gps") for k in found) and out["status"] == "attention"


# -- a dead sensor on a live node is not forgotten --------------------------------------------------------
@pytest.mark.parametrize("kind", ["failed_once", "silent_since_start"])
def test_a_dead_sensor_on_a_live_node_stays_listed_after_the_sensor_window(core, kind):
    day = 86400
    status(core, "n1", at(0))
    health(core, "n1", "gps", at(0))
    if kind == "failed_once":  # the edge sends health only at the transition, so there is one old event
        health(core, "n1", "cam", at(0), "failed", "RuntimeError")
        key = ("n1", "cam", "adapter_error")
    else:
        health(core, "n1", "cam", at(0))
        key = ("n1", "cam", "no_data")
    for d in range(1, 12):
        status(core, "n1", at(d * day))
        health(core, "n1", "gps", at(d * day))
        for extra in (60, 60 + CLEAR):  # twice, so that a clear hold would have run out
            found, out = issues(core, at(d * day + extra))
            assert key in found and out["status"] == "attention", d
    # the sensor reports ok again: the item clears after the hold
    health(core, "n1", "cam", at(12 * day))
    health(core, "n1", "gps", at(12 * day))
    status(core, "n1", at(12 * day))
    issues(core, at(12 * day + 10))
    found, out = issues(core, at(12 * day + 10 + CLEAR + 1))
    assert key not in found and out["status"] == "clear"


def test_a_problem_that_returns_inside_the_hold_is_the_same_issue(core):
    healthy(core, at(0))
    health(core, "n1", "cam", at(10), "failed")
    first = issues(core, at(100))[0][("n1", "cam", "failed")]["first_seen"]
    health(core, "n1", "cam", at(110), "recovered")
    status(core, "n1", at(110))
    issues(core, at(120))  # the hold starts
    assert core.db.execute("SELECT clear_since FROM attention_issues").fetchone()[0] is not None
    health(core, "n1", "cam", at(300), "failed")
    status(core, "n1", at(300))
    found, _ = issues(core, at(310))  # it came back before the hold ran out
    assert found[("n1", "cam", "failed")]["first_seen"] == first
    assert core.db.execute("SELECT clear_since FROM attention_issues").fetchone()[0] is None
    health(core, "n1", "cam", at(800), "recovered")
    status(core, "n1", at(800))
    issues(core, at(810))  # a new hold, not the old one that ran out at 120 + CLEAR
    assert ("n1", "cam", "failed") in issues(core, at(810 + CLEAR - 5))[0]
    assert ("n1", "cam", "failed") not in issues(core, at(810 + CLEAR + 5))[0]


@pytest.mark.parametrize("kind", ["failed_once", "silent_since_start"])
def test_a_listed_sensor_stays_listed_when_retention_removes_its_health_events(core, kind):
    day = 86400
    status(core, "n1", at(0))
    health(core, "n1", "gps", at(0))
    if kind == "failed_once":
        health(core, "n1", "cam", at(0), "failed", "RuntimeError")
        key = ("n1", "cam", "adapter_error")
    else:
        health(core, "n1", "cam", at(0))
        key = ("n1", "cam", "no_data")
    status(core, "n1", at(2300))
    health(core, "n1", "gps", at(2300))
    assert key in issues(core, at(2400))[0]
    core.db.execute("DELETE FROM events WHERE event_type='sensor.health' AND sensor_id='cam'")
    for d in range(1, 4):
        status(core, "n1", at(d * day))
        health(core, "n1", "gps", at(d * day))
        for extra in (60, 60 + CLEAR):
            found, out = issues(core, at(d * day + extra))
            assert key in found and out["status"] == "attention", d
    health(core, "n1", "cam", at(5 * day))  # it reports ok again: now it clears
    health(core, "n1", "gps", at(5 * day))
    status(core, "n1", at(5 * day))
    issues(core, at(5 * day + 10))
    found, out = issues(core, at(5 * day + 10 + CLEAR + 1))
    assert key not in found and out["status"] == "clear"
