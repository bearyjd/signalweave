"""Synthetic soak of the two storage backends (ADR-0017): the same simulated year into SQLite and PostgreSQL, then a
comparison of summaries, rollups, retention deletion and the audit chain, with timings. Synthetic data only; nothing
leaves this machine except a connection to the PostgreSQL server you name.

    SW_SOAK_PG=postgresql://user:password@127.0.0.1:28501/postgres \\
        python scripts/soak_backends.py --days 365 [--json out.json]

The account must be allowed to create databases; it makes one (swsoak_...) and drops it at the end. Exit status 1 if
any comparison differs. Timings are only meaningful on an idle machine (the load average is printed with them);
PostgreSQL here is whatever you point it at (one local container in the recorded run).
"""
from __future__ import annotations

import argparse
import json
import os
import secrets
import sys
import tempfile
import time
import uuid
from datetime import datetime, timedelta, timezone
from pathlib import Path
from urllib.parse import urlsplit

sys.path.insert(0, str(Path(__file__).resolve().parent))
import bench_summary as bench  # noqa: E402  (also puts the app packages on sys.path)
from fastapi.testclient import TestClient  # noqa: E402
from signalweave_api import app as api  # noqa: E402
from signalweave_api.auth import AuthStore  # noqa: E402
from signalweave_core import CoreService  # noqa: E402
from signalweave_core.service import DEFAULT_RETENTION  # noqa: E402
from signalweave_events import format_ts  # noqa: E402

timings: dict[str, dict[str, float]] = {"sqlite": {}, "postgres": {}}
diffs: list[str] = []


def timed(backend: str, step: str, fn, *a, **kw):
    began = time.perf_counter()
    try:
        return fn(*a, **kw)
    finally:
        timings[backend][step] = round(time.perf_counter() - began, 3)


def same(what: str, a, b) -> None:
    if a != b:
        diffs.append(what)
        where = [k for k in a if a[k] != b[k]] if isinstance(a, dict) and isinstance(b, dict) else ""
        print(f"  DIFFERS: {what} {where}")
    else:
        print(f"  same:    {what}")


def tables(core) -> dict:
    rows = lambda q: [tuple(r) for r in core.db.execute(q)]  # noqa: E731
    return {
        "rollup": rows("SELECT bucket, observations, raining FROM rollup_weather ORDER BY 1"),
        "events_by_type": rows("SELECT event_type, COUNT(*), MIN(ts), MAX(ts) FROM events GROUP BY 1 ORDER BY 1"),
        # the API's sign-in is audited with the wall clock, which differs between the two runs and so does every hash
        # after it: compare what the records say, and let verify_audit judge each chain
        "audit": rows("SELECT kind, detail FROM audit WHERE kind!='auth.login' ORDER BY id"),
        "anchor_set": bool(rows("SELECT value FROM settings WHERE key='audit_anchor'")),
    }


def answers(core, end: datetime, start: datetime) -> dict:
    since = format_ts(start)
    return {
        "latest": core.latest_ts(),
        "newest": core.events(limit=200),
        "vision": core.events(prefix="vision.", since=format_ts(end - timedelta(days=30)), limit=500),
        "rain_by_bucket": core.rain_by_bucket(since),
        "rain_observations": core.rain_observations(format_ts(end - timedelta(days=20))),
        "camera_health_brief": core.camera_health_brief(since),
        "vehicles_present": core.vehicles_present(end),
        "sensor_status": core.sensor_status(end),
    }


def api_summary(target: str, tmp: str, days: int) -> dict:
    auth, password = os.path.join(tmp, f"auth-{uuid.uuid4().hex[:6]}.db"), secrets.token_urlsafe(16)
    AuthStore(auth).set_user("soak", password, "viewer")
    client = TestClient(api.create_app(target, auth, secure_cookie=False), base_url="http://localhost")
    client.post("/api/login", json={"username": "soak", "password": password},
                headers={"x-signalweave": "1"}).raise_for_status()
    response = client.get("/api/summary", params={"days": days, "tz": "UTC"})
    response.raise_for_status()
    return response.json()


def main() -> int:
    ap = argparse.ArgumentParser()
    ap.add_argument("--days", type=int, default=365)
    ap.add_argument("--json", help="write the timings and the result here")
    a = ap.parse_args()
    admin_dsn = os.environ.get("SW_SOAK_PG")
    if not admin_dsn:
        sys.exit("set SW_SOAK_PG to a postgresql:// address (an account that may create databases)")
    import psycopg
    parts = urlsplit(admin_dsn)
    if parts.password:
        os.environ["PGPASSWORD"] = parts.password
    name = "swsoak_" + uuid.uuid4().hex[:10]
    with psycopg.connect(admin_dsn, autocommit=True) as admin:
        admin.execute(f"CREATE DATABASE {name}")
        version = admin.execute("SHOW server_version").fetchone()[0]
    host = parts.hostname + (f":{parts.port}" if parts.port else "")
    pg_target = f"{parts.scheme}://{parts.username}@{host}/{name}"
    end = datetime.now(timezone.utc).replace(minute=0, second=0, microsecond=0)
    start = end - timedelta(days=a.days)
    print(f"load before: {' '.join(f'{x:.1f}' for x in os.getloadavg())}  PostgreSQL {version}")
    try:
        with tempfile.TemporaryDirectory() as tmp:
            targets = {"sqlite": os.path.join(tmp, "core.db"), "postgres": pg_target}
            counts = {}
            for backend, target in targets.items():
                counts[backend] = timed(backend, "load", bench.build, target, a.days, end)
            print(f"loaded {counts}")
            same("event count", counts["sqlite"], counts["postgres"])
            cores = {b: CoreService(t) for b, t in targets.items()}
            for b, c in cores.items():
                same_ok = timed(b, "verify_rollups", c.verify_rollups)
                if not same_ok:
                    diffs.append(f"{b}: rollup does not match its events")
            ans = {b: timed(b, "queries", answers, c, end, start) for b, c in cores.items()}
            for key in ans["sqlite"]:
                same(f"query {key}", ans["sqlite"][key], ans["postgres"][key])
            summ = {b: timed(b, "api_summary", api_summary, t, tmp, a.days) for b, t in targets.items()}
            same("API /api/summary (whole body)", summ["sqlite"], summ["postgres"])
            same("tables before retention", *(tables(c) for c in cores.values()))

            long_days = DEFAULT_RETENTION["long"]
            sweeps = [end + timedelta(days=long_days - a.days // 2),  # drops about the older half of the year
                      end + timedelta(days=long_days + DEFAULT_RETENTION["audit"] + 30)]  # drops the rest, prunes audit
            for n, now in enumerate(sweeps, 1):
                if n == 2:  # a range deletion with its audit record first, then the second sweep
                    since, until = format_ts(end - timedelta(days=100)), format_ts(end - timedelta(days=70))
                    gone = {b: timed(b, "delete_range", c.delete_events, end, "soak", since=since, until=until,
                                     prefix="vision.") for b, c in cores.items()}
                    same("delete_events(vision., 30 days) removed", gone["sqlite"], gone["postgres"])
                    same("tables after range delete", *(tables(c) for c in cores.values()))
                removed = {b: timed(b, f"retention_{n}", c.apply_retention, now) for b, c in cores.items()}
                print(f"  sweep {n} removed {removed}")
                same(f"retention sweep {n} removed", removed["sqlite"], removed["postgres"])
                same(f"tables after sweep {n}", *(tables(c) for c in cores.values()))
                for b, c in cores.items():
                    if not c.verify_rollups():
                        diffs.append(f"{b}: rollup out of step after sweep {n}")
                    if not c.verify_audit():
                        diffs.append(f"{b}: audit chain broken after sweep {n}")
                    print(f"  {b}: rollups {'ok' if c.verify_rollups() else 'BAD'}, audit chain "
                          f"{'ok' if c.verify_audit() else 'BAD'} ({len(c.audit_log())} records)")
            sizes = {b: c.storage.size_bytes() for b, c in cores.items()}
            for c in cores.values():
                c.close()
    finally:
        with psycopg.connect(admin_dsn, autocommit=True) as admin:
            admin.execute(f"DROP DATABASE IF EXISTS {name} WITH (FORCE)")
    load = " ".join(f"{x:.1f}" for x in os.getloadavg())
    print(f"\nload after: {load} (timings are only meaningful on an idle machine)")
    print(f"{'step':16}{'sqlite s':>10}{'postgres s':>12}")
    for step in timings["sqlite"]:
        print(f"{step:16}{timings['sqlite'][step]:>10}{timings['postgres'].get(step, '')!s:>12}")
    print("size bytes after sweeps:", sizes)
    print("RESULT:", "DRIFT in " + ", ".join(diffs) if diffs else "no drift")
    if a.json:
        Path(a.json).write_text(json.dumps({"days": a.days, "postgres_version": version, "timings_s": timings,
                                            "differences": diffs, "load_after": load}, indent=1))
    return 1 if diffs else 0


if __name__ == "__main__":
    sys.exit(main())
