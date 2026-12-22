"""Time the saved alerts on a database, with no rules and with the most there can be (ADR-0025).

    python -m signalweave_sim --days 90 --db /tmp/sim90.db
    python scripts/bench_alerts.py --db /tmp/sim90.db [--runs 15]

Starts the API on a free local port and loads what the Overview loads, the same requests at the same time, with the
poll of the open dashboard beside them and, to compare, without it. The cases take turns, so that a busy machine
slows them all. The rules are the widest: any zone, all day, the longest cooldown. The rules of the database are
REPLACED while it runs and put back at the end: use a throwaway copy.
"""
from __future__ import annotations

import argparse
import json
import secrets
import sys
import tempfile
import threading
import time
from concurrent.futures import ThreadPoolExecutor
from datetime import datetime, timezone
from pathlib import Path
from statistics import median, quantiles

ROOT = Path(__file__).resolve().parents[1]
sys.path[:0] = [str(ROOT / p) for p in ("apps/api", "apps/core", "packages/analytics", "packages/event-schema",
                                        "packages/plugin-sdk")]

import httpx  # noqa: E402
import uvicorn  # noqa: E402
from signalweave_api.app import create_app  # noqa: E402
from signalweave_api.auth import AuthStore  # noqa: E402
from signalweave_core import CoreService  # noqa: E402
from signalweave_core.alertrules import ACTIVITY_TYPES, COOLDOWNS, KEY, MAX_RULES  # noqa: E402
from signalweave_core.attention import Attention, reference  # noqa: E402

OVERVIEW = ("/api/attention", "/api/sensors", "/api/sensors/timeline", "/api/summary?days=1", "/api/privacy",
            "/api/events?prefix=vision.&limit=40", "/api/events?type=audit.privacy_drop&limit=5",
            "/api/events?type=sensor.health&limit=300&skip_states=ok,disabled&keep=50")
NONE = {"rules": [], "quiet": None}
MOST = {"quiet": None, "rules": [{"id": "system", "kind": "system", "level": "all", "cooldown": 1440, "enabled": True}]
        + [{"id": f"r{n}", "kind": "activity", "type": ACTIVITY_TYPES[n % len(ACTIVITY_TYPES)], "zone": None,
            "days": list(range(7)), "start": 0, "end": 0, "source": "all", "cooldown": COOLDOWNS[-1], "enabled": True}
           for n in range(MAX_RULES - 1)]}


def spread(ms: list[float]) -> str:
    q = quantiles(ms, n=4)
    return f"median {median(ms):7.1f} ms   middle half {q[0]:.1f} to {q[2]:.1f} ms"


def main() -> None:
    ap = argparse.ArgumentParser()
    ap.add_argument("--db", required=True)
    ap.add_argument("--runs", type=int, default=15)
    a = ap.parse_args()
    core = CoreService(a.db)
    old = core.db.execute("SELECT value FROM settings WHERE key=?", (KEY,)).fetchone()

    def rules(state: dict) -> None:
        with core.db:
            core.db.execute(core.storage.upsert_setting_sql, (KEY, json.dumps(state)))

    with tempfile.TemporaryDirectory() as tmp:
        password = secrets.token_urlsafe(16)
        AuthStore(f"{tmp}/auth.db").set_user("bench", password, "operator")
        server = uvicorn.Server(uvicorn.Config(create_app(a.db, f"{tmp}/auth.db", secure_cookie=False), port=0,
                                               log_level="error"))
        thread = threading.Thread(target=server.run)
        thread.start()
        while not server.started:
            time.sleep(0.05)
        port = server.servers[0].sockets[0].getsockname()[1]
        client = httpx.Client(base_url=f"http://127.0.0.1:{port}", timeout=60)
        pool = ThreadPoolExecutor(len(OVERVIEW) + 1)

        def get(path: str) -> float:
            t = time.perf_counter()
            r = client.get(path)
            r.raise_for_status()
            return (time.perf_counter() - t) * 1000

        try:
            client.post("/api/login", json={"username": "bench", "password": password},
                        headers={"x-signalweave": "1"}).raise_for_status()
            took: dict[tuple[str, str], list[float]] = {}
            for n in range(a.runs + 1):
                for name, state in (("no rules", NONE), (f"{MAX_RULES} rules", MOST)):
                    rules(state)
                    now = datetime.now(timezone.utc)
                    Attention(core).evaluate(reference(core, now))  # as core does twice a minute
                    alone = get("/api/alerts")
                    t = time.perf_counter()
                    poll = pool.submit(get, "/api/alerts")
                    list(pool.map(get, OVERVIEW))
                    refresh = (time.perf_counter() - t) * 1000
                    poll.result()
                    t = time.perf_counter()
                    list(pool.map(get, OVERVIEW))
                    without = (time.perf_counter() - t) * 1000
                    if n:  # the first round fills caches
                        took.setdefault((name, "poll alone"), []).append(alone)
                        took.setdefault((name, "Overview refresh with a poll beside it"), []).append(refresh)
                        took.setdefault(("no poll", "Overview refresh alone"), []).append(without)
                        for days in (7, 90):
                            took.setdefault((name, f"history of {days} days"), []).append(
                                get(f"/api/alerts/history?days={days}"))
            for (name, what), ms in sorted(took.items(), key=lambda kv: kv[0][1]):
                print(f"{what:40} {name:9} {spread(ms)}")
            (events,) = core.db.execute("SELECT COUNT(*) FROM events").fetchone()
            print(f"{events} events, {a.runs} runs")
        finally:
            server.should_exit = True
            thread.join()
            rules(json.loads(old[0]) if old else NONE)
            core.close()


if __name__ == "__main__":
    main()
