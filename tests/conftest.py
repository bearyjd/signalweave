"""Run the suite on PostgreSQL (EXPERIMENTAL backend, ADR-0017) with SW_TEST_DB=postgresql://user:pw@host:port/db.

Without SW_TEST_DB nothing here has any effect: SQLite stays the default. With it, every CoreService that a test
builds on ':memory:' gets a database of its own on that server, and one built on a file path gets one database per
path (so that a reopen of the same path sees the same data). Databases are dropped when the session ends. The
account must be allowed to create databases. Tests that depend on SQLite itself carry the `sqlite_only` marker and are
skipped on this run, each with its reason."""
import hashlib
import os
import sqlite3
import uuid
from urllib.parse import urlsplit

import pytest

SW_TEST_DB = os.environ.get("SW_TEST_DB")
_created: list[str] = []
_by_path: dict[str, str] = {}


def pytest_configure(config):
    config.addinivalue_line("markers", "sqlite_only(reason): depends on SQLite itself; skipped when SW_TEST_DB is set")


def in_part(names, part):
    """Those of the tests that belong to a part, written "0/4" to "3/4". By single tests, as a few files take most of
    the time; by the order of the names, as that is the same in every run, so that each test is in exactly one part."""
    number, _, of = part.partition("/")
    number, of = int(number), int(of)
    if not 0 <= number < of:
        raise ValueError(f"SW_TEST_PART={part}: the first part is 0/{of}, the last {of - 1}/{of}")
    return set(sorted(names)[number::of])


def pytest_collection_modifyitems(config, items):
    if part := os.environ.get("SW_TEST_PART"):
        mine = in_part([item.nodeid for item in items], part)
        config.hook.pytest_deselected(items=[item for item in items if item.nodeid not in mine])
        items[:] = [item for item in items if item.nodeid in mine]
    if not SW_TEST_DB:
        return
    for item in items:
        mark = item.get_closest_marker("sqlite_only")
        if mark:
            item.add_marker(pytest.mark.skip(reason="SQLite-specific: " + (mark.args[0] if mark.args else "")))


def _admin():
    import psycopg
    return psycopg.connect(SW_TEST_DB, autocommit=True)


def _fresh_address() -> str:
    parts = urlsplit(SW_TEST_DB)
    name = "swt_" + uuid.uuid4().hex[:16]
    with _admin() as admin:
        admin.execute(f"CREATE DATABASE {name}")
    _created.append(name)
    if parts.password:
        os.environ["PGPASSWORD"] = parts.password
    host = parts.hostname + (f":{parts.port}" if parts.port else "")
    return f"{parts.scheme}://{parts.username}@{host}/{name}"


if SW_TEST_DB:
    from signalweave_core import service as _service

    _orig_init = _service.CoreService.__init__

    def _init(self, db_path: str = ":memory:", *args, **kw):
        if db_path == ":memory:":
            db_path = _fresh_address()
        elif not db_path.lower().startswith(("postgres://", "postgresql://")):
            key = hashlib.sha256(db_path.encode()).hexdigest()
            if key not in _by_path:
                _by_path[key] = _fresh_address()
            db_path = _by_path[key]
        _orig_init(self, db_path, *args, **kw)

    _service.CoreService.__init__ = _init


@pytest.fixture
def store_error():
    """store_error(kind): the error with which the backend of this run says that its store is "full", cannot be read or
    written ("io"), is locked ("busy") or "damaged"."""
    def make(kind: str) -> Exception:
        if SW_TEST_DB:
            from psycopg import errors
            return {"full": errors.DiskFull, "io": errors.IoError, "busy": errors.LockNotAvailable,
                    "damaged": errors.DataCorrupted}[kind]("x")
        exc = (sqlite3.DatabaseError if kind == "damaged" else sqlite3.OperationalError)("x")
        exc.sqlite_errorcode = {"full": sqlite3.SQLITE_FULL, "io": sqlite3.SQLITE_IOERR, "busy": sqlite3.SQLITE_BUSY,
                                "damaged": sqlite3.SQLITE_CORRUPT}[kind]
        return exc
    return make


@pytest.fixture
def logged(caplog):
    """logged(name): what the logger of this name wrote in this test. To count `caplog.records` counts also what the
    threads that earlier tests left behind write (the removal of a plugin container goes on for a while)."""
    return lambda name: [r for r in caplog.records if r.name == name]


def pytest_sessionfinish(session, exitstatus):
    if not (SW_TEST_DB and _created):
        return
    with _admin() as admin:
        for name in _created:
            admin.execute(f"DROP DATABASE IF EXISTS {name} WITH (FORCE)")
