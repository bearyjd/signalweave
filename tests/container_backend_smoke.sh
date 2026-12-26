#!/usr/bin/env bash
# The container backend of isolated plugins (ADR-0014) with real rootless podman, supervisor on the host.
# Builds and removes only the image localhost/signalweave:plugincont; pulls nothing itself (the Dockerfile's base
# image and pinned packages must already be cached, or the build needs the network). Receive-only, synthetic.
# Usage: PYTHONPATH=<packages/*:apps/*:adapters/*> tests/container_backend_smoke.sh
set -euo pipefail
cd "$(dirname "$0")/.."
ENGINE=${ENGINE:-podman}
PY=${PY:-.venv/bin/python}
img=localhost/signalweave:plugincont
tmp=$(mktemp -d)
cleanup() { $ENGINE rmi "$img" >/dev/null 2>&1 || true; rm -rf "$tmp"; }
trap cleanup EXIT
$ENGINE build -q -t "$img" -f infrastructure/docker/Dockerfile.python . >/dev/null
echo secret > "$tmp/host_secret"
export SW_HOST_SECRET=1 SMOKE_IMG=$img SMOKE_SECRET=$tmp/host_secret
"$PY" - <<'PYEOF'
import os, subprocess, sys, time
from datetime import datetime, timezone
from signalweave_sdk.isolated import IsolatedAdapter

PLUGINS = os.path.abspath("tests/plugins")
ENGINE = os.environ.get("ENGINE", "podman")
NOW = datetime.now(timezone.utc)

def make(mode, **extra):
    cfg = {"backend": "container", "container_image": os.environ["SMOKE_IMG"], "entry": "probe_plugin:Probe",
           "read_paths": [PLUGINS], "poll_timeout_s": 5, "start_timeout_s": 60,
           "settings": {"mode": mode, "host_secret": os.environ["SMOKE_SECRET"]}, **extra}
    return IsolatedAdapter("n-probe", "n", cfg)

def containers():
    out = subprocess.run([ENGINE, "ps", "-aq", "--filter", "label=signalweave.plugin=1"], capture_output=True, text=True)
    return out.stdout.split()

def gone(seconds=10):
    """Removal after a failure runs in the background (poll must not block), so give it a moment."""
    end = time.monotonic() + seconds
    while containers() and time.monotonic() < end:
        time.sleep(0.2)
    return not containers()

def gone_name(name, seconds=10):
    end = time.monotonic() + seconds
    while time.monotonic() < end:
        out = subprocess.run([ENGINE, "ps", "-aq", "--filter", "name=^" + name + "$"], capture_output=True, text=True)
        if not out.stdout.split():
            return True
        time.sleep(0.2)
    return False

def drive(a, rounds=400):
    got = []
    for _ in range(rounds):
        got += a.poll(NOW)
        if got:
            return got
        time.sleep(0.1)
    return got

def check(cond, what):
    print(("ok: " if cond else "FAIL: ") + what)
    if not cond:
        sys.exit(1)

assert not containers(), "leftover plugin containers"
FACTS = """
import os
def writable(path):
    try:
        open(path, "w").close(); os.unlink(path); return True
    except OSError:
        return False
st = dict(l.split(":\\t", 1) for l in open("/proc/self/status").read().splitlines() if ":\\t" in l)
facts = [not writable("/probe-root-test"), writable("/scratch/x"),
         [n for n in os.listdir("/sys/class/net") if n != "lo"] == [], int(st["CapEff"].strip(), 16) == 0,
         st["NoNewPrivs"].strip() == "1", "SW_HOST_SECRET" not in os.environ,
         not os.path.exists(os.environ["SMOKE_SECRET"]), not writable(os.environ["SMOKE_PLUGINS"] + "/x"),
         os.getuid() != 0]
print(sum(1 << i for i, ok in enumerate(facts) if ok))
"""
# The exact command line the supervisor builds, with the child replaced by a script that reports the facts
# (the child's own Landlock would hide /proc from it, which is a separate layer).
a = make("ok")
argv = a._container_argv("sw-plugin-facts")[:-3] + ["python", "-c", FACTS]
argv[argv.index("--label") + 2:argv.index("--label") + 2] = ["--env", "SMOKE_SECRET=" + os.environ["SMOKE_SECRET"],
                                                             "--env", "SMOKE_PLUGINS=" + PLUGINS]
out = subprocess.run(argv, capture_output=True, text=True, timeout=120)
check(out.returncode == 0 and out.stdout.strip() == "511",
      f"facts inside the container are all true (got {out.stdout.strip()!r}, want 511: root read-only, scratch "
      f"writable, no network interface but lo, no capabilities, no_new_privs, host env and secret path absent, "
      f"plugin dir read-only, not root) {out.stderr[-300:]}")

a = make("ok"); a.start()
try:
    got = drive(a)
    check(len(got) == 1, "an event came back through the validator")
    rep = a.sandbox_report
    check(rep["container"] is True and rep["rlimit"] is True and rep["seccomp"] is True, f"layers {rep}")
    print("note: container_limits =", rep["container_limits"], "(cpu, memory, pids cgroup controllers delegated)")
    check(len(containers()) == 1, "exactly one plugin container is running")
finally:
    a.stop()
check(gone(), "stop removes the container")

for mode, what in (("other-sensor", "an event for another sensor"), ("other-type", "an undeclared event type")):
    a = make(mode); a.start()
    try:
        try:
            drive(a); check(False, what + " should have failed the adapter")
        except RuntimeError as exc:
            check("refused" in str(exc), what + " is refused")
    finally:
        a.stop()
    check(gone(), "container gone after the refusal")

a = make("hang", poll_timeout_s=2); a.start()
try:
    try:
        drive(a); check(False, "a hang should time out")
    except TimeoutError:
        check(True, "a plugin that stops answering is killed")
    check(gone(), "its container is removed too")
finally:
    a.stop()

a = make("crash"); a.start()
try:
    try:
        drive(a); check(False, "a crash should fail the adapter")
    except RuntimeError:
        check(True, "a crashing plugin fails the adapter")
    check(gone(), "no container left after the crash")
finally:
    a.stop()

# An edge killed with SIGKILL while its plugin ignores EOF leaves the container: the next start sweeps it, by owner only.
def leftover(name, owner):
    r = subprocess.run([ENGINE, "run", "-d", "--rm", "--name", name, "--pull", "never", "--network", "none",
                        "--label", "signalweave.plugin=1", "--label", "signalweave.owner=" + owner,
                        os.environ["SMOKE_IMG"], "sleep", "300"], capture_output=True, text=True, timeout=60)
    check(r.returncode == 0, f"{name} started {r.stderr[-200:]}")

a = make("ok")
leftover("sw-plugin-sweep-mine", a._owner)
leftover("sw-plugin-sweep-other", "someoneelse")
a.start()
try:
    check(gone_name("sw-plugin-sweep-mine"), "the sweep at start removed this sensor's leftover container")
    check(not gone_name("sw-plugin-sweep-other", 1), "another owner's container was not touched")
finally:
    a.stop()
    subprocess.run([ENGINE, "rm", "-f", "-v", "-t", "0", "sw-plugin-sweep-other"], capture_output=True)
check(gone(), "nothing left after the sweep check")

check(gone(), "no plugin container left at the end")
print("PASS")
PYEOF
