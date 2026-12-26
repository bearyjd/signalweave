"""Run a plugin adapter in its own confined process (ADR-0011).

`IsolatedAdapter` is an ordinary `SensorAdapter` to the supervisor. Behind it, the plugin runs in a child
process (`signalweave_sdk.child`) under `sandbox.apply`, and every event it returns is validated against the
event schema, the sensor and node ids it was given, and the event types it declared, before the supervisor
sees it. Nothing here blocks: `poll` sends a request, returns what has arrived, and a plugin that does not
answer in time is killed and restarted later.

CPU: the child lowers its own priority, and this side adds up the CPU time of every process in the plugin's
process group (which seccomp stops them leaving), including children already reaped. A plugin that averages
more than `cpu_percent` of one core over `cpu_window_s` is killed. The window spans restarts, so exiting and
being started again does not reset it. This is a sampled limit, not a hard one: see docs/PLUGIN-SDK.md.

Config (in the node's TOML, `type = "isolated"`):
  entry         "package.module:Class" of the plugin's SensorAdapter (this or `manifest` is required)
  manifest      path of the plugin's plugin.toml, which then names the entry point; the plugin is refused if
                it does not match, or if the grants below do not cover what it says it needs
  read_paths    extra directories the plugin may read (its own code and data); never "/"
  devices       device files it may open for reading and writing, under /dev
  settings      a table passed to the plugin as its config
  memory_mb     address-space limit, default 256
  poll_timeout_s  default 5; start_timeout_s default 10; restart_after_s default 30; max_events default 1000
  cpu_percent   default 50, of one core; cpu_window_s default 30
  cpu_seconds_max  optional lifetime CPU cap for each plugin process (RLIMIT_CPU); off by default
  require       layers that must have taken effect, default rlimit, landlock, seccomp, signals_scoped (ABI 6)
                ("cpu", the lowered priority, can be added)
  synthetic     what to claim before the plugin has said so
  backend       "process" (default: Landlock and seccomp in a child process) or "container" (experimental,
                ADR-0014: one rootless podman container per plugin, for kernels without Landlock)
Container backend only (the supervisor must run on the host, never inside a container):
  container_image   image that holds signalweave_sdk and python, already present locally (never pulled)
  container_engine  "podman" (the only one tried)
  container_pids    default 64; container_memory_mb default memory_mb; the CPU share is cpu_percent
  container_pythonpath  PYTHONPATH inside the image, default what Dockerfile.python sets
  Here `require` defaults to rlimit, seccomp, container. read_paths are mounted read-only at the same path,
  devices are passed with --device. The CPU limit is the container's --cpus, not the sampled one.
"""
from __future__ import annotations

import collections
import hashlib
import json
import logging
import math
import os
import queue
import re
import secrets
import shutil
import signal
import subprocess
import sys
import tempfile
import threading
import time
from datetime import datetime
from typing import Any

from signalweave_events import Event, validate_event

from . import manifest as manifests
from .adapter import SDK_API_VERSION, Capabilities, Reason, SensorAdapter
from .sandbox import CONTAINER_LAYERS, KNOWN_LAYERS, LAYERS, SUPERVISOR_LAYERS

log = logging.getLogger("signalweave.plugin")
RM_ATTEMPTS = 3  # `podman rm -f` tries per container before giving up
RM_RETRY_DELAY_S = 1.0
RM_TIMEOUT_S = 15
MAX_LINE = 4 * 1024 * 1024
INBOX_MAX = 4  # lines (raw, unparsed) waiting for the next poll; the protocol never has more than one or two
_LABEL = re.compile(r"[a-z][a-z0-9_-]{0,31}")
_VERSION = re.compile(r"\d{1,4}(\.\d{1,4}){0,3}([-+][0-9A-Za-z.]{1,12})?")
CPU_SAMPLE_S = 5.0
_CLASS = re.compile(r"[A-Za-z_][A-Za-z0-9_]{0,39}")
NOT_ACCEPTING = "the plugin process is not accepting requests"
CPU_FAULT = "the plugin used more CPU than it is allowed"
BACKENDS = ("process", "container")
_IMAGE = re.compile(r"[a-z0-9][a-z0-9._/:@-]{0,254}")
IMAGE_PYTHONPATH = ("/app/packages/event-schema:/app/packages/plugin-sdk:/app/packages/analytics:/app/apps/edge:"
                    "/app/apps/core:/app/apps/api:/app/apps/lab:/app/adapters/gps:/app/adapters/sdr:"
                    "/app/adapters/vision:/app/adapters/environment:/app/simulations")  # as infrastructure/docker
CONTAINER_SCRATCH = "/scratch"
_CGROUP_NEEDED = {"cpu", "memory", "pids"}


def _pids() -> list[int]:
    return [int(n) for n in os.listdir("/proc") if n.isdigit()]


def _stat(pid: int) -> list[bytes] | None:
    """The fields after the name: state, ppid, pgrp, ... utime at 11. None when the process has gone."""
    try:
        with open(f"/proc/{pid}/stat", "rb") as f:
            fields = f.read().rpartition(b")")[2].split()  # the name before it is the process's to choose
    except OSError:
        return None
    return fields if len(fields) > 14 else None


def group_cpu_seconds(pgrp: int) -> float:
    """User and system time of every process in this process group, plus that of the children each has reaped.
    Zombies count. Two passes: find the members, then read each parent's time before its children's (whatever
    their pids), so that a child reaped meanwhile is missed this time, and counted next time, rather than
    counted twice."""
    parents = {}
    for pid in _pids():
        fields = _stat(pid)
        if fields and int(fields[2]) == pgrp:
            parents[pid] = int(fields[1])

    def depth(pid: int) -> int:  # from the leader, which is also the reaper of orphans
        seen: set[int] = set()
        while pid != pgrp and pid not in seen:
            seen.add(pid)
            pid = parents.get(pid, pgrp)
        return len(seen)

    ticks = 0
    for pid in sorted(parents, key=depth):
        fields = _stat(pid)
        if fields and int(fields[2]) == pgrp:
            ticks += sum(int(v) for v in fields[11:15])  # utime, stime, cutime, cstime
    return ticks / os.sysconf("SC_CLK_TCK")


class SandboxRefused(ValueError):
    """A required sandbox layer is missing: the plugin is refused and never started again until the edge restarts."""


class CpuBudget:
    """Average CPU use of one adapter over a sliding window, across however many processes it has had."""

    def __init__(self, percent: float, window_s: float):
        self.share, self.window_s = percent / 100.0, window_s
        self.reset(0.0)

    def reset(self, mono: float) -> None:
        self._samples = collections.deque([(mono, 0.0)])
        self._used = self._high = 0.0

    def new_process(self) -> None:
        self._high = 0.0

    def add(self, mono: float, total: float) -> bool:
        """`total` is the current process group's CPU seconds so far. True when over the limit. A plugin that
        has not run for a whole window may use at most one window's allowance."""
        self._used += max(0.0, total - self._high)
        self._high = max(self._high, total)
        s = self._samples
        while len(s) > 1 and s[1][0] <= mono - self.window_s:
            s.popleft()
        since, base = s[0]
        s.append((mono, self._used))
        return self._used - base > self.share * max(self.window_s, mono - since)


def _check_paths(paths: Any, what: str, under: str | None = None) -> list[str]:
    if not isinstance(paths, list) or not all(isinstance(p, str) for p in paths):
        raise ValueError(f"{what} must be a list of paths")
    out = []
    for p in paths:
        norm = os.path.normpath(p)
        if not os.path.isabs(p) or not norm.strip("/") or (under and not norm.startswith(under + "/")):
            raise ValueError(f"{what}: {p!r} is not allowed")
        out.append(norm)
    return out


class IsolatedAdapter(SensorAdapter):
    adapter_name = "isolated"
    adapter_version = "0.0.1"

    def __init__(self, sensor_id: str, node_id: str, config: dict[str, Any] | None = None):
        super().__init__(sensor_id, node_id, config)
        c = self.config
        path = c.get("manifest")
        if path is not None and (not isinstance(path, str) or not os.path.isabs(path) or "entry" in c):
            raise ValueError("isolated adapter: manifest must be an absolute path, given instead of entry")
        self.entry = c.get("entry", "")
        if path is None and (not isinstance(self.entry, str) or not manifests.ENTRY.fullmatch(self.entry)):
            raise ValueError("isolated adapter: entry must look like 'package.module:Class'")
        self.backend = c.get("backend", "process")
        if self.backend not in BACKENDS:
            raise ValueError(f"backend must be one of {BACKENDS}")
        self.read_paths = _check_paths(c.get("read_paths", []), "read_paths")
        self.devices = _check_paths(c.get("devices", []), "devices", under="/dev")
        self.image = c.get("container_image", "")
        self.engine = c.get("container_engine", "podman")
        self.pythonpath = c.get("container_pythonpath", IMAGE_PYTHONPATH)
        if self.backend == "container":
            if not isinstance(self.image, str) or not _IMAGE.fullmatch(self.image):
                raise ValueError("container_image must name a local image")
            if self.engine != "podman":
                raise ValueError("container_engine must be 'podman'")
            if not isinstance(self.pythonpath, str) or any(ch in self.pythonpath for ch in " ,\n="):
                raise ValueError("container_pythonpath is not allowed")
            if any(ch in p for p in (*self.read_paths, *self.devices) for ch in ":,"):
                raise ValueError("read_paths and devices must not contain ':' or ','")
        pids = c.get("container_pids", 64)
        if not isinstance(pids, int) or isinstance(pids, bool) or not 4 <= pids <= 4096:
            raise ValueError("container_pids must be 4..4096")
        self.container_pids = pids
        self.require = list(c.get("require", CONTAINER_LAYERS if self.backend == "container" else LAYERS))
        if not set(self.require) <= set(KNOWN_LAYERS):
            raise ValueError(f"require must be a subset of {KNOWN_LAYERS}")
        self.cpu_percent = float(c.get("cpu_percent", 50.0))
        self.cpu_window_s = float(c.get("cpu_window_s", 30.0))
        if not (math.isfinite(self.cpu_percent) and 0 < self.cpu_percent <= 6400
                and math.isfinite(self.cpu_window_s) and 1 <= self.cpu_window_s <= 3600):
            raise ValueError("cpu_percent must be in (0, 6400] and cpu_window_s in 1..3600")
        cap = c.get("cpu_seconds_max")
        if cap is not None and (not isinstance(cap, int) or isinstance(cap, bool) or not 1 <= cap <= 10**9):
            raise ValueError("cpu_seconds_max must be a whole number of seconds, 1 or more")
        self.cpu_seconds_max = cap
        self.memory_mb = int(c.get("memory_mb", 256))
        self.container_memory_mb = int(c.get("container_memory_mb", self.memory_mb))
        if not 16 <= self.container_memory_mb <= 65536:
            raise ValueError("container_memory_mb must be 16..65536")
        self._stopping = False
        self._engine_path: str | None = None
        self._container: str | None = None  # name of the running container
        # Owner of this sensor's containers, stable across edge restarts and unique per node, sensor, OS user, install
        # (Python prefix) and working directory, so the sweep at start (_sweep) never touches the containers of another
        # edge or sensor. Two edges that share all of these (same venv, same directory) must set a different
        # `container_owner`; it adds to the id.
        try:
            cwd = os.path.realpath(os.getcwd())
        except OSError:  # a deleted launch directory is reported at start, not here
            cwd = ""
        who = "\0".join([str(os.getuid()), node_id, sensor_id, os.path.realpath(sys.prefix),
                         cwd, str(self.config.get("container_owner", ""))])
        self._owner = hashlib.sha256(who.encode()).hexdigest()[:20]
        self._limits_enforced = False
        self.poll_timeout_s = float(c.get("poll_timeout_s", 5.0))
        self.start_timeout_s = float(c.get("start_timeout_s", 10.0))
        self.restart_after_s = float(c.get("restart_after_s", 30.0))
        self.max_events = int(c.get("max_events", 1000))
        self.synthetic = bool(c.get("synthetic", False))
        # A manifest that is refused fails this adapter at poll, not the node at start-up.
        self.manifest: manifests.Manifest | None = None
        self._refusal: str | None = None
        if path is not None:
            try:
                m = manifests.load(path)
                manifests.check_grants(m, self.read_paths, self.devices)
                self.manifest, self.entry, self.synthetic = m, m.entry, m.synthetic
            except manifests.ManifestError as exc:
                self._refusal = str(exc)
        self._cpu = CpuBudget(self.cpu_percent, self.cpu_window_s)
        self._cpu_over = False
        self._cpu_sampled = 0.0
        self._cpu_sample_s = min(CPU_SAMPLE_S, self.cpu_window_s / 4)
        self.sandbox_report: dict[str, Any] = {}
        self._proc: subprocess.Popen | None = None
        self._scratch: str | None = None
        self._inbox: queue.Queue = queue.Queue()
        self._state = "idle"  # idle | starting | ready
        self._since = 0.0  # monotonic time of the last spawn or request
        self._last_spawn: float | None = None
        self._pending: int | None = None
        self._seq = 0
        self._events: list[Event] = []
        self._fault: str | None = None
        self._latch = False  # the fault is a failed sandbox check: it is never retried (see poll)
        self._caps: Capabilities | None = None
        self._declared: frozenset[str] = frozenset()
        self.health.resource.update({"rejected": 0, "restarts": 0})

    # -- SensorAdapter ------------------------------------------------------------------------------------
    def capabilities(self) -> Capabilities:
        if self._caps is None:
            raise RuntimeError("the plugin has not started yet")
        return self._caps

    def start(self) -> None:
        super().start()
        self._cpu.reset(time.monotonic())
        self._cpu_over = False
        if self.backend == "container" and not self._refusal:
            self._engine_path = shutil.which(self.engine)
            if self._engine_path is None:
                self._refusal = f"{self.engine} was not found"
            else:
                self._limits_enforced = self._cgroup_limits()
                self._sweep()
        if not self._refusal:
            self._spawn()

    def stop(self) -> None:
        self._stopping = True
        try:
            self._stop()
        finally:
            self._stopping = False

    def _stop(self) -> None:
        proc = self._proc
        if proc is not None and not self._exited(proc):
            self._account()  # waiting for it reaps it, and its CPU time with it
            self._write({"op": "stop"})
            deadline = time.monotonic() + 2
            while not self._exited(proc) and time.monotonic() < deadline:
                time.sleep(0.01)  # not wait(): the group has to be killed before the leader is reaped
        self._kill()
        super().stop()

    def poll(self, now: datetime) -> list[Event]:
        if self._refusal:
            raise RuntimeError(Reason(self._refusal))
        self._pump()
        exited = self._proc is not None and self._exited(self._proc)
        if self._proc is not None and (exited or time.monotonic() - self._cpu_sampled >= self._cpu_sample_s):
            self._account()  # before anything reaps it
        if self._cpu_over:
            self._kill()
            mono = time.monotonic()
            self._cpu.reset(mono)
            self._cpu_over, self._fault, self._events = False, None, []
            self._last_spawn = mono  # wait the whole restart delay from the kill, not from the start
            raise RuntimeError(Reason(CPU_FAULT))
        if self._state != "idle" and (proc := self._proc) is not None and exited:
            self._kill()  # kills what is left of its group, then reaps it
            if self._fault in (None, NOT_ACCEPTING):  # a failed request says less than the exit
                self._fault = f"the plugin process exited ({proc.returncode})"
        if self._fault:
            fault, self._fault, self._events = self._fault, None, []
            self._kill()
            if self._latch:  # a plugin that failed a sandbox check is not started again until the edge is
                self._refusal = fault
            raise RuntimeError(Reason(fault))
        mono = time.monotonic()
        if self._state == "idle":
            if self._last_spawn is None or mono - self._last_spawn >= self.restart_after_s:
                self.health.resource["restarts"] += 1
                self._spawn()
            return []
        if self._state == "starting":
            if mono - self._since > self.start_timeout_s:
                self._kill()
                raise TimeoutError(Reason("the plugin did not finish starting in time"))
            return []
        if self._pending is None:
            self._seq += 1
            self._pending, self._since = self._seq, mono
            self._write({"op": "poll", "req": self._seq, "now": now.isoformat()})
        elif mono - self._since > self.poll_timeout_s:
            self._kill()
            raise TimeoutError(Reason("the plugin did not answer a poll in time"))
        out, self._events = self._events, []
        return out

    # -- process ------------------------------------------------------------------------------------------
    @staticmethod
    def _exited(proc: subprocess.Popen) -> bool:
        """Without reaping: a zombie still shows its CPU time, and its process group id cannot be reused."""
        if proc.returncode is not None:
            return True
        try:
            return os.waitid(os.P_PID, proc.pid, os.WEXITED | os.WNOHANG | os.WNOWAIT) is not None
        except ChildProcessError:
            return True

    def _cgroup_limits(self) -> bool:
        """Whether rootless podman has the cpu, memory and pids controllers, so its limits are not ignored.
        Asked once, at start, because it takes a moment."""
        try:
            out = subprocess.run([self._engine_path, "info", "--format", "{{json .Host.CgroupControllers}}"],  # noqa: S603
                                 capture_output=True, timeout=20, check=True).stdout
            return _CGROUP_NEEDED <= set(json.loads(out) or [])
        except (OSError, ValueError, subprocess.SubprocessError):
            return False

    def _account(self) -> None:
        proc = self._proc
        if proc is None or proc.returncode is not None or self.backend == "container":
            return  # in a container the client's CPU time is not the plugin's: --cpus is the limit
        self._cpu_sampled = mono = time.monotonic()
        try:
            over = self._cpu.add(mono, group_cpu_seconds(proc.pid))
        except (OSError, ValueError):  # no /proc: a limit that cannot be measured is treated as exceeded
            over = True
        self._cpu_over = self._cpu_over or over

    def _spawn(self) -> None:
        self._kill()
        try:
            cwd = os.path.realpath(os.getcwd())  # `python -m` puts it first on sys.path; it is not what imports need
        except FileNotFoundError:
            raise RuntimeError(Reason("the launch directory was deleted; restart the edge from one that exists")
                               ) from None
        self._last_spawn = self._since = self._cpu_sampled = time.monotonic()
        self._cpu.new_process()
        if self.backend == "container":
            self._spawn_container()
            return
        self._scratch = tempfile.mkdtemp(prefix="sw-plugin-")
        paths = os.pathsep.join([*self.read_paths, *(p for p in sys.path if p and p != "/" and os.path.exists(p)
                                                     and os.path.realpath(p) != cwd)])
        env = {"PATH": "/usr/bin:/bin", "LANG": "C.UTF-8", "PYTHONPATH": paths, "PYTHONDONTWRITEBYTECODE": "1",
               "PYTHONUNBUFFERED": "1", "HOME": self._scratch, "TMPDIR": self._scratch}  # nothing else is inherited
        self._proc = subprocess.Popen(  # noqa: S603 - fixed argv
            [sys.executable, "-m", "signalweave_sdk.child"], stdin=subprocess.PIPE, stdout=subprocess.PIPE,
            stderr=subprocess.PIPE, cwd=self._scratch, env=env, close_fds=True, start_new_session=True)
        self._inbox = q = queue.Queue(maxsize=INBOX_MAX)
        threading.Thread(target=self._read, args=(self._proc, q), daemon=True).start()
        threading.Thread(target=self._drain, args=(self._proc,), daemon=True).start()
        self._state, self._pending, self._events = "starting", None, []
        self._write({"op": "init", "entry": self.entry, "sensor_id": self.sensor_id, "node_id": self.node_id,
                     "config": self.config.get("settings", {}), "scratch": self._scratch,
                     "read_paths": self.read_paths, "devices": self.devices, "memory_mb": self.memory_mb,
                     "require": [k for k in self.require if k not in SUPERVISOR_LAYERS],
                     "cpu_seconds_max": self.cpu_seconds_max})

    def _container_argv(self, name: str) -> list[str]:
        cpus = max(0.01, min(self.cpu_percent / 100.0, float(os.cpu_count() or 1)))
        pythonpath = ":".join([*self.read_paths, self.pythonpath])
        argv = [self._engine_path or self.engine, "run", "-i", "--rm", "--name", name, "--pull", "never",
                "--network", "none", "--read-only", "--cap-drop", "ALL", "--security-opt", "no-new-privileges",
                "--pids-limit",
                str(self.container_pids), "--memory", f"{self.container_memory_mb}m",
                "--memory-swap", f"{self.container_memory_mb}m",  # podman's default allows as much swap again
                "--cpus", f"{cpus:.2f}",
                "--tmpfs", f"{CONTAINER_SCRATCH}:rw,noexec,nosuid,size=64m", "--workdir", CONTAINER_SCRATCH,
                "--label", "signalweave.plugin=1", "--label", f"signalweave.owner={self._owner}",
                "--env", f"PYTHONPATH={pythonpath}",
                "--env", "PYTHONDONTWRITEBYTECODE=1", "--env", "PYTHONUNBUFFERED=1", "--env", "LANG=C.UTF-8",
                "--env", f"HOME={CONTAINER_SCRATCH}", "--env", f"TMPDIR={CONTAINER_SCRATCH}"]
        for p in self.read_paths:
            argv += ["-v", f"{p}:{p}:ro"]
        for d in self.devices:
            argv += ["--device", d]
        return [*argv, self.image, "python", "-m", "signalweave_sdk.child"]

    def _spawn_container(self) -> None:
        self._container = name = "sw-plugin-" + secrets.token_hex(6)
        self._proc = subprocess.Popen(  # noqa: S603 - fixed argv; the image and paths were checked
            self._container_argv(name), stdin=subprocess.PIPE, stdout=subprocess.PIPE, stderr=subprocess.PIPE,
            close_fds=True, start_new_session=True, env={"PATH": "/usr/bin:/bin:/usr/local/bin",
                                                         "HOME": os.path.expanduser("~"),
                                                         "XDG_RUNTIME_DIR": os.environ.get("XDG_RUNTIME_DIR", "")})
        self._inbox = q = queue.Queue(maxsize=INBOX_MAX)
        threading.Thread(target=self._read, args=(self._proc, q), daemon=True).start()
        threading.Thread(target=self._drain, args=(self._proc,), daemon=True).start()
        self._state, self._pending, self._events = "starting", None, []
        self._write({"op": "init", "entry": self.entry, "sensor_id": self.sensor_id, "node_id": self.node_id,
                     "config": self.config.get("settings", {}), "scratch": CONTAINER_SCRATCH,
                     "read_paths": self.read_paths, "devices": self.devices, "memory_mb": self.memory_mb,
                     "require": [k for k in self.require if k not in SUPERVISOR_LAYERS],
                     "cpu_seconds_max": self.cpu_seconds_max})

    def _sweep(self) -> None:
        """Remove containers a previous edge of this sensor left behind (it was killed while the plugin ignored EOF on
        stdin). Matches the plugin label and this sensor's owner id only; best effort, never fatal."""
        eng = self._engine_path or self.engine
        try:
            ps = subprocess.run([eng, "ps", "-aq", "--filter", "label=signalweave.plugin=1",  # noqa: S603
                                 "--filter", f"label=signalweave.owner={self._owner}"], stdin=subprocess.DEVNULL,
                                capture_output=True, text=True, timeout=RM_TIMEOUT_S)
            ids = [i for i in ps.stdout.split() if re.fullmatch(r"[0-9a-f]{6,64}", i)] if ps.returncode == 0 else []
            if ids:
                log.warning("%s: removing %d plugin container(s) left by an earlier edge", self.sensor_id, len(ids))
                subprocess.run([eng, "rm", "-f", "-v", "-t", "0", "--ignore", *ids],  # noqa: S603
                               stdin=subprocess.DEVNULL, capture_output=True, timeout=RM_TIMEOUT_S)
        except (OSError, subprocess.SubprocessError):
            log.warning("%s: the sweep for leftover plugin containers failed", self.sensor_id)

    def _rm_container(self, name: str) -> None:
        """`rm -f` by name, tried up to RM_ATTEMPTS times; says so when it never worked. `-v`: the anonymous volume of
        the image goes too, which podman leaves behind otherwise, also after `run --rm`."""
        eng = self._engine_path or self.engine
        for attempt in range(1, RM_ATTEMPTS + 1):
            try:
                rm = subprocess.run([eng, "rm", "-f", "-v", "-t", "0", "--ignore", name],  # noqa: S603
                                    stdin=subprocess.DEVNULL, capture_output=True, timeout=RM_TIMEOUT_S,
                                    start_new_session=True)
                ok = rm.returncode == 0
            except (OSError, subprocess.SubprocessError):
                ok = False
            if ok:
                if attempt > 1:
                    log.info("plugin container %s removed after %d attempts", name, attempt)
                return
            log.warning("plugin container %s could not be removed (attempt %d of %d)", name, attempt, RM_ATTEMPTS)
            if attempt < RM_ATTEMPTS:
                time.sleep(RM_RETRY_DELAY_S)
        log.error("giving up on plugin container %s after %d attempts: remove it with `podman rm -f -v %s`; the next "
                  "start of this sensor also sweeps it", name, RM_ATTEMPTS, name)

    def _remove_container(self, wait: bool) -> None:
        """Killing the `podman run` client does not stop the container: remove it by name."""
        name, self._container = self._container, None
        if name is None:
            return
        if wait:
            self._rm_container(name)
        else:
            threading.Thread(target=self._rm_container, args=(name,), daemon=True).start()  # poll must not block

    def _kill(self) -> None:
        self._account()  # the last look before its children are orphaned to init
        proc, self._proc = self._proc, None
        self._remove_container(wait=self._stopping)
        if proc is not None:
            if proc.returncode is None:  # unreaped, so the group id cannot yet belong to anybody else
                try:
                    os.killpg(proc.pid, signal.SIGKILL)
                except (ProcessLookupError, PermissionError):
                    pass
            try:
                proc.wait(timeout=2)
            except subprocess.TimeoutExpired:
                pass
            for f in (proc.stdin, proc.stdout, proc.stderr):
                try:
                    f.close()  # type: ignore[union-attr]
                except (OSError, AttributeError):
                    pass
        if self._scratch:
            shutil.rmtree(self._scratch, ignore_errors=True)
            self._scratch = None
        self._state, self._pending = "idle", None

    def _write(self, doc: dict) -> None:
        try:
            assert self._proc is not None and self._proc.stdin is not None
            self._proc.stdin.write((json.dumps(doc, separators=(",", ":")) + "\n").encode())
            self._proc.stdin.flush()
        except (OSError, ValueError, AssertionError):
            self._fault = self._fault or NOT_ACCEPTING

    @staticmethod
    def _read(proc: subprocess.Popen, inbox: queue.Queue) -> None:
        """Lines stay raw (at most MAX_LINE each, INBOX_MAX of them) until the pump parses them. A plugin that
        writes faster than the supervisor polls is killed instead of being buffered."""
        try:
            while line := proc.stdout.readline(MAX_LINE + 1):  # type: ignore[union-attr]
                try:
                    if len(line) > MAX_LINE or not line.endswith(b"\n"):
                        inbox.put_nowait({"ok": False, "error": "oversize"})
                        return
                    inbox.put_nowait(line)
                except queue.Full:
                    if proc.returncode is None:  # not yet reaped by _kill, so the group id is still ours
                        try:
                            os.killpg(proc.pid, signal.SIGKILL)
                        except (ProcessLookupError, PermissionError):
                            pass
                    return  # what is already queued holds an unexpected message, which faults the plugin
        except (OSError, ValueError):
            pass
        try:
            inbox.put_nowait(None)
        except queue.Full:
            pass

    @staticmethod
    def _drain(proc: subprocess.Popen) -> None:
        try:
            while chunk := proc.stderr.read(4096):  # type: ignore[union-attr]
                log.debug("plugin stderr: %d bytes", len(chunk))  # content may be anything; never logged
        except (OSError, ValueError):
            pass

    # -- replies --------------------------------------------------------------------------------------
    def _pump(self) -> None:
        while True:
            try:
                msg = self._inbox.get_nowait()
            except queue.Empty:
                return
            if msg is None:
                continue  # the process ending is noticed through poll()
            try:
                if isinstance(msg, bytes):
                    if self._fault:
                        continue  # one fault is enough; do not parse what a misbehaving plugin sent after it
                    try:
                        msg = json.loads(msg)
                    except (ValueError, RecursionError):  # RecursionError: absurdly nested JSON
                        msg = {"ok": False, "error": "unreadable"}
                self._take(msg)
            except ValueError as exc:  # our own messages, never the plugin's text
                self._latch = self._latch or isinstance(exc, SandboxRefused)
                self._fault = self._fault or f"the plugin was refused: {exc}"
            except (KeyError, TypeError, AttributeError) as exc:
                self._fault = self._fault or f"the plugin sent a malformed reply ({type(exc).__name__})"

    def _take(self, msg: dict) -> None:
        if not isinstance(msg, dict):
            raise TypeError("reply")
        if self._state == "idle":  # queued by a process that has been killed since: not a new fault
            self.sandbox_report = msg.get("sandbox") or self.sandbox_report
            return
        if not msg.get("ok"):
            self.sandbox_report = msg.get("sandbox") or self.sandbox_report
            said = str(msg.get("error"))  # the class of its exception; what is no class name is not repeated
            self._fault = self._fault or f"the plugin failed: {said if _CLASS.fullmatch(said) else 'unknown'}"
            self._latch = self._latch or msg.get("error") == "sandbox"  # the child could not apply a required layer
            return
        if self._state == "starting" and "capabilities" in msg:
            report = {**msg["sandbox"], "container": self.backend == "container",  # ours to say, not the plugin's
                      "container_limits": self.backend == "container" and self._limits_enforced}
            missing = [k for k in self.require if report.get(k) is not True]
            if missing:
                raise SandboxRefused(f"sandbox layers missing: {','.join(missing)}")
            if msg["sdk"] != SDK_API_VERSION:
                raise ValueError("unsupported SDK version")
            name, version = str(msg["name"]), str(msg["version"])
            caps = msg["capabilities"]
            types = tuple(str(t) for t in caps["event_types"])
            if (m := self.manifest) is not None:
                if (name, version, msg["sdk"]) != (m.name, m.version, m.sdk):
                    raise ValueError("name, version or SDK version differs from the manifest")
                if (msg["synthetic"], caps["requires_hardware"]) != (m.synthetic, m.requires_hardware):
                    raise ValueError("synthetic or requires_hardware differs from the manifest")
                if not set(types) <= set(m.event_types):
                    raise ValueError("it declares an event type the manifest does not list")
            self.sandbox_report = report
            self.adapter_name = name if _LABEL.fullmatch(name) else "plugin"
            self.adapter_version = version if _VERSION.fullmatch(version) else "0.0.0"
            self.synthetic = bool(msg["synthetic"])
            self._declared = frozenset(types)
            self._caps = Capabilities(types, float(caps["timestamp_precision_ms"]), bool(caps["requires_hardware"]))
            self._state, self._since = "ready", time.monotonic()
        elif self._state == "ready" and msg.get("req") == self._pending:
            self._pending = None
            self._events.extend(self._checked(msg["events"]))
        else:
            raise ValueError("unexpected reply")

    def _checked(self, docs: Any) -> list[Event]:
        if not isinstance(docs, list) or len(docs) > self.max_events:
            raise ValueError("too many events")
        out = []
        for d in docs:
            ok = isinstance(d, dict) and not validate_event(d)
            if not ok or d["sensor_id"] != self.sensor_id or d["node_id"] != self.node_id \
                    or d["event_type"] not in self._declared \
                    or d["event_type"].startswith(("node.", "audit.")):  # only the supervisor speaks for the node
                self.health.resource["rejected"] += 1
                raise ValueError("the plugin sent an event it may not send")
            out.append(Event.from_dict(d))
        return out
