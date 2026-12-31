"""Run the M5 synthetic offline handoff drill against a disposable, in-process API."""
import argparse
import json
import shutil
import sqlite3
import sys
import tomllib
from contextlib import closing
from datetime import datetime, timedelta, timezone
from pathlib import Path
from tempfile import TemporaryDirectory
from unittest.mock import patch
from uuid import uuid4

ROOT = Path(__file__).resolve().parents[1]
paths = tomllib.loads((ROOT / "pyproject.toml").read_text())["tool"]["pytest"]["ini_options"]["pythonpath"]
sys.path[:0] = [str(ROOT / path) for path in paths]

from fastapi.testclient import TestClient  # noqa: E402
from signalweave_api import journeys  # noqa: E402
from signalweave_api.app import create_app  # noqa: E402
from signalweave_api.auth import AuthStore  # noqa: E402
from signalweave_events import format_ts, parse_ts  # noqa: E402

NOW = datetime(2026, 12, 29, 14, tzinfo=timezone.utc)
HEADERS = {"x-signalweave": "1"}
URL = "/api/journey"


def clock(at):
    class Clock(datetime):
        @classmethod
        def now(cls, tz=None):
            return at.astimezone(tz)

    return Clock


def require(condition, step):
    if not condition:
        raise RuntimeError(f"Synthetic phone rehearsal failed at {step}")


def export_reports(root, schedule):
    phone = root / "portable.db"
    journeys.provision(phone)
    # Separate connections exercise durability across an offline process restart.
    expected = []
    for seconds, action in schedule:
        at = NOW - timedelta(seconds=seconds)
        key = str(uuid4())
        expected.append({"id": key, "at": format_ts(at), "action": action})
        with journeys.transaction(phone, at) as db:
            journeys.apply(db, at, {"id": key, "action": action})
    transfer = root / "transfer"
    args = ["journeys", str(phone), "handoff", str(transfer)]
    with patch.object(sys, "argv", args), patch.object(journeys, "datetime", clock(NOW)):
        journeys.main()
    require(pending(root) == expected, "handoff differs from source")
    return expected


def portable_batch(root):
    batch = {"reports": export_reports(root, [(1800, "mark"), (900, "travel"), (300, "mark")])}
    require([r["action"] for r in batch["reports"]] == ["mark", "travel", "mark"], "offline reports")
    return batch


def pending(root):
    """Reload immutable handoff rows and durable acknowledgements after each disconnect."""
    # The synthetic writer is frozen after export. A directory listing alone cannot detect a lost last page.
    with journeys.transaction(root / "portable.db", NOW) as source:
        original = [{"id": key, "at": format_ts(parse_ts(at)), "action": action}
                    for key, at, action in source.execute("SELECT id,at,action FROM journal ORDER BY at,rowid")]
    transfer = root / "transfer"
    offsets = range(0, len(original), journeys.BATCH)
    pages = [transfer / f"reports-{i + 1}.json" for i in range(len(offsets))]
    require(set(transfer.glob("reports-*.json")) == set(pages), "incomplete page set")
    reports = []
    for page, offset in zip(pages, offsets, strict=True):
        rows = json.loads(page.read_text())["reports"]
        require(rows == original[offset:offset + journeys.BATCH], "page content mismatch")
        reports.extend(rows)
    with closing(sqlite3.connect(root / "receipts.db")) as db:
        db.execute("CREATE TABLE IF NOT EXISTS acknowledged(id TEXT PRIMARY KEY)")
        done = {key for key, in db.execute("SELECT id FROM acknowledged")}
    return [row for row in reports if row["id"] not in done]


def deliver(root, send, reports):
    """Only acknowledge the exact synchronous request after a complete, unexpired receipt."""
    receipt = send({"reports": reports})
    require(receipt["expired"] == 0 and receipt["saved"] + receipt["duplicates"] == len(reports),
            "incomplete receipt")
    with closing(sqlite3.connect(root / "receipts.db")) as db, db:
        db.executemany("INSERT OR IGNORE INTO acknowledged VALUES (?)", [(row["id"],) for row in reports])
    return receipt


def paged_handoff(root, login):
    """A warning after a full page must survive both a lost receipt and a client restart."""
    root.mkdir()
    rows = export_reports(root, [(i, "mark") for i in range(65, 1, -1)] + [(1, "travel")])
    first, last = rows[:journeys.BATCH], rows[journeys.BATCH:]
    require(len(first) == 64 and len(last) == 1, "page sizes")

    def send(body, status=200):
        response = client.post(URL, headers=HEADERS, json=body)
        require(response.status_code == status, "paged journal response")
        return response.json()

    with closing(login()) as client:
        before = client.get(URL).json()["entries"]
        send({"reports": rows}, 422)
        require(client.get(URL).json()["entries"] == before, "oversize batch rollback")
        lost = send({"reports": first})
        require(lost["saved"] == len(first) and not lost["reasons"], "first page commit")

    with closing(login()) as client:
        queued = pending(root)
        require(queued == rows, "lost page receipt")
        retry = deliver(root, send, queued[:journeys.BATCH])
        require(retry["duplicates"] == len(first) and retry["saved"] == 0, "first page retry")

    with closing(login()) as client:
        tail = pending(root)
        require(tail == last, "pending warning")
        final = deliver(root, send, tail)
        require(final["saved"] == 1 and final["duplicates"] == 0 and not pending(root), "warning receipt")
        observed = [(r["action"], parse_ts(r["at"])) for r in final["entries"] if r["imported"]]
        require(observed == [(r["action"], parse_ts(r["at"])) for r in rows], "paged report sequence")
        require(final["reasons"] == ["phone_reported_travel"], "late page warning")
    return {"page_sizes": [len(first), len(last)], "duplicates": retry["duplicates"],
            "pending": [len(queued), len(tail), len(pending(root))], "saved": len(observed),
            "warning_reviewed": True, "oversize_rejected": True}


def drill():
    # The client calls the ASGI app directly. Skip background timers that use wall time.
    with TemporaryDirectory(prefix="sw-phone-") as folder, patch("signalweave_api.app.datetime", clock(NOW)):
        root = Path(folder)
        accounts, journal = root / "auth.db", root / "owner.db"
        password = str(uuid4())
        auth = AuthStore(str(accounts))
        for who in ("owner", "other"):
            auth.set_user(who, password, "admin")
        journeys.provision(journal, accounts, "owner")

        def login(name, path=journal):
            app = create_app(str(root / "core.db"), str(accounts), journey_path=str(path))
            client = TestClient(app, base_url="https://localhost")
            response = client.post("/api/login", headers=HEADERS, json={"username": name, "password": password})
            require(response.is_success, "temporary login")
            return client

        def send(body, status=200):
            response = client.post(URL, headers=HEADERS, json=body)
            require(response.status_code == status, "journal response")
            return response.json()

        with journeys.transaction(journal, NOW - timedelta(hours=1)) as db:
            journeys.apply(db, NOW - timedelta(hours=1), {"id": str(uuid4()), "action": "start", "revision": None})
        paged = root / "paged.db"
        shutil.copy2(journal, paged)
        pages = paged_handoff(root / "pages", lambda: login("owner", paged))
        batch = portable_batch(root)
        control = root / "in-order.db"
        shutil.copy2(journal, control)
        with journeys.transaction(control, NOW) as db:
            journeys.apply(db, NOW, batch)
            reference = journeys.snapshot(db, NOW)
        client = login("other")
        require(client.get(URL).status_code == 404, "owner-only read")
        send(batch, 404)
        client.close()

        client = login("owner")
        before = client.get(URL).json()["entries"]
        require(len(before) == 1 and before[0]["action"] == "start", "offline isolation")
        future = {"id": str(uuid4()), "at": format_ts(NOW + timedelta(seconds=1)), "action": "travel"}
        send({"reports": [batch["reports"][0], future]}, 422)
        require(client.get(URL).json()["entries"] == before, "clock error rollback")

        # The two newest reports arrive backwards. The server commits but the phone loses the receipt.
        _, warning, newest = pending(root)
        partial = send({"reports": [newest, warning]})
        require(partial["saved"] == 2 and partial["duplicates"] == 0, "partial reconnect")
        client.close()
        client = login("owner")
        backlog = {"lost_receipt": len(pending(root))}
        require(pending(root) == batch["reports"], "unacknowledged reports lost")
        oldest, warning, newest = pending(root)
        require(client.get(URL).json()["entries"] == partial["entries"], "partial reconnect durability")

        # A conflict on the second row must also roll back the valid, previously unseen first row.
        send({"reports": [oldest, dict(warning, action="mark")]}, 409)
        require(client.get(URL).json()["entries"] == partial["entries"] and pending(root) == batch["reports"],
                "conflict rollback")
        backlog["conflict"] = len(pending(root))
        overlap = deliver(root, send, [oldest, warning])
        require(overlap["saved"] == overlap["duplicates"] == 1, "overlap receipt")
        client.close()
        client = login("owner")
        remaining = pending(root)
        require(remaining == [newest], "wrong report pending after restart")
        backlog["partial_ack"] = len(remaining)
        final = deliver(root, send, remaining)
        require(final["duplicates"] == 1 and final["saved"] == 0 and not pending(root), "final acknowledgement")
        backlog["drained"] = len(pending(root))
        require(final["reasons"] == ["phone_reported_travel"], "reconciled review")
        expected = [(r["action"], parse_ts(r["at"])) for r in batch["reports"]]
        observed = [(r["action"], parse_ts(r["at"])) for r in final["entries"] if r["imported"]]
        require(observed == expected, "original report times")
        for key in ("entries", "reasons", "history_reasons", "urgency", "rule"):
            require(final[key] == reference[key], "in-order comparison")
        # An old copy of the full handoff may still arrive after the phone has drained its queue.
        client.close()
        backup = root / "snapshot.db"
        shutil.copy2(journal, backup)
        client = login("owner")
        retry = send(batch)
        require(retry["duplicates"] == 3 and retry["saved"] == 0 and retry["entries"] == final["entries"],
                "duplicate suppression")
        expired = dict(future, at=format_ts(NOW - journeys.WINDOW))
        require(send({"reports": [expired]})["expired"] == 1, "expiry boundary")

        later = NOW + journeys.WINDOW
        with patch("signalweave_api.app.datetime", clock(later)):
            require(client.get(URL).json()["entries"] == [], "retention sweep")
            client.close()
            # Only copy closed, disposable SQLite files. Restore before the next API read.
            shutil.copy2(backup, journal)
            client = login("owner")
            require(client.get(URL).json()["entries"] == [], "expired entries after restore")
            replay = send(batch)
            require(replay["expired"] == 3 and replay["entries"] == [], "expired replay")
            client.close()

    return {
        "provenance": {"synthetic": True},
        "transport": "in-process API",
        "reconnect_utc": format_ts(NOW),
        "multi_page": pages,
        "offline_actions": [action for action, _ in observed],
        "saved": partial["saved"] + overlap["saved"] + final["saved"],
        "pending_reports": backlog,
        "conflict_rolled_back": True,
        "matches_in_order_review": True,
        "redelivered_duplicates": retry["duplicates"],
        "review_reasons": final["reasons"],
        "other_admin_denied": True,
        "future_batch_rolled_back": True,
        "expired_after_restore": replay["expired"],
        "remaining_after_restore": len(replay["entries"]),
        "native_android_tested": False,
    }


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--out", required=True, type=Path, help="new folder for the synthetic result")
    args = parser.parse_args()
    try:
        args.out.mkdir(mode=0o700)
    except FileExistsError:
        parser.error("choose a new output directory")
    result = drill()
    path = args.out / "phone.json"
    path.write_text(json.dumps(result, indent=2, sort_keys=True) + "\n", encoding="utf-8")
    print(path)


if __name__ == "__main__":
    main()
