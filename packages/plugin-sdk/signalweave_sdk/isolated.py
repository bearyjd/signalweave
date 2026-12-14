"""Run a plugin adapter in its own confined process (ADR-0011).

`IsolatedAdapter` is an ordinary `SensorAdapter` to the supervisor. Behind it, the plugin runs in a child
process (`signalweave_sdk.child`) under `sandbox.apply`, and every event it returns is validated against the
event schema, the sensor and node ids it was given, and the event types it declared, before the supervisor
sees it. Nothing here blocks: `poll` sends a request, returns what has arrived, and a plugin that does not
answer in time is killed and restarted later.

Config (in the node's TOML, `type = "isolated"`):
  entry         "package.module:Class" of the plugin's SensorAdapter (required)
  read_paths    extra directories the plugin may read (its own code and data); never "/"
  devices       device files it may open for reading and writing, under /dev
  settings      a table passed to the plugin as its config
  memory_mb     address-space limit, default 256
  poll_timeout_s  default 5; start_timeout_s default 10; restart_after_s default 30; max_events default 1000
  require       sandbox layers that must have taken effect, default all of rlimit, landlock, seccomp
  synthetic     what to claim before the plugin has said so
"""
from __future__ import annotations

import json
import logging
import os
import queue
import re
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

from .adapter import SDK_API_VERSION, Capabilities, SensorAdapter
from .sandbox import LAYERS

log = logging.getLogger("signalweave.plugin")
MAX_LINE = 4 * 1024 * 1024
_ENTRY = re.compile(r"[A-Za-z_][\w.]*:[A-Za-z_]\w*")
_LABEL = re.compile(r"[a-z][a-z0-9_-]{0,31}")
_VERSION = re.compile(r"\d{1,4}(\.\d{1,4}){0,3}([-+][0-9A-Za-z.]{1,12})?")


def _check_paths(paths: Any, what: str, under: str | None = None) -> list[str]:
    if not isinstance(paths, list) or not all(isinstance(p, str) for p in paths):
        raise ValueError(f"{what} must be a list of paths")
    out = []
    for p in paths:
        norm = os.path.normpath(p)
        if not os.path.isabs(p) or norm == "/" or (under and not norm.startswith(under + "/")):
            raise ValueError(f"{what}: {p!r} is not allowed")
        out.append(norm)
    return out


class IsolatedAdapter(SensorAdapter):
    adapter_name = "isolated"
    adapter_version = "0.0.1"

    def __init__(self, sensor_id: str, node_id: str, config: dict[str, Any] | None = None):
        super().__init__(sensor_id, node_id, config)
        c = self.config
        self.entry = c.get("entry", "")
        if not isinstance(self.entry, str) or not _ENTRY.fullmatch(self.entry):
            raise ValueError("isolated adapter: entry must look like 'package.module:Class'")
        self.read_paths = _check_paths(c.get("read_paths", []), "read_paths")
        self.devices = _check_paths(c.get("devices", []), "devices", under="/dev")
        self.require = list(c.get("require", LAYERS))
        if not set(self.require) <= set(LAYERS):
            raise ValueError(f"require must be a subset of {LAYERS}")
        self.memory_mb = int(c.get("memory_mb", 256))
        self.poll_timeout_s = float(c.get("poll_timeout_s", 5.0))
        self.start_timeout_s = float(c.get("start_timeout_s", 10.0))
        self.restart_after_s = float(c.get("restart_after_s", 30.0))
        self.max_events = int(c.get("max_events", 1000))
        self.synthetic = bool(c.get("synthetic", False))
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
        self._spawn()

    def stop(self) -> None:
        proc = self._proc
        if proc is not None and proc.poll() is None:
            try:
                self._write({"op": "stop"})
                proc.wait(timeout=2)
            except (OSError, subprocess.TimeoutExpired):
                pass
        self._kill()
        super().stop()

    def poll(self, now: datetime) -> list[Event]:
        self._pump()
        if self._state != "idle" and self._proc is not None and (code := self._proc.poll()) is not None:
            self._fault = self._fault or f"the plugin process exited ({code})"
            self._kill()
        if self._fault:
            fault, self._fault, self._events = self._fault, None, []
            self._kill()
            raise RuntimeError(fault)
        mono = time.monotonic()
        if self._state == "idle":
            if self._last_spawn is None or mono - self._last_spawn >= self.restart_after_s:
                self.health.resource["restarts"] += 1
                self._spawn()
            return []
        if self._state == "starting":
            if mono - self._since > self.start_timeout_s:
                self._kill()
                raise TimeoutError("the plugin did not finish starting in time")
            return []
        if self._pending is None:
            self._seq += 1
            self._pending, self._since = self._seq, mono
            self._write({"op": "poll", "req": self._seq, "now": now.isoformat()})
        elif mono - self._since > self.poll_timeout_s:
            self._kill()
            raise TimeoutError("the plugin did not answer a poll in time")
        out, self._events = self._events, []
        return out

    # -- process ------------------------------------------------------------------------------------------
    def _spawn(self) -> None:
        self._kill()
        self._last_spawn = self._since = time.monotonic()
        self._scratch = tempfile.mkdtemp(prefix="sw-plugin-")
        paths = os.pathsep.join([*self.read_paths, *(p for p in sys.path if p and p != "/" and os.path.exists(p))])
        env = {"PATH": "/usr/bin:/bin", "LANG": "C.UTF-8", "PYTHONPATH": paths, "PYTHONDONTWRITEBYTECODE": "1",
               "PYTHONUNBUFFERED": "1", "HOME": self._scratch, "TMPDIR": self._scratch}  # nothing else is inherited
        self._proc = subprocess.Popen(  # noqa: S603 - fixed argv
            [sys.executable, "-m", "signalweave_sdk.child"], stdin=subprocess.PIPE, stdout=subprocess.PIPE,
            stderr=subprocess.PIPE, cwd=self._scratch, env=env, close_fds=True, start_new_session=True)
        self._inbox = q = queue.Queue()
        threading.Thread(target=self._read, args=(self._proc, q), daemon=True).start()
        threading.Thread(target=self._drain, args=(self._proc,), daemon=True).start()
        self._state, self._pending, self._events = "starting", None, []
        self._write({"op": "init", "entry": self.entry, "sensor_id": self.sensor_id, "node_id": self.node_id,
                     "config": self.config.get("settings", {}), "scratch": self._scratch,
                     "read_paths": self.read_paths, "devices": self.devices, "memory_mb": self.memory_mb,
                     "require": self.require})

    def _kill(self) -> None:
        proc, self._proc = self._proc, None
        if proc is not None:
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
            self._fault = self._fault or "the plugin process is not accepting requests"

    @staticmethod
    def _read(proc: subprocess.Popen, inbox: queue.Queue) -> None:
        try:
            while line := proc.stdout.readline(MAX_LINE + 1):  # type: ignore[union-attr]
                if len(line) > MAX_LINE or not line.endswith(b"\n"):
                    inbox.put({"ok": False, "error": "oversize"})
                    return
                try:
                    inbox.put(json.loads(line))
                except ValueError:
                    inbox.put({"ok": False, "error": "unreadable"})
                    return
        except (OSError, ValueError):
            pass
        inbox.put(None)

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
                self._take(msg)
            except ValueError as exc:  # our own messages, never the plugin's text
                self._fault = self._fault or f"the plugin was refused: {exc}"
            except (KeyError, TypeError, AttributeError) as exc:
                self._fault = self._fault or f"the plugin sent a malformed reply ({type(exc).__name__})"

    def _take(self, msg: dict) -> None:
        if not isinstance(msg, dict):
            raise TypeError("reply")
        if not msg.get("ok"):
            self.sandbox_report = msg.get("sandbox") or self.sandbox_report
            self._fault = self._fault or f"the plugin failed: {str(msg.get('error', 'unknown'))[:40]}"
            return
        if self._state == "starting" and "capabilities" in msg:
            report = msg["sandbox"]
            missing = [k for k in self.require if report.get(k) is not True]
            if missing:
                raise ValueError(f"sandbox layers missing: {','.join(missing)}")
            if msg["sdk"] != SDK_API_VERSION:
                raise ValueError("unsupported SDK version")
            name, version = str(msg["name"]), str(msg["version"])
            caps = msg["capabilities"]
            types = tuple(str(t) for t in caps["event_types"])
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
