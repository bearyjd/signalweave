"""What the server may change on this node (ADR-0010): the key, and the settings it has applied.

Settings the server pushed are kept in a small file so they survive a restart. The file holds only
the last sequence number, its outcome, which adapters are switched off, the zones and lines of cameras and which
prepared settings were chosen, by name (ADR-0031); it is written atomically and is not trusted beyond what the same
checks accept when a command arrives. A version from before ADR-0031 ignores the choices and starts what is installed.
"""
from __future__ import annotations

import contextlib
import json
import logging
import os
import re
import tempfile
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any

from signalweave_events.commands import INSTALLED, MIN_KEY_LENGTH, validate_settings

log = logging.getLogger("signalweave.edge")
KEEP_DONE = 200  # numbers of commands that were carried out
CHOICE_STATES = ("trying", "kept", "fallback")
DIGEST = re.compile(r"[0-9a-f]{64}")


def _choices(saved: Any) -> dict[str, dict[str, Any]]:
    """The saved choices that are well-formed: a damaged or edited file must not choose anything else."""
    return {s: {"name": c["name"], "digest": c["digest"], "state": c["state"],
                "runs": c["runs"] if type(c.get("runs")) is int and c["runs"] > 0 else 0,
                "instead_of_real": instead if type(instead := c.get("instead_of_real")) is bool else None}
            for s, c in (saved.items() if isinstance(saved, dict) else ())
            if isinstance(c, dict) and validate_settings({"options": {s: c.get("name")}}) is None
            and isinstance(c.get("digest"), str) and DIGEST.fullmatch(c["digest"])
            and c.get("state") in CHOICE_STATES}


def _number(saved: Any) -> int | None:
    return saved if type(saved) is int and 0 <= saved < 2**63 else None


def _of_options(saved: Any, what: str) -> dict[str, dict[str, dict[str, Any]]]:
    """The saved zones or lines (`what`) of each option."""
    out: dict[str, dict[str, dict[str, Any]]] = {}
    for sensor, by_name in (saved.items() if isinstance(saved, dict) else ()):
        for name, kept in (by_name.items() if isinstance(by_name, dict) else ()):
            if (isinstance(kept, dict) and isinstance(kept.get("digest"), str) and DIGEST.fullmatch(kept["digest"])
                    and validate_settings({"options": {sensor: name}}) is None
                    and validate_settings({what: {sensor: kept.get(what)}}) is None):
                out.setdefault(sensor, {})[name] = {"digest": kept["digest"], what: kept[what]}
    return out


def _is_there(path: str) -> bool:
    """False only if there is no such file: in a directory that cannot be entered there may be one."""
    try:
        os.lstat(path)
    except FileNotFoundError:
        return False
    except OSError:
        pass
    return True


@dataclass
class RemoteState:
    path: str | None = None  # None keeps it in memory only (tests, simulation)
    last_seq: int = 0
    last_result: str = "applied"
    last_reason: str | None = None
    adapters: dict[str, bool] = field(default_factory=dict)  # sensor id -> enabled
    zones: dict[str, list[dict[str, Any]]] = field(default_factory=dict)  # of what is installed, never of an option
    # sensor id -> {"name", "digest" of the settings it was chosen with, "state", "runs": how many runs of the node have
    # begun with it on trial and not ended cleanly, this one included, "instead_of_real": it is not real and what is
    # installed is (None: an older version did not say)}; none: what is installed
    options: dict[str, dict[str, Any]] = field(default_factory=dict)
    # sensor id -> option -> {"digest", "zones"}: another camera has another view, so its zones are its own
    option_zones: dict[str, dict[str, dict[str, Any]]] = field(default_factory=dict)
    # the same for the lines (ADR-0038). An empty list was sent too: it takes away those of edge.toml
    lines: dict[str, list[dict[str, Any]]] = field(default_factory=dict)
    option_lines: dict[str, dict[str, dict[str, Any]]] = field(default_factory=dict)
    # the commands that were carried out, by number, complete from `known_from` on (None: not kept). Core may send one
    # again under a new number (`was`)
    done: list[int] = field(default_factory=list)
    known_from: int | None = None
    # real sensors that are off because the state could not be read, and that nobody has switched since
    left_off: list[str] = field(default_factory=list)
    unreadable: bool = False  # there is a file, and what it said is not known
    _move_aside: bool = field(default=False, repr=False)  # that file has no second name yet

    def __post_init__(self) -> None:
        if not self.path:
            return
        if not _is_there(self.path):  # a link that leads nowhere is not "nothing was set"
            # `save` was cut off between its two renames, or a person deleted the new file and not this one
            self.unreadable = _is_there(self._kept)
            if self.unreadable:
                log.warning("the remote settings are gone, and those before could not be read: what was switched off "
                            "is not known")
            return
        try:
            data = json.loads(Path(self.path).read_text())
            done = data.get("done", [])
            # the rules of a command for each entry, but not its limit on their number: these are of many commands
            self.adapters = {s: on for s, on in data.get("adapters", {}).items()
                             if validate_settings({"adapters": {s: {"enabled": on}}}) is None}
            self.zones = {s: z for s, z in data.get("zones", {}).items()
                          if validate_settings({"zones": {s: z}}) is None}
            self.lines = {s: x for s, x in data.get("lines", {}).items()
                          if validate_settings({"lines": {s: x}}) is None}
            self.options = _choices(data.get("options"))
            self.option_zones = _of_options(data.get("option_zones"), "zones")
            self.option_lines = _of_options(data.get("option_lines"), "lines")
            left = data.get("left_off")
            self.left_off = [s for s in left if isinstance(s, str) and self.adapters.get(s) is False] if isinstance(
                left, list) else []
            self.last_seq = _number(data.get("last_seq")) or 0
            self.last_result = "rejected" if data.get("last_result") == "rejected" else "applied"
            reason = data.get("last_reason")
            self.last_reason = reason if reason in ("invalid_setting", "unsupported", "expired", "failed") else None
            self.done = [n for n in done if _number(n)][-KEEP_DONE:] if isinstance(done, list) else []
            self.known_from = _number(data.get("known_from")) if isinstance(done, list) else None
        except (OSError, ValueError, TypeError, AttributeError, RecursionError) as exc:
            log.warning("the remote settings cannot be read (%s): what was switched off is not known",
                        type(exc).__name__)
            self.last_seq, self.adapters, self.zones, self.options, self.option_zones = 0, {}, {}, {}, {}
            self.lines, self.option_lines = {}, {}
            self.left_off = []
            self.unreadable = True
            self._put_aside()

    def _put_aside(self) -> None:
        """Keep what could not be read under a second name: perhaps only its owner is wrong, and the next `save` puts a
        new file in its place. It stays where it is until then: with no file at all nothing would seem to be lost."""
        new = f"{self._kept}.new"
        try:
            Path(new).unlink(missing_ok=True)
            os.link(self.path, new)
            os.replace(new, self._kept)
        except OSError:  # as for a file of somebody else: `save` can still rename it
            self._move_aside = True
            with contextlib.suppress(OSError):
                Path(new).unlink(missing_ok=True)

    @property
    def _kept(self) -> str:
        return f"{self.path}.unreadable"

    def remember_from(self, clock: int) -> None:
        """Begin to keep the numbers. Of what came before, only the last answer is known."""
        if self.known_from is None:
            self.known_from = self.last_seq or clock
            self.done = [self.last_seq] if self.last_seq and self.last_result == "applied" else []

    def answered(self, seq: int, result: str, reason: str | None) -> None:
        self.last_seq, self.last_result, self.last_reason = seq, result, reason
        if self.known_from is not None and result == "applied" and seq not in self.done:
            self.done = [*self.done, seq]
            if len(self.done) > KEEP_DONE:
                self.known_from, self.done = self.done[-KEEP_DONE], self.done[-KEEP_DONE:]

    def running(self, sensor: str) -> str:
        """The name of the choice that is in use. One that made the node crash (`fallback`) is not."""
        choice = self.options.get(sensor)
        return choice["name"] if choice and choice["state"] != "fallback" else INSTALLED

    def zones_of(self, sensor: str) -> list[dict[str, Any]] | None:
        """The zones that were sent for the choice in use."""
        name = self.running(sensor)
        if name == INSTALLED:
            return self.zones.get(sensor)
        return self.option_zones.get(sensor, {}).get(name, {}).get("zones")

    def set_zones(self, sensor: str, zones: list[dict[str, Any]]) -> None:
        name = self.running(sensor)
        if name == INSTALLED:
            self.zones[sensor] = zones
        else:
            self.option_zones.setdefault(sensor, {})[name] = {"digest": self.options[sensor]["digest"], "zones": zones}

    def lines_of(self, sensor: str) -> list[dict[str, Any]] | None:
        name = self.running(sensor)
        if name == INSTALLED:
            return self.lines.get(sensor)
        return self.option_lines.get(sensor, {}).get(name, {}).get("lines")

    def set_lines(self, sensor: str, lines: list[dict[str, Any]]) -> None:
        name = self.running(sensor)
        if name == INSTALLED:
            self.lines[sensor] = lines
        else:
            self.option_lines.setdefault(sensor, {})[name] = {"digest": self.options[sensor]["digest"], "lines": lines}

    def save(self) -> None:
        if not self.path:
            return
        body = json.dumps({"last_seq": self.last_seq, "last_result": self.last_result,
                           "last_reason": self.last_reason, "adapters": self.adapters, "zones": self.zones,
                           # only with a choice: a node without options writes the file it always wrote
                           **({"options": self.options} if self.options else {}),
                           **({"option_zones": self.option_zones} if self.option_zones else {}),
                           **({"lines": self.lines} if self.lines else {}),
                           **({"option_lines": self.option_lines} if self.option_lines else {}),
                           **({"left_off": self.left_off} if self.left_off else {}),
                           **({} if self.known_from is None else {"done": self.done,
                                                                  "known_from": self.known_from})}, sort_keys=True)
        directory = os.path.dirname(self.path) or "."
        fd, tmp = tempfile.mkstemp(dir=directory, prefix=".remote-")
        try:
            with os.fdopen(fd, "w") as f:
                f.write(body)
                f.flush()
                os.fsync(f.fileno())
            os.chmod(tmp, 0o600)
            if self._move_aside:
                try:
                    os.replace(self.path, self._kept)
                except OSError as exc:
                    log.warning("the file that cannot be read is not kept: %s", type(exc).__name__)
                self._move_aside = False
            os.replace(tmp, self.path)
        except BaseException:
            Path(tmp).unlink(missing_ok=True)
            raise
        try:
            dfd = os.open(directory, os.O_RDONLY)
            try:
                os.fsync(dfd)  # so a power cut cannot roll the replay guard back
            finally:
                os.close(dfd)
        except OSError as exc:  # the new file is in place and the next start reads it: it is saved, not refused
            log.warning("remote settings are saved, but a power cut may undo that: %s", type(exc).__name__)


@dataclass
class RemoteControl:
    key: bytes
    state: RemoteState = field(default_factory=RemoteState)

    def __post_init__(self) -> None:
        if len(self.key) < MIN_KEY_LENGTH:
            raise ValueError("command key too short")


def load_key(path: str | None) -> bytes | None:
    """The node's command key, or None: without one this node accepts no commands at all."""
    if not path:
        return None
    try:
        key = Path(path).read_text().strip().encode()
    except OSError:
        return None
    return key if len(key) >= MIN_KEY_LENGTH else None
