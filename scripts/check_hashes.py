#!/usr/bin/env python3
"""Offline check of the supply-chain pins (ADR-0013). Reads local files only; no network.

Fails (exit 1) when:
- a requirements-<flavour>.txt entry is not `name==version` with a sha256 hash, or there is an index/URL/editable line;
- a version differs from infrastructure/docker/constraints.txt, or vision is not a superset of base;
- the Dockerfile does not install with --require-hashes and --only-binary=:all:, or does not install the pinned SQLite;
- that SQLite has no sha256 for amd64 or arm64, or is a version with the WAL-reset bug;
- the broker image in compose.secure.yml is not pinned by digest, or broker-images.txt has no image id for that digest;
- a GitHub action in .github/workflows is referenced by a tag or branch instead of `owner/name@<40 hex>` (local `./`
  actions and `docker://` references are not checked).
Usage: python scripts/check_hashes.py
"""
from __future__ import annotations

import re
import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
DOCKER = ROOT / "infrastructure" / "docker"
FLAVOURS = ("base", "vision")
ENTRY = re.compile(r"^([A-Za-z0-9][A-Za-z0-9._-]*)==([A-Za-z0-9.!+_-]+)(?:\s*;.*?)?\s*\\?$")
HASH = re.compile(r"^--hash=sha256:[0-9a-f]{64}\s*\\?$")
USES = re.compile(r"^\s*-?\s*uses:\s*(\S+)")


def norm(name: str) -> str:
    return re.sub(r"[-_.]+", "-", name).lower()


def action_errors(ref: str) -> list[str]:
    """Problems with one `uses:` value: it must be `owner/name[/path]@<40 hex>`. Local and docker:// are skipped."""
    ref = ref.strip("\"'")
    if ref.startswith(("./", "docker://")):
        return []
    if not re.fullmatch(r"[\w.-]+/[\w./-]+@[0-9a-f]{40}", ref):
        return [f"action not pinned by a 40-hex commit id: {ref}"]
    return []


def parse_requirements(path: Path, errors: list[str]) -> dict[str, tuple[str, int]]:
    """name -> (version, hash count). Joins continuation lines so a marker after the pin is handled."""
    found: dict[str, tuple[str, int]] = {}
    current: str | None = None
    for n, raw in enumerate(path.read_text().splitlines(), 1):
        line = raw.strip()
        if not line or line.startswith("#"):
            continue
        if HASH.match(line):
            if current is None:
                errors.append(f"{path.name}:{n}: hash without a requirement")
            else:
                version, count = found[current]
                found[current] = (version, count + 1)
            continue
        m = ENTRY.match(line)
        if not m:
            errors.append(f"{path.name}:{n}: not a pinned `name==version` entry: {line}")
            current = None
            continue
        current = norm(m.group(1))
        if current in found:
            errors.append(f"{path.name}:{n}: {current} listed twice")
        found[current] = (m.group(2), 0)
    for name, (_, count) in found.items():
        if count == 0:
            errors.append(f"{path.name}: {name} has no --hash")
    return found


def constraints() -> dict[str, str]:
    out = {}
    for raw in (DOCKER / "constraints.txt").read_text().splitlines():
        m = ENTRY.match(raw.split("#")[0].strip())
        if m:
            out[norm(m.group(1))] = m.group(2)
    return out


def sqlite_errors(source: str, dockerfile: str) -> list[str]:
    """Problems with the pinned SQLite: `source` is the text of fetch_sqlite.py."""
    errors = []
    m = re.search(r'^VERSION = "(\d+)\.(\d+)\.(\d+)"$', source, re.M)
    if not m or tuple(map(int, m.groups())) < (3, 51, 3):
        errors.append("fetch_sqlite.py: SQLite must be 3.51.3 or later (WAL-reset bug)")
    for arch in ("amd64", "arm64"):
        if not re.search(rf'"{arch}": \("[0-9a-f]{{40}}",\s*"[0-9a-f]{{64}}"\)', source):
            errors.append(f"fetch_sqlite.py: no pinned sha256 for {arch}")
    if "fetch_sqlite.py" not in dockerfile or "dpkg -i" not in dockerfile:
        errors.append("Dockerfile.python does not install the pinned SQLite")
    return errors


def broker_errors(compose: str, lab: str, ids: str) -> list[str]:
    """Problems with the pinned broker: `lab` is docker-compose.yml, `ids` broker-images.txt."""
    pins, lab_pins = (re.findall(r"eclipse-mosquitto:[\w.-]+@(sha256:[0-9a-f]{64})\}?$", text, re.M)
                      for text in (compose, lab))
    if len(pins) != 1:
        return ["compose.secure.yml: the broker image is not pinned once by its digest"]
    if lab_pins != pins:  # Dependabot may see only that one, because this one is the default of a variable
        return ["compose.secure.yml and docker-compose.yml pin different broker images: change both"]
    if not re.search(rf"^{pins[0]} amd64 [0-9a-f]{{64}}$", ids, re.M):
        return ["broker-images.txt: no image id of amd64 for the broker's digest in compose.secure.yml "
                "(the file says how to find it)"]
    return []


def check() -> tuple[list[str], list[str]]:
    errors: list[str] = []
    notices: list[str] = []
    pins = constraints()
    parsed = {}
    for flavour in FLAVOURS:
        path = DOCKER / f"requirements-{flavour}.txt"
        if not path.exists():
            errors.append(f"missing {path.relative_to(ROOT)}")
            continue
        parsed[flavour] = parse_requirements(path, errors)
        for name, (version, _) in parsed[flavour].items():
            if pins.get(name) != version:
                errors.append(f"{path.name}: {name}=={version} differs from constraints.txt ({pins.get(name)})")
    if len(parsed) == len(FLAVOURS):
        missing = set(parsed["base"]) - set(parsed["vision"])
        if missing:
            errors.append(f"requirements-vision.txt lacks base packages: {sorted(missing)}")
    dockerfile = (DOCKER / "Dockerfile.python").read_text()
    for flag in ("--require-hashes", "--only-binary=:all:"):
        if flag not in dockerfile:
            errors.append(f"Dockerfile.python does not use {flag}")
    errors.extend(sqlite_errors((DOCKER / "fetch_sqlite.py").read_text(), dockerfile))
    errors.extend(broker_errors((DOCKER.parents[1] / "compose.secure.yml").read_text(),
                                (DOCKER.parents[1] / "docker-compose.yml").read_text(),
                                (DOCKER / "broker-images.txt").read_text()))
    for wf in sorted((ROOT / ".github" / "workflows").glob("*.y*ml")):
        for n, line in enumerate(wf.read_text().splitlines(), 1):
            m = USES.match(line)
            if m:
                errors.extend(f"{wf.name}:{n}: {e}" for e in action_errors(m.group(1)))
    return errors, notices


def main() -> int:
    errors, notices = check()
    for line in notices:
        print("notice:", line)
    for line in errors:
        print("FAIL:", line, file=sys.stderr)
    if errors:
        return 1
    print(f"ok: {', '.join(FLAVOURS)} requirement files are fully hashed and match constraints.txt")
    return 0


if __name__ == "__main__":
    sys.exit(main())
