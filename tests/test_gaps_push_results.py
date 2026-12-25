"""Tests that kill the mutants of the push-result and revert code in service.py that the first tests let live
(scripts/mutants_new_modules.py). All events are synthetic."""
from datetime import timedelta

import pytest
from signalweave_core import CoreService
from signalweave_core.service import STOP_ACTOR, Unrevertable, sort_key
from signalweave_events import format_ts
from test_push_results import OFF, ON, answer, push, t

ZONE = [{"name": "Door", "polygon": [[0.1, 0.1], [0.9, 0.1], [0.9, 0.9], [0.1, 0.9]]}]
ZONES = {"zones": {"cam": ZONE}}


@pytest.fixture
def core():
    c = CoreService(profile="production")
    yield c
    c.close()


def test_the_result_row_says_when_it_was_issued_and_which_command_it_is(core):
    a = push(core, "n1", when=0)
    b = push(core, "n2", when=30)
    answer(core, "n2", b, "rejected", "unsupported")
    rows = {r["node_id"]: r for r in core.push_results()}
    assert rows["n1"] == {"node_id": "n1", "seq": a, "issued": sort_key(format_ts(t(0))), "result": "no_answer",
                          "result_text": "No answer yet", "reason": None}
    assert rows["n2"]["issued"] == sort_key(format_ts(t(30))) and rows["n2"]["reason"] == "unsupported"
    assert [r["node_id"] for r in core.push_results()] == ["n1", "n2"]  # by node


def test_commanded_settings_stack_newest_over_oldest_by_sensor_and_kind(core):
    first = push(core, settings={"adapters": {"cam": {"enabled": False}, "gps": {"enabled": False}}}, when=0)
    second = push(core, settings={"adapters": {"cam": {"enabled": True}}, **ZONES}, when=1)
    third = push(core, settings={"adapters": {"gps": {"enabled": True}}}, when=2)
    other = push(core, "n2", settings={"adapters": {"cam": {"enabled": False}}}, when=3)
    assert core.commanded_settings("n1") == {"adapters": {"cam": {"enabled": True}, "gps": {"enabled": True}},
                                             "zones": {"cam": ZONE}, "lines": {}, "options": {}}
    assert core.commanded_settings("n3") == {"adapters": {}, "zones": {}, "lines": {}, "options": {}}
    core.db.execute("UPDATE node_commands SET state='applied' WHERE seq=?", (first,))
    core.db.execute("UPDATE node_commands SET state='rejected' WHERE seq=?", (second,))
    core.db.execute("UPDATE node_commands SET state='expired' WHERE seq=?", (third,))
    assert core.commanded_settings("n1") == {"adapters": {"cam": {"enabled": False}, "gps": {"enabled": False}},
                                             "zones": {}, "lines": {}, "options": {}}
    # a refused or expired command says nothing about the node
    assert core.commanded_settings("n1", ("rejected",)) == {"adapters": {"cam": {"enabled": True}},
                                                            "zones": {"cam": ZONE}, "lines": {}, "options": {}}
    assert core.commanded_settings("n2")["adapters"] == {"cam": {"enabled": False}} and other


def test_a_choice_leaves_no_zones_of_what_the_sensor_was_before(core):
    """Another option of a camera has another view (ADR-0031): what was sent for the old one is not what it has."""
    push(core, settings={**ZONES, "lines": {"cam": [{"name": "Gate", "points": [[0, 0], [1, 1]]}]}}, when=0)
    push(core, settings={"options": {"cam": "front", "gps": "gpsd"}}, when=1)
    assert core.commanded_settings("n1") == {"adapters": {}, "zones": {}, "lines": {},
                                             "options": {"cam": "front", "gps": "gpsd"}}
    assert core.pending_touches("n1", ZONES) and core.pending_touches("n1", {"options": {"cam": "back"}})
    assert not core.pending_touches("n1", {"adapters": {"cam": {"enabled": False}}})
    core.db.execute("UPDATE node_commands SET state='applied'")  # new zones wait for that
    push(core, settings=ZONES, when=2)
    assert core.commanded_settings("n1")["zones"] == {"cam": ZONE}


def test_a_waiting_command_blocks_only_pushes_that_touch_the_same_sensor_and_kind(core):
    seq = push(core, settings=OFF, when=0)
    assert core.pending_touches("n1", ON) is True
    assert core.pending_touches("n1", {"adapters": {"gps": {"enabled": True}}}) is False
    assert core.pending_touches("n1", ZONES) is False  # the same sensor, but zones are another kind
    assert core.pending_touches("n2", ON) is False
    assert core.pending_touches("n1", {}) is False
    core.db.execute("UPDATE node_commands SET state='applied' WHERE seq=?", (seq,))
    assert core.pending_touches("n1", ON) is False  # answered: nothing waits


def test_revert_blocker_names_each_reason_and_clears_for_a_plain_applied_push(core):
    assert core.revert_blocker("n1", 12345) == "not_found"
    seq = push(core, when=0)
    assert core.revert_blocker("n1", seq) == "not_applied"
    answer(core, "n1", seq, "applied")
    assert core.revert_blocker("n1", seq) is None
    bare = core.queue_command("n1", {"adapters": {"gps": {"enabled": False}}}, t(10), "admin")  # no `previous`
    answer(core, "n1", bare, "applied")
    assert core.revert_blocker("n1", bare) == "no_previous"
    later = push(core, settings={"adapters": {"cam": {"enabled": True}}}, when=20)
    assert core.revert_blocker("n1", seq) == "superseded"  # a newer push touches the same sensor, still waiting
    answer(core, "n1", later, "applied")
    assert core.revert_blocker("n1", seq) == "superseded"
    unrelated = push(core, settings={"adapters": {"gps": {"enabled": True}}, **ZONES}, when=30, previous=None)
    answer(core, "n1", unrelated, "applied")
    assert core.revert_blocker("n1", later) is None  # a later change of other sensors does not block
    assert core.revert_blocker("n2", seq) == "not_found"  # another node's number is not this node's


def test_a_revert_is_a_new_command_that_puts_back_what_was_there(core):
    seq = push(core, settings=OFF, previous=ON, when=0)
    answer(core, "n1", seq, "applied")
    new = core.revert_command("n1", seq, t(60), "bob")
    assert new > seq
    cmd = next(c for c in core.commands() if c["seq"] == new)
    assert cmd["settings"] == ON and cmd["reverts"] == seq and cmd["actor"] == "bob" and cmd["state"] == "pending"
    assert cmd["expires"] == sort_key(format_ts(t(60) + timedelta(hours=1)))  # the default lifetime is an hour
    assert core.revert_blocker("n1", seq) == "already_reverted"
    with pytest.raises(Unrevertable) as err:
        core.revert_command("n1", seq, t(61), "bob")
    assert err.value.code == "already_reverted"
    # and the revert itself can be reverted: it was a push with `previous` = what it replaced
    answer(core, "n1", new, "applied")
    again = core.revert_command("n1", new, t(120), "bob", ttl_s=7200)
    cmd = next(c for c in core.commands() if c["seq"] == again)
    assert cmd["settings"] == OFF and cmd["expires"] == sort_key(format_ts(t(120) + timedelta(hours=2)))


def test_a_revert_that_cannot_run_says_why_before_anything_is_queued(core):
    with pytest.raises(Unrevertable) as err:
        core.revert_command("n1", 99, t(0), "bob")
    assert err.value.code == "not_found"
    bare = core.queue_command("n1", OFF, t(0), "admin")
    answer(core, "n1", bare, "applied")
    with pytest.raises(Unrevertable) as err:
        core.revert_command("n1", bare, t(10), "bob")
    assert err.value.code == "no_previous"
    waiting = push(core, settings={"adapters": {"gps": {"enabled": False}}}, when=20)
    with pytest.raises(Unrevertable) as err:
        core.revert_command("n1", waiting, t(30), "bob")
    assert err.value.code == "not_applied"
    assert [c["seq"] for c in core.commands()] == [waiting, bare]  # nothing new


def test_lines_that_had_run_out_before_the_cameras_report_are_not_what_it_has(core):
    """Zones and switches stay as they were sent, and so do the lines of a camera that is not in `heard`."""
    line, newer = [{"name": "Gate", "points": [[0.1, 0.5], [0.9, 0.5]]}], [{"name": "Path", "points": [[0, 0], [1, 1]]}]
    core.queue_command("n1", {**ON, **ZONES, "lines": {"cam": line, "gps": line}}, t(0), "ann", ttl_s=7200)
    core.queue_command("n1", {"lines": {"cam": newer}}, t(1), "ann")
    core.db.execute("UPDATE node_commands SET state='applied', expires=? WHERE settings LIKE '%Path%'",
                    (sort_key(format_ts(t(60))),))
    core.db.commit()
    whole = core.commanded_settings("n1", ("applied", "pending"))
    assert whole["lines"] == {"cam": newer, "gps": line} == core.commanded_settings("n1", heard={"cam": t(60)})["lines"]
    said = core.commanded_settings("n1", heard={"cam": t(61)})
    assert said == {**whole, "lines": {"gps": line}} and said["zones"] == {"cam": ZONE}  # nor the older one again


def test_a_switch_of_the_version_has_its_own_reason_for_no_revert(core):
    seq = core.queue_command("n1", {"release": {"from": "src-" + "a" * 12, "to": "src-" + "b" * 12}}, t(0), "ann")
    answer(core, "n1", seq, "applied")
    assert core.revert_blocker("n1", seq) == "version"
    with pytest.raises(Unrevertable) as err:
        core.revert_command("n1", seq, t(10), "bob")
    assert err.value.code == "version" and len(core.commands()) == 1


def test_a_stop_that_core_sent_by_itself_is_not_said_to_have_replaced_something_unknown(core):
    core.queue_command("n1", {"adapters": {"cam": {"enabled": False}}}, t(0), STOP_ACTOR)
    core.queue_command("n1", {"adapters": {"gps": {"enabled": False}}}, t(1), "ann")
    said = {c["actor"]: (c["no_previous"], c["revertable"]) for c in core.commands()}
    assert said == {STOP_ACTOR: (False, False), "ann": (True, False)}


def test_the_history_says_of_each_command_which_when_and_why(core):
    seq = push(core, "n1", when=0)
    core.db.execute("UPDATE node_commands SET state='rejected', reason='unsupported'")
    row = core.commands()[0]
    assert {k: row[k] for k in ("seq", "node_id", "issued", "state", "reason", "result")} == {
        "seq": seq, "node_id": "n1", "issued": sort_key(format_ts(t(0))), "state": "rejected",
        "reason": "unsupported", "result": "refused"}
    core.db.execute("UPDATE node_commands SET state='expired', reason='replaced'")
    row = core.commands()[0]
    assert (row["result"], row["reason"]) == ("replaced", None)  # it is no reason of the node's
    for n in range(50):
        core.db.execute("INSERT INTO node_commands SELECT seq+?, node_id, settings, issued, expires, actor, state, "
                        "reason, published_at FROM node_commands WHERE seq=?", (n + 1, seq))
    assert len(core.commands()) == 50 and len(core.commands(51)) == 51
