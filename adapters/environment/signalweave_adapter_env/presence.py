"""Presence of ENROLLED household devices on the local network.

Reads the kernel neighbour table and compares each address with the keyed hashes of enrolled
devices. Every other address is discarded at once: none is stored, logged or emitted. Events carry the label chosen at
enrollment and, only if `report_unrecognized` is set, how many other devices there were.

A cached ("stale") entry does not prove a device is still there, so presence needs a recent
confirmation. For enrolled devices only, a stale entry is nudged with an empty UDP datagram to the
discard port, which makes the kernel check it. Phones that sleep deeply can still read as away.
Real-network behaviour is untested.

Enroll (consent of the device owner is required and recorded):
    python -m signalweave_adapter_env.presence enroll --ref kitchen-tablet --consent "name, date"
The address is read from stdin so it does not land in shell history.

Equipment of your own that is always there (the router, a printer, the server) is enrolled with `--own-equipment`: it is
recognised and never reported. With `report_unrecognized = true` the sensor also says whether anything that is not
enrolled was on the network, and how many at once (ADR-0048). No address or other mark of such a device is kept or sent.

config: enrollments (path), period_s, away_after_s, report_unrecognized, command (default `ip -s neigh show`),
table (read this file instead of running the command).
"""
from __future__ import annotations

import argparse
import getpass
import hashlib
import hmac
import json
import os
import re
import secrets
import socket
import subprocess
import sys
from datetime import datetime, timezone
from pathlib import Path

from signalweave_events import make_event
from signalweave_events.privacy import IDENTIFIER_RE
from signalweave_sdk import Capabilities, SensorAdapter, not_after, seconds_since

MAC_RE = re.compile(r"^(?:[0-9a-f]{2}:){5}[0-9a-f]{2}$")
REF_RE = re.compile(r"^[a-z][a-z0-9_-]{1,31}$")
# 192.168.1.9 dev eth0 lladdr aa:.. ref 1 used 3/6/2probes 1 REACHABLE   (used/confirmed/updated)
NEIGH_RE = re.compile(r"^(?P<ip>\S+) .*?lladdr (?P<mac>\S+).*?used \d+/(?P<confirmed>\d+)/\d+.*?(?P<state>[A-Z]+)\s*$")
COMMAND = ("ip", "-s", "neigh", "show")


def _normalise(mac: str) -> str:
    mac = mac.strip().lower().replace("-", ":")
    if not MAC_RE.match(mac):
        raise ValueError("not a hardware address")
    return mac


class Enrollments:
    """JSON file {key, devices: {ref: {digest, consent, at}}, withdrawn: {ref: time}}, mode 0600."""

    def __init__(self, path: str):
        self.path = Path(path)
        data = json.loads(self.path.read_text()) if self.path.exists() else {}
        self.key = data.get("key") or secrets.token_hex(32)
        self.devices: dict[str, dict] = data.get("devices", {})
        self.withdrawn: dict[str, str] = data.get("withdrawn", {})  # ref -> time, so core can be told

    def digest(self, mac: str) -> str:
        return hmac.new(bytes.fromhex(self.key), _normalise(mac).encode(), hashlib.sha256).hexdigest()

    def add(self, ref: str, mac: str, consent: str, *, own_equipment: bool = False) -> None:
        if not REF_RE.match(ref) or IDENTIFIER_RE.search(ref):
            raise ValueError("ref must be a short lower-case label, not an identifier")
        if not consent.strip():
            raise ValueError("record who consented and when")
        if own_equipment and ref in self.devices and not self.devices[ref].get("own_equipment"):
            raise ValueError("this ref is a person's device: withdraw it first, or use another ref")
        self.devices[ref] = {"digest": self.digest(mac), "consent": consent.strip(),
                             "at": datetime.now(timezone.utc).date().isoformat(),
                             **({"own_equipment": True} if own_equipment else {})}
        # an earlier withdrawal stays listed: core may not have heard of it yet
        self.save()

    def remove(self, ref: str) -> bool:
        found = self.devices.pop(ref, None) is not None
        if found:
            self.withdrawn[ref] = datetime.now(timezone.utc).isoformat()
        self.save()
        return found

    def save(self) -> None:
        tmp = self.path.with_suffix(".tmp")
        fd = os.open(tmp, os.O_WRONLY | os.O_CREAT | os.O_TRUNC, 0o600)
        with os.fdopen(fd, "w") as f:
            json.dump({"key": self.key, "devices": self.devices, "withdrawn": self.withdrawn}, f)
        os.replace(tmp, self.path)


def neighbours(table_text: str):
    """(ip, mac, state, seconds since last confirmed) from `ip -s neigh show` output."""
    for line in table_text.splitlines():
        if (m := NEIGH_RE.match(line)) and MAC_RE.match(m["mac"].lower()):
            yield m["ip"], m["mac"].lower(), m["state"], int(m["confirmed"])


def nudge(ip: str) -> None:
    """Ask the kernel to re-check one neighbour by sending it an empty datagram."""
    family = socket.AF_INET6 if ":" in ip else socket.AF_INET
    try:
        with socket.socket(family, socket.SOCK_DGRAM) as s:
            s.setblocking(False)
            s.sendto(b"", (ip, 9))
    except OSError:
        pass


class PresenceAdapter(SensorAdapter):
    adapter_name = "presence"

    def __init__(self, *a, nudge=nudge, **kw):
        super().__init__(*a, **kw)
        self._nudge = nudge
        self._seen: dict[str, datetime] = {}
        self._state: dict[str, bool] = {}  # what core was last told
        self._announced: set[tuple[str, str]] = set()
        self._unknown_at: datetime | None = None  # when something not enrolled was last there; never what
        self._unknown_said: tuple[int, datetime] | None = None
        self._started: datetime | None = None
        self._last: datetime | None = None

    def capabilities(self) -> Capabilities:
        unknown = ("presence.unrecognized",) if self.config.get("report_unrecognized") is True else ()
        return Capabilities(("presence.enrolled_device", *unknown), timestamp_precision_ms=60_000.0,
                            notes="enrolled devices; of others only how many, if set")

    def _table(self) -> str:
        if path := self.config.get("table"):
            return Path(path).read_text()
        return subprocess.run(list(self.config.get("command", COMMAND)), capture_output=True, text=True,
                              check=True, timeout=5).stdout

    def poll(self, now: datetime):
        period = float(self.config.get("period_s", 30))
        if seconds_since(now, self._last) < period:
            return []
        enrolled = Enrollments(self.config["enrollments"])  # re-read: withdrawal applies at once
        by_digest = {v["digest"]: ref for ref, v in enrolled.devices.items()}
        table = self._table()  # raises before _last is set: an unreadable table is retried and counted
        self._last = now
        self._started = not_after(self._started, now) or now
        self._seen = {ref: not_after(t, now) for ref, t in self._seen.items()}  # clock stepped back
        away_after = float(self.config.get("away_after_s", 600))
        strangers: set[str] = set()  # of this reading only: one device may stand in the table with two addresses
        for ip, mac, state, confirmed in neighbours(table):
            fresh = state == "REACHABLE" or confirmed <= 2 * period
            if not (ref := by_digest.get(enrolled.digest(mac))):
                if fresh:
                    strangers.add(mac)  # it is not nudged, and only how many there were is remembered
                continue
            if fresh:
                self._seen[ref] = now
            else:
                self._nudge(ip)
        events = []

        def event(metadata, when=now, **kw):
            return make_event(
                sensor_id=self.sensor_id, node_id=self.node_id, event_type="presence.enrolled_device",
                when=when, adapter=self.adapter_name, privacy_class="sensitive", retention_category="short",
                timestamp_uncertainty_ms=60_000.0, metadata=metadata, **kw)

        for ref, at in enrolled.withdrawn.items():
            if (ref, at) not in self._announced:  # core erases this person's earlier presence history
                self._announced.add((ref, at))
                self._seen.pop(ref, None)
                self._state.pop(ref, None)
                digest = hashlib.sha256(f"{self.sensor_id}:{ref}:{at}".encode()).hexdigest()[:32]
                # dated when consent ended, so history from a later re-enrollment survives
                events.append(event({"enrollment_ref": ref, "present": False, "withdrawn": True},
                                    when=min(datetime.fromisoformat(at), now), event_id=digest))
        for ref in sorted(enrolled.devices):
            if enrolled.devices[ref].get("own_equipment"):
                continue
            seen = self._seen.get(ref)
            if seen and seconds_since(now, seen) <= away_after:
                present = True
            elif seconds_since(now, seen or self._started) > away_after:
                present = False  # also corrects a "home" left over from before a restart
            else:
                continue  # just started: not enough evidence either way
            if self._state.get(ref) != present:
                self._state[ref] = present
                events.append(event({"enrollment_ref": ref, "present": present}))
        if self.config.get("report_unrecognized") is True:
            n, said = len(strangers), self._unknown_said
            self._unknown_at = now if n else not_after(self._unknown_at, now)
            # A number is sent only from a reading that found them, so that no time and no position is recorded from
            # memory. "none" waits `away_after_s` after the last one, and is said only while something enrolled is
            # seen: a table that shows nothing at all may just as well not be working.
            quiet = (seconds_since(now, self._started) > away_after
                     and (self._unknown_at is None or seconds_since(now, self._unknown_at) > away_after)
                     and any(seconds_since(now, seen) <= away_after for seen in self._seen.values()))
            # a rise and a change to "none" at once; a number that only went down waits for the next repeat
            due = (said is None or n > said[0] or (n == 0 and said[0] > 0)
                   or not 0 <= (now - said[1]).total_seconds() < 300)
            if (n or quiet) and due:
                self._unknown_said = (n, now)
                events.append(make_event(
                    sensor_id=self.sensor_id, node_id=self.node_id, event_type="presence.unrecognized", when=now,
                    adapter=self.adapter_name, privacy_class="sensitive", retention_category="standard",
                    timestamp_uncertainty_ms=60_000.0, metadata={"present": n > 0, "count": n}))
        self.health.events_emitted += len(events)
        return events


def main() -> None:
    ap = argparse.ArgumentParser(description="Manage enrolled presence devices")
    ap.add_argument("action", choices=["enroll", "withdraw", "list"])
    ap.add_argument("--ref")
    ap.add_argument("--consent", default="")
    ap.add_argument("--own-equipment", action="store_true",
                    help="a router, printer or server of your own: recognised, never reported")
    ap.add_argument("--file", default=os.environ.get("SW_ENROLLMENTS", "/data/enrollments.json"))
    a = ap.parse_args()
    store = Enrollments(a.file)
    if a.action == "list":
        for ref, v in store.devices.items():
            own = "\town equipment" if v.get("own_equipment") else ""
            print(f"{ref}\tconsent: {v['consent']}\tenrolled {v['at']}{own}")
        return
    if not a.ref:
        sys.exit("--ref is required")
    if a.action == "withdraw":
        print("removed" if store.remove(a.ref) else "no such enrollment")
        return
    mac = getpass.getpass("Device address: ") if sys.stdin.isatty() else sys.stdin.readline()
    try:
        store.add(a.ref, mac, a.consent, own_equipment=a.own_equipment)
    except ValueError as exc:
        sys.exit(str(exc))


if __name__ == "__main__":
    main()
