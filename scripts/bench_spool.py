"""How fast the edge's spool writes on this disk, and how large its journal gets (benchmark B8, experimental).

On the computer whose disk is to be measured. On an installed Pi node, from the server's checkout:

    ssh user@<pi> 'python3 -B - --release ~/.local/share/signalweave/<node>/current' < scripts/bench_spool.py

It makes a new directory under --dir (default: the home directory, not /tmp, which is often in memory), writes
synthetic events through the edge's own `Spool`, and removes the directory. It never opens the node's spool. It adds
load to a running node: its result is then for that load, and the node shares the disk.

Two phases. "delivering": one event at a time is queued, taken, marked published and confirmed, as with core
answering. "outage": events are only queued, then all are taken and confirmed. A rate of 0 means as fast as it goes.
The result is JSON: events a second, time per event, the largest size of the journal (WAL) and of the file, the bytes
the process caused to be written to the disk (Linux), and events lost.
"""
from __future__ import annotations

import argparse
import json
import os
import shutil
import sys
import tempfile
import time
from datetime import datetime, timezone
from pathlib import Path

PARTS = ("apps/edge", "packages/event-schema", "packages/plugin-sdk")
MIN_FREE = 500 * 1024 * 1024


def written_bytes() -> int | None:
    try:
        for line in Path("/proc/self/io").read_text().splitlines():
            if line.startswith("write_bytes:"):
                return int(line.split()[1])
    except (OSError, ValueError):
        pass
    return None


def filesystem(path: str) -> str | None:
    """The type of the filesystem that holds `path`, for example ext4 or tmpfs."""
    best = ("", None)
    try:
        for line in Path("/proc/mounts").read_text().splitlines():
            _, point, kind = line.split()[:3]
            if len(point) > len(best[0]) and os.path.commonpath([point, path]) == point:
                best = (point, kind)
    except (OSError, ValueError):
        pass
    return best[1]


def size(path: str) -> int:
    try:
        return os.stat(path).st_size
    except OSError:
        return 0


def percentile(sorted_ms: list[float], share: float) -> float:
    return round(sorted_ms[min(len(sorted_ms) - 1, int(share * len(sorted_ms)))], 2)


def phase(directory: str, name: str, events: int, rate: float) -> dict:
    from signalweave_edge.spool import Spool
    from signalweave_events import make_event

    path = os.path.join(directory, f"{name}.db")
    spool = Spool(path)
    made = [make_event(sensor_id="bench-sensor", node_id="bench-node", event_type="weather.observation",
                       when=datetime.now(timezone.utc), adapter="bench", stage="aggregate",
                       retention_category="short", privacy_class="operational", synthetic=True,
                       metadata={"temp_c": 20.0, "raining": False}) for _ in range(events)]
    wal = largest = 0
    took: list[float] = []
    before, began = written_bytes(), time.monotonic()

    def finish(rows):
        spool.mark_published_many([seq for seq, _ in rows])
        spool.confirm([(json.loads(payload)["event_id"], "accepted") for _, payload in rows])

    for n, event in enumerate(made):
        if rate and (early := began + n / rate - time.monotonic()) > 0:
            time.sleep(early)
        start = time.perf_counter()
        spool.enqueue(event)
        if name == "delivering":
            finish(spool.pending(limit=1, retry_after=3600))
        took.append((time.perf_counter() - start) * 1000)
        wal, largest = max(wal, size(path + "-wal")), max(largest, size(path))
    queued_s = time.monotonic() - began
    drain_s = None
    if name == "outage":
        start = time.monotonic()
        while rows := spool.pending(limit=16, retry_after=3600):  # the publish window of the node
            finish(rows)
            wal, largest = max(wal, size(path + "-wal")), max(largest, size(path))
        drain_s = round(time.monotonic() - start, 2)
    os.sync()  # so that the bytes written are counted
    took.sort()
    after = written_bytes()
    result = {"events": events, "events_per_s": round(events / max(queued_s, 1e-9), 1),
              "ms_p50": percentile(took, 0.5), "ms_p99": percentile(took, 0.99), "ms_max": round(took[-1], 2),
              "wal_max_bytes": wal, "file_max_bytes": largest,
              "disk_written_bytes": None if before is None or after is None else after - before,
              "lost": spool.evicted + spool.dropped + spool.held + spool.backlog(), "fault": spool.fault}
    if drain_s is not None:
        result["drain_s"] = drain_s
    return result


def main(argv: list[str] | None = None) -> int:
    ap = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    ap.add_argument("--dir", default=str(Path.home()), help="on the disk to measure")
    ap.add_argument("--events", type=int, default=5000, help="in each phase")
    ap.add_argument("--rate", type=float, default=0, help="events a second; 0: as fast as it goes")
    ap.add_argument("--release", help="an installed version of a node, to import the edge from")
    a = ap.parse_args(argv)
    if not 1 <= a.events <= 100_000 or a.rate < 0:  # the spool holds 100,000: more would measure eviction
        ap.error("--events 1 to 100000, --rate 0 or above")
    if a.release:
        sys.path[:0] = [str(Path(a.release).expanduser() / part) for part in PARTS]
    if shutil.disk_usage(a.dir).free < MIN_FREE:
        print("Not done: less than 500 MiB are free there", file=sys.stderr)
        return 1
    import sqlite3

    with tempfile.TemporaryDirectory(prefix="sw-bench-spool-", dir=a.dir) as directory:
        out = {"sqlite": sqlite3.sqlite_version, "filesystem": filesystem(os.path.realpath(directory)),
               "rate_asked": a.rate, **{name: phase(directory, name, a.events, a.rate)
                                        for name in ("delivering", "outage")}}
    print(json.dumps(out, indent=2))
    return 0 if not any(out[n]["lost"] or out[n]["fault"] for n in ("delivering", "outage")) else 1


if __name__ == "__main__":
    sys.exit(main())
