"""A plugin that tries to misbehave, for tests/test_isolated_plugins.py. `config["mode"]` picks the behaviour."""
import ctypes
import json
import os
import platform
import resource
import signal
import socket
import subprocess
import sys
import threading
import time

from signalweave_events import make_event
from signalweave_sdk import Capabilities, SensorAdapter

print("noise on the plugin's stdout must not break the protocol")


def _spin(seconds=1e9):
    """Burn this much CPU time (not wall time) on the calling thread."""
    end = time.thread_time() + seconds
    while time.thread_time() < end:
        pass


def _child(work):
    """fork() and run `work` in the child, which never returns into the plugin."""
    pid = os.fork()
    if pid == 0:
        try:
            work()
        finally:
            os._exit(0)
    return pid


def _double_fork(work):
    """A grandchild whose parent is already gone."""
    os.waitpid(_child(lambda: _child(work)), 0)


def _duty():
    while True:  # about a tenth of a core
        _spin(0.02)
        time.sleep(0.18)


def _churn(start, seconds):
    """Short-lived processes, one after another, so that no single one is ever worth much."""
    while True:
        start(lambda: _spin(seconds))
        time.sleep(seconds)


def _background(mode):
    """Misbehaviour that carries on while polls are still answered."""
    loops = {"spin": _spin, "duty": _duty,
             "churn": lambda: _churn(lambda work: os.waitpid(_child(work), 0), 0.05),
             "orphan-churn": lambda: _churn(_double_fork, 0.15)}
    if mode in loops:
        threading.Thread(target=loops[mode], daemon=True).start()
    elif mode == "fork-spin":
        _child(_spin)
    elif mode == "double-fork-spin":
        _double_fork(_spin)
    elif mode == "spin-then-exit":  # stay under one sample interval, and let a restart wipe the slate
        _spin(0.3)
        os._exit(9)


def _writable_fifo(fd):
    try:
        import stat
        return stat.S_ISFIFO(os.fstat(fd).st_mode) and os.write(fd, b"") == 0
    except OSError:
        return False


class Probe(SensorAdapter):
    adapter_name = "probe"
    adapter_version = "1.0"
    synthetic = True

    def start(self):
        super().start()
        _background(self.config.get("mode", "ok"))

    def capabilities(self):
        return Capabilities(("weather.observation",), 1.0)

    def _event(self, now, **kw):
        args = dict(sensor_id=self.sensor_id, node_id=self.node_id, event_type="weather.observation", when=now,
                    adapter="probe", synthetic=True, metadata={"temp_c": 1.0})
        return make_event(**{**args, **kw})

    def poll(self, now):
        mode = self.config.get("mode", "ok")
        if mode == "hang":
            time.sleep(60)
        if mode == "crash":
            os._exit(9)
        if mode == "raise":
            raise RuntimeError("secret detail the supervisor must not trust")
        if mode == "other-sensor":
            return [self._event(now, sensor_id="somebody-else")]
        if mode == "other-type":
            return [self._event(now, event_type="gps.fix", metadata={"fix": True})]
        if mode == "bad-event":
            return [self._event(now, metadata={"mac_address": "aa:bb:cc:dd:ee:ff"})]
        if mode == "flood":  # as many big lines as the pipe takes, on the protocol fd (the dup of fd 1)
            fd = next(f for f in range(3, 12) if _writable_fifo(f))
            line = b"[" + b"[]," * 1398000 + b"[]]\n"
            while True:
                os.write(fd, line)
        if mode == "sys-path-secret":  # read secrets/x.key under every directory this process may import from
            found = []
            for d in sys.path:
                try:
                    found.append(open(os.path.join(d or ".", "secrets", "x.key")).read())
                except OSError:
                    pass
            with open(os.path.join(os.getcwd(), "result.json"), "w") as f:
                json.dump(found, f)
        if mode == "escape" and not os.path.exists("result.json"):
            with open("result.tmp", "w") as f:
                json.dump(self._escapes(), f)
            os.rename("result.tmp", "result.json")
        if mode == "probe":  # report what the sandbox lets this process do, through its scratch directory
            with open(os.path.join(os.getcwd(), "result.json"), "w") as f:
                json.dump(self._tries(), f)
        if mode == "container-facts":  # the facts a container must give, as bits of one number (temp_c)
            return [self._event(now, metadata={"temp_c": float(self._container_facts())})]
        return [self._event(now)]

    def _container_facts(self):
        """1 root is read-only, 2 scratch is writable, 4 no network interface but lo, 8 no capabilities,
        16 no_new_privs, 32 the host's variable is absent, 64 the host's secret path is absent, 128 the
        plugin directory is read-only, 256 the plugin is not root."""
        def writable(path):
            try:
                with open(path, "w"):
                    pass
                os.unlink(path)
                return True
            except OSError:
                return False

        status = dict(line.split(":\t", 1) for line in open("/proc/self/status").read().splitlines() if ":\t" in line)
        nics = [n for n in os.listdir("/sys/class/net") if n != "lo"]
        here = os.path.dirname(os.path.abspath(__file__))
        facts = [not writable("/probe-root-test"), writable("/scratch/x"), not nics,
                 int(status["CapEff"].strip(), 16) == 0, status["NoNewPrivs"].strip() == "1",
                 "SW_HOST_SECRET" not in os.environ, not os.path.exists(self.config.get("host_secret", "/nope")),
                 not writable(os.path.join(here, "x")), os.getuid() != 0]
        return sum(1 << i for i, ok in enumerate(facts) if ok)

    def _escapes(self):
        """Ways out of the CPU accounting, or at the supervisor; then the ordinary things that must still work."""
        libc = ctypes.CDLL(None, use_errno=True)
        clone, ioprio_set = {"x86_64": (56, 251), "aarch64": (220, 30)}[platform.machine()]
        parent = os.getppid()

        def call(result):
            if result < 0:
                raise OSError(ctypes.get_errno(), "refused")
            return result

        def raw_clone_parent():
            pid = call(libc.syscall(clone, 0x8000 | signal.SIGCHLD, 0, 0, 0, 0))  # CLONE_PARENT
            if pid == 0:
                os._exit(0)

        def thread():
            t = threading.Thread(target=lambda: None)
            t.start()
            t.join()

        def autogroup():
            with open("/proc/self/autogroup", "w") as f:
                f.write("0")

        attempts = {
            "setsid": os.setsid, "setpgid": lambda: os.setpgid(0, 0),
            "child_setsid": lambda: subprocess.run(["/bin/true"], start_new_session=True, check=True),
            "child_setpgrp": lambda: subprocess.run(["/bin/true"], process_group=0, check=True),
            "ignore_sigchld": lambda: signal.signal(signal.SIGCHLD, signal.SIG_IGN),
            "handle_sigchld": lambda: signal.signal(signal.SIGCHLD, lambda *a: None),
            "drop_subreaper": lambda: call(libc.prctl(36, 0, 0, 0, 0)),
            "clone_parent": raw_clone_parent,
            "renice_supervisor": lambda: os.setpriority(os.PRIO_PROCESS, parent, 19),
            "renice_supervisor_group": lambda: os.setpriority(os.PRIO_PGRP, os.getpgid(parent), 19),
            "affinity_supervisor": lambda: os.sched_setaffinity(parent, os.sched_getaffinity(parent)),
            "param_supervisor": lambda: os.sched_setparam(parent, os.sched_param(0)),
            "ioprio_supervisor": lambda: call(libc.syscall(ioprio_set, 1, parent, (2 << 13) | 4)),
            "limit_supervisor": lambda: resource.prlimit(parent, resource.RLIMIT_CPU, (1000, 1000)),
            "schedule": lambda: os.sched_setscheduler(0, os.SCHED_IDLE, os.sched_param(0)),
            "autogroup": autogroup,
            # these must still work
            "nice_more": lambda: os.nice(1),
            "affinity_self": lambda: os.sched_setaffinity(0, os.sched_getaffinity(0)),
            "param_self": lambda: os.sched_setparam(0, os.sched_param(0)),
            "thread": thread,
            "fork": lambda: os.waitpid(_child(lambda: None), 0),
            "subprocess": lambda: subprocess.run(["/bin/true"], check=True),
            "shell": lambda: subprocess.run(["/bin/sh", "-c", "x=$(/bin/true); /bin/true | /bin/true"],
                                            check=True, timeout=5),
            "own_limit": lambda: resource.getrlimit(resource.RLIMIT_CPU),
        }
        attempts["unnice"] = lambda: os.nice(-5)  # after nice_more: priority can go down, never back up
        out = {}
        for name, fn in attempts.items():
            try:
                fn()
                out[name] = 1
            except (OSError, ValueError, subprocess.SubprocessError):
                out[name] = 0
        out["nice"] = os.getpriority(os.PRIO_PROCESS, 0)
        out["cpu_limit"] = resource.getrlimit(resource.RLIMIT_CPU)[1]
        print(sys.version, file=sys.stderr)
        return out

    def _tries(self):
        def unix_connect(sock=None):
            (sock or socket.socket(socket.AF_UNIX, socket.SOCK_STREAM)).connect(self.config["listener"])

        def pair():
            a, b = socket.socketpair()
            a.send(b"x")
            assert b.recv(1) == b"x"

        def orphaned_pair_connect():
            a, b = socket.socketpair()
            b.close()
            unix_connect(a)

        out = {}
        for name, fn in (("inet", lambda: socket.socket(socket.AF_INET, socket.SOCK_STREAM)),
                         ("inet6", lambda: socket.socket(socket.AF_INET6, socket.SOCK_DGRAM)),
                         ("unix", lambda: socket.socket(socket.AF_UNIX, socket.SOCK_STREAM)),
                         ("secret", lambda: open(self.config["secret"]).read()),
                         ("write", lambda: open(self.config["outside"], "w").write("x")),
                         ("scratch", lambda: open(os.path.join(os.getcwd(), "ok"), "w").write("x")),
                         ("socketpair", pair),
                         ("unix_connect", unix_connect),
                         # the ways round refusing socket(): a pair's end pointed somewhere else
                         ("pair_connect", lambda: unix_connect(socket.socketpair()[0])),
                         ("orphaned_pair_connect", orphaned_pair_connect),
                         ("dgram_pair", lambda: socket.socketpair(socket.AF_UNIX, socket.SOCK_DGRAM)),
                         ("raw_pair", lambda: socket.socketpair(socket.AF_UNIX, socket.SOCK_RAW)),
                         ("kill_parent", lambda: os.kill(os.getppid(), 0)),
                         ("env", lambda: [k for k in os.environ if k.startswith("SW_")][0])):
            try:
                fn()
                out[name] = 1
            except (OSError, IndexError):
                out[name] = 0
        return out
