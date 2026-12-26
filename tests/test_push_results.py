"""Per-node results of a settings push, and revert as a new command (ADR-0020). All events are synthetic."""
import json
from datetime import datetime, timedelta, timezone

import pytest
from signalweave_core import CoreService
from signalweave_core.attention import Attention
from signalweave_core.service import Unrevertable
from signalweave_events import format_ts, make_event
from signalweave_events.commands import PUSH_RESULTS, REVERT_REFUSALS
from test_remote_settings import Rig, at, wire

T0 = datetime(2026, 3, 2, 12, tzinfo=timezone.utc)
OFF, ON = {"adapters": {"cam": {"enabled": False}}}, {"adapters": {"cam": {"enabled": True}}}
_n = [0]


def t(s):
    return T0 + timedelta(seconds=s)


def answer(core, node, seq, result, reason=None, when=None):
    _n[0] += 1
    meta = {"seq": seq, "result": result, **({"reason": reason} if reason else {})}
    e = make_event(sensor_id=f"{node}-supervisor", node_id=node, event_type="node.command", when=when or t(5),
                   adapter="synthetic", synthetic=True, event_id=f"pr-{_n[0]:08d}", metadata=meta,
                   retention_category="long")
    assert core.ingest(json.dumps(e.to_dict()), when or t(5)) == "accepted"


def push(core, node="n1", settings=OFF, when=0, previous=ON, **kw):
    return core.queue_command(node, settings, t(when), "admin", previous=previous, **kw)


@pytest.fixture
def core():
    c = CoreService(profile="production")
    yield c
    c.close()


def result_of(core, node):
    return {r["node_id"]: r for r in core.push_results()}[node]


# -- per-node results --------------------------------------------------------------------------------------
def test_each_node_gets_its_own_result_and_partial_application_is_visible(core):
    a, b, c, d = (push(core, n) for n in ("n1", "n2", "n3", "n4"))
    answer(core, "n1", a, "applied")
    answer(core, "n2", b, "rejected", "unsupported")
    core.due_commands(t(7200))  # n3 and n4 never answered: past the 1 h expiry
    answer(core, "n4", d, "applied", when=t(7300))  # the node's late word is final
    got = {r["node_id"]: (r["result"], r["reason"]) for r in core.push_results()}
    assert got == {"n1": ("applied", None), "n2": ("refused", "unsupported"), "n3": ("timed_out", None),
                   "n4": ("applied", None)}
    assert c and {r["result_text"] for r in core.push_results()} <= set(PUSH_RESULTS.values())


def test_a_node_offline_during_the_push_says_no_answer_yet_then_timed_out_and_raises_nothing_new(core):
    seq = push(core, "n1", when=0)
    assert result_of(core, "n1")["result"] == "no_answer"
    assert result_of(core, "n1")["result_text"] == "No answer yet"
    core.due_commands(t(7200))
    assert result_of(core, "n1")["result"] == "timed_out" and result_of(core, "n1")["seq"] == seq
    att = Attention(core)
    att.note_alive(t(7199))
    causes = {i["cause"] for g in att.report(t(7200))["nodes"] for i in g["issues"]}
    assert "push_refused" not in causes  # offline is not a refusal: node_offline says it, not this


def test_the_newest_command_is_the_highest_sequence_number(core):
    old = push(core, when=100)
    new = push(core, settings=ON, when=0)  # issued "earlier" by a clock that stepped back; its number is still higher
    assert new > old
    answer(core, "n1", old, "applied")
    answer(core, "n1", new, "rejected", "failed")
    assert result_of(core, "n1")["seq"] == new and result_of(core, "n1")["result"] == "refused"


def test_a_node_that_did_not_apply_shows_through_push_refused_only(core):
    seq = push(core)
    answer(core, "n1", seq, "rejected", "invalid_setting")
    att = Attention(core)
    att.note_alive(t(9))
    out = att.report(t(10))
    found = [i for g in out["nodes"] for i in g["issues"] if i["cause"] == "push_refused"]
    assert len(found) == 1 and found[0]["node"] == "n1"


def test_a_refused_revert_raises_push_refused_like_any_refused_push(core):
    seq = push(core)
    answer(core, "n1", seq, "applied")
    rev = core.revert_command("n1", seq, t(20), "admin")
    answer(core, "n1", rev, "rejected", "failed", when=t(25))
    att = Attention(core)
    att.note_alive(t(29))
    causes = {i["cause"] for g in att.report(t(30))["nodes"] for i in g["issues"]}
    assert "push_refused" in causes


def test_the_result_words_are_a_closed_list():
    assert set(PUSH_RESULTS) == {"applied", "refused", "no_answer", "timed_out", "replaced"}
    assert set(REVERT_REFUSALS) == {"not_found", "not_applied", "no_previous", "version", "already_reverted",
                                    "superseded", "other_choice"}
    for text in [*PUSH_RESULTS.values(), *REVERT_REFUSALS.values()]:
        assert "{" not in text and text[0].isupper()


# -- revert --------------------------------------------------------------------------------------------------
def test_a_revert_is_a_new_audited_command_with_the_earlier_value(core):
    seq = push(core, when=0)
    answer(core, "n1", seq, "applied")
    rev = core.revert_command("n1", seq, t(60), "ann")
    assert rev > seq
    by = {c["seq"]: c for c in core.commands()}
    assert by[rev]["settings"] == ON and by[rev]["reverts"] == seq and by[rev]["state"] == "pending"
    assert by[rev]["actor"] == "ann" and by[seq]["state"] == "applied"  # the old command is untouched, never re-sent
    queued = [d for _, k, d in core.audit_log() if k == "node.command.queued"]
    assert queued[-1]["reverts"] == seq and queued[-1]["by"] == "ann" and queued[-1]["seq"] == rev
    assert core.verify_audit()


def test_a_revert_is_sent_and_applied_by_the_node_while_the_old_command_stays_refused():
    core, rig = CoreService(), Rig()
    for e in rig.tick():
        core.ingest(json.dumps(e), at(rig.clock), source_node="n")
    seq = core.queue_command("n", {"adapters": {"s1": {"enabled": False}}}, at(rig.clock), "ann",
                             previous={"adapters": {"s1": {"enabled": True}}})
    first = wire({"adapters": {"s1": {"enabled": False}}}, seq)
    for e in rig.tick(raw=first):
        core.ingest(json.dumps(e), at(rig.clock), source_node="n")
    assert core.commands()[0]["state"] == "applied"
    rev = core.revert_command("n", seq, at(rig.clock + 5), "ann")
    undo = next(c for c in core.due_commands(at(rig.clock + 5)) if c["seq"] == rev)
    for e in rig.tick(raw=wire(undo["settings"], rev)):
        core.ingest(json.dumps(e), at(rig.clock), source_node="n")
    assert {c["seq"]: c["state"] for c in core.commands()} == {seq: "applied", rev: "applied"}
    assert rig.probe.starts == 2  # started again by the revert
    refused = rig.node.remote_refused.get("replay", 0)
    rig.tick(raw=first)  # a captured copy of the old command, replayed
    assert rig.node.remote_refused.get("replay", 0) == refused + 1
    assert rig.state.last_seq == rev


@pytest.mark.parametrize("make, code", [
    (lambda c: 999, "not_found"),
    (lambda c: push(c), "not_applied"),                                  # still pending
    (lambda c: push(c, previous=None), "no_previous"),
])
def test_a_revert_is_refused_with_a_fixed_reason(core, make, code):
    seq = make(core)
    if code == "no_previous":
        answer(core, "n1", seq, "applied")
    with pytest.raises(Unrevertable) as exc:
        core.revert_command("n1", seq, t(30), "admin")
    assert exc.value.code == code and str(exc.value) == REVERT_REFUSALS[code]
    assert len(core.commands()) == (0 if code == "not_found" else 1)  # nothing was queued


def test_a_refused_or_timed_out_push_cannot_be_reverted(core):
    a, b = push(core, when=0), push(core, "n2", when=0)
    answer(core, "n1", a, "rejected", "failed")
    core.due_commands(t(7200))
    for node, seq in (("n1", a), ("n2", b)):
        with pytest.raises(Unrevertable) as exc:
            core.revert_command(node, seq, t(7300), "admin")
        assert exc.value.code == "not_applied"


def test_a_stale_revert_is_refused_once_a_newer_change_touches_the_same_sensor(core):
    first = push(core, settings=OFF, previous=ON, when=0)
    answer(core, "n1", first, "applied")
    second = push(core, settings=ON, previous=OFF, when=10)  # someone switched it back on, and it applied
    answer(core, "n1", second, "applied", when=t(11))
    with pytest.raises(Unrevertable) as exc:
        core.revert_command("n1", first, t(20), "admin")
    assert exc.value.code == "superseded"
    s2 = {"adapters": {"s2": {"enabled": True}}}
    other = push(core, settings={"adapters": {"s2": {"enabled": False}}}, previous=s2, when=30)
    answer(core, "n1", other, "applied", when=t(31))  # a different sensor does not make the second one stale
    assert core.revert_command("n1", second, t(40), "admin") > other


def test_a_change_is_reverted_only_once_but_a_failed_revert_can_be_tried_again(core):
    seq = push(core)
    answer(core, "n1", seq, "applied")
    rev = core.revert_command("n1", seq, t(10), "admin")
    with pytest.raises(Unrevertable) as exc:
        core.revert_command("n1", seq, t(11), "admin")
    assert exc.value.code == "already_reverted"
    answer(core, "n1", rev, "rejected", "failed", when=t(12))
    again = core.revert_command("n1", seq, t(20), "admin")
    assert again > rev
    # and a revert can itself be reverted (it carries the value it replaced)
    answer(core, "n1", again, "applied", when=t(21))
    assert core.commands()[0]["settings"] == ON
    assert core.revert_command("n1", again, t(30), "admin") > again


def test_revertable_is_reported_for_the_dashboard(core):
    seq = push(core)
    assert core.commands()[0]["revertable"] is False
    answer(core, "n1", seq, "applied")
    assert core.commands()[0]["revertable"] is True
    core.revert_command("n1", seq, t(10), "admin")
    assert {c["seq"]: c["revertable"] for c in core.commands()}[seq] is False


def test_a_revert_to_an_offline_node_waits_and_times_out_like_any_command(core):
    seq = push(core)
    answer(core, "n1", seq, "applied")
    rev = core.revert_command("n1", seq, t(10), "admin")
    assert result_of(core, "n1")["seq"] == rev and result_of(core, "n1")["result"] == "no_answer"
    core.due_commands(t(10 + 7200))
    assert result_of(core, "n1")["result"] == "timed_out"
    assert core.revert_command("n1", seq, t(8000), "admin") > rev  # nothing changed on the node: try again


def test_the_audit_chain_stays_intact(core):
    seq = push(core)
    answer(core, "n1", seq, "applied")
    core.revert_command("n1", seq, t(10), "admin")
    with pytest.raises(Unrevertable):
        core.revert_command("n1", seq, t(11), "admin")
    kinds = [k for _, k, _ in core.audit_log()]
    assert kinds.count("node.command.queued") == 2 and kinds.count("node.command.result") == 1
    assert core.verify_audit()


def test_old_meta_goes_with_old_commands(core):
    seq = push(core)
    answer(core, "n1", seq, "applied")
    assert core.db.execute("SELECT COUNT(*) FROM node_command_meta").fetchone()[0] == 1
    core.apply_retention(t(86400 * 400))
    assert core.commands() == []
    assert core.db.execute("SELECT COUNT(*) FROM node_command_meta").fetchone()[0] == 0


# -- the API -------------------------------------------------------------------------------------------------
def test_the_api_captures_the_previous_value_checks_roles_and_reverts(tmp_path):
    pytest.importorskip("fastapi")
    from fastapi.testclient import TestClient
    from signalweave_api.app import create_app
    from signalweave_api.auth import AuthStore

    db, auth, pw = str(tmp_path / "c.db"), str(tmp_path / "a.db"), "a long enough password"
    store = AuthStore(auth)
    for role in ("viewer", "operator", "admin"):
        store.set_user(role, pw, role)
    core, now = CoreService(db), datetime.now(timezone.utc)
    rig = Rig()
    for e in rig.tick():
        e["timestamp"] = format_ts(now)
        core.ingest(json.dumps(e), now)
    core.close()
    app = create_app(db, auth, secure_cookie=False)

    def client(role):
        c = TestClient(app, base_url="http://localhost")
        c.post("/api/login", json={"username": role, "password": pw}, headers={"x-signalweave": "1"})
        return c

    h, admin = {"x-signalweave": "1"}, client("admin")
    seq = admin.post("/api/nodes/n/settings", json={"adapters": {"s1": {"enabled": False}}}, headers=h).json()["seq"]
    assert client("viewer").get("/api/pushes").status_code == 403
    pushes = client("operator").get("/api/pushes").json()
    assert [(p["node_id"], p["result"], p["result_text"]) for p in pushes] == [("n", "no_answer", "No answer yet")]
    body = {"seq": seq}
    for role in ("viewer", "operator"):
        assert client(role).post("/api/nodes/n/settings/revert", json=body, headers=h).status_code == 403
    assert admin.post("/api/nodes/n/settings/revert", json=body).status_code == 403  # needs the header
    r = admin.post("/api/nodes/n/settings/revert", json=body, headers=h)
    assert r.status_code == 409 and r.json()["detail"] == REVERT_REFUSALS["not_applied"]
    assert admin.post("/api/nodes/n/settings/revert", json={"seq": 5}, headers=h).status_code == 404
    for bad in ({}, {"seq": "1"}, {"seq": True}, {"seq": 0}):
        assert admin.post("/api/nodes/n/settings/revert", json=bad, headers=h).status_code == 422
    # the node answers: now it can be reverted, and the new command carries the value the node reported before
    core = CoreService(db)
    answer(core, "n", seq, "applied", when=now)
    core.close()
    listed = client("operator").get("/api/commands").json()
    assert listed[0]["revertable"] is True and listed[0]["result"] == "applied"
    done = admin.post("/api/nodes/n/settings/revert", json=body, headers=h)
    assert done.status_code == 200 and done.json()["reverts"] == seq and done.json()["seq"] > seq
    cmds = {c["seq"]: c for c in client("operator").get("/api/commands").json()}
    assert cmds[done.json()["seq"]]["settings"] == {"adapters": {"s1": {"enabled": True}}}
    assert cmds[done.json()["seq"]]["actor"] == "admin"
    again = admin.post("/api/nodes/n/settings/revert", json=body, headers=h)
    assert again.status_code == 409 and again.json()["detail"] == REVERT_REFUSALS["already_reverted"]


def test_previous_follows_earlier_pending_and_applied_pushes_not_only_the_last_report(tmp_path):
    pytest.importorskip("fastapi")
    from fastapi.testclient import TestClient
    from signalweave_api.app import create_app
    from signalweave_api.auth import AuthStore

    db, auth, pw = str(tmp_path / "c.db"), str(tmp_path / "a.db"), "a long enough password"
    AuthStore(auth).set_user("admin", pw, "admin")
    core, now = CoreService(db), datetime.now(timezone.utc)
    for e in Rig().tick():
        e["timestamp"] = format_ts(now)
        core.ingest(json.dumps(e), now)
    core.close()
    c, h = TestClient(create_app(db, auth, secure_cookie=False), base_url="http://localhost"), {"x-signalweave": "1"}
    c.post("/api/login", json={"username": "admin", "password": pw}, headers=h)

    def post(on):
        return c.post("/api/nodes/n/settings", json={"adapters": {"s1": {"enabled": on}}}, headers=h).json()["seq"]

    def previous(seq):
        core = CoreService(db)
        try:
            row = core.db.execute("SELECT previous FROM node_command_meta WHERE node_id='n' AND seq=?",
                                  (seq,)).fetchone()
            return json.loads(row[0])["adapters"]["s1"]["enabled"]
        finally:
            core.close()

    def stored(seq):
        core = CoreService(db)
        try:
            row = core.db.execute("SELECT previous FROM node_command_meta WHERE node_id='n' AND seq=?",
                                  (seq,)).fetchone()
            return row and row[0]
        finally:
            core.close()

    a = post(False)   # nothing pending before it: the node's report (on) is what it had
    assert previous(a) is True
    b = post(True)    # A is still waiting and may be refused or expire: what the node has is unknown, so no revert
    assert stored(b) is None
    core = CoreService(db)
    answer(core, "n", a, "applied", when=now)  # applied but not yet reported again
    answer(core, "n", b, "applied", when=now)
    core.close()
    d = post(False)  # nothing pending now: the applied commands say s1 is on
    assert previous(d) is True


def test_a_refused_earlier_push_cannot_make_a_revert_restore_a_value_the_node_never_had(tmp_path):
    pytest.importorskip("fastapi")
    from fastapi.testclient import TestClient
    from signalweave_api.app import create_app
    from signalweave_api.auth import AuthStore

    db, auth, pw = str(tmp_path / "c.db"), str(tmp_path / "a.db"), "a long enough password"
    AuthStore(auth).set_user("admin", pw, "admin")
    core, now = CoreService(db), datetime.now(timezone.utc)
    for e in Rig().tick():
        e["timestamp"] = format_ts(now)
        core.ingest(json.dumps(e), now)
    core.close()
    c, h = TestClient(create_app(db, auth, secure_cookie=False), base_url="http://localhost"), {"x-signalweave": "1"}
    c.post("/api/login", json={"username": "admin", "password": pw}, headers=h)

    def post(on):
        return c.post("/api/nodes/n/settings", json={"adapters": {"s1": {"enabled": on}}}, headers=h).json()["seq"]

    a, b = post(False), post(True)
    core = CoreService(db)
    answer(core, "n", a, "rejected", reason="unsupported", when=now)
    answer(core, "n", b, "applied", when=now)
    core.close()
    r = c.post("/api/nodes/n/settings/revert", json={"seq": b}, headers=h)
    assert r.status_code == 409 and r.json()["detail"] == REVERT_REFUSALS["no_previous"]


def test_a_revert_keeps_nothing_of_what_was_real_then():
    core, was = CoreService(), {"options": {"n1-cam": "installed"}}
    seq = core.queue_command("n1", {"options": {"n1-cam": "front"}, "real": ["n1-cam"]}, t(0), "ann", previous=was)
    answer(core, "n1", seq, "applied", when=t(5))
    back = core.revert_command("n1", seq, t(10), "ann")
    assert core.replaced_by("n1", back) == (was, {"options": {"n1-cam": "front"}})  # asked again if it is reverted
