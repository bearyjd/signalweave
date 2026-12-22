"""An export of 100,000 events: bounded memory, and an answer that breaks half-way is seen as broken and recorded."""
import asyncio
import http.client
import json
import threading
import time
import tracemalloc
from datetime import timedelta

import pytest

pytest.importorskip("fastapi")
from signalweave_core import CoreService, history
from signalweave_events import format_ts
from test_event_history import DAY, client, ev, exports

N_BIG = 100_000


@pytest.fixture(scope="module")
def big_db(tmp_path_factory):
    """100,000 events of one day, written straight into the table: ingest would take minutes."""
    db = str(tmp_path_factory.mktemp("big") / "core.db")
    core = CoreService(db)
    core.throwaway_data()
    e = ev(DAY, eid="placeholder-id", sensor="porch-wx")

    def rows():
        for i in range(N_BIG):
            t = DAY + timedelta(seconds=i // 2)
            body = {**e, "event_id": f"big-{i:07d}", "timestamp": format_ts(t)}
            yield (body["event_id"], f"{t:%Y-%m-%dT%H:%M:%S}.000000Z", "porch", "porch-wx", e["event_type"], e["stage"],
                   None, "standard", "operational", 1, format_ts(t), json.dumps(body))
    with core.db:
        core.db.executemany(core.storage.insert_event_sql, rows())
    core.close()
    return db


@pytest.mark.parametrize("fmt", ["jsonl", "csv"])
def test_a_large_export_uses_bounded_memory(big_db, tmp_path, fmt):
    """Through the whole application, to a receiver that throws the bytes away."""
    c = client(big_db, tmp_path, "admin")
    scope = {"type": "http", "asgi": {"version": "3.0", "spec_version": "2.3"}, "http_version": "1.1", "method": "GET",
             "scheme": "http", "path": "/api/export", "raw_path": b"/api/export", "root_path": "",
             "query_string": f"day=2026-03-03&format={fmt}".encode(), "server": ("localhost", 80),
             "client": ("127.0.0.1", 1), "headers": [(b"host", b"localhost"),
                                                     (b"cookie", f"sw_session={c.cookies['sw_session']}".encode())]}
    got = {"bytes": 0, "lines": 0, "status": None, "largest": 0}

    async def receive():
        await asyncio.sleep(3600)

    async def send(message):
        if message["type"] == "http.response.start":
            got["status"] = message["status"]
            return
        body = message.get("body", b"")
        got["bytes"] += len(body)
        got["lines"] += body.count(b"\n")
        got["largest"] = max(got["largest"], len(body))

    tracemalloc.start()
    try:
        asyncio.run(c.app(scope, receive, send))
        peak = tracemalloc.get_traced_memory()[1]
    finally:
        tracemalloc.stop()
    assert got["status"] == 200 and got["lines"] == N_BIG + (fmt == "csv")
    assert got["bytes"] > 10_000_000
    assert peak < 12_000_000 and got["largest"] < 2_000_000, (peak, got)
    kind, last = exports(big_db)[-1]
    assert kind == "data.exported" and last["rows"] == N_BIG and last["complete"] is True and last["format"] == fmt


def serve(app):
    import uvicorn
    server = uvicorn.Server(uvicorn.Config(app, host="127.0.0.1", port=0, log_level="critical", lifespan="off"))
    thread = threading.Thread(target=server.run, daemon=True)
    thread.start()
    for _ in range(600):
        if server.started:
            break
        time.sleep(0.05)
    return server, thread, server.servers[0].sockets[0].getsockname()[1]


def test_an_export_that_breaks_or_is_dropped_is_seen_and_recorded(big_db, tmp_path, monkeypatch):
    """Over a real connection: a store that fails half-way leaves a cut-off answer, never one that looks whole, and a
    receiver that goes away ends the export. Both are in the audit log with the rows that left."""
    c = client(big_db, tmp_path, "admin")
    cookie = {"cookie": f"sw_session={c.cookies['sw_session']}", "host": "localhost"}
    server, thread, port = serve(c.app)
    read = history._read
    calls = [0]

    def breaks(*args):
        calls[0] += 1
        if calls[0] > 3:
            raise RuntimeError("disk trouble")
        return read(*args)

    def wait_for_record(n):
        for _ in range(600):
            done = [d for k, d in exports(big_db) if k == "data.exported"]
            if len(done) > n:
                return done[-1]
            time.sleep(0.05)
        raise AssertionError("no record of the export")

    try:
        before = len([1 for k, _ in exports(big_db) if k == "data.exported"])
        monkeypatch.setattr(history, "_read", breaks)
        conn = http.client.HTTPConnection("127.0.0.1", port, timeout=60)
        conn.request("GET", "/api/export?day=2026-03-03", headers=cookie)
        r = conn.getresponse()
        assert r.status == 200
        with pytest.raises((http.client.IncompleteRead, ConnectionError)):
            r.read()
        conn.close()
        last = wait_for_record(before)
        assert last["rows"] == 3000 and last["complete"] is False
        monkeypatch.setattr(history, "_read", read)
        conn = http.client.HTTPConnection("127.0.0.1", port, timeout=60)
        conn.request("GET", "/api/export?day=2026-03-03", headers=cookie)
        assert conn.getresponse().read(1000)
        conn.close()
        conn.sock = None
        last = wait_for_record(before + 1)
        assert 0 < last["rows"] < N_BIG and last["complete"] is False
        # a store that cannot be read at all is an error answer
        monkeypatch.setattr(history, "_read", lambda *a: (_ for _ in ()).throw(RuntimeError("disk trouble")))
        conn = http.client.HTTPConnection("127.0.0.1", port, timeout=60)
        conn.request("GET", "/api/export?day=2026-03-03", headers=cookie)
        assert conn.getresponse().status == 500
        conn.close()
    finally:
        server.should_exit = True
        thread.join(20)
