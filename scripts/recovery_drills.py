"""Recovery drills on throwaway fixtures: what happens to events when core's database is full or damaged, when the edge
is killed while it writes, and through a snapshot and a restore. Every event is accounted for by its id.

    python scripts/recovery_drills.py [--only NAME ...] [--dir DIR] [--list]

Needs the `api` and `dev` extras (the restore drill signs in to the API). Synthetic data only, in a new directory that
is removed at the end; no container, network, broker, device or real disk is involved. A full disk is played by
SQLite's page limit and by a file size limit on one child process or on core's writes. One line per drill:

    PASS name  offered=N acknowledged=N stored=N missing=N  what was checked

offered: written to the edge spool. acknowledged: the edge was told it may erase its copy. missing: acknowledged but
not stored, which is a lost event. PASS, FAIL, or KNOWN for a failure that is known and not fixed yet. Exit status 1 if
any drill failed or any acknowledged event is missing.
"""
from __future__ import annotations

import argparse
import json
import os
import queue
import random
import resource
import shutil
import sqlite3
import subprocess
import sys
import tempfile
import threading
import tomllib
from contextlib import closing, contextmanager
from dataclasses import dataclass, field
from datetime import datetime, timedelta, timezone
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
sys.path[:0] = [str(ROOT / "scripts")] + [str(ROOT / p) for p in tomllib.loads(
    (ROOT / "pyproject.toml").read_text())["tool"]["pytest"]["ini_options"]["pythonpath"]]
import core_snapshot  # noqa: E402
from signalweave_adapter_env import SimWeather  # noqa: E402
from signalweave_adapter_gps import SimGps  # noqa: E402
from signalweave_adapter_sdr import SimSdr  # noqa: E402
from signalweave_core import CoreService  # noqa: E402
from signalweave_core.mqtt_ingest import handle  # noqa: E402
from signalweave_edge import EdgeNode, MemoryTransport, PrivacyFilter, PrivacyPolicy, Spool  # noqa: E402
from signalweave_edge.instance import load_instance  # noqa: E402
from signalweave_edge.transport import Transport  # noqa: E402
from signalweave_events import make_event  # noqa: E402

NODE = "drill"
TOPIC = f"signalweave/v1/{NODE}/events"
NOW = datetime.now(timezone.utc).replace(microsecond=0)
PASSWORD = "drill only password"
KILLS = 5


class DrillFailed(Exception):
    """A drill did not end as it should; the message says what was wrong."""


def check(ok: bool, what: str) -> None:
    if not ok:
        raise DrillFailed(what)


@dataclass
class Count:
    offered: set[str] = field(default_factory=set)
    acknowledged: set[str] = field(default_factory=set)
    stored: set[str] = field(default_factory=set)
    note: str = ""
    known: bool = False

    @property
    def missing(self) -> set[str]:
        return self.acknowledged - self.stored


# -- the two ends ----------------------------------------------------------------------------------------
def open_core(path: Path) -> CoreService:
    core = CoreService(str(path), profile="production", node_rate=0)  # the drills run faster than a node may send
    core.throwaway_data()  # no flush per commit: that matters for a power cut, which is not drilled here
    return core


def open_spool(tmp: Path) -> Spool:
    spool = Spool(str(tmp / "spool.db"))
    spool.db.execute("PRAGMA synchronous=OFF")  # as above; the edge that is killed keeps its real settings
    return spool


def events(first: int, count: int):
    for n in range(first, first + count):
        yield make_event(sensor_id="wx", node_id=NODE, event_type="weather.observation", adapter="drill",
                         when=NOW - timedelta(hours=2) + timedelta(seconds=n), synthetic=True,
                         event_id=f"drill-event-{n:06d}", metadata={"temp_c": 2, "raining": n % 3 == 0})


def fill(spool: Spool, count: Count, first: int, n: int) -> None:
    for e in events(first, n):
        spool.enqueue(e)
        count.offered.add(e.event_id)


def record(spool: Spool, note) -> Spool:
    """Tell `note` the id of every event that the node hands to the spool. What is still in the spool later cannot
    show what the spool lost."""
    enqueue = spool.enqueue

    def noted(e, **how) -> None:
        enqueue(e, **how)
        note(e.event_id)
    spool.enqueue = noted
    return spool


def receive(core: CoreService, payload: bytes) -> str | None:
    """The id core acknowledges, or None. An error means no acknowledgement, as in core's on_message."""
    try:
        ack = handle(core, TOPIC, payload, NOW)
    except Exception:  # noqa: BLE001 - as on_message: logged there, the event is sent again
        return None
    return json.loads(ack[1])["event_id"] if ack else None


def deliver(core: CoreService, spool: Spool, count: Count) -> int:
    """Offer everything that waits in the spool once; returns how many events core acknowledged."""
    acks = [i for _, payload in spool.pending(limit=100_000) if (i := receive(core, payload.encode()))]
    spool.confirm(acks)
    count.acknowledged.update(acks)
    return len(acks)


def waiting(spool: Spool) -> set[str]:
    return {json.loads(payload)["event_id"] for _, payload in spool.pending(limit=100_000)}


def stored(core: CoreService) -> set[str]:
    rows = [r[0] for r in core.db.execute("SELECT event_id FROM events")]
    check(len(rows) == len(set(rows)), "an event is stored twice")
    return set(rows)


def check_core(core: CoreService) -> None:
    check(core.verify_audit(), "the audit chain is broken")
    check(core.verify_rollups(), "the rain rollup does not match the events")
    check(core.db.execute("PRAGMA integrity_check").fetchall() == [("ok",)], "the database is damaged")


def damage(path: Path, name: str) -> None:
    """Overwrite the root page of a table or index of a disposable database."""
    with closing(sqlite3.connect(path)) as db:
        (page,) = db.execute("SELECT rootpage FROM sqlite_master WHERE name=?", (name,)).fetchone()
        (size,) = db.execute("PRAGMA page_size").fetchone()
    with path.open("r+b") as f:
        f.seek((page - 1) * size)
        f.write(b"\xff" * size)


# -- drills ----------------------------------------------------------------------------------------------
def core_full(tmp: Path, c: Count) -> None:
    core, spool = open_core(tmp / "core.db"), open_spool(tmp)
    core.db.execute(f"PRAGMA max_page_count={core.db.execute('PRAGMA page_count').fetchone()[0] + 8}")
    fill(spool, c, 0, 400)
    first = deliver(core, spool, c)
    check(0 < first < 400, "the database never became full")
    check(waiting(spool) == c.offered - stored(core), "the spool does not hold exactly what was not stored")
    check_core(core)
    core.db.execute("PRAGMA max_page_count=1000000")  # space again
    deliver(core, spool, c)
    check(not spool.backlog(), "events still wait after there was space again")
    check_core(core)
    c.stored = stored(core)
    core.close()
    c.note = f"{first} fitted, {400 - first} waited at the edge until there was space"


@contextmanager
def file_limit(size: int):
    """No file of this process can grow past `size` meanwhile. Python ignores SIGXFSZ, so the write fails."""
    soft, hard = resource.getrlimit(resource.RLIMIT_FSIZE)
    resource.setrlimit(resource.RLIMIT_FSIZE, (size, hard))
    try:
        yield
    finally:
        resource.setrlimit(resource.RLIMIT_FSIZE, (soft, hard))


def core_disk_full(tmp: Path, c: Count) -> None:
    """The file system is full: core.db cannot grow, so what core still stores stays in its journal, even after a clean
    stop. The way out is `recover` to a larger disk."""
    live, moved = tmp / "core.db", tmp / "larger-disk.db"
    core, spool = open_core(live), open_spool(tmp)
    fill(spool, c, 0, 400)
    deliver(core, spool, c)
    core.close()
    core = open_core(live)
    fill(spool, c, 400, 100)
    waits = [payload.encode() for _, payload in spool.pending(limit=100_000)]
    with file_limit(live.stat().st_size + 4096):
        acks = [i for payload in waits if (i := receive(core, payload))]
        core.close()
    spool.confirm(acks)
    c.acknowledged.update(acks)
    check(0 < len(acks) < 100, "the disk never became full")
    wal = Path(f"{live}-wal")
    check(wal.exists() and wal.stat().st_size > 0, "no journal was left, so the drill proved nothing")
    before = live.read_bytes(), wal.read_bytes()
    try:
        core_snapshot.snapshot(live, moved)
        raise DrillFailed("a backup left the journal out without a word")
    except core_snapshot.Refused as exc:
        check("recover" in str(exc), "the refusal does not name the way out")
    _, doubts, _ = core_snapshot.recover(live, moved)
    check(not doubts, "an intact journal was called incomplete")
    check((live.read_bytes(), wal.read_bytes()) == before, "the original was changed")
    core = open_core(moved)
    c.stored = stored(core)
    check(c.stored == c.acknowledged, "the recovered database does not hold what core had acknowledged")
    deliver(core, spool, c)
    c.stored = stored(core)
    check(c.stored == c.offered and not spool.backlog(), "the recovered core does not hold every event")
    check_core(core)
    core.close()
    c.note = f"{len(acks)} stored in the journal only, recovered to a new file; {100 - len(acks)} waited at the edge"


def core_killed(tmp: Path, c: Count) -> None:
    """The files as a killed core leaves them. A damaged journal loses events that nobody has any more: the tool must
    say so, as SQLite itself drops them without a word."""
    live, left = tmp / "core.db", tmp / "left.db"
    core, spool = open_core(live), open_spool(tmp)
    fill(spool, c, 0, 60)
    deliver(core, spool, c)
    core.close()
    core = open_core(live)
    fill(spool, c, 60, 40)
    deliver(core, spool, c)
    for suffix in ("", "-wal", "-shm"):
        shutil.copyfile(f"{live}{suffix}", f"{left}{suffix}")
    core.close()
    _, doubts, _ = core_snapshot.recover(left, tmp / "recovered.db")
    check(not doubts, "an intact journal was called incomplete")
    core = open_core(tmp / "recovered.db")
    c.stored = stored(core)
    check_core(core)
    core.close()
    check(c.stored == c.offered, "the recovered database does not hold every event")
    wal = bytearray(Path(f"{left}-wal").read_bytes())
    wal[32 + 24 + 100] ^= 1  # one bit of the first page in it
    Path(f"{left}-wal").write_bytes(wal)
    (kept, _), doubts, _ = core_snapshot.recover(left, tmp / "partial.db")
    check(kept < 100 and bool(doubts), "the loss of a damaged journal was not reported")
    c.note = f"journal brought in; with one damaged bit in it, the loss of {100 - kept} events is reported"


def core_damaged(tmp: Path, c: Count, part: str) -> None:
    live, snap, fresh = tmp / "core.db", tmp / "snapshot.db", tmp / "restored.db"
    core, spool = open_core(live), open_spool(tmp)
    fill(spool, c, 0, 60)
    deliver(core, spool, c)
    core.close()
    core_snapshot.snapshot(live, snap)
    damage(live, part)
    core = open_core(live)
    fill(spool, c, 60, 40)
    taken = deliver(core, spool, c)
    core.close()
    core_snapshot.snapshot(snap, fresh)
    core = open_core(fresh)
    refused = spool.backlog()
    deliver(core, spool, c)
    c.stored = stored(core)
    check(taken == 0 and refused == 40, f"the damaged database acknowledged {taken} of 40 events")
    check(c.stored == c.offered and not spool.backlog(), "the restored core does not hold every event")
    check_core(core)
    core.close()
    c.note = f"{part}: 40 not acknowledged, delivered to the restored core"


def snapshot_no_space(tmp: Path, c: Count) -> None:
    live, snap = tmp / "core.db", tmp / "snapshot.db"
    core, spool = open_core(live), open_spool(tmp)
    fill(spool, c, 0, 200)
    deliver(core, spool, c)
    core.close()
    before = live.read_bytes()
    command = [sys.executable, str(ROOT / "scripts" / "core_snapshot.py"), "backup", str(live), str(snap)]
    limit = len(before) // 2
    failed = subprocess.run(command, capture_output=True, text=True, timeout=120, preexec_fn=lambda:
                            resource.setrlimit(resource.RLIMIT_FSIZE, (limit, limit)))
    check(failed.returncode == 1 and "Traceback" not in failed.stderr, "the backup did not fail cleanly")
    check(not snap.exists() and not list(tmp.glob(core_snapshot.STAGING + "*")), "a partial snapshot was left")
    done = subprocess.run(command, capture_output=True, text=True, timeout=120)
    check(done.returncode == 0, "the backup failed with space available")
    check(live.read_bytes() == before, "the backup changed the original")
    core = open_core(snap)
    c.stored = stored(core)
    check(c.stored == c.offered, "the snapshot does not hold every event")
    core.close()
    c.note = "no partial snapshot, the original unchanged, the next run complete"


def restore(tmp: Path, c: Count) -> None:
    try:
        from fastapi.testclient import TestClient
    except (ImportError, RuntimeError):
        raise DrillFailed("needs the api and dev extras") from None
    from signalweave_api.app import create_app
    from signalweave_api.auth import AuthStore

    live, auth, safe, fresh = tmp / "core.db", tmp / "auth.db", tmp / "snapshots", tmp / "recovery"
    safe.mkdir()
    fresh.mkdir()
    AuthStore(str(auth)).set_user("drill", PASSWORD, "admin")
    core, spool = open_core(live), open_spool(tmp)
    fill(spool, c, 0, 100)
    deliver(core, spool, c)
    core.audit(NOW, "drill.marker", {})
    core.close()
    taken = core_snapshot.snapshot(live, safe / "core.db")
    core_snapshot.snapshot(auth, safe / "auth.db", accounts=True)
    check(core_snapshot.snapshot(safe / "core.db") == taken, "the snapshot does not verify")

    core = open_core(live)  # after the snapshot: a deletion the restored core will not know about
    core.delete_events(NOW, "drill", since="2020-01-01T00:00:00Z", until="2020-01-02T00:00:00Z")
    core.close()
    damage(live, "events")
    try:
        core_snapshot.snapshot(live)
        raise DrillFailed("the damaged original passed verification")
    except (ValueError, sqlite3.Error):
        pass
    core = open_core(live)
    fill(spool, c, 100, 50)
    check(deliver(core, spool, c) == 0, "the damaged database acknowledged an event")
    core.close()
    before = live.read_bytes()

    for target in (live, safe / "core.db"):
        try:
            core_snapshot.snapshot(safe / "core.db", target)
            raise DrillFailed("a restore replaced an existing file")
        except FileExistsError:
            pass
    core_snapshot.snapshot(safe / "core.db", fresh / "core.db")
    core_snapshot.snapshot(safe / "auth.db", fresh / "auth.db", accounts=True)
    lines, doubts, _ = core_snapshot.changes(safe / "core.db", live)
    check(len(lines) == 1 and "deletion" in lines[0] and not doubts, "the later deletion is not reported")

    core = open_core(fresh / "core.db")
    check(core.verify_audit() and core.audit_log(1)[0][1] == "drill.marker", "the audit chain does not continue")
    deliver(core, spool, c)
    check_core(core)
    c.stored = stored(core)
    core.close()
    check(c.stored == c.offered and not spool.backlog(), "the restored core does not hold every event")
    client = TestClient(create_app(str(fresh / "core.db"), str(fresh / "auth.db"), secure_cookie=False),
                        base_url="http://localhost")
    login = client.post("/api/login", json={"username": "drill", "password": PASSWORD},
                        headers={"x-signalweave": "1"})
    check(login.status_code == 200, "cannot sign in with the restored accounts")
    total = sum(client.get("/api/storage").json()["events_by_type"].values())
    check(total == len(c.offered), "the API does not see every event")
    check(client.get("/api/audit").json()["chain_intact"], "the API finds the audit chain broken")
    check(live.read_bytes() == before, "the damaged original was changed")
    c.note = "50 refused by the damaged core, delivered after the restore; API sign-in works"


def edge_killed(tmp: Path, c: Count) -> None:
    """The real node code in a child process, killed with SIGKILL again and again on one spool."""
    core, path, rng = open_core(tmp / "core.db"), tmp / "spool.db", random.Random(1)
    with_backlog = 0
    for round_no in range(KILLS + 1):
        last = round_no == KILLS
        child = subprocess.Popen([sys.executable, __file__, "--edge-child", str(path), str(round_no),
                                  "drain" if last else "write"], stdin=subprocess.PIPE, stdout=subprocess.PIPE)
        stuck, timer = threading.Timer(90, child.kill), threading.Timer(rng.uniform(0.2, 0.7), child.kill)
        stuck.start()
        try:
            for n, line in enumerate(child.stdout):  # from its first message on, it is writing
                if n == 0 and not last:
                    timer.start()
                try:
                    payload = json.loads(line).encode()
                except ValueError:
                    continue  # the line it was writing when it died
                event_id = receive(core, payload)
                if event_id and (last or n % 2 == 0):  # half of the acknowledgements are lost on the way
                    c.acknowledged.add(event_id)
                    try:
                        child.stdin.write(json.dumps(event_id).encode() + b"\n")
                        child.stdin.flush()
                    except BrokenPipeError:
                        pass
            code = child.wait(timeout=60)
        finally:
            timer.cancel()
            stuck.cancel()
            child.kill()
            child.wait()
            child.stdout.close()
            try:
                child.stdin.close()
            except BrokenPipeError:
                pass
        check(code == (0 if last else -9), f"the edge process ended with status {code}")
        committed, unsent = spool_state(path, tmp / f"look-{round_no}")
        check(c.offered < committed, "an event left the spool, or this life of the edge wrote none")
        check(set(Path(f"{path}.written").read_text().split()) <= committed, "the spool lost an event it had taken")
        c.offered |= committed
        with_backlog += not last and unsent > 0
    check(unsent == 0, f"{unsent} events still wait in the spool")
    check(with_backlog > 0, "no kill left anything waiting, so the drill proved nothing")
    c.stored = stored(core)
    check(c.stored == c.offered, "core and the spool do not hold the same events")
    check_core(core)
    core.close()
    c.note = f"{KILLS} kills, {with_backlog} with events waiting; each committed event stored once"


def spool_state(path: Path, look: Path) -> tuple[set[str], int]:
    """Ids committed to the spool, and how many are unsent, from a copy: the restart must do its own recovery."""
    look.mkdir()
    for suffix in ("", "-wal"):
        if Path(str(path) + suffix).exists():
            shutil.copyfile(str(path) + suffix, look / ("spool.db" + suffix))
    with closing(sqlite3.connect(look / "spool.db")) as db:
        rows = db.execute("SELECT event_id, sent FROM spool").fetchall()
    return {i for i, _ in rows}, sum(not sent for _, sent in rows)


def edge_node(spool: Spool, transport: Transport, instance: int = 0) -> EdgeNode:
    adapters = [kind(f"{NODE}-{name}", NODE, {"seed": 1, "period_s": 60})
                for kind, name in ((SimGps, "gps"), (SimSdr, "sdr"), (SimWeather, "wx"))]
    return EdgeNode(NODE, adapters, PrivacyFilter(PrivacyPolicy("production", frozenset()), NODE), spool, transport,
                    require_ack=True, retry_after=0.5, status_s=300, instance=instance)


class PipeTransport(Transport):
    """Events go out on stdout, acknowledgements come in on stdin."""

    def __init__(self) -> None:
        self._acks: queue.SimpleQueue[str] = queue.SimpleQueue()
        threading.Thread(target=lambda: [self._acks.put(json.loads(x)) for x in sys.stdin], daemon=True).start()

    def publish(self, topic: str, payload: bytes, token: int | None = None) -> None:
        sys.stdout.write(json.dumps(payload.decode()) + "\n")
        sys.stdout.flush()

    def drain_acks(self) -> list[str]:
        out = []
        while not self._acks.empty():
            out.append(self._acks.get())
        return out


def edge_child(path: str, round_no: int, mode: str) -> None:
    instance, _ = load_instance(f"{path}.instance")
    written = os.open(f"{path}.written", os.O_WRONLY | os.O_CREAT | os.O_APPEND, 0o600)
    spool = record(Spool(path), lambda event_id: os.write(written, f"{event_id}\n".encode()))
    node = edge_node(spool, PipeTransport(), instance)
    node.start()
    at = NOW - timedelta(days=KILLS + 2 - round_no)  # each life has its own day, so it makes new events
    while mode == "write":
        node.tick(at)
        at += timedelta(minutes=1)
    node.tick(at)
    pause = threading.Event()
    while node.spool.backlog():
        node.flush()
        pause.wait(0.05)


def journal(path: Path) -> Path:
    return Path(f"{path}-wal")


def readable_events(path: Path, payloads: dict[str, str]) -> set[str]:
    """Which of these events are whole in a damaged spool or its journal, as text: its tables cannot be asked any
    more."""
    raw = b"".join(p.read_bytes() for p in (path, journal(path)) if p.exists())
    return {event_id for event_id, payload in payloads.items() if payload.encode() in raw}


def edge_spool_fault(tmp: Path, c: Count, fault: str) -> None:
    """A spool that fails while the edge runs and the network is down: it goes on, and everything it still has reaches
    core once the fault is over."""
    path, core = tmp / "spool.db", open_core(tmp / "core.db")
    spool, transport = record(Spool(str(path)), c.offered.add), MemoryTransport()
    spool.RETRY_S = 0.0
    transport.up = False
    node, minute = edge_node(spool, transport), iter(range(200))

    def ticks(n: int) -> None:
        for m in [next(minute) for _ in range(n)]:
            node.tick(NOW - timedelta(hours=4) + timedelta(minutes=m))

    ticks(3)
    if fault == "damaged":  # as a kill leaves it: the file with events, and its journal with later ones
        ticks(20)
        spool.db.execute("PRAGMA wal_checkpoint(TRUNCATE)").fetchall()
        ticks(1)
    before = {json.loads(payload)["event_id"]: payload for _, payload in spool.pending(limit=100_000)}
    if fault == "full":
        spool.db.execute(f"PRAGMA max_page_count={spool.db.execute('PRAGMA page_count').fetchone()[0]}")
        ticks(60)
        spool.db.execute("PRAGMA max_page_count=1000000")
    elif fault == "disk":
        with file_limit(max(Path(f"{path}{s}").stat().st_size for s in ("", "-wal"))):
            ticks(60)
    else:
        (size,) = spool.db.execute("PRAGMA page_size").fetchone()
        found = {p: p.read_bytes() for p in (path, journal(path))}
        spool.db.close()  # brings the journal in, so the files from before are put back
        for p, data in found.items():
            p.write_bytes(data)
        oldest = next(iter(before.values())).encode()  # its page is not in the journal, which would mend the damage
        at = found[path].index(oldest) // size * size
        with path.open("r+b") as f:  # what a restart finds
            f.seek(at)
            f.write(b"\xff" * size)
        left = readable_events(path, before)
        only = {i for i in left if before[i].encode() not in path.read_bytes()}
        check(bool(only) and left > only, "the damage did not leave events in both files, so the drill proves nothing")
        spool = node.spool = record(Spool(str(path)), c.offered.add)
        ticks(60)
    held = spool.held
    check(spool.state() == {"full": "full", "disk": "unwritable"}.get(fault, "damaged"), "the fault was not noticed")
    check(held > 0 if fault != "damaged" else spool.set_aside == 1, "nothing was held, so the drill proved nothing")
    check(len(c.offered) > len(before) + 60, "the edge stopped sensing")
    ticks(1)
    check(not spool.held and spool.losses.lost == 0, "events are still held, or were dropped")
    deliver(core, spool, c)
    c.stored = stored(core)
    check_core(core)
    core.close()
    if fault == "damaged":
        kept = Path(f"{path}.damaged-1")
        check(kept.stat().st_mode & 0o777 == 0o600, "the damaged file is not private")
        check(c.offered - c.stored <= set(before), "an event from after the damage is missing")
        check(readable_events(kept, before) == left, "events that the damaged file still held are gone")
        c.note = (f"the edge kept running on a new file; the damaged one is kept, with {len(left)} of its "
                  f"{len(before)} events still in it, {len(only)} of these only in its journal")
        return
    check(c.stored == c.offered, "core does not hold every event")
    c.note = f"the edge kept running; {held} events held in memory, all delivered"


DRILLS = {
    "core-full": core_full,
    "core-disk-full": core_disk_full,
    "core-killed": core_killed,
    "damaged-index": lambda tmp, c: core_damaged(tmp, c, "ix_events_type_ts"),
    "damaged-table": lambda tmp, c: core_damaged(tmp, c, "events"),
    "edge-killed": edge_killed,
    "snapshot-no-space": snapshot_no_space,
    "restore": restore,
    "edge-spool-full": lambda tmp, c: edge_spool_fault(tmp, c, "full"),
    "edge-disk-full": lambda tmp, c: edge_spool_fault(tmp, c, "disk"),
    "edge-spool-damaged": lambda tmp, c: edge_spool_fault(tmp, c, "damaged"),
}


def run(name: str, tmp: Path) -> str:
    count, status = Count(), "PASS"
    tmp.mkdir()
    try:
        DRILLS[name](tmp, count)
        status = "KNOWN" if count.known else "PASS"
    except DrillFailed as exc:
        status, count.note = "FAIL", str(exc)
    except Exception as exc:  # noqa: BLE001 - the other drills still run
        status, count.note = "FAIL", f"{type(exc).__name__}: {exc}"
    if count.missing:
        status = "FAIL"
    print(f"{status:<5} {name:<18} offered={len(count.offered)} acknowledged={len(count.acknowledged)} "
          f"stored={len(count.stored)} missing={len(count.missing)}  {count.note}", flush=True)
    return status


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    parser.add_argument("--only", action="append", choices=list(DRILLS), help="run this drill (repeatable)")
    parser.add_argument("--dir", type=Path, help="where to make the temporary directory (default: the system's)")
    parser.add_argument("--list", action="store_true", help="print the names of the drills")
    parser.add_argument("--edge-child", nargs=3, help=argparse.SUPPRESS)
    args = parser.parse_args(argv)
    if args.edge_child:
        edge_child(args.edge_child[0], int(args.edge_child[1]), args.edge_child[2])
        return 0
    if args.list:
        print("\n".join(DRILLS))
        return 0
    with tempfile.TemporaryDirectory(prefix="sw-drills-", dir=args.dir) as tmp:
        results = [run(name, Path(tmp) / name) for name in args.only or DRILLS]
    print(f"{results.count('PASS')} passed, {results.count('KNOWN')} known failures, {results.count('FAIL')} failed")
    return 1 if "FAIL" in results else 0


if __name__ == "__main__":
    sys.exit(main())
