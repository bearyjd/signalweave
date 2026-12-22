"""The storage seam of core (ADR-0017, experimental).

Everything that is specific to one database engine and not to a query lives here: opening, pragmas, schema
creation, the errors that are the store's fault and not the event's ("do not acknowledge, the sender keeps it"),
the size of the store, and scrubbing deleted data from the engine's journal. The queries in `service.py` are written
in SQLite's dialect; the few places where PostgreSQL differs (JSON access, the write lock, upserts, the rain rollup)
are methods and attributes of the storage.
SQLite is the default and the only backend that is `proven`; `storage_pg.py` is an EXPERIMENTAL PostgreSQL backend
that is chosen only by a `postgres://` address and needs the optional `pg` extra (ADR-0017).
"""
from __future__ import annotations

import re
import sqlite3
from typing import Any, Protocol

POSTGRES_SCHEMES = ("postgres://", "postgresql://")


class StorageNotSupported(ValueError):
    """The requested backend does not exist in this build."""


# The form of core's database (ADR-0025). Raise it with a change after which older code must not open the database: a
# column that changes, or a table or trigger that older code would leave wrong. A new table or index that older code
# can ignore does not need it. A database without a marker was written before there was one, and is version 1.
SCHEMA_VERSION = 1
SCHEMA_KEY = "schema_version"  # in the `settings` table


class SchemaTooNew(ValueError):
    """The database was written by newer code. The message is a fixed text with whole numbers, safe to print."""


def check_schema(stored: str | None) -> bool:
    """`stored`: the marker, or None if there is none. True if it has to be written. Raises SchemaTooNew."""
    if stored is None:
        return True
    version = int(stored) if stored.isascii() and stored.isdigit() and len(stored) < 10 else None
    if version is None or version > SCHEMA_VERSION:
        raise SchemaTooNew(
            f"this database has schema version {'unknown' if version is None else version} and this version of "
            f"SignalWeave reads up to {SCHEMA_VERSION}: a newer version wrote it. Nothing was changed. Start the newer "
            "version again, or go back with scripts/server_upkeep.py rollback (docs/DEPLOYMENT.md)")
    return version < SCHEMA_VERSION


class StoredStateUnreadable(Exception):
    """A record core itself wrote cannot be read back: the store is damaged, whatever event was being handled."""


_PATH = re.compile(r"[a-z_]+(\.[a-z_]+)*")


def _checked(path: str) -> str:
    """JSON paths are code constants; a path is spliced into SQL, so anything else is refused."""
    if not _PATH.fullmatch(path):
        raise ValueError("not a JSON path of this code base")
    return path


class Storage(Protocol):
    name: str  # "sqlite" | "postgres"
    connection: Any  # DB-API-like connection; the dialect is the backend's. Supports `with`, commit, rollback.
    transient_errors: tuple[type[BaseException], ...]  # always the store's fault: disk full, locked, unreachable
    insert_event_sql: str  # insert one event row, ignoring one that exists already
    upsert_setting_sql: str  # (key, value) into `settings`, replacing
    greatest: str  # two-argument "larger of"
    like_op: str  # case-insensitive LIKE

    def is_fault(self, exc: BaseException) -> bool: ...  # the store failed, not the event: do not acknowledge it
    def size_bytes(self) -> int: ...
    def scrub_journal(self) -> None: ...  # deleted row images must not linger in the write-ahead log
    def close(self) -> None: ...
    def begin_write(self, lock: str) -> None: ...  # inside `with connection`: serialise writers that chain on a row
    def begin_snapshot(self) -> None: ...  # inside `with connection`: several reads that see one state
    def jval(self, column: str, path: str) -> str: ...  # SQL for a JSON value, as a Python value (bool, str, number)
    def jtext(self, column: str, path: str) -> str: ...  # SQL for a JSON string, as text
    def rain_flag(self) -> str: ...  # SQL for the stored rain flag of a weather event: NULL, or truthy / falsy


class SqliteStorage:
    name = "sqlite"
    # MemoryError is what sqlite3 raises for SQLITE_NOMEM; an event is at most 64 KB and cannot cause it
    transient_errors: tuple[type[BaseException], ...] = (sqlite3.OperationalError, sqlite3.InternalError, MemoryError)
    insert_event_sql = "INSERT OR IGNORE INTO events VALUES (?,?,?,?,?,?,?,?,?,?,?,?)"
    upsert_setting_sql = "INSERT OR REPLACE INTO settings VALUES (?, ?)"
    greatest = "max"
    like_op = "LIKE"  # case-insensitive for ASCII

    def __init__(self, path: str, schema: str, *, check_same_thread: bool = True):
        self.connection = sqlite3.connect(path, timeout=10, check_same_thread=check_same_thread)
        try:
            mark = check_schema(self._marker())  # before anything is changed
            self.connection.execute("PRAGMA journal_mode=WAL")
            self.connection.execute("PRAGMA secure_delete=ON")  # deleted rows are overwritten, not just unlinked
            self.connection.executescript(schema)
            if mark and self._has_settings():
                with self.connection:
                    self.connection.execute(self.upsert_setting_sql, (SCHEMA_KEY, str(SCHEMA_VERSION)))
        except BaseException:
            self.connection.close()
            raise

    def _has_settings(self) -> bool:
        return bool(self.connection.execute(
            "SELECT 1 FROM sqlite_master WHERE type='table' AND name='settings'").fetchone())

    def _marker(self) -> str | None:
        if not self._has_settings():
            return None
        row = self.connection.execute("SELECT value FROM settings WHERE key=?", (SCHEMA_KEY,)).fetchone()
        return str(row[0]) if row else None

    def is_fault(self, exc: BaseException) -> bool:
        """Damage (SQLITE_CORRUPT, SQLITE_NOTADB) is raised as DatabaseError itself. Its other subclasses can be the
        event's doing (a value that cannot be bound, too large, breaks a constraint) and must end in a rejection."""
        return isinstance(exc, self.transient_errors) or type(exc) is sqlite3.DatabaseError

    def size_bytes(self) -> int:
        (pages,) = self.connection.execute("PRAGMA page_count").fetchone()
        (size,) = self.connection.execute("PRAGMA page_size").fetchone()
        return pages * size

    def scrub_journal(self) -> None:
        # secure_delete cleans the database file; old row images linger in the WAL until truncated
        self.connection.execute("PRAGMA wal_checkpoint(TRUNCATE)")

    def close(self) -> None:
        self.connection.close()

    def begin_write(self, lock: str) -> None:
        if not self.connection.in_transaction:  # IMMEDIATE: two processes cannot chain from the same predecessor
            self.connection.execute("BEGIN IMMEDIATE")

    def begin_snapshot(self) -> None:
        if not self.connection.in_transaction:
            self.connection.execute("BEGIN")

    def jval(self, column: str, path: str) -> str:
        return f"json_extract({column}, '$.{_checked(path)}')"

    jtext = jval

    def rain_flag(self) -> str:
        return self.jval("body", "metadata.raining")


def open_storage(target: str, schema: str, *, check_same_thread: bool = True) -> Storage:
    """`target` is a SQLite path or ':memory:', or an EXPERIMENTAL `postgres://` address (needs the `pg` extra;
    the password comes from PGPASSWORD or a password file, not from the address)."""
    if target.lower().startswith(POSTGRES_SCHEMES):
        try:
            from .storage_pg import PgStorage
        except ImportError as exc:  # psycopg is not installed
            raise StorageNotSupported("PostgreSQL needs the optional driver: pip install 'signalweave[pg]'") from exc
        return PgStorage(target)
    return SqliteStorage(target, schema, check_same_thread=check_same_thread)
