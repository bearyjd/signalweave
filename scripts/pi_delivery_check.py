"""Reconcile an isolated Pi trial service against its local Podman core without recording individual ids."""
from __future__ import annotations

import argparse
import json
import re
import shlex
import subprocess
import time

from pi_install import check_node

REMOTE = """
import json,sqlite3,sys
from pathlib import Path
db = Path.home() / ".local/share/signalweave" / sys.argv[1] / "spool.db"
c = sqlite3.connect(db.as_uri() + "?mode=ro", uri=True)
rows = c.execute("SELECT seq,event_id,sent FROM spool ORDER BY seq")
print(json.dumps(rows.fetchall()))
"""
SERVER = """
import json,sqlite3,sys
db = sqlite3.connect("file:/data/core.db?mode=ro", uri=True)
ids = json.load(sys.stdin)
missing = 0
for i in range(0, len(ids), 400):
    batch = ids[i:i+400]
    q = "SELECT count(*) FROM events WHERE node_id=? AND event_id IN (" + ",".join("?" * len(batch)) + ")"
    missing += len(batch) - db.execute(q, [sys.argv[1], *batch]).fetchone()[0]
print(missing)
"""


def check_batch(rows, previous, pending, *, previous_id=None):
    if not rows or (previous and rows[-1][0] < previous):
        raise ValueError("missing or reset spool")
    if previous and not any(seq == previous and (previous_id is None or event == previous_id)
                            for seq, event, _ in rows):
        raise ValueError("checkpoint no longer overlaps spool")
    ids = {event for seq, event, sent in rows if seq > previous or event in pending}
    waiting = {event for seq, event, sent in rows if not sent}
    if pending - ids:
        raise ValueError("pending id disappeared")
    return rows[-1][0], ids - waiting, waiting


def monitor(host, node, container, seconds, interval):
    check_node(node)
    if not re.fullmatch(r"(?:[a-z_][a-z0-9_-]*@)?[A-Za-z0-9][A-Za-z0-9.-]*", host):
        raise ValueError("invalid host")
    if not re.fullmatch(r"[a-zA-Z0-9][a-zA-Z0-9_.-]*", container):
        raise ValueError("invalid container")
    ssh = ["ssh", "-o", "BatchMode=yes", "-o", "StrictHostKeyChecking=yes", "-o", "ConnectTimeout=10",
           host, shlex.join(["python3", "-I", "-c", REMOTE, node])]
    core = ["podman", "exec", "-i", container, "python", "-c", SERVER, node]
    start = last = time.monotonic()
    previous, previous_id, pending, confirmed = 0, None, set(), set()
    baseline = None
    while True:
        rows = json.loads(subprocess.check_output(ssh, timeout=30))
        current, acked, pending = check_batch(rows, previous, pending, previous_id=previous_id)
        if baseline is None:
            baseline = current
        if current > previous:
            last = time.monotonic()
        previous, previous_id = current, rows[-1][1]
        missing = int(subprocess.check_output(core, input=json.dumps(sorted(acked)).encode(), timeout=30))
        if missing or time.monotonic() - last > 600 or len(pending) > 1000:
            raise RuntimeError("delivery failure or no progress")
        confirmed.update(acked)
        elapsed = time.monotonic() - start
        print(json.dumps({"elapsed_s": round(elapsed, 2), "distinct_verified": len(confirmed),
                          "pending": len(pending), "missing": missing}), flush=True)
        if elapsed >= seconds and not pending:
            if seconds and current == baseline:
                raise RuntimeError("no new spool event during timed check")
            return
        if elapsed >= seconds + 120:
            raise RuntimeError("backlog did not drain")
        time.sleep(min(interval, max(2, seconds - elapsed)))


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    for key in ("host", "node", "container"):
        parser.add_argument("--" + key, required=True)
    parser.add_argument("--seconds", type=int, default=0)
    parser.add_argument("--interval", type=int, default=60)
    args = parser.parse_args()
    if not 0 <= args.seconds <= 72 * 3600 + 600 or not 2 <= args.interval <= 300:
        parser.error("duration or interval outside trial limits")
    monitor(**vars(args))
