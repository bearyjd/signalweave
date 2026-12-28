"""The handover bundle: what was recorded in one period, in one file that can be given to somebody else (ADR-0050).

A zip with the events (JSON lines and CSV), the times nobody was watching, the audit records of the period, a README
in plain words, an empty incident log and a SHA-256 manifest. The command line can add your own files (notes,
photographs); they are copied byte for byte and never parsed.

    python -m signalweave_api.handover --core-db /data/core.db --since 2026-03-01 --until 2026-03-07 --out bundle.zip
"""
from __future__ import annotations

import argparse
import hashlib
import json
import os
import shutil
import stat
import sys
import zipfile
from datetime import date, datetime, timedelta, timezone, tzinfo
from pathlib import Path
from typing import Callable, Iterator, Sequence
from zoneinfo import ZoneInfo, ZoneInfoNotFoundError

from signalweave_analytics.spans import local_midnight
from signalweave_core import CoreService, history
from signalweave_core.workfiles import WorkFolder
from signalweave_events import format_ts, parse_ts

from .exporting import as_csv, coverage_rows

MIN_FREE = 256 * 1_000_000  # left on the disk of the database, so that core can go on storing
# Audit records that say what became of the data and of the sensors. Sign-ins, accounts, tokens and alert receivers
# are not about that, and hold names and addresses of people.
AUDITED = ("data.", "retention.", "privacy.", "presence.withdrawn", "consent.", "restore.", "sensor.setup",
           "camera.removed", "node.command", "node.conflict", "node.forgotten", "node.restored", "node.returned",
           "audit.pruned")
PERSONAL = ("by", "from", "host", "receiver")

README = """\
SignalWeave handover bundle

Period: {since} up to (not including) {until} (UTC). Times in the files are UTC; the column time_local
of the CSV files is in {timezone}. Made {made} (UTC) by: {by}.

Events: {events}, of which {simulated} are simulated (test data, not observations).
Audit records of the period: {audit}.
Files added by the person who made the bundle: {attached}.

FILES
  events.csv          the events, one per row, for a spreadsheet
  events.jsonl        the same events, one JSON record per line, complete
  coverage.csv        when nobody was watching, and why; read this before drawing any conclusion
  audit-records.jsonl what became of the data and the sensors in the period: deletions, retention, exports and
                      changes of the setup. No sign-ins, account names or network addresses.
  incident-log.txt    an empty form for what you saw yourself
  attachments/        files added by hand, unchanged; SignalWeave did not read or check them
  MANIFEST.sha256     a checksum of each file above

WHAT THE DATA SHOWS
  Counts and measurements from the sensors at this installation: for example that a camera counted a vehicle in a
  zone at a time, that radio power in a band rose, that a device the owner had registered was or was not seen.

WHAT IT DOES NOT SHOW
  It does not say who was there. The recorded data holds no licence plate, face, phone, Bluetooth or network
  identifier of anyone, so it cannot show that the same person or vehicle came back. Files in attachments/ are
  whatever was added, and may hold anything.
  A time without events does not mean that nothing happened: see coverage.csv. Events that the retention setting or
  a deletion removed before the bundle was made are not in it.
  Radio measurements are experimental and not calibrated.
{notes}
BEFORE YOU GIVE IT AWAY
  The events can show where the installation was (GPS positions, if a node was set to send them), when somebody was
  at home, and the labels given to registered devices and camera zones.
CHECKING THE FILES
  In the unpacked folder:  sha256sum -c MANIFEST.sha256
  The checksums show that a file was not changed after the bundle was made. They do not show that what it says is
  true, or who made it. The SHA-256 of MANIFEST.sha256 is in the audit record of this installation.
"""

INCIDENT_LOG = """\
Incident log. One block for each thing you saw or heard yourself. Write it as soon as you can.

Date:
Time (and time zone):
Place:
What happened:
Who else saw it (witnesses):
Vehicle or person, as you saw it:
Photographs or notes (file names):
Reported to (who, when, reference number):
Written down on:

---
"""


class HandoverError(ValueError):
    pass


def _attachments(paths: Sequence[Path]) -> list[tuple[str, Path]]:
    """(name in the bundle, file). Only the file name is kept, so that a bundle does not tell your folders."""
    out: dict[str, Path] = {}
    for path in paths:
        name = path.name
        if not name or "\\" in name or not name.isprintable():
            raise HandoverError(f"cannot attach a file with this name: {name!r}")
        if name in out:
            raise HandoverError(f"two attached files are called {name}; rename one")
        try:
            regular = stat.S_ISREG(path.stat().st_mode)
        except OSError as exc:
            raise HandoverError(f"cannot attach {name}: {exc.strerror}") from None
        if not regular:
            raise HandoverError(f"cannot attach {name}: not an ordinary file")
        out[name] = path
    return list(out.items())


def _room(folder: Path) -> None:
    if shutil.disk_usage(folder).free < MIN_FREE:
        raise HandoverError("not enough free disk to build the bundle; choose a shorter period")


def build(c: CoreService, folder: Path, since: str, until: str, *, tz: tzinfo, now: datetime, by: str,
          attach: Sequence[Path] = (), still_allowed: Callable[[], None] = lambda: None) -> tuple[Path, dict]:
    """(the zip in `folder`, what to write in the audit log). `still_allowed` is called between batches and raises
    to stop. Raises `history.EventsDeleted` if events were deleted while they were read."""
    extra = _attachments(attach)
    if shutil.disk_usage(folder).free < MIN_FREE + 2 * sum(path.stat().st_size for _, path in extra):
        raise HandoverError("not enough free disk for the attached files")
    files = folder / "files"
    files.mkdir()
    sel = history.Selection(since, until)
    watched: dict = {}
    count = {"events": 0, "simulated": 0}

    def beside() -> None:
        watched.update(history.watched(c, sel, now).as_json(limit=None))

    def batches() -> Iterator[list[dict]]:
        with (files / "events.jsonl").open("w", encoding="utf-8") as lines:
            for events in history.batches(c, sel, beside=beside):
                still_allowed()
                _room(folder)
                count["events"] += len(events)
                count["simulated"] += sum(bool(e["provenance"]["synthetic"]) for e in events)
                lines.writelines(json.dumps(e, separators=(",", ":")) + "\n" for e in events)
                yield events

    with (files / "events.csv").open("w", encoding="utf-8", newline="") as out:
        out.writelines(as_csv(batches(), tz))
    rows = coverage_rows(watched, {"source": "all"}, tz)
    with (files / "coverage.csv").open("w", encoding="utf-8", newline="") as out:
        out.writelines(as_csv([rows], tz))

    start, end = parse_ts(since), parse_ts(until)
    records = [(at, kind, {k: v for k, v in detail.items() if k not in PERSONAL})
               for at, kind, detail in c.audit_log() if start <= parse_ts(at) < end and kind.startswith(AUDITED)]
    with (files / "audit-records.jsonl").open("w", encoding="utf-8") as out:
        out.writelines(json.dumps({"at": at, "kind": kind, "detail": detail}, separators=(",", ":")) + "\n"
                       for at, kind, detail in records)
    (files / "incident-log.txt").write_text(INCIDENT_LOG, encoding="utf-8")

    notes = []
    pruned = c.audit_from()
    if pruned and pruned > start:
        notes.append(f"  Audit records older than {format_ts(pruned)} were already removed by the retention setting.")
    if end > now:
        notes.append("  The period had not ended when the bundle was made.")
    (files / "README.txt").write_text(README.format(
        since=since, until=until, timezone=str(tz), made=format_ts(now), by=by, events=count["events"],
        simulated=count["simulated"], audit=len(records), attached=len(extra),
        notes="".join(n + "\n" for n in notes)), encoding="utf-8")

    members = [(p.name, p) for p in sorted(files.iterdir())] + [(f"attachments/{n}", p) for n, p in extra]
    bundle, manifest = folder / "handover.zip", []
    with zipfile.ZipFile(bundle, "w", zipfile.ZIP_DEFLATED) as zf:
        for name, path in members:
            still_allowed()
            _room(folder)
            digest = hashlib.sha256()
            # the checksum is of the bytes that went in, also if the file changes while it is copied
            with path.open("rb") as src, zf.open(name, "w", force_zip64=True) as dst:
                while block := src.read(1 << 20):
                    digest.update(block)
                    dst.write(block)
            manifest.append(f"{digest.hexdigest()}  {name}\n")
        body = "".join(manifest).encode()
        zf.writestr("MANIFEST.sha256", body)
    shutil.rmtree(files)
    return bundle, {"by": by, "since": since, "until": until, "events": count["events"], "attached": len(extra),
                    "manifest_sha256": hashlib.sha256(body).hexdigest()}


def _instant(value: str, tz: tzinfo, *, until: bool) -> str:
    """A date means that whole day in `tz`, so `--until` with a date takes the day in."""
    try:
        if len(value) == 10:
            day = date.fromisoformat(value) + timedelta(days=1 if until else 0)
            return format_ts(local_midnight(day, tz, until=until))
        return format_ts(parse_ts(value))
    except (ValueError, OverflowError):
        raise HandoverError(f"not a date (2026-03-01) or a time (2026-03-01T12:00:00Z): {value}") from None


def main(argv: list[str] | None = None) -> int:
    ap = argparse.ArgumentParser(prog="python -m signalweave_api.handover",
                                 description="Make a handover bundle of what was recorded in a period.")
    ap.add_argument("--core-db", default=os.environ.get("SW_DB_PATH", "/data/core.db"))
    ap.add_argument("--since", required=True, help="first day (2026-03-01) or time (2026-03-01T12:00:00Z)")
    ap.add_argument("--until", required=True, help="last day, which is included, or the time to stop before")
    ap.add_argument("--tz", default=os.environ.get("SW_TIMEZONE", "UTC"), help="time zone of the days")
    ap.add_argument("--attach", action="append", type=Path, default=[], metavar="FILE",
                    help="a file of your own to put in unchanged; may be given more than once")
    ap.add_argument("--out", required=True, type=Path, help="the zip file to write; it must not exist")
    args = ap.parse_args(argv)
    try:
        try:
            tz = ZoneInfo(args.tz)
        except (ZoneInfoNotFoundError, ValueError):
            raise HandoverError(f"unknown time zone: {args.tz}") from None
        since, until = _instant(args.since, tz, until=False), _instant(args.until, tz, until=True)
        if parse_ts(since) >= parse_ts(until):
            raise HandoverError("--until must be after --since")
        if "://" not in args.core_db and not os.path.isfile(args.core_db):
            raise HandoverError(f"no database at {args.core_db}")  # opening would make an empty one
        if args.out.exists() or args.out.is_symlink():
            raise HandoverError(f"{args.out} exists already")
        # made first, so that a place that cannot be written to is told at once. O_EXCL: never over a file that
        # appeared meanwhile; 0600: it says when somebody was where
        fd, done = os.open(args.out, os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o600), False
        try:
            with os.fdopen(fd, "wb") as dst:
                work = WorkFolder(args.core_db)
                try:
                    c = CoreService(args.core_db, profile=os.environ.get("SW_PROFILE", "production"), backfill=False)
                    try:
                        now = datetime.now(timezone.utc)
                        bundle, detail = build(c, work.path, since, until, tz=tz, now=now, by="command line",
                                               attach=args.attach)
                        with bundle.open("rb") as src:
                            shutil.copyfileobj(src, dst)
                        dst.flush()
                        c.audit(now, "data.handover", detail)  # no bundle stays without its record
                        done = True
                    finally:
                        c.close()
                finally:
                    work.remove()
        finally:
            if not done:
                args.out.unlink(missing_ok=True)
    except (HandoverError, history.EventsDeleted, OSError) as exc:
        print(f"no bundle was made: {exc}", file=sys.stderr)
        return 1
    print(f"wrote {args.out}: {detail['events']} events, {detail['attached']} attached file(s)")
    print(f"SHA-256 of its manifest: {detail['manifest_sha256']}")
    return 0


if __name__ == "__main__":
    sys.exit(main())
