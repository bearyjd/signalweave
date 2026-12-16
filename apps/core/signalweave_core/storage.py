"""The storage seam of core (ADR-0017, experimental).

Everything that is specific to one database engine and not to a query lives here: opening, pragmas, schema
creation, the error class that means "try again later", the size of the store, and scrubbing deleted data from
the engine's journal. The queries in `service.py` are still written in SQLite's dialect and use
`CoreService.db` directly, so SQLite is the only backend. A second backend needs those queries ported first
(see ADR-0017); `open_storage` refuses a PostgreSQL address instead of pretending.
"""
from __future__ import annotations

import sqlite3
from typing import Protocol

POSTGRES_SCHEMES = ("postgres://", "postgresql://")


class StorageNotSupported(ValueError):
    """The requested backend does not exist in this build."""


class Storage(Protocol):
    connection: sqlite3.Connection  # DB-API connection; the dialect is the backend's (SQLite today)
    transient_errors: tuple[type[BaseException], ...]  # raised for "disk full, locked": do not acknowledge, retry

    def size_bytes(self) -> int: ...
    def scrub_journal(self) -> None: ...  # deleted row images must not linger in the write-ahead log
    def close(self) -> None: ...


class SqliteStorage:
    name = "sqlite"
    transient_errors: tuple[type[BaseException], ...] = (sqlite3.OperationalError,)

    def __init__(self, path: str, schema: str, *, check_same_thread: bool = True):
        self.connection = sqlite3.connect(path, timeout=10, check_same_thread=check_same_thread)
        self.connection.execute("PRAGMA journal_mode=WAL")
        self.connection.execute("PRAGMA secure_delete=ON")  # deleted rows are overwritten, not just unlinked
        self.connection.executescript(schema)

    def size_bytes(self) -> int:
        (pages,) = self.connection.execute("PRAGMA page_count").fetchone()
        (size,) = self.connection.execute("PRAGMA page_size").fetchone()
        return pages * size

    def scrub_journal(self) -> None:
        # secure_delete cleans the database file; old row images linger in the WAL until truncated
        self.connection.execute("PRAGMA wal_checkpoint(TRUNCATE)")

    def close(self) -> None:
        self.connection.close()


def open_storage(target: str, schema: str, *, check_same_thread: bool = True) -> SqliteStorage:
    """`target` is a SQLite path or ':memory:'. A PostgreSQL address is refused: no such backend exists yet."""
    if target.lower().startswith(POSTGRES_SCHEMES):
        raise StorageNotSupported("PostgreSQL is not implemented: core's queries are SQLite-only (ADR-0017)")
    return SqliteStorage(target, schema, check_same_thread=check_same_thread)
