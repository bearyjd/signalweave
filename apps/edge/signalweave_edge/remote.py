"""What the server may change on this node (ADR-0010): the key, and the settings it has applied.

Settings the server pushed are kept in a small file so they survive a restart. The file holds only
the last sequence number, its outcome, which adapters are switched off and the camera zones; it is
written atomically and is not trusted beyond what the same checks accept when a command arrives.
"""
from __future__ import annotations

import json
import os
import tempfile
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any

from signalweave_events.commands import MIN_KEY_LENGTH, validate_settings


@dataclass
class RemoteState:
    path: str | None = None  # None keeps it in memory only (tests, simulation)
    last_seq: int = 0
    last_result: str = "applied"
    last_reason: str | None = None
    adapters: dict[str, bool] = field(default_factory=dict)  # sensor id -> enabled
    zones: dict[str, list[dict[str, Any]]] = field(default_factory=dict)

    def __post_init__(self) -> None:
        if not self.path or not Path(self.path).exists():
            return
        try:
            data = json.loads(Path(self.path).read_text())
            # the same rules as for a command: a damaged or edited file must not widen anything
            adapters, zones = data.get("adapters", {}), data.get("zones", {})
            listed = {"adapters": {n: {"enabled": e} for n, e in adapters.items()}}
            if not adapters or validate_settings(listed) is None:
                self.adapters = dict(adapters)
            if not zones or validate_settings({"zones": zones}) is None:
                self.zones = dict(zones)
            self.last_seq = int(data.get("last_seq", 0))
            self.last_result = "rejected" if data.get("last_result") == "rejected" else "applied"
            reason = data.get("last_reason")
            self.last_reason = reason if reason in ("invalid_setting", "unsupported", "expired", "failed") else None
        except (OSError, ValueError, TypeError, AttributeError):
            self.last_seq, self.adapters, self.zones = 0, {}, {}

    def save(self) -> None:
        if not self.path:
            return
        body = json.dumps({"last_seq": self.last_seq, "last_result": self.last_result,
                           "last_reason": self.last_reason, "adapters": self.adapters, "zones": self.zones},
                          sort_keys=True)
        directory = os.path.dirname(self.path) or "."
        fd, tmp = tempfile.mkstemp(dir=directory, prefix=".remote-")
        try:
            with os.fdopen(fd, "w") as f:
                f.write(body)
                f.flush()
                os.fsync(f.fileno())
            os.chmod(tmp, 0o600)
            os.replace(tmp, self.path)
            dfd = os.open(directory, os.O_RDONLY)
            try:
                os.fsync(dfd)  # so a power cut cannot roll the replay guard back
            finally:
                os.close(dfd)
        except BaseException:
            Path(tmp).unlink(missing_ok=True)
            raise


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
