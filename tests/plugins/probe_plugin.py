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
        if mode == "escape" and not os.path.exists("result.json"):
            with open("result.tmp", "w") as f:
                json.dump(self._escapes(), f)
            os.rename("result.tmp", "result.json")
        if mode == "probe":  # report what the sandbox lets this process do, through its scratch directory
            with open(os.path.join(os.getcwd(), "result.json"), "w") as f:
                json.dump(self._tries(), f)
        return [self._event(now)]

    def _escapes(self):
        """Ways out of the CPU accounting, or at the supervisor; then the ordinary things that must still work."""
        libc = ctypes.CDLL(None, use_errno=True)
        clone = {"x86_64": 56, "aarch64": 220}[platform.machine()]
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
            "limit_supervisor": lambda: resource.prlimit(parent, resource.RLIMIT_CPU, (1000, 1000)),
            "schedule": lambda: os.sched_setscheduler(0, os.SCHED_IDLE, os.sched_param(0)),
            "unnice": lambda: os.nice(-5), "autogroup": autogroup,
            # these must still work
            "thread": thread,
            "fork": lambda: os.waitpid(_child(lambda: None), 0),
            "subprocess": lambda: subprocess.run(["/bin/true"], check=True),
            "shell": lambda: subprocess.run(["/bin/sh", "-c", "x=$(/bin/true); /bin/true | /bin/true"],
                                            check=True, timeout=5),
            "own_limit": lambda: resource.getrlimit(resource.RLIMIT_CPU),
        }
        out = {}
        for name, fn in attempts.items():
            try:
                fn()
                out[name] = 1
            except (OSError, ValueError, subprocess.SubprocessError):
                out[name] = 0
        out["nice"] = os.getpriority(os.PRIO_PROCESS, 0)  # os.nice() sets, which is refused
        out["cpu_limit"] = resource.getrlimit(resource.RLIMIT_CPU)[1]
        print(sys.version, file=sys.stderr)
        return out

    def _tries(self):
        out = {}
        for name, fn in (("inet", lambda: socket.socket(socket.AF_INET, socket.SOCK_STREAM)),
                         ("inet6", lambda: socket.socket(socket.AF_INET6, socket.SOCK_DGRAM)),
                         ("unix", lambda: socket.socket(socket.AF_UNIX, socket.SOCK_STREAM)),
                         ("secret", lambda: open(self.config["secret"]).read()),
                         ("write", lambda: open(self.config["outside"], "w").write("x")),
                         ("scratch", lambda: open(os.path.join(os.getcwd(), "ok"), "w").write("x")),
                         ("kill_parent", lambda: os.kill(os.getppid(), 0)),
                         ("env", lambda: [k for k in os.environ if k.startswith("SW_")][0])):
            try:
                fn()
                out[name] = 1
            except (OSError, IndexError):
                out[name] = 0
        return out
