"""The container backend of isolated plugins (ADR-0014), without a container engine: a stand-in `podman` that
checks the command line it is given and then runs the plugin child directly. The real thing is
tests/container_backend_smoke.sh."""
import json
import os
import stat
import sys
import time
from datetime import datetime, timezone

import pytest
from signalweave_sdk import sandbox
from signalweave_sdk.isolated import IsolatedAdapter

PLUGINS = os.path.join(os.path.dirname(__file__), "plugins")
NOW = datetime(2026, 1, 5, 12, tzinfo=timezone.utc)
SDK = os.pathsep.join(p for p in sys.path if p and os.path.isdir(p))

FAKE = """#!{python}
import json, os, sys
args = sys.argv[1:]
log = os.environ.get("FAKE_LOG") or {log!r}
with open(log, "a") as f:
    f.write(json.dumps(args) + "\\n")
if args[:1] == ["info"]:
    print(json.dumps({controllers}))
elif args[:1] == ["ps"]:
    if os.path.exists(log + ".ps"):
        print(open(log + ".ps").read())
elif args[:1] == ["rm"]:
    left = int(open(log + ".rmfail").read()) if os.path.exists(log + ".rmfail") else 0
    if left > 0:
        open(log + ".rmfail", "w").write(str(left - 1))
        sys.exit(1)
else:
    i = args.index({image!r})
    os.execve({python!r}, [{python!r}, "-m", "signalweave_sdk.child"],
              {{"PATH": "/usr/bin:/bin", "PYTHONPATH": {sdk!r} + ":" + {plugins!r}}})
"""


@pytest.fixture
def engine(tmp_path, monkeypatch):
    def make(controllers=("cpu", "memory", "pids")):
        log = tmp_path / "calls.log"
        exe = tmp_path / "bin" / "podman"
        exe.parent.mkdir(exist_ok=True)
        exe.write_text(FAKE.format(python=sys.executable, log=str(log), controllers=json.dumps(list(controllers)),
                                   image="img:test", sdk=SDK, plugins=PLUGINS))
        exe.chmod(exe.stat().st_mode | stat.S_IXUSR)
        monkeypatch.setenv("PATH", f"{exe.parent}:{os.environ['PATH']}")
        return log

    return make


def make(**cfg):
    cfg.setdefault("backend", "container")
    cfg.setdefault("container_image", "img:test")
    cfg.setdefault("entry", "probe_plugin:Probe")
    cfg.setdefault("read_paths", [PLUGINS])
    cfg.setdefault("poll_timeout_s", 3.0)
    cfg.setdefault("start_timeout_s", 10.0)
    cfg.setdefault("settings", {"mode": "ok"})
    return IsolatedAdapter("n-probe", "n", cfg)


def run(a, rounds=60):
    got = []
    for _ in range(rounds):
        got += a.poll(NOW)
        if got:
            return got
        time.sleep(0.1)
    return got


def calls(log):
    return [json.loads(line) for line in log.read_text().splitlines()]


def test_config_is_checked():
    for bad in ({"container_image": ""}, {"container_image": "--privileged"}, {"container_image": "a b"},
                {"container_engine": "docker"}, {"backend": "vm"}, {"read_paths": ["/a:b"]},
                {"devices": ["/dev/a,b"]}, {"container_pids": 1}, {"container_pythonpath": "a b"},
                {"container_memory_mb": 1}):
        with pytest.raises(ValueError):
            make(**bad)
    assert make().require == list(sandbox.CONTAINER_LAYERS)
    assert IsolatedAdapter("n-p", "n", {"entry": "a:B"}).require == list(sandbox.LAYERS)  # the default is unchanged


def test_command_line_is_the_hardened_one():
    a = make(devices=["/dev/ttyUSB1"], cpu_percent=50, memory_mb=128, container_pids=32)
    argv = a._container_argv("sw-plugin-x")
    flat = " ".join(argv)
    for want in ("run -i --rm", "--pull never", "--network none", "--read-only", "--cap-drop ALL",
                 "--security-opt no-new-privileges", "--pids-limit 32", "--memory 128m",
                 "--memory-swap 128m", "--cpus 0.50",
                 f"-v {PLUGINS}:{PLUGINS}:ro", "--device /dev/ttyUSB1"):
        assert want in flat, want
    assert argv[-4:] == ["img:test", "python", "-m", "signalweave_sdk.child"]
    for forbidden in ("--privileged", "--network host", "--net host", "/run/podman", "podman.sock", "--cap-add",
                      "--userns host", "--pid host"):
        assert forbidden not in flat
    assert not any(x.startswith("SW_") for x in argv)  # nothing of the host's environment is passed on


def test_missing_engine_fails_the_adapter_not_the_start(monkeypatch):
    monkeypatch.setenv("PATH", "/nonexistent")
    a = make()
    a.start()
    with pytest.raises(RuntimeError, match="was not found"):
        a.poll(NOW)
    a.stop()


def test_events_flow_and_layers_are_attested(engine):
    log = engine()
    a = make()
    a.start()
    try:
        got = run(a)
        assert len(got) == 1 and got[0].event_type == "weather.observation"
        rep = a.sandbox_report
        assert rep["container"] is True and rep["container_limits"] is True
        assert rep["rlimit"] is True and rep["seccomp"] is True
    finally:
        a.stop()
    seen = calls(log)
    assert seen[0][0] == "info" and any(c[0] == "run" for c in seen)
    assert any(c[0] == "rm" and c[1:4] == ["-f", "-v", "-t"] for c in seen)  # stop removes the container by name


def test_limits_not_enforced_is_reported_and_can_be_required(engine):
    engine(controllers=())
    a = make()
    a.start()
    try:
        assert len(run(a)) == 1 and a.sandbox_report["container_limits"] is False
    finally:
        a.stop()
    strict = make(require=["rlimit", "seccomp", "container", "container_limits"])
    strict.start()
    try:
        with pytest.raises(RuntimeError, match="sandbox layers missing: container_limits"):
            for _ in range(60):
                strict.poll(NOW)
                time.sleep(0.1)
    finally:
        strict.stop()


def test_plugin_cannot_claim_the_supervisors_layers(engine):
    """A process-backend plugin that is asked for "container" does not get it, whatever its report says."""
    engine()
    a = IsolatedAdapter("n-probe", "n", {"entry": "probe_plugin:Probe", "read_paths": [PLUGINS],
                                         "require": ["rlimit", "container"], "settings": {"mode": "ok"}})
    a.start()
    try:
        with pytest.raises(RuntimeError, match="sandbox layers missing: container"):
            for _ in range(60):
                a.poll(NOW)
                time.sleep(0.1)
    finally:
        a.stop()


def test_bad_events_are_still_refused(engine):
    engine()
    a = make(settings={"mode": "other-sensor"})
    a.start()
    try:
        with pytest.raises(RuntimeError, match="refused"):
            for _ in range(80):
                a.poll(NOW)
                time.sleep(0.1)
    finally:
        a.stop()
    assert a.health.resource["rejected"] == 1




def test_start_sweeps_only_this_sensors_leftover_containers(engine, tmp_path, monkeypatch):
    log = engine()
    (log.parent / "calls.log.ps").write_text("aaa111\nbbb222\n")
    a = make()
    a.start()
    try:
        seen = calls(log)
    finally:
        a.stop()
    ps = next(c for c in seen if c[0] == "ps")
    assert "label=signalweave.plugin=1" in ps and f"label=signalweave.owner={a._owner}" in ps
    rm = next(c for c in seen if c[0] == "rm" and "aaa111" in c)
    assert rm[-2:] == ["aaa111", "bbb222"] and "-v" in rm
    assert seen.index(ps) < seen.index(rm)
    # another sensor, or another node, has another owner id: its containers are not matched
    other = IsolatedAdapter("n-other", "n", dict(a.config))
    assert other._owner != a._owner
    assert IsolatedAdapter("n-probe", "m", dict(a.config))._owner != a._owner
    assert f"signalweave.owner={a._owner}" in " ".join(a._container_argv("x"))
    assert make(container_owner="mine")._owner != make()._owner
    # an edge started from another directory (a test edge next to a production one) has another owner id
    here = os.getcwd()
    try:
        base = make()._owner
        monkeypatch.chdir(tmp_path)
        assert make()._owner != base
    finally:
        os.chdir(here)


def test_failed_removal_is_retried_a_bounded_number_of_times(engine, monkeypatch, caplog):
    from signalweave_sdk import isolated
    monkeypatch.setattr(isolated, "RM_RETRY_DELAY_S", 0.0)
    log = engine()
    (log.parent / "calls.log.rmfail").write_text("2")
    a = make()
    a.start()
    caplog.set_level("INFO", logger="signalweave.plugin")
    a.stop()
    rms = [c for c in calls(log) if c[0] == "rm" and "-t" in c]
    assert len(rms) == 3  # two failures, then success
    assert "-f" in rms[0] and "--ignore" in rms[0]
    assert "could not be removed" in caplog.text and "removed after" in caplog.text
    # always failing: bounded, with a clear last message
    (log.parent / "calls.log.rmfail").write_text("99")
    log.write_text("")
    caplog.clear()
    b = make()
    b.start()
    b.stop()
    assert len([c for c in calls(log) if c[0] == "rm" and "-t" in c]) == isolated.RM_ATTEMPTS
    assert "giving up" in caplog.text and "podman rm -f -v" in caplog.text
