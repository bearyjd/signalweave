"""`plugin.toml`: what a plugin says about itself, and the checks that keep it from mattering more than it should.

The manifest ships with the plugin, so it is untrusted input. It names the entry point and says what the plugin
expects. It grants nothing and takes nothing away: the node's configuration alone decides what is granted, and
what the manifest lists is only checked against that. It is not a signature and proves nothing about who wrote
the code.

Errors are fixed messages that never quote the file.
"""
from __future__ import annotations

import os
import re
import stat
import tomllib
from dataclasses import dataclass

from signalweave_events.privacy import EVENT_TYPES, LABEL, VERSION

from .adapter import SDK_API_VERSION

MAX_BYTES = 16 * 1024
MAX_ITEMS = 32
MAX_PATH = 255
ENTRY = re.compile(r"[A-Za-z_][\w.]{0,127}:[A-Za-z_]\w{0,63}", re.ASCII)

_REQUIRED = ("name", "version", "sdk", "entry", "event_types", "requires_hardware", "synthetic")
_OPTIONAL = ("devices", "read_paths")


class ManifestError(ValueError):
    pass


@dataclass(frozen=True)
class Manifest:
    name: str
    version: str
    sdk: str
    entry: str
    event_types: tuple[str, ...]
    requires_hardware: bool
    synthetic: bool
    devices: tuple[str, ...] = ()
    read_paths: tuple[str, ...] = ()


def _bad(why: str) -> ManifestError:
    return ManifestError(f"plugin manifest: {why}")


def _read(path: str) -> bytes:
    try:
        fd = os.open(path, os.O_RDONLY | os.O_NONBLOCK | os.O_CLOEXEC)  # a FIFO must not hang the node
    except (OSError, ValueError):
        raise _bad("cannot be read") from None
    try:
        if not stat.S_ISREG(os.fstat(fd).st_mode):
            raise _bad("is not a regular file")
        data = b""
        while len(data) <= MAX_BYTES and (chunk := os.read(fd, MAX_BYTES + 1 - len(data))):
            data += chunk
    except OSError:
        raise _bad("cannot be read") from None
    finally:
        os.close(fd)
    if len(data) > MAX_BYTES:
        raise _bad("is too large")
    return data


def _text(value, shape: re.Pattern, key: str) -> str:
    if not isinstance(value, str) or not shape.fullmatch(value):
        raise _bad(f"{key} has the wrong shape")
    return value


def _list(value, key: str) -> list[str]:
    if not isinstance(value, list) or len(value) > MAX_ITEMS or not all(isinstance(v, str) for v in value):
        raise _bad(f"{key} must be a short list of strings")
    return value


def _paths(value, key: str, under: str | None = None) -> tuple[str, ...]:
    out = []
    for p in _list(value, key):
        norm = os.path.normpath(p)
        if len(p) > MAX_PATH or "\x00" in p or not os.path.isabs(p) or norm in ("/", "//") \
                or (under and not norm.startswith(under + "/")):
            raise _bad(f"{key} has a path that is not allowed")
        out.append(norm)
    return tuple(out)


def load(path: str) -> Manifest:
    """Read and validate a manifest. Raises ManifestError."""
    try:
        doc = tomllib.loads(_read(path).decode("utf-8"))
    except ManifestError:
        raise
    except (ValueError, RecursionError):
        raise _bad("is not valid TOML") from None
    if set(doc) - {*_REQUIRED, *_OPTIONAL}:
        raise _bad("has an unknown key")
    if any(k not in doc for k in _REQUIRED):
        raise _bad("is missing a key")
    types = _list(doc["event_types"], "event_types")
    if not types:
        raise _bad("event_types is empty")
    if any(t not in EVENT_TYPES for t in types):
        raise _bad("has an event type that is not registered")
    for key in ("requires_hardware", "synthetic"):
        if not isinstance(doc[key], bool):
            raise _bad(f"{key} must be true or false")
    if doc["sdk"] != SDK_API_VERSION:
        raise _bad("is for an SDK version this node does not support")
    return Manifest(
        name=_text(doc["name"], LABEL, "name"), version=_text(doc["version"], VERSION, "version"),
        sdk=doc["sdk"], entry=_text(doc["entry"], ENTRY, "entry"), event_types=tuple(types),
        requires_hardware=doc["requires_hardware"], synthetic=doc["synthetic"],
        devices=_paths(doc.get("devices", []), "devices", under="/dev"),
        read_paths=_paths(doc.get("read_paths", []), "read_paths"))


def check_grants(m: Manifest, read_paths: list[str], devices: list[str]) -> None:
    """Refuse a plugin that needs more than the node's configuration gives it. Both lists are already
    normalised. Nothing here ever adds to them."""
    if any(d not in devices for d in m.devices):
        raise _bad("needs a device the configuration does not grant")
    if any(not any(need == have or need.startswith(have + "/") for have in read_paths) for need in m.read_paths):
        raise _bad("needs a path the configuration does not grant")
