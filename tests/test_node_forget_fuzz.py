"""Random sequences of reports, silence, forgets, restores and core clock steps (ADR-0024). Two rules must hold after
every step: a node heard since it was forgotten is not forgotten, and a forgotten node has no stored issue and no place
in the list. Synthetic events only."""
import random

import pytest
from signalweave_core import CoreService
from signalweave_core.attention import Attention, StillReporting
from test_attention_maintenance import at, health, status

NODES = ("n1", "n2", "n3")


@pytest.mark.parametrize("seed", range(120))
def test_forget_never_hides_a_node_that_has_spoken(seed):
    rnd = random.Random(seed)
    core = CoreService(profile="production")
    att, t, hidden = Attention(core), 0, set()
    for n in NODES:
        status(core, n, 0)
        health(core, n, "cam", 0)
    for step in range(60):
        t += rnd.choice((30, 300, 1200, 4000))
        clock = t - 3600 if rnd.random() < 0.05 else t  # core's clock stepped back
        node = rnd.choice(NODES)
        what = rnd.choice(("status", "failed", "forget", "forget", "restore", "quiet"))
        if what == "status":
            status(core, node, clock)
            hidden.discard(node)
        elif what == "failed":
            health(core, node, "cam", clock, "failed", "OSError")
            hidden.discard(node)
        elif what == "forget":
            try:
                att.forget(node, at(clock), "admin")
                hidden.add(node)
            except StillReporting:
                pass
        elif what == "restore":
            att.restore(node, at(clock), "admin")
            hidden.discard(node)
        out = att.report(at(clock))
        assert core.forgotten_nodes() == hidden, (seed, step, what)
        stored = {r[0] for r in core.db.execute("SELECT node_id FROM attention_issues")}
        listed = {g["node"] for g in out["nodes"]}
        assert not hidden & (stored | listed), (seed, step, what, node)
        assert out["nodes_seen"] == len(NODES) - len(hidden), (seed, step, what)
    assert core.verify_audit()
    core.close()
