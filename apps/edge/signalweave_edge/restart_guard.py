"""Loop guard for the edge process (health-ops-3): a node that keeps crashing waits longer before each start.

The restarts themselves are the service manager's (systemd `Restart=on-failure`, compose `restart: unless-stopped`):
this module only remembers the starts in a small file beside the spool, so that a crash loop backs off instead of
burning the CPU, the spool and the broker, and so that the node's own status report carries the count to core, where
it becomes the `restart_loop` advisory. It never restarts anything itself, and a plugin that failed a sandbox check is
not touched here (the isolated adapter latches that refusal until the edge itself is restarted).

A start is *unclean* until the process leaves on SIGTERM (`clean_stop`): a crash, a kill or a power cut leave it so.
Only unclean starts count, and only those in the last `window_s` (30 minutes), so a node that ran a while is forgiven
and a deliberate `systemctl restart` is not a crash.

Time: the records are wall-clock UTC stamps and every age is `seconds_since`. A record that is ahead of now (the clock
was stepped back) is not counted and is dropped when the file is next written: the guard then fails open (less
back-off),
never closed (a node held back for hours because of a clock step). A file that cannot be read or written means no
history and no back-off, with a warning once; it never stops the node.
"""
from __future__ import annotations

import json
import logging
import os
import tempfile
from datetime import datetime
from pathlib import Path

from signalweave_events import format_ts, parse_ts
from signalweave_sdk import seconds_since

log = logging.getLogger("signalweave.edge")
WINDOW_S = 1800.0  # unclean starts older than this are forgiven
FREE = 2  # earlier unclean starts that cost no delay
BASE_S = 10.0  # the delay after FREE earlier ones; it doubles with each further one
CAP_S = 300.0  # never longer than this (a node must not look offline: that is 900 s of silence)
KEEP = 20  # records kept
ALIVE_S = 300.0  # how often a run notes that it is still alive


def backoff_s(prior: int) -> float:
    """Seconds to wait before starting, given the number of earlier unclean starts in the window."""
    if prior < FREE:
        return 0.0
    return min(CAP_S, BASE_S * 2 ** min(prior - FREE, 10))


class RestartGuard:
    def __init__(self, path: str | None, *, window_s: float = WINDOW_S):
        self.path, self.window_s = path, window_s
        self.prior = 0
        self.crashed = 0  # as `prior`, but by the last sign of life: a run of a day that has just crashed is one
        self.backoff_s = 0.0
        self._records: list[dict] = []
        self._warned = False

    def _read(self) -> list[dict]:
        if not self.path:
            return []
        try:
            raw = json.loads(Path(self.path).read_text())["starts"]
            return [{"at": str(r["at"]), "clean": bool(r["clean"]),
                     **({"seen": str(r["seen"])} if r.get("seen") else {})} for r in raw][-KEEP:]
        except FileNotFoundError:
            return []
        except (OSError, ValueError, KeyError, TypeError, AttributeError):
            self._warn("the restart history cannot be read")
            return []

    def _warn(self, why: str) -> None:
        if not self._warned:
            self._warned = True
            log.warning("%s: no back-off for a crash loop", why)

    def _write(self) -> None:
        if not self.path:
            return
        tmp = None
        try:
            fd, tmp = tempfile.mkstemp(dir=os.path.dirname(self.path) or ".", prefix=".restarts-")
            with os.fdopen(fd, "w") as f:
                json.dump({"starts": self._records[-KEEP:]}, f)
            os.replace(tmp, self.path)
        except OSError:
            if tmp:  # a full disk: every start would leave one more empty file
                Path(tmp).unlink(missing_ok=True)
            self._warn("the restart history cannot be written")

    def _unclean(self, records: list[dict], now: datetime) -> int:
        n = 0
        for r in records:
            try:
                age = seconds_since(now, parse_ts(r["at"]))
            except ValueError:
                continue
            n += not r["clean"] and age <= self.window_s  # infinite when ahead of now: not counted
        return n

    def begin(self, now: datetime) -> float:
        """Read the history and return the seconds to wait before going on (0 when none)."""
        self._records = [r for r in self._read() if self._ok(r, now)]
        self.prior = self._unclean(self._records, now)
        # by the last sign of life: a node may be started again long after the power went
        self.crashed = self._unclean([{**r, "at": r["seen"]} for r in self._records if "seen" in r], now)
        self.backoff_s = backoff_s(self.prior)
        return self.backoff_s

    @staticmethod
    def _ok(r: dict, now: datetime) -> bool:
        try:
            return seconds_since(now, parse_ts(r["at"])) != float("inf")  # ahead of now: dropped
        except ValueError:
            return False

    def mark_started(self, now: datetime) -> None:
        """Record this start (unclean until `clean_stop`). Called once the wait is over, so that the time the node
        really started counts, not the time it began waiting."""
        self._records.append({"at": format_ts(now), "clean": False, "seen": format_ts(now)})
        self._write()

    def alive(self, now: datetime) -> None:
        """Called at every tick; writes only every few minutes."""
        if self._records and seconds_since(now, parse_ts(self._records[-1]["seen"])) >= ALIVE_S:
            self._records[-1]["seen"] = format_ts(now)
            self._write()

    def recent(self, now: datetime) -> int:
        """Earlier unclean starts still in the window (not this run's own), for the status report."""
        return self._unclean(self._records[:-1], now)

    def clean_stop(self) -> None:
        if self._records:
            self._records[-1]["clean"] = True
            self._write()
