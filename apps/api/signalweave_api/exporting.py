"""Writing an export: JSON lines or CSV, one batch of events at a time; and the CSV file of a report."""
from __future__ import annotations

import csv
import io
import json
from datetime import tzinfo
from typing import Any, Callable, Iterable, Iterator

from signalweave_core.arrivals import WAYS
from signalweave_events import parse_ts
from starlette.concurrency import run_in_threadpool
from starlette.responses import FileResponse, StreamingResponse

FORMATS = {"jsonl": "application/x-ndjson", "csv": "text/csv; charset=utf-8"}
COLUMNS = ("time_utc", "time_local", "event_type", "node_id", "sensor_id", "zone", "data", "confidence", "metadata")
REPORT_COLUMNS = (
    "period", "starts", "ends", "timezone", "ended", "area", "zone", "data", "vehicles", "people", "animals",
    "packages", "state", "length_s", "watched_s", "not_watched_s", "unknown_s", "some_s", "reasons", "setup_changes",
    "may_change", "figures", "made_utc", "view_notes")
LINE_COLUMNS = tuple(WAYS)  # after those, and only in a file with a line in it
# A spreadsheet takes a cell that starts with one of these for a formula (the wide forms too, in some locales), and may
# skip blanks and control characters in front of it.
FORMULA = tuple("=+-@\uff1d\uff0b\uff0d\uff20")


def cell(value: Any) -> Any:
    """Text that a spreadsheet could run gets a leading apostrophe, which makes it text. Numbers are left alone."""
    if isinstance(value, str) and (value.lstrip().startswith(FORMULA) or value[:1] in ("\t", "\r", "\n")):
        return "'" + value
    return value


def coverage_rows(told: dict[str, Any], filters: dict[str, Any], tz: tzinfo) -> list[dict[str, Any]]:
    """What a file can begin with: one row for the period, then its gaps, the notes about the
    cameras' view and the changes of the setup, oldest first
    (ADR-0029). They are no events. `told`: `Coverage.as_json` with every gap."""
    def row(at: str, kind: str, metadata: dict[str, Any], node: str | None = None, sensor: str | None = None,
            zone: str | None = None) -> dict[str, Any]:
        return {"timestamp": at, "event_type": f"coverage.{kind}", "node_id": node, "sensor_id": sensor, "zone": zone,
                "metadata": metadata}

    said = ("until", "state", "length_s", "watched_s", "not_watched_s", "unknown_s", "some_s", "known_from",
            "changes_from", "losses", "rule")
    out = [row(told["since"], "summary", {"timezone": str(tz), "filters": filters, **{k: told[k] for k in said}})]
    for gap in reversed(told["gaps"]):
        for s in gap["sensors"] or [{"node_id": None, "sensor_id": None}]:
            out.append(row(gap["from"], "gap", {"until": gap["to"], "state": gap["state"], "reason": gap["reason"]},
                           s["node_id"], s["sensor_id"]))
    for note in reversed(told["notes"]):
        for s in note["sensors"]:
            out.append(row(note["from"], "note", {"until": note["to"], "what": note["what"]}, s["node_id"],
                           s["sensor_id"]))
    return out + [row(c["at"], "change", {"what": c["what"], "after": c["after"]}, c["node_id"], c["sensor_id"],
                      c["zone"]) for c in reversed(told["changes"])]


def _data(e: dict[str, Any]) -> str:
    """The column that tells the kinds of rows apart."""
    return "coverage" if "provenance" not in e else "simulated" if e["provenance"]["synthetic"] else "real"


def jsonl(batches: Iterable[list[dict]]) -> Iterator[str]:
    for events in batches:
        yield "".join(json.dumps(e, separators=(",", ":")) + "\n" for e in events)


def as_csv(batches: Iterable[list[dict]], tz: tzinfo) -> Iterator[str]:
    out = io.StringIO()
    writer = csv.writer(out)
    writer.writerow(COLUMNS)
    for events in batches:
        for e in events:
            local = parse_ts(e["timestamp"]).astimezone(tz).isoformat(" ", "seconds")
            writer.writerow([cell(v) for v in (
                e["timestamp"], local, e["event_type"], e["node_id"], e["sensor_id"], e.get("zone"), _data(e),
                e.get("confidence"), json.dumps(e["metadata"], separators=(",", ":")))])
        yield out.getvalue()
        out.seek(0)
        out.truncate()
    if out.tell():
        yield out.getvalue()  # the head line of an export without events


def report_csv(rows: Iterable[dict[str, Any]], made: str) -> str:
    """The rows of `arrivals.totals`. A count that is not known is an empty cell, never 0. Without a line the file is
    the same as before there were any (ADR-0038)."""
    rows = list(rows)
    columns = (REPORT_COLUMNS + (LINE_COLUMNS if any(row["area"] == "line" for row in rows) else ())
               + ("node_losses",))  # the newest column, so last also in a file with lines
    def text(value: Any) -> Any:
        if isinstance(value, bool):
            return "yes" if value else "no"
        return cell(";".join(value) if isinstance(value, list) else value)

    out = io.StringIO()
    writer = csv.writer(out)
    writer.writerow(columns)
    for row in rows:
        writer.writerow([text({**row, "made_utc": made}.get(column)) for column in columns])
    return out.getvalue()


class ClosingStream(StreamingResponse):
    """A streamed answer that says when it is over, however it ends: sent, failed, or the browser went away."""

    def __init__(self, chunks: Iterator[str], done: Callable[[], None], **kw: Any):
        super().__init__(chunks, **kw)
        self._done = done

    async def __call__(self, scope, receive, send) -> None:
        import anyio
        try:
            await super().__call__(scope, receive, send)
        finally:
            with anyio.CancelScope(shield=True):  # also when this request was cancelled
                await run_in_threadpool(self._done)


class ClosingFile(FileResponse):
    """A file that says when its sending is over, however it ends, so that it can be removed."""

    def __init__(self, path: Any, done: Callable[[], None], **kw: Any):
        super().__init__(path, **kw)
        self._done = done

    async def __call__(self, scope, receive, send) -> None:
        import anyio
        try:
            await super().__call__(scope, receive, send)
        finally:
            with anyio.CancelScope(shield=True):
                await run_in_threadpool(self._done)
