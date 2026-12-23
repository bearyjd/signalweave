"""EXPERIMENTAL PostgreSQL backend of core (ADR-0017). Off unless a `postgres://` address is given and the optional
`pg` extra (psycopg 3) is installed. SQLite stays the default and the only backend that is `proven`.

What differs from SQLite, and how it is covered:
- The queries of `service.py` keep their SQLite form with `?` placeholders; `PgConnection` rewrites `?` to `%s` and
  mimics the part of sqlite3's transaction behaviour that core relies on (a transaction opens before the first
  INSERT/UPDATE/DELETE; `with connection` commits or rolls back; reads outside one are not held open).
- Text columns use the "C" collation, so that order and range tests on timestamps and event types are bytewise, as
  in SQLite, whatever the locale of the server.
- `events` gets a `rowid` column (a sequence) because core orders node reports by arrival.
- The rain rollup (ADR-0015) is two row triggers calling plpgsql functions; unreadable bodies count as no flag.
- `BEGIN IMMEDIATE` becomes a transaction-level advisory lock, so that the audit chain, the command queue and the
  backfill have one writer at a time.
- NOT equivalent: SQLite's `secure_delete` and WAL truncation. Here a delete leaves dead tuples until VACUUM, and old
  row images stay in write-ahead log segments, replicas and backups, which core cannot reach. Do not rely on
  this backend for erasure promises. See docs/ARCHITECTURE.md, ADR-0017.
- A connection the server dropped is replaced at the next statement outside a transaction; the transaction that
  was open on it fails (OperationalError: not acknowledged, the edge retries). Not done: connection pooling, TLS
  settings beyond what libpq reads from the address and environment, and any measurement of speed.
"""
from __future__ import annotations

import logging
from typing import Any

import psycopg
import psycopg.conninfo

from .storage import SCHEMA_KEY, SCHEMA_VERSION, StoredStateUnreadable, _checked, check_schema

log = logging.getLogger("signalweave.core")

# one number per kind of writer; held until the end of the transaction
LOCKS = {"schema": 0x5357_0001, "audit": 0x5357_0002, "commands": 0x5357_0003, "backfill": 0x5357_0004,
         "attention": 0x5357_0005, "walktest": 0x5357_0006}
WRITES = ("INSERT", "UPDATE", "DELETE")
LOCK_TIMEOUT = "10s"  # SQLite's busy timeout is 10 s as well

PG_SCHEMA = '''
CREATE TABLE IF NOT EXISTS events (
  event_id TEXT COLLATE "C" NOT NULL, ts TEXT COLLATE "C" NOT NULL, node_id TEXT COLLATE "C" NOT NULL,
  sensor_id TEXT COLLATE "C" NOT NULL, event_type TEXT COLLATE "C" NOT NULL, stage TEXT COLLATE "C" NOT NULL,
  zone TEXT COLLATE "C", retention TEXT COLLATE "C" NOT NULL, privacy TEXT COLLATE "C" NOT NULL,
  synthetic INTEGER NOT NULL, received_at TEXT COLLATE "C" NOT NULL, body TEXT NOT NULL,
  rowid BIGSERIAL,
  PRIMARY KEY (node_id, event_id));
CREATE INDEX IF NOT EXISTS ix_events_ts ON events(ts);
CREATE INDEX IF NOT EXISTS ix_events_expiry ON events(retention, ts)
  WHERE event_type NOT IN ('sensor.health', 'node.status');
CREATE INDEX IF NOT EXISTS ix_events_report_expiry ON events(retention, substr(received_at, 1, 19))
  WHERE event_type IN ('sensor.health', 'node.status');
CREATE INDEX IF NOT EXISTS ix_events_received ON events(substr(received_at, 1, 19));
CREATE INDEX IF NOT EXISTS ix_events_type_ts ON events(event_type, ts);
CREATE INDEX IF NOT EXISTS ix_events_type_ts_syn ON events(event_type, ts, synthetic);
CREATE INDEX IF NOT EXISTS ix_events_status ON events(node_id, sensor_id) WHERE event_type='node.status';
CREATE INDEX IF NOT EXISTS ix_events_health ON events(node_id, sensor_id, rowid) WHERE event_type='sensor.health';
CREATE INDEX IF NOT EXISTS ix_events_sensor ON events(node_id, sensor_id, rowid);
CREATE INDEX IF NOT EXISTS ix_events_sensor_ts ON events(node_id, sensor_id, ts);
CREATE TABLE IF NOT EXISTS audit (
  id BIGSERIAL PRIMARY KEY, at TEXT COLLATE "C" NOT NULL, kind TEXT COLLATE "C" NOT NULL,
  detail TEXT NOT NULL, hash TEXT NOT NULL);
CREATE TABLE IF NOT EXISTS settings (key TEXT COLLATE "C" PRIMARY KEY, value TEXT NOT NULL);
CREATE TABLE IF NOT EXISTS node_commands (
  seq BIGINT NOT NULL, node_id TEXT COLLATE "C" NOT NULL, settings TEXT NOT NULL, issued TEXT COLLATE "C" NOT NULL,
  expires TEXT COLLATE "C" NOT NULL, actor TEXT NOT NULL, state TEXT COLLATE "C" NOT NULL, reason TEXT,
  published_at TEXT, PRIMARY KEY (node_id, seq));
CREATE TABLE IF NOT EXISTS node_command_meta (
  node_id TEXT COLLATE "C" NOT NULL, seq BIGINT NOT NULL, previous TEXT, reverts BIGINT,
  PRIMARY KEY (node_id, seq));
CREATE TABLE IF NOT EXISTS presence_withdrawals (
  node_id TEXT COLLATE "C" NOT NULL, ref TEXT COLLATE "C" NOT NULL, ts TEXT COLLATE "C" NOT NULL,
  PRIMARY KEY (node_id, ref));
CREATE TABLE IF NOT EXISTS attention_issues (
  issue_id TEXT COLLATE "C" PRIMARY KEY, node_id TEXT COLLATE "C" NOT NULL, sensor_id TEXT COLLATE "C" NOT NULL,
  cause TEXT COLLATE "C" NOT NULL, severity TEXT COLLATE "C" NOT NULL, first_seen TEXT COLLATE "C" NOT NULL,
  clear_since TEXT COLLATE "C");
CREATE TABLE IF NOT EXISTS attention_ignored (
  issue_id TEXT COLLATE "C" PRIMARY KEY, actor TEXT NOT NULL, at TEXT COLLATE "C" NOT NULL,
  expires TEXT COLLATE "C" NOT NULL);
CREATE TABLE IF NOT EXISTS attention_maintenance (
  node_id TEXT COLLATE "C" NOT NULL, sensor_id TEXT COLLATE "C" NOT NULL, actor TEXT NOT NULL,
  at TEXT COLLATE "C" NOT NULL, expires TEXT COLLATE "C" NOT NULL, PRIMARY KEY (node_id, sensor_id));
CREATE TABLE IF NOT EXISTS attention_forgotten (
  node_id TEXT COLLATE "C" PRIMARY KEY, actor TEXT NOT NULL, at TEXT COLLATE "C" NOT NULL);
CREATE TABLE IF NOT EXISTS rollup_weather (
  bucket TEXT COLLATE "C" PRIMARY KEY, observations BIGINT NOT NULL, raining BIGINT NOT NULL);

-- the rain flag of a weather event body as 1 or 0 (what Python's bool() makes of it); NULL if it has none or the
-- body cannot be read, so that no body can make an insert, a delete or the backfill fail (ADR-0015)
CREATE OR REPLACE FUNCTION sw_rain_flag(body text) RETURNS integer LANGUAGE plpgsql IMMUTABLE AS $$
DECLARE v jsonb;
BEGIN
  v := body::jsonb #> '{metadata,raining}';
  IF v IS NULL THEN RETURN NULL; END IF;
  CASE jsonb_typeof(v)
    WHEN 'null' THEN RETURN NULL;
    WHEN 'boolean' THEN RETURN CASE WHEN v = 'true'::jsonb THEN 1 ELSE 0 END;
    WHEN 'number' THEN RETURN CASE WHEN (v #>> '{}')::numeric = 0 THEN 0 ELSE 1 END;
    WHEN 'string' THEN RETURN CASE WHEN (v #>> '{}') = '' THEN 0 ELSE 1 END;
    ELSE RETURN 1;
  END CASE;
EXCEPTION WHEN others THEN
  RETURN NULL;
END $$;

-- start of the 15-minute bucket of a fixed-width timestamp, in the same form
CREATE OR REPLACE FUNCTION sw_bucket(ts text) RETURNS text LANGUAGE sql IMMUTABLE AS $$
  SELECT substr(ts, 1, 14) || lpad(((substr(ts, 15, 2)::int / 15) * 15)::text, 2, '0') || ':00.000000Z'
$$;

CREATE OR REPLACE FUNCTION sw_rollup_add() RETURNS trigger LANGUAGE plpgsql AS $$
DECLARE flag integer;
BEGIN
  IF NEW.event_type = 'weather.observation' THEN
    flag := sw_rain_flag(NEW.body);
    IF flag IS NOT NULL THEN
      INSERT INTO rollup_weather AS r VALUES (sw_bucket(NEW.ts), 1, flag)
      ON CONFLICT (bucket) DO UPDATE SET observations = r.observations + 1, raining = r.raining + EXCLUDED.raining;
    END IF;
  END IF;
  RETURN NULL;
END $$;

CREATE OR REPLACE FUNCTION sw_rollup_remove() RETURNS trigger LANGUAGE plpgsql AS $$
DECLARE flag integer;
BEGIN
  IF OLD.event_type = 'weather.observation' THEN
    flag := sw_rain_flag(OLD.body);
    IF flag IS NOT NULL THEN
      UPDATE rollup_weather SET observations = observations - 1, raining = raining - flag
      WHERE bucket = sw_bucket(OLD.ts);
      DELETE FROM rollup_weather WHERE bucket = sw_bucket(OLD.ts) AND observations <= 0;
    END IF;
  END IF;
  RETURN NULL;
END $$;

CREATE OR REPLACE TRIGGER rollup_weather_add AFTER INSERT ON events
  FOR EACH ROW EXECUTE FUNCTION sw_rollup_add();
CREATE OR REPLACE TRIGGER rollup_weather_remove AFTER DELETE ON events
  FOR EACH ROW EXECUTE FUNCTION sw_rollup_remove();
'''

ROLLUP_FROM_EVENTS = ("SELECT sw_bucket(ts), COUNT(*), SUM(sw_rain_flag(body))::bigint FROM events "
                      "WHERE event_type = 'weather.observation' AND sw_rain_flag(body) IS NOT NULL "
                      "GROUP BY sw_bucket(ts) ORDER BY sw_bucket(ts) COLLATE \"C\"")

# the same answer as the SQLite statement of CoreService.rain_by_bucket, same parameters
RAIN_BY_BUCKET = (
    "SELECT * FROM (SELECT ?::text AS bucket, COUNT(*) AS n, COALESCE(SUM(sw_rain_flag(body)), 0)::bigint AS r "
    "FROM events WHERE event_type='weather.observation' AND ts>=? AND ts<? AND sw_rain_flag(body) IS NOT NULL) a "
    "WHERE n>0 UNION ALL SELECT bucket, observations, raining FROM rollup_weather WHERE bucket>=? ORDER BY 1")


class PgConnection:
    """The sqlite3.Connection surface that core uses, over psycopg. Autocommit underneath, transactions by hand."""

    def __init__(self, dsn: str):
        self._dsn = dsn
        self._in_tx = False
        self._conn = self._connect()

    def _connect(self) -> psycopg.Connection:
        """libpq and psycopg quote the address in some errors (a malformed one is echoed whole, password
        included): say what is wrong without it."""
        try:
            conn = psycopg.connect(self._dsn, autocommit=True, connect_timeout=10)
        except psycopg.ProgrammingError:
            raise ValueError("the PostgreSQL address cannot be parsed") from None
        except psycopg.OperationalError as exc:
            text = str(exc)
            try:
                secrets = [self._dsn, psycopg.conninfo.conninfo_to_dict(self._dsn).get("password") or ""]
            except psycopg.Error:
                secrets = [self._dsn]
            for secret in secrets:
                text = text.replace(secret, "<redacted>") if secret else text
            raise psycopg.OperationalError(text) from None
        try:
            conn.execute(f"SET lock_timeout = '{LOCK_TIMEOUT}'")
        except BaseException:
            conn.close()  # not left open when the first statement fails
            raise
        return conn

    def _ensure(self) -> None:
        """A connection that the server dropped between two transactions (restart, idle timeout, failover) is
        replaced; inside a transaction the error stands and the caller's rollback comes first."""
        if not self._in_tx and (self._conn.closed or self._conn.broken):
            self._conn = self._connect()

    @property
    def in_transaction(self) -> bool:
        return self._in_tx

    def execute(self, sql: str, args: Any = None) -> psycopg.Cursor:
        self._ensure()
        if args is not None:  # `?` is SQLite's placeholder; a literal % has to be doubled for psycopg
            sql = sql.replace("%", "%%").replace("?", "%s")
        if not self._in_tx and sql.lstrip()[:6].upper() in WRITES:  # sqlite3 opens one before DML
            self._begin()
        return self._conn.execute(sql, args)

    def executemany(self, sql: str, rows: Any) -> None:
        self._ensure()
        if not self._in_tx:
            self._begin()
        with self._conn.cursor() as cur:
            cur.executemany(sql.replace("%", "%%").replace("?", "%s"), rows)

    def _begin(self, mode: str = "BEGIN") -> None:
        self._ensure()
        self._conn.execute(mode)
        self._in_tx = True

    def begin(self, mode: str = "BEGIN") -> None:
        if not self._in_tx:
            self._begin(mode)

    def commit(self) -> None:
        if self._in_tx:
            try:
                self._conn.execute("COMMIT")
            finally:
                self._in_tx = False

    def rollback(self) -> None:
        if self._in_tx:
            try:
                if not self._conn.closed:
                    self._conn.execute("ROLLBACK")
            except psycopg.Error:  # a dead connection has nothing left to roll back; the next call says so
                pass
            finally:
                self._in_tx = False

    def __enter__(self) -> PgConnection:
        return self

    def __exit__(self, exc_type, exc, tb) -> None:
        if exc_type is None:
            self.commit()
        else:
            self.rollback()

    def close(self) -> None:
        self.rollback()
        self._conn.close()


class PgStorage:
    name = "postgres"
    # lost link, disk full, lock wait; InternalError is a damaged table or index (XX001, XX002) or a read-only standby
    transient_errors: tuple[type[BaseException], ...] = (psycopg.OperationalError, psycopg.InternalError, MemoryError)
    insert_event_sql = "INSERT INTO events VALUES (?,?,?,?,?,?,?,?,?,?,?,?) ON CONFLICT DO NOTHING"
    upsert_setting_sql = "INSERT INTO settings VALUES (?, ?) ON CONFLICT (key) DO UPDATE SET value = EXCLUDED.value"
    greatest = "GREATEST"
    like_op = "ILIKE"
    rollup_from_events = ROLLUP_FROM_EVENTS
    rain_by_bucket_sql = RAIN_BY_BUCKET

    def __init__(self, dsn: str):
        log.warning("PostgreSQL storage is EXPERIMENTAL (ADR-0017): not measured, and a delete is not scrubbed")
        self.connection = PgConnection(dsn)
        try:
            with self.connection:  # concurrent openers (core, API) take turns creating the schema
                self.connection.begin()
                self.connection.execute("SELECT pg_advisory_xact_lock(?)", (LOCKS["schema"],))
                mark = check_schema(self._marker())  # before anything is changed
                self.connection.execute(PG_SCHEMA)
                if mark:
                    self.connection.execute(self.upsert_setting_sql, (SCHEMA_KEY, str(SCHEMA_VERSION)))
        except BaseException:
            self.connection.close()
            raise

    def _marker(self) -> str | None:
        if self.connection.execute("SELECT to_regclass('settings')").fetchone()[0] is None:
            return None
        row = self.connection.execute("SELECT value FROM settings WHERE key=?", (SCHEMA_KEY,)).fetchone()
        return row[0] if row else None

    def is_fault(self, exc: BaseException) -> bool:
        """As SqliteStorage.is_fault. Two exceptions to the class of the error: a value over a limit of the server
        (SQLSTATE class 54, an OperationalError) is the event's fault, and a table that is gone or not readable by
        this account (ProgrammingError) is not. SQLite reports a missing table as an OperationalError."""
        state = getattr(exc, "sqlstate", None) or ""
        if state.startswith("54"):
            return False
        return (isinstance(exc, self.transient_errors) or type(exc) is psycopg.DatabaseError
                or state in ("42P01", "42501"))

    def fault_kind(self, exc: BaseException) -> str:
        """As sqlite_fault_kind, by SQLSTATE: a lock wait or a deadlock is "busy", a damaged table or index is not."""
        state = getattr(exc, "sqlstate", None) or ""
        if isinstance(exc, StoredStateUnreadable) or state in ("XX001", "XX002"):
            return "damaged"
        if state == "42P01":  # no such table
            return "software"
        return "busy" if state in ("55P03", "40P01", "40001") else "unwritable"

    def reusable_bytes(self) -> int | None:
        return None  # it needs an extension (pgstattuple) to tell

    def free_bytes(self) -> int | None:
        return None  # the server may be on another host, and does not say

    def size_bytes(self) -> int:
        return self.connection.execute("SELECT pg_database_size(current_database())").fetchone()[0]

    def scrub_journal(self) -> None:
        """Weaker than SQLite's: VACUUM frees the space of deleted rows for reuse but does not overwrite it, and
        write-ahead log segments, replicas and backups are outside core's reach."""
        # parallel workers of a VACUUM need shared memory; a container's default /dev/shm (64 MB) is too small for a
        # year of events and the sweep then fails with DiskFull, so VACUUM runs in this process alone
        self.connection.execute("SET max_parallel_maintenance_workers = 0")
        for table in ("events", "audit", "node_commands", "presence_withdrawals", "rollup_weather"):
            self.connection.execute(f"VACUUM {table}")

    def close(self) -> None:
        self.connection.close()

    def begin_write(self, lock: str) -> None:
        self.connection.begin()
        self.connection.execute("SELECT pg_advisory_xact_lock(?)", (LOCKS[lock],))

    def begin_snapshot(self) -> None:
        self.connection.begin("BEGIN ISOLATION LEVEL REPEATABLE READ READ ONLY")

    def jval(self, column: str, path: str) -> str:
        return f"({column}::jsonb #> '{{{_checked(path).replace('.', ',')}}}')"  # psycopg returns the parsed value

    def jtext(self, column: str, path: str) -> str:
        return f"({column}::jsonb #>> '{{{_checked(path).replace('.', ',')}}}')"

    def rain_flag(self) -> str:
        return "sw_rain_flag(body)"
