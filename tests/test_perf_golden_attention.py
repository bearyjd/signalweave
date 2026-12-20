"""Golden output for the needs-attention list and its two health queries (perf-4: no output may change).

The expected JSON in tests/golden/perf4_attention.json was recorded from main's code before the queries were
rewritten (set SW_RECORD_GOLDEN=1 to record again). The data is synthetic, fixed in time, and includes the awkward
cases: a sensor whose newest arrival has an older receipt time than an earlier one (core's clock stepped back), sensors
that went quiet outside the window, degraded and failed sensors, a node with one sensor only, and a sensor that
recovered.
"""
import json
import os
from datetime import datetime, timedelta, timezone
from pathlib import Path

import pytest
from signalweave_core import CoreService
from signalweave_core.attention import Attention
from signalweave_events import make_event

GOLDEN = Path(__file__).parent / "golden" / "perf4_attention.json"
REF = datetime(2026, 6, 1, 12, 0, 0, tzinfo=timezone.utc)
_n = [0]


def put(core, node, sensor, kind, when, meta, received=None):
    _n[0] += 1
    e = make_event(sensor_id=sensor, node_id=node, event_type=kind, when=when, adapter="synthetic", synthetic=True,
                   event_id=f"golden-{_n[0]:08d}", metadata=meta)
    assert core.ingest(json.dumps(e.to_dict()), received or when) == "accepted"


def seed(core):
    m = timedelta(minutes=1)
    d = timedelta(days=1)
    for k in range(40):  # background health traffic: ok reports, many rows per sensor
        for node, sensors in (("edge-a", ("cam", "gps", "sdr")), ("edge-b", ("cam", "wifi")), ("edge-c", ("cam",))):
            for s in sensors:
                put(core, node, s, "sensor.health", REF - d * 3 - m * (50 - k), {"state": "ok"})
    put(core, "edge-a", "cam", "sensor.health", REF - m * 30, {"state": "degraded", "error": "TimeoutError"})
    put(core, "edge-a", "gps", "sensor.health", REF - m * 20, {"state": "failed", "error": "PermissionError"})
    put(core, "edge-a", "gps", "sensor.health", REF - m * 10, {"state": "ok"})  # recovered
    put(core, "edge-a", "sdr", "sensor.health", REF - m * 5, {"state": "ok"})
    # clock step back: the last to arrive carries an older receipt time than the one before it
    put(core, "edge-b", "cam", "sensor.health", REF - m * 2, {"state": "ok"})
    put(core, "edge-b", "cam", "sensor.health", REF - d * 2, {"state": "failed", "error": "OSError"})
    # quiet beyond the window, last word bad / ok
    put(core, "edge-d", "cam", "sensor.health", REF - d * 12, {"state": "failed", "error": "OSError"})
    put(core, "edge-d", "gps", "sensor.health", REF - d * 12, {"state": "ok"})
    put(core, "edge-d", "sdr", "sensor.health", REF - d * 8, {"state": "ok"})
    for node, t in (("edge-a", REF - m), ("edge-b", REF - m * 3), ("edge-c", REF - m * 4)):
        put(core, node, f"{node}-supervisor", "node.status", t, {"remote_settings": True, "commands_refused": 0})
    put(core, "edge-d", "edge-d-supervisor", "node.status", REF - d * 8, {"remote_settings": True,
                                                                          "commands_refused": 0})


def snapshot(core):
    att = Attention(core)
    return {"sensors": att._sensors(REF - timedelta(days=7)), "sensors_1d": att._sensors(REF - timedelta(days=1)),
            "sensors_future": att._sensors(REF + timedelta(days=1)),
            "bad": {k: sorted(v) for k, v in sorted(att._bad_sensors().items())},
            "report": att.report(REF)}


@pytest.fixture
def core(tmp_path):
    c = CoreService(str(tmp_path / "core.db"), profile="production")
    seed(c)
    yield c
    c.close()


def test_attention_output_is_identical_to_main(core):
    got = json.loads(json.dumps(snapshot(core), sort_keys=True))
    if os.environ.get("SW_RECORD_GOLDEN"):
        GOLDEN.write_text(json.dumps(got, indent=1, sort_keys=True) + "\n")
    assert got == json.loads(GOLDEN.read_text())
    assert got["bad"], "the data must exercise bad sensors"


@pytest.mark.sqlite_only("counts SQLite virtual-machine steps")
def test_health_queries_do_not_read_every_report(core):
    """Cost must not grow with the number of health reports: 3000 more reports of one sensor, a few sensors."""
    for k in range(3000):
        put(core, "edge-a", "cam", "sensor.health", REF - timedelta(days=3) - timedelta(seconds=3000 - k),
            {"state": "ok"})
    steps = [0]

    def tick():
        steps[0] += 1
        return 0

    core.db.set_progress_handler(tick, 100)  # one call per 100 virtual machine instructions
    att = Attention(core)
    att._bad_sensors()
    att._sensors(REF - timedelta(days=7))
    core.db.set_progress_handler(None, 0)
    assert steps[0] < 150, steps[0]  # a scan of the 3000+ reports needs several thousand
