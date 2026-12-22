"""Plugins in a confined process (ADR-0011). These run the real sandbox, so they need Linux with Landlock and
seccomp; they are skipped where the kernel offers neither."""
import json
import os
import socket
import struct
import subprocess
import sys
import time
from datetime import datetime, timezone

import pytest
from signalweave_edge.config import EdgeConfig, build_adapters
from signalweave_sdk import isolated, sandbox
from signalweave_sdk.isolated import CPU_FAULT, CpuBudget, IsolatedAdapter, group_cpu_seconds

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
    listener = socket.socket(socket.AF_UNIX, socket.SOCK_STREAM)  # a service outside the plugin's read_paths
    listener.bind(str(tmp_path / "s"))
    listener.listen(4)
    listener.setblocking(False)
    secret.write_text("top secret")
    monkeypatch.setenv("SW_COMMAND_KEY", "must-not-leak")
    a = adapter("probe", extra={"secret": str(secret), "outside": str(outside), "listener": str(tmp_path / "s")})
    a.start()
    assert run(a)
    seen = None
    for _ in range(40):  # the file is written by the poll that produced the events
        try:
            seen = json.loads(open(os.path.join(a._scratch, "result.json")).read())
            break
        except (OSError, ValueError):
            time.sleep(0.1)
    assert seen == {"inet": 0, "inet6": 0, "unix": 0, "secret": 0, "write": 0, "scratch": 1, "socketpair": 1,
                    "unix_connect": 0, "pair_connect": 0, "orphaned_pair_connect": 0,
                    "dgram_pair": 0, "raw_pair": 0,
                    "kill_parent": 0, "env": 0}, seen  # on every Landlock ABI, not only >= 6
    assert not outside.exists()
    with pytest.raises(BlockingIOError):
        listener.accept()  # nothing ever reached it
    listener.close()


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


def killed_for_cpu(a, within):
    """Poll until the adapter fails; the failure must be the CPU one, within `within` seconds."""
    began = time.monotonic()
    with pytest.raises(RuntimeError) as info:
        while time.monotonic() - began < within:
            a.poll(NOW)
            time.sleep(0.05)
    assert str(info.value) == CPU_FAULT  # nothing from the plugin in it
    return time.monotonic() - began


def group(a):
    out = []
    for pid in os.listdir("/proc"):
        try:
            if pid.isdigit() and os.getpgid(int(pid)) == a:
                out.append(int(pid))
        except ProcessLookupError:
            pass
    return out


# A low limit, so that these pass on a busy machine, where a plugin at low priority gets a small share.
TIGHT = {"cpu_percent": 8, "cpu_window_s": 5}


@needs_sandbox
@pytest.mark.parametrize("mode", ["spin", "fork-spin", "double-fork-spin", "churn", "orphan-churn"])
def test_a_plugin_that_uses_too_much_cpu_is_killed_however_it_spreads_it(adapter, mode):
    # orphan-churn needs more allowance than any one of its processes (and the plugin) has used, so that it
    # passes only if the dead grandchildren are still being added up
    limits = {**TIGHT, "cpu_window_s": 10} if mode == "orphan-churn" else TIGHT
    a = adapter(mode, **limits)
    a.start()
    pgrp = a._proc.pid
    assert run(a)  # it answers polls all the while, so only the CPU limit can catch it
    killed_for_cpu(a, limits["cpu_window_s"] + 10)
    for _ in range(100):  # whatever it had started goes with it (init may take a moment to reap)
        if not group(pgrp):
            break
        time.sleep(0.05)
    assert not group(pgrp)


@pytest.mark.parametrize("child", [5, 500])  # below the parent's pid after a wrap, or above it
def test_a_child_reaped_during_the_scan_is_not_counted_twice(monkeypatch, child):
    def fields(ppid, utime, cutime=0):
        return [b"S", str(ppid).encode(), b"100", *[b"0"] * 8, str(utime).encode(), b"0", str(cutime).encode(),
                b"0"]

    table = {100: fields(1, 10), child: fields(100, 50)}
    reads = []

    def stat(pid):
        out = table.get(pid)
        reads.append(pid)
        if pid == child and reads.count(child) == 2:  # reaped just after the reading that counts
            table.pop(child)
            table[100] = fields(1, 10, 50)
        return out

    monkeypatch.setattr(isolated, "_pids", lambda: sorted(table))
    monkeypatch.setattr(isolated, "_stat", stat)
    assert group_cpu_seconds(100) * os.sysconf("SC_CLK_TCK") == 60


@needs_sandbox
@pytest.mark.parametrize("how", ["crash", "stop"])
def test_the_group_is_killed_before_its_leader_is_reaped(adapter, monkeypatch, how):
    a = adapter("crash" if how == "crash" else "ok")
    a.start()
    proc, seen, real = a._proc, [], os.killpg
    monkeypatch.setattr(isolated.os, "killpg", lambda pgrp, sig: (seen.append(proc.returncode), real(pgrp, sig)))
    if how == "crash":
        with pytest.raises(RuntimeError, match=r"exited \(9\)"):
            for _ in range(100):
                a.poll(NOW)
                time.sleep(0.05)
    else:
        assert run(a)
        a.stop()
    assert seen == [None] and proc.returncode is not None


@needs_sandbox
def test_exiting_and_being_restarted_does_not_reset_the_cpu_count(adapter):
    a = adapter("spin-then-exit", cpu_percent=8, cpu_window_s=20, restart_after_s=0)
    a.start()
    began, faults = time.monotonic(), []
    while time.monotonic() - began < 30 and CPU_FAULT not in faults:
        try:
            a.poll(NOW)
        except RuntimeError as exc:
            faults.append(str(exc))
        time.sleep(0.05)
    assert faults[-1] == CPU_FAULT and len(faults) > 1, faults  # no one process was anywhere near the limit


@needs_sandbox
@pytest.mark.parametrize("mode", ["ok", "duty"])
def test_a_plugin_within_the_cpu_limit_is_left_alone(adapter, mode):
    a = adapter(mode, cpu_percent=50, cpu_window_s=4)
    a.start()
    events, began = [], time.monotonic()
    while time.monotonic() - began < 9:  # more than two windows; "duty" burns about a tenth of a core
        events += a.poll(NOW)
        time.sleep(0.1)
    assert len(events) > 20 and a.health.resource["restarts"] == 0


@needs_sandbox
def test_after_a_cpu_kill_the_plugin_waits_the_restart_delay_from_the_kill(adapter):
    a = adapter("spin", restart_after_s=3, **TIGHT)
    a.start()
    killed_for_cpu(a, 15)
    for _ in range(20):
        assert a.poll(NOW) == [] and a._proc is None
        time.sleep(0.05)
    time.sleep(2.5)
    a.poll(NOW)
    assert a._proc is not None and a.health.resource["restarts"] == 1


@needs_sandbox
def test_a_plugin_cannot_leave_the_cpu_accounting_or_touch_the_supervisor(adapter):
    nice, affinity = os.nice(0), os.sched_getaffinity(0)
    a = adapter("escape", cpu_seconds_max=600, require=["cpu", *sandbox.LAYERS], poll_timeout_s=10)
    a.start()
    assert run(a, rounds=100)
    with open(os.path.join(a._scratch, "result.json")) as f:
        seen = json.load(f)
    refused = ("setsid", "setpgid", "child_setsid", "child_setpgrp", "ignore_sigchld",
               "handle_sigchld", "drop_subreaper", "clone_parent", "renice_supervisor", "limit_supervisor",
               "schedule", "unnice", "autogroup", "renice_supervisor_group", "affinity_supervisor",
               "param_supervisor", "ioprio_supervisor")
    works = ("thread", "fork", "subprocess", "shell", "own_limit", "nice_more", "affinity_self", "param_self")
    assert seen == {**dict.fromkeys(refused, 0), **dict.fromkeys(works, 1),
                    "nice": min(nice + sandbox.NICE + 1, 19), "cpu_limit": 600}, seen
    assert os.nice(0) == nice and os.sched_getaffinity(0) == affinity
    assert a.sandbox_report["cpu"] is True and os.getpriority(os.PRIO_PROCESS, a._proc.pid) == seen["nice"]


@needs_sandbox
def test_the_lifetime_cpu_cap_kills_a_process(adapter):
    a = adapter("spin", cpu_seconds_max=1, cpu_percent=6400)
    a.start()
    with pytest.raises(RuntimeError, match="exited \\(-9\\)"):
        for _ in range(600):
            a.poll(NOW)
            time.sleep(0.05)


@needs_sandbox
def test_a_process_that_dies_just_before_a_request_is_reported_by_its_exit(adapter):
    a = adapter()
    a.start()
    assert run(a)
    os.killpg(a._proc.pid, 9)
    while not a._exited(a._proc):
        time.sleep(0.01)
    a._write({"op": "poll"})  # what a poll does when the process ends after the poll looked whether it had
    assert a._fault == isolated.NOT_ACCEPTING
    with pytest.raises(RuntimeError, match="exited \\(-9\\)"):
        a.poll(NOW)


def test_the_cpu_budget_is_an_average_over_a_window():
    b = CpuBudget(50, 30)
    b.reset(0)
    assert not any(b.add(t, 0.4 * t) for t in range(5, 300, 5))  # 40 percent, for ever
    b.reset(0)
    assert [t for t in range(5, 60, 5) if b.add(t, float(t))][0] == 20  # a whole core: over at 15 CPU seconds
    b.reset(0)
    assert not b.add(5, 14.0)  # a burst inside one window's allowance
    assert not any(b.add(t, 14.0) for t in range(10, 200, 5))
    assert not b.add(205, 28.0)  # and another, much later
    b.reset(0)
    b.add(5, 10.0)
    b.new_process()  # the next process counts from zero, and the window remembers the last one
    assert b.add(35 - 5, 6.0)
    b.reset(0)
    b.add(5, 10.0)
    assert not b.add(10, 9.0) and not b.add(15, 10.0)  # a reading that dips and recovers is not counted twice
    assert b._used == 10.0


@pytest.mark.skipif(not sys.platform.startswith("linux"), reason="reads /proc")
def test_cpu_time_of_a_process_group_includes_reaped_children():
    code = ("import os,time\n"
            "def spin():\n"
            "    while time.process_time() < 0.3: pass\n"
            "pid = os.fork()\n"
            "if not pid: spin(); os._exit(0)\n"
            "os.waitpid(pid, 0)\n"
            "open('/proc/self/comm', 'w').write(') Z 1 1 1')\n"  # a name chosen to confuse the parser
            "print(flush=True); time.sleep(30)")
    p = subprocess.Popen([sys.executable, "-c", code], stdout=subprocess.PIPE, start_new_session=True)
    try:
        p.stdout.readline()
        assert 0.25 < group_cpu_seconds(p.pid) < 3
    finally:
        p.kill()
        p.wait()
        p.stdout.close()


def decide(arch, nr, *args):
    """Run the seccomp filter on a made-up syscall, so that the architecture not under test is checked too."""
    data = struct.pack("<IIQ6Q", nr, sandbox._ARCH[arch][0], 0, *(*args, *[0] * (6 - len(args))))
    ins = list(struct.iter_unpack("<HBBI", sandbox.seccomp_program(arch)))
    pc = acc = 0
    while True:
        code, jt, jf, k = ins[pc]
        pc += 1
        if code == 0x20:
            acc = struct.unpack_from("<I", data, k)[0]
        elif code == 0x54:
            acc &= k
        elif code == 0x06:
            return {0x7FFF0000: "allow", 0x80000000: "kill", 0x50001: "eperm", 0x50026: "enosys"}[k]
        else:
            pc += jt if {0x15: acc == k, 0x35: acc >= k, 0x45: bool(acc & k)}[code] else jf


@pytest.mark.parametrize("arch", ["x86_64", "aarch64"])
def test_seccomp_decisions(arch):
    n = sandbox._ARCH[arch][1]
    for name in sandbox._DENIED:
        assert decide(arch, n[name], 1) == "eperm", name  # socket(AF_UNIX) included
    for kind, verdict in ((1, "allow"), (5, "allow"), (2, "eperm"), (3, "eperm")):
        assert decide(arch, n["socketpair"], 1, kind) == verdict
        assert decide(arch, n["socketpair"], 1, kind | 0o2000000) == verdict  # SOCK_CLOEXEC
    for name in sandbox._OWN_PID:
        assert decide(arch, n[name], 0) == "allow" and decide(arch, n[name], 1234) == "eperm", name
    for which, who, verdict in ((0, 0, "allow"), (1, 0, "allow"), (2, 0, "eperm"), (0, 9, "eperm"),
                                (1, 9, "eperm")):
        assert decide(arch, n["setpriority"], which, who) == verdict
    assert decide(arch, n["clone3"]) == "enosys"
    assert decide(arch, n["clone"], 0x11) == "allow" and decide(arch, n["clone"], 0x8011) == "eperm"
    assert decide(arch, n["prctl"], 36) == "eperm" and decide(arch, n["prctl"], 15) == "allow"
    sigchld = n["rt_sigaction"]
    assert decide(arch, sigchld, 17, 0x7000) == "eperm" and decide(arch, sigchld, 17, 1 << 40) == "eperm"
    assert decide(arch, sigchld, 17, 0) == "allow" and decide(arch, sigchld, 15, 0x7000) == "allow"
    assert decide(arch, 0) == "allow"  # read, or io_setup: something unrelated


@pytest.mark.parametrize("arch", ["x86_64", "aarch64"])
def test_seccomp_lets_a_plugin_signal_only_itself(arch):
    n, me = sandbox._ARCH[arch][1], os.getpid()
    for name in ("kill", "tkill", "tgkill", "rt_sigqueueinfo", "rt_tgsigqueueinfo"):
        assert decide(arch, n[name], me) == "allow" and decide(arch, n[name], 0) == "allow", name
        assert decide(arch, n[name], (1 << 32) - me) == "allow", name  # its own process group
        for other in (1, me + 1, 0xFFFFFFFF):  # init, somebody else, kill(-1, sig)
            assert decide(arch, n[name], other) == "eperm", (name, other)
    assert decide(arch, n["pidfd_send_signal"], 3) == "eperm"


def test_a_kernel_without_signal_scope_refuses_the_plugin_by_default(adapter):
    a = adapter()
    assert "signals_scoped" in a.require
    a._state = "starting"
    report = {k: True for k in sandbox.LAYERS} | {"signals_scoped": False}  # as a kernel below Landlock ABI 6 reports
    with pytest.raises(ValueError, match="sandbox layers missing: signals_scoped"):
        a._take({"ok": True, "capabilities": {}, "sandbox": report, "sdk": 1, "name": "x", "version": "1"})
    a.require = [k for k in a.require if k != "signals_scoped"]  # shortening `require` is the documented opt-out
    a._state = "starting"
    try:
        a._take({"ok": True, "capabilities": {}, "sandbox": report, "sdk": 1, "name": "x", "version": "1"})
    except ValueError as exc:
        assert "sandbox layers missing" not in str(exc)
    except (KeyError, TypeError):
        pass  # the fake message is not a full reply; only the layer check matters here


def test_a_deleted_launch_directory_is_a_clear_error(adapter, tmp_path, monkeypatch):
    gone = tmp_path / "gone"
    gone.mkdir()
    monkeypatch.chdir(gone)
    gone.rmdir()
    a = adapter()
    with pytest.raises(RuntimeError, match="launch directory was deleted"):
        a.start()


def test_the_filter_stops_a_process_signalling_its_parent_whatever_landlock_offers():
    code = ("import os, sys\nfrom signalweave_sdk import sandbox\nassert sandbox._seccomp()['seccomp']\n"
            "try:\n os.kill(os.getppid(), 0)\nexcept PermissionError:\n sys.exit(0)\nsys.exit(1)\n")
    env = {**os.environ, "PYTHONPATH": os.pathsep.join(sys.path)}
    assert subprocess.run([sys.executable, "-c", code], env=env, timeout=30).returncode == 0


def test_signals_scoped_is_required_by_default_because_seccomp_cannot_stop_sigio_ownership():
    assert "signals_scoped" in sandbox.LAYERS and "signals_scoped" in sandbox.KNOWN_LAYERS
    code = ("import fcntl, os, signal, sys\nfrom signalweave_sdk import sandbox\nassert sandbox._seccomp()['seccomp']\n"
            "a, b = os.pipe()\nfcntl.fcntl(a, fcntl.F_SETOWN, os.getppid())\n"
            "fcntl.fcntl(a, fcntl.F_SETSIG, signal.SIGUSR1)\n"
            "sys.exit(7)\n")
    # the route is open under seccomp alone: the call is not refused (documented; Landlock ABI 6 closes it)
    env = {**os.environ, "PYTHONPATH": os.pathsep.join(sys.path)}
    assert subprocess.run([sys.executable, "-c", code], env=env, timeout=30).returncode == 7


@needs_sandbox
def test_a_plugin_that_floods_the_supervisor_cannot_grow_its_inbox(adapter):
    def rss_mb():
        with open("/proc/self/statm") as f:
            return int(f.read().split()[1]) * os.sysconf("SC_PAGE_SIZE") / 2**20

    a = adapter("flood", memory_mb=512, poll_timeout_s=5)
    a.start()
    before = rss_mb()
    for _ in range(50):  # until the poll request is out; the plugin never answers it, it floods
        a.poll(NOW)
        if a._pending is not None:
            break
        time.sleep(0.1)
    time.sleep(2)  # nobody polls: the pump does not run
    assert a._inbox.qsize() <= isolated.INBOX_MAX
    assert rss_mb() - before < 200
    with pytest.raises(RuntimeError):
        for _ in range(30):
            a.poll(NOW)
            time.sleep(0.1)


@needs_sandbox
def test_the_launch_directory_is_not_readable_by_a_plugin(adapter, tmp_path, monkeypatch):
    (tmp_path / "secrets").mkdir()
    (tmp_path / "secrets" / "x.key").write_text("TOPSECRET")
    monkeypatch.chdir(tmp_path)
    monkeypatch.syspath_prepend(str(tmp_path))  # what `python -m` puts first
    a = adapter("sys-path-secret")
    a.start()
    assert run(a)
    for _ in range(40):
        try:
            seen = json.loads(open(os.path.join(a._scratch, "result.json")).read())
            break
        except (OSError, ValueError):
            time.sleep(0.1)
    assert seen == []


def test_configuration_is_checked_before_anything_starts():
    for bad in ({"entry": "no-colon"}, {"read_paths": ["/"]}, {"read_paths": ["//"]}, {"read_paths": ["//.."]},
                {"read_paths": ["relative"]},
                {"devices": ["/etc/passwd"]}, {"require": ["magic"]}, {"cpu_percent": 0},
                {"cpu_percent": float("nan")}, {"cpu_window_s": 0.5}, {"cpu_seconds_max": 0},
                {"cpu_seconds_max": 1.5}, {"manifest": "plugin.toml"}, {"manifest": "/p/plugin.toml"}):
        with pytest.raises(ValueError):
            make(**bad)


def test_a_reply_left_over_from_a_killed_process_is_not_a_new_fault():
    a = make()
    a._last_spawn = time.monotonic()  # killed a moment ago, waiting to be started again
    a._inbox.put({"ok": True, "req": 7, "events": []})
    a._inbox.put({"ok": False, "error": "x"})
    assert a.poll(NOW) == [] and a.poll(NOW) == []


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


@pytest.mark.parametrize("reply", [
    {"ok": False, "sandbox": {}, "error": "sandbox"},
    {"ok": True, "capabilities": {}, "sandbox": {k: True for k in sandbox.LAYERS} | {"signals_scoped": False},
     "sdk": 1, "name": "x", "version": "1"}])
def test_a_plugin_that_failed_a_sandbox_check_is_never_started_again(adapter, reply, monkeypatch):
    a = adapter(restart_after_s=0.0)  # the restart delay is not what holds it back
    spawned = []
    monkeypatch.setattr(a, "_spawn", lambda: spawned.append(1))
    a._state = "starting"
    a._inbox.put(json.dumps(reply).encode())
    with pytest.raises(RuntimeError, match="sandbox|refused"):
        a.poll(NOW)
    a._state = "idle"  # as after the kill
    for _ in range(3):
        with pytest.raises(RuntimeError, match="sandbox|refused"):
            a.poll(NOW)
    assert spawned == [] and a._refusal


def test_an_ordinary_plugin_fault_is_still_restarted_after_the_delay(adapter, monkeypatch):
    a = adapter(restart_after_s=0.0)
    spawned = []
    monkeypatch.setattr(a, "_spawn", lambda: spawned.append(1))
    a._state = "starting"
    a._inbox.put(json.dumps({"ok": False, "error": "ValueError"}).encode())
    with pytest.raises(RuntimeError):
        a.poll(NOW)
    a._state = "idle"
    a.poll(NOW)
    assert spawned == [1] and not a._refusal
