"""The dashboard's idea of the server's time (static/places.js), from the time each answer was stamped with."""
import shutil
import subprocess
from pathlib import Path

import pytest

PLACES = Path(__file__).resolve().parents[1] / "apps/api/signalweave_api/static/places.js"


@pytest.mark.skipif(not shutil.which("node"), reason="requires Node")
def test_a_slow_answer_does_not_move_the_clock_and_a_corrected_server_does():
    done = subprocess.run(["node", "-e", PLACES.read_text() + """
const assert = require("node:assert/strict");
const now = 1000000000;
assert.equal(skewAfter(0, now - 900, now, 50), 0);              // stamped to the second: no difference to see
assert.equal(skewAfter(0, now - 15000, now, 15100), 0);         // slow: it may have been stamped 15 s ago
assert.equal(skewAfter(5000, now - 10000, now, 15100), 5000);
assert.equal(skewAfter(0, now + 3600000, now, 50), 3600000);    // an hour ahead
const back = skewAfter(3600000, now, now, 50);                  // and set right again
assert.ok(back >= 0 && back <= 2050, back);
assert.ok(skewAfter(3600000, now - 20000, now, 20000) <= 2000); // also if the answer that tells is slow
"""], capture_output=True, text=True, timeout=15)
    assert done.returncode == 0, done.stderr
