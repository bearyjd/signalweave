"""The versions of this node's software that the dashboard may switch between (ADR-0037). Experimental.

Only on a node that was installed with `--remote-updates`. The server names one of the versions that are already on the
node: the one a person prepared (`staged`) or the one before (`previous`). Nothing is downloaded, and no path, address
or message is reported: a version is `src-` and 12 hex digits. One with a name of a person's own, or one that could
not be asked to switch back, is not named at all.

The node only writes down what was asked (`switch.json`) and starts a second unit. That one does the switch with
`scripts/pi_install.py` and comes back by itself if the new version does not work.
"""
from __future__ import annotations

import contextlib
import fcntl
import hashlib
import json
import logging
import os
import subprocess
import tempfile
import time
from collections.abc import Callable
from pathlib import Path
from typing import Any

from signalweave_events.privacy import RELEASE

log = logging.getLogger("signalweave.edge")
HERE = "apps/edge/signalweave_edge/software.py"
GIVE_UP_S = 300.0  # the second unit begins within seconds; one that cannot begin by then never will
AGAIN_S = 60.0  # how often the second unit is started as long as the switch is not finished
UNFINISHED = ("asked", "trying", "delivered", "returning")  # as in scripts/pi_install.py, which writes the later ones
REASONS = ("not_delivered", "not_started", "interrupted", "refused")


def start_unit(node_id: str) -> bool:
    """Whether systemd takes the order to start the second unit. One that runs already goes on."""
    try:
        return subprocess.run(["systemctl", "--user", "--no-block", "start", f"signalweave-switch-{node_id}.service"],
                              capture_output=True, timeout=10).returncode == 0
    except (OSError, subprocess.SubprocessError):
        return False


def _write(path: Path, content: bytes) -> None:
    """All or nothing, and on the disk when this returns."""
    fd, tmp = tempfile.mkstemp(dir=path.parent, prefix=".switch-")
    try:
        with os.fdopen(fd, "wb") as f:
            f.write(content)
            f.flush()
            os.fsync(f.fileno())
        os.replace(tmp, path)
    except BaseException:
        Path(tmp).unlink(missing_ok=True)
        raise
    directory = os.open(path.parent, os.O_RDONLY)
    try:
        os.fsync(directory)
    finally:
        os.close(directory)


class Software:
    def __init__(self, root: str | Path, node_id: str, *, active: str | None = None,
                 start: Callable[[str], bool] = start_unit, monotonic: Callable[[], float] = time.monotonic):
        self.root, self.node_id, self._start, self.monotonic = Path(root), node_id, start, monotonic
        # the version this process is, and not where the link leads now
        self.active = active or Path(__file__).resolve().parents[3].name
        self._nudged: float | None = None
        self._asked: float | None = None  # since when the second unit has not begun

    # -- what is here --------------------------------------------------------
    def _link(self, slot: str) -> str | None:
        try:
            where, _, name = os.readlink(self.root / slot).rpartition("/")
        except OSError:
            return None
        return name if where == "releases" and RELEASE.fullmatch(name) else None

    def _reads(self, release: str) -> Any:
        return json.loads((self.root / "releases" / release / "runtime.json").read_text())["state_format"]

    def _usable(self, release: str | None) -> bool:
        """Whether that version reads the same files as this one, and can be asked to switch back."""
        with contextlib.suppress(OSError, ValueError, TypeError, KeyError):
            return (release is not None and release != self.active
                    and (self.root / "releases" / release / HERE).is_file()
                    and self._reads(release) == self._reads(self.active))
        return False

    def _journal(self) -> dict[str, Any] | None:
        try:
            said = json.loads((self.root / "switch.json").read_text())
            return said if RELEASE.fullmatch(said["to"]) and isinstance(said["state"], str) else None
        except (OSError, ValueError, TypeError, KeyError):
            return None

    def report(self) -> dict[str, Any]:
        """For `node.software`: fixed words and names of versions."""
        there = {slot: name if self._usable(name := self._link(slot)) else None for slot in ("previous", "staged")}
        named, said = RELEASE.fullmatch(self.active) is not None, self._journal()
        state = said["state"] if said else None
        reason = said.get("reason") if said and state == "went_back" else None
        return {"active": self.active if named else None, **there, "switchable": named,
                "last_switch": "trying" if state in UNFINISHED else state if state in ("done", "went_back") else "none",
                "last_to": said["to"] if said else None, "reason": reason if reason in REASONS else None}

    # -- a switch ------------------------------------------------------------
    @contextlib.contextmanager
    def _lock(self):
        """The installer's own lock: BlockingIOError while a person's command or a switch works on this node."""
        with (self.root / "install.lock").open("a") as lock:
            fcntl.flock(lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
            yield

    def ask(self, wanted: dict[str, str], seq: int) -> str | None:
        """Write down a switch for the second unit. None, or why the command is refused (as in `node.command`)."""
        try:
            with self._lock():
                said = self._journal()
                if said and said.get("seq") == seq:
                    return None  # it was begun, and the node was stopped before it had saved its answer
                if said and said["state"] in UNFINISHED:
                    return "failed"
                if (wanted["from"] != self.active or self._link("current") != self.active
                        or wanted["to"] not in (self._link("staged"), self._link("previous"))):
                    return "invalid_setting"  # late, or meant for what was here before
                if not self._usable(wanted["to"]):
                    return "unsupported"
                # the version that works judges the new one, so its installer is kept before anything changes
                works = self.root / "releases" / self.active
                installer = (works / "scripts/pi_install.py").read_bytes()
                known = json.loads((works / "runtime.json").read_text())["installer"]
                if hashlib.sha256(installer).hexdigest() != known:
                    log.warning("no switch to %s: the installer of the version that runs is damaged", wanted["to"])
                    return "failed"
                _write(self.root / "switcher.py", installer)
                _write(self.root / "switch.json", json.dumps(
                    {"from": self.active, "to": wanted["to"], "seq": seq, "state": "asked"}).encode())
        except (OSError, ValueError, TypeError, KeyError) as exc:  # also BlockingIOError
            log.warning("a switch to another version cannot begin: %s", type(exc).__name__)
            return "failed"
        self._nudged = self._asked = None
        return None

    def nudge(self) -> None:
        """Start the second unit if there is a switch to finish, and again now and then in case it was stopped."""
        said = self._journal()
        if not said or said["state"] != "asked":
            self._asked = None
        if not said or said["state"] not in UNFINISHED:
            return
        if said["state"] == "asked":
            self._asked = self.monotonic() if self._asked is None else self._asked
        if self._nudged is not None and self.monotonic() - self._nudged < AGAIN_S:
            return
        self._nudged = self.monotonic()
        self._start(self.node_id)  # systemd may be busy: one refusal says nothing yet
        if self._asked is not None and self.monotonic() - self._asked >= GIVE_UP_S:
            self._give_up()

    def _give_up(self) -> None:
        """Nobody can carry it out, and nothing has changed yet. The second unit has the lock while it checks."""
        try:
            with self._lock():
                said = self._journal()
                if said and said["state"] == "asked":
                    log.warning("no switch to %s: the unit for it does not start", said["to"])
                    _write(self.root / "switch.json",
                           json.dumps({**said, "state": "went_back", "reason": "refused"}).encode())
        except OSError as exc:  # it runs after all, or a person's command does
            log.warning("a switch to another version waits: %s", type(exc).__name__)
