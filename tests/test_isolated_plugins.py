"""Plugins in a confined process (ADR-0011). These run the real sandbox, so they need Linux with Landlock and
seccomp; they are skipped where the kernel offers neither."""
import json
import os
import sys
import time
from datetime import datetime, timezone

import pytest
from signalweave_edge.config import EdgeConfig, build_adapters
from signalweave_sdk import sandbox
from signalweave_sdk.isolated import IsolatedAdapter

PLUGINS = os.path.join(os.path.dirname(__file__), "plugins")
NOW = datetime(2026, 1, 5, 12, tzinfo=timezone.utc)
needs_sandbox = pytest.mark.skipif(not sys.platform.startswith("linux") or sandbox.landlock_abi() < 1,
                                   reason="needs Linux with Landlock")


def make(mode="ok", **cfg):
    cfg.setdefault("entry", "probe_plugin:Probe")
    cfg.setdefault("read_paths", [PLUGINS])
    cfg.setdefault("poll_timeout_s", 2.0)
    cfg.setdefault("settings", {"mode": mode, **cfg.pop("extra", {})})
    return IsolatedAdapter("n-probe", "n", cfg)


def run(a, rounds=40):
    """Poll until something comes back (replies arrive between polls) or the adapter fails."""
    got = []
    for _ in range(rounds):
        got += a.poll(NOW)
        if got:
            return got
        time.sleep(0.1)
    return got


@pytest.fixture
def adapter(request):
    made = []

    def build(*a, **kw):
        made.append(make(*a, **kw))
        return made[-1]

    yield build
    for a in made:
        a.stop()


def test_seccomp_program_is_well_formed():
    for arch in ("x86_64", "aarch64"):
        prog = sandbox.seccomp_program(arch)
        assert len(prog) % 8 == 0 and len(prog) // 8 < 64
    # every jump stays inside the program
    import struct
    for arch in ("x86_64", "aarch64"):
        n = len(sandbox.seccomp_program(arch)) // 8
        for i, (code, jt, jf, _k) in enumerate(struct.iter_unpack("<HBBI", sandbox.seccomp_program(arch))):
            if code in (0x15, 0x35):
                assert i + 1 + max(jt, jf) < n


@needs_sandbox
def test_a_plugin_runs_and_its_events_arrive_validated(adapter):
    a = adapter()
    a.start()
    events = run(a)
    assert events and events[0].sensor_id == "n-probe" and events[0].event_type == "weather.observation"
    assert (a.adapter_name, a.adapter_version, a.synthetic) == ("probe", "1.0", True)
    assert a.capabilities().event_types == ("weather.observation",)
    assert all(a.sandbox_report[k] for k in sandbox.LAYERS)


@needs_sandbox
def test_the_sandbox_confines_the_plugin(adapter, tmp_path, monkeypatch):
    secret, outside = tmp_path / "secret.txt", tmp_path / "outside.txt"
    secret.write_text("top secret")
    monkeypatch.setenv("SW_COMMAND_KEY", "must-not-leak")
    a = adapter("probe", extra={"secret": str(secret), "outside": str(outside)})
    a.start()
    assert run(a)
    seen = None
    for _ in range(40):  # the file is written by the poll that produced the events
        try:
            seen = json.loads(open(os.path.join(a._scratch, "result.json")).read())
            break
        except (OSError, ValueError):
            time.sleep(0.1)
    assert seen == {"inet": 0, "inet6": 0, "unix": 1, "secret": 0, "write": 0, "scratch": 1,
                    "kill_parent": 0 if a.sandbox_report.get("signals_scoped") else 1, "env": 0}, seen
    assert not outside.exists()


@needs_sandbox
@pytest.mark.parametrize("mode", ["other-sensor", "other-type"])
def test_events_the_plugin_may_not_send_fail_the_adapter_and_are_never_released(adapter, mode):
    a = adapter(mode)
    a.start()
    with pytest.raises(RuntimeError, match="refused"):
        run(a)
    assert a.health.resource["rejected"] == 1


@needs_sandbox
def test_an_identifier_from_a_plugin_is_stopped_by_the_privacy_filter_like_any_other(adapter):
    from signalweave_edge.privacy import PrivacyFilter, PrivacyPolicy

    a = adapter("bad-event")
    a.start()
    events = run(a)
    assert events and "mac_address" in events[0].metadata  # the schema allows it; the privacy filter must not
    kept = PrivacyFilter(PrivacyPolicy("production", frozenset()), "n").apply(events, NOW)
    assert all("mac_address" not in e.metadata for e in kept)


@needs_sandbox
def test_a_crash_a_raise_and_a_hang_are_failures_not_hangs(adapter):
    for mode, exc in (("crash", RuntimeError), ("raise", RuntimeError), ("hang", TimeoutError)):
        a = adapter(mode, poll_timeout_s=0.5)
        a.start()
        began = time.monotonic()
        with pytest.raises(exc) as info:
            for _ in range(100):
                a.poll(NOW)
                time.sleep(0.1)
        assert time.monotonic() - began < 8
        assert "secret detail" not in str(info.value)  # the supervisor reports the exception type only


@needs_sandbox
def test_poll_never_blocks_and_a_dead_plugin_is_restarted_later(adapter):
    a = adapter("crash", restart_after_s=0.3)
    a.start()
    slow = 0.0
    failures = 0
    for _ in range(60):
        began = time.monotonic()
        try:
            a.poll(NOW)
        except RuntimeError:
            failures += 1
        slow = max(slow, time.monotonic() - began)
        time.sleep(0.1)
    assert slow < 0.5 and failures >= 2 and a.health.resource["restarts"] >= 1


@needs_sandbox
def test_a_plugin_whose_confinement_is_incomplete_does_not_run(adapter):
    a = adapter()
    a.require = ["rlimit", "landlock", "seccomp", "nonexistent"]  # a layer the child can never report as applied
    a.start()
    with pytest.raises(RuntimeError):
        run(a)
    assert a.sandbox_report.get("landlock") is True and not a.sandbox_report.get("nonexistent")


def test_configuration_is_checked_before_anything_starts():
    for bad in ({"entry": "no-colon"}, {"read_paths": ["/"]}, {"read_paths": ["relative"]},
                {"devices": ["/etc/passwd"]}, {"require": ["magic"]}):
        with pytest.raises(ValueError):
            make(**bad)


def test_the_edge_builds_isolated_adapters_from_config():
    cfg = EdgeConfig(adapters=[{"type": "isolated", "id": "p", "entry": "probe_plugin:Probe", "read_paths": [PLUGINS]}])
    (a,) = build_adapters(cfg)
    assert isinstance(a, IsolatedAdapter) and a.sensor_id == "node-sim-p"


@pytest.mark.parametrize("kind", ["node.status", "node.command", "audit.privacy_drop"])
def test_a_plugin_may_not_speak_for_the_supervisor_even_if_it_declares_the_type(kind):
    from signalweave_events import make_event

    a = make()
    a._declared = frozenset({kind, "weather.observation"})
    doc = make_event(sensor_id="n-probe", node_id="n", event_type=kind, when=NOW, adapter="probe",
                     synthetic=True).to_dict()
    with pytest.raises(ValueError, match="may not send"):
        a._checked([doc])
    assert a.health.resource["rejected"] == 1
