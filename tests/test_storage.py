"""The storage seam (ADR-0017): SQLite by default; PostgreSQL (tests/test_postgres.py) needs its driver."""
import sqlite3
import sys

import pytest
from signalweave_core import CoreService
from signalweave_core.storage import StorageNotSupported, open_storage


@pytest.mark.parametrize("target", ["postgres://u@h/db", "postgresql://u@h/db", "PostgreSQL://u@h/db"])
def test_a_postgresql_address_is_refused_without_the_driver(target, monkeypatch):
    monkeypatch.setitem(sys.modules, "signalweave_core.storage_pg", None)  # what a missing psycopg looks like
    with pytest.raises(StorageNotSupported, match="pg"):
        CoreService(target)


def test_sqlite_storage_reports_size_and_transient_errors():
    store = open_storage(":memory:", "CREATE TABLE t (a INTEGER);")
    assert store.size_bytes() > 0
    assert sqlite3.OperationalError in store.transient_errors
    store.scrub_journal()
    store.close()


def test_core_exposes_the_storage_and_its_connection(tmp_path):
    core = CoreService(str(tmp_path / "c.db"))
    assert core.db is core.storage.connection
    assert core.storage_stats()["database_bytes"] == core.storage.size_bytes()
    core.close()
