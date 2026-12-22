"""Writing an export: JSON lines or CSV, one batch of events at a time."""
from __future__ import annotations

import csv
import io
import json
from datetime import tzinfo
from typing import Any, Callable, Iterable, Iterator

from signalweave_events import parse_ts
from starlette.concurrency import run_in_threadpool
from starlette.responses import StreamingResponse

FORMATS = {"jsonl": "application/x-ndjson", "csv": "text/csv; charset=utf-8"}
COLUMNS = ("time_utc", "time_local", "event_type", "node_id", "sensor_id", "zone", "data", "confidence", "metadata")
# A spreadsheet takes a cell that starts with one of these for a formula (the wide forms too, in some locales), and may
# skip blanks and control characters in front of it.
FORMULA = tuple("=+-@\uff1d\uff0b\uff0d\uff20")


def cell(value: Any) -> Any:
    """Text that a spreadsheet could run gets a leading apostrophe, which makes it text. Numbers are left alone."""
    if isinstance(value, str) and (value.lstrip().startswith(FORMULA) or value[:1] in ("\t", "\r", "\n")):
        return "'" + value
    return value


def jsonl(batches: Iterable[list[dict]]) -> Iterator[str]:
    for events in batches:
        yield "".join(json.dumps(e, separators=(",", ":")) + "\n" for e in events)


def as_csv(batches: Iterable[list[dict]], tz: tzinfo) -> Iterator[str]:
    out = io.StringIO()
    writer = csv.writer(out)
    writer.writerow(COLUMNS)
    for events in batches:
        for e in events:
            writer.writerow([cell(v) for v in (
                e["timestamp"], parse_ts(e["timestamp"]).astimezone(tz).isoformat(" ", "seconds"), e["event_type"],
                e["node_id"], e["sensor_id"], e.get("zone"), "simulated" if e["provenance"]["synthetic"] else "real",
                e.get("confidence"), json.dumps(e["metadata"], separators=(",", ":")))])
        yield out.getvalue()
        out.seek(0)
        out.truncate()
    if out.tell():
        yield out.getvalue()  # the head line of an export without events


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
