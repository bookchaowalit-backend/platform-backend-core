"""Storage for the API product kit: one interface, a SQLite adapter and a PostgreSQL adapter.

Tables (all prefixed ``apikit_``, additive only; schema version in ``apikit_schema``):
- ``apikit_quota``: one counter per product, key id, period ('minute'/'day') and bucket;
- ``apikit_usage_events``: append-only, one row per key per billable call, unique (product, key_id, operation,
  request_id);
- ``apikit_usage_daily``: daily rollup, rebuilt from the events (derived, safe to rebuild);
- ``apikit_audit``: append-only admin/security events, hash-chained per product;
- ``apikit_forward_cursor``: per product and stream ('usage'/'audit'), the last ``seq`` a forwarder delivered
  downstream (schema version 2). It only moves forward.
Append-only is enforced by triggers in both dialects (usage rows may only increase ``duplicates``).
"""
import sqlite3
import threading
import time
from collections.abc import Callable, Iterator, Sequence
from contextlib import AbstractContextManager, contextmanager
from typing import Any, Protocol

SCHEMA_VERSION = 2

_GUARDED_USAGE_COLUMNS = ('seq', 'event_id', 'product', 'key_id', 'operation', 'units', 'status', 'request_id',
                          'occurred_at', 'day')

SQLITE_STATEMENTS: tuple[str, ...] = (
    'CREATE TABLE IF NOT EXISTS apikit_schema (version INTEGER PRIMARY KEY, applied_at TEXT NOT NULL)',
    """CREATE TABLE IF NOT EXISTS apikit_quota (
    product TEXT NOT NULL, key_id TEXT NOT NULL, period TEXT NOT NULL, bucket TEXT NOT NULL,
    used INTEGER NOT NULL DEFAULT 0, updated_at REAL NOT NULL,
    PRIMARY KEY (product, key_id, period, bucket))""",
    """CREATE TABLE IF NOT EXISTS apikit_usage_events (
    seq INTEGER PRIMARY KEY AUTOINCREMENT, event_id TEXT NOT NULL UNIQUE,
    product TEXT NOT NULL, key_id TEXT NOT NULL, operation TEXT NOT NULL, units INTEGER NOT NULL,
    status INTEGER NOT NULL, request_id TEXT NOT NULL, occurred_at TEXT NOT NULL, day TEXT NOT NULL,
    duplicates INTEGER NOT NULL DEFAULT 0, UNIQUE (product, key_id, operation, request_id))""",
    'CREATE INDEX IF NOT EXISTS apikit_usage_events_day ON apikit_usage_events (product, day)',
    """CREATE TABLE IF NOT EXISTS apikit_usage_daily (
    product TEXT NOT NULL, day TEXT NOT NULL, key_id TEXT NOT NULL, operation TEXT NOT NULL,
    status_class INTEGER NOT NULL, calls INTEGER NOT NULL, units INTEGER NOT NULL, duplicates INTEGER NOT NULL,
    PRIMARY KEY (product, day, key_id, operation, status_class))""",
    """CREATE TABLE IF NOT EXISTS apikit_audit (
    seq INTEGER PRIMARY KEY AUTOINCREMENT, event_id TEXT NOT NULL UNIQUE, product TEXT NOT NULL,
    occurred_at TEXT NOT NULL, actor TEXT NOT NULL, action TEXT NOT NULL, target TEXT, outcome TEXT NOT NULL,
    request_id TEXT, detail TEXT NOT NULL, prev_hash TEXT NOT NULL, hash TEXT NOT NULL)""",
    'CREATE INDEX IF NOT EXISTS apikit_audit_product ON apikit_audit (product, seq)',
    """CREATE TRIGGER IF NOT EXISTS apikit_audit_no_update BEFORE UPDATE ON apikit_audit
    BEGIN SELECT RAISE(ABORT, 'apikit_audit is append-only'); END""",
    """CREATE TRIGGER IF NOT EXISTS apikit_audit_no_delete BEFORE DELETE ON apikit_audit
    BEGIN SELECT RAISE(ABORT, 'apikit_audit is append-only'); END""",
    """CREATE TRIGGER IF NOT EXISTS apikit_usage_no_delete BEFORE DELETE ON apikit_usage_events
    BEGIN SELECT RAISE(ABORT, 'apikit_usage_events is append-only'); END""",
    """CREATE TRIGGER IF NOT EXISTS apikit_usage_only_duplicates BEFORE UPDATE ON apikit_usage_events
    WHEN """ + ' OR '.join(f'NEW.{c} IS NOT OLD.{c}' for c in _GUARDED_USAGE_COLUMNS) + """
      OR NEW.duplicates < OLD.duplicates
    BEGIN SELECT RAISE(ABORT, 'apikit_usage_events is append-only'); END""",
    """CREATE TABLE IF NOT EXISTS apikit_forward_cursor (
    product TEXT NOT NULL, stream TEXT NOT NULL, seq INTEGER NOT NULL DEFAULT 0, updated_at TEXT NOT NULL,
    PRIMARY KEY (product, stream))""",
    *(f"INSERT OR IGNORE INTO apikit_schema (version, applied_at) VALUES ({v}, "
      "strftime('%Y-%m-%dT%H:%M:%SZ', 'now'))" for v in range(1, SCHEMA_VERSION + 1)),
)

POSTGRES_SCHEMA = """
CREATE TABLE IF NOT EXISTS apikit_schema (version INTEGER PRIMARY KEY, applied_at TIMESTAMPTZ NOT NULL DEFAULT now());
CREATE TABLE IF NOT EXISTS apikit_quota (
    product TEXT NOT NULL, key_id TEXT NOT NULL, period TEXT NOT NULL, bucket TEXT NOT NULL,
    used BIGINT NOT NULL DEFAULT 0, updated_at DOUBLE PRECISION NOT NULL,
    PRIMARY KEY (product, key_id, period, bucket));
CREATE TABLE IF NOT EXISTS apikit_usage_events (
    seq BIGINT GENERATED ALWAYS AS IDENTITY PRIMARY KEY, event_id TEXT NOT NULL UNIQUE,
    product TEXT NOT NULL, key_id TEXT NOT NULL, operation TEXT NOT NULL, units BIGINT NOT NULL,
    status INTEGER NOT NULL, request_id TEXT NOT NULL, occurred_at TEXT NOT NULL, day TEXT NOT NULL,
    duplicates BIGINT NOT NULL DEFAULT 0, UNIQUE (product, key_id, operation, request_id));
CREATE INDEX IF NOT EXISTS apikit_usage_events_day ON apikit_usage_events (product, day);
CREATE TABLE IF NOT EXISTS apikit_usage_daily (
    product TEXT NOT NULL, day TEXT NOT NULL, key_id TEXT NOT NULL, operation TEXT NOT NULL,
    status_class INTEGER NOT NULL, calls BIGINT NOT NULL, units BIGINT NOT NULL, duplicates BIGINT NOT NULL,
    PRIMARY KEY (product, day, key_id, operation, status_class));
CREATE TABLE IF NOT EXISTS apikit_audit (
    seq BIGINT GENERATED ALWAYS AS IDENTITY PRIMARY KEY, event_id TEXT NOT NULL UNIQUE, product TEXT NOT NULL,
    occurred_at TEXT NOT NULL, actor TEXT NOT NULL, action TEXT NOT NULL, target TEXT, outcome TEXT NOT NULL,
    request_id TEXT, detail TEXT NOT NULL, prev_hash TEXT NOT NULL, hash TEXT NOT NULL);
CREATE INDEX IF NOT EXISTS apikit_audit_product ON apikit_audit (product, seq);
CREATE OR REPLACE FUNCTION apikit_append_only() RETURNS trigger LANGUAGE plpgsql AS $$
BEGIN RAISE EXCEPTION '% is append-only', TG_TABLE_NAME; END $$;
CREATE OR REPLACE FUNCTION apikit_usage_guard() RETURNS trigger LANGUAGE plpgsql AS $$
BEGIN
  IF (NEW.seq, NEW.event_id, NEW.product, NEW.key_id, NEW.operation, NEW.units, NEW.status, NEW.request_id,
      NEW.occurred_at, NEW.day) IS DISTINCT FROM (OLD.seq, OLD.event_id, OLD.product, OLD.key_id, OLD.operation,
      OLD.units, OLD.status, OLD.request_id, OLD.occurred_at, OLD.day) OR NEW.duplicates < OLD.duplicates THEN
    RAISE EXCEPTION 'apikit_usage_events is append-only';
  END IF;
  RETURN NEW;
END $$;
CREATE OR REPLACE TRIGGER apikit_audit_append_only BEFORE UPDATE OR DELETE ON apikit_audit
    FOR EACH ROW EXECUTE FUNCTION apikit_append_only();
CREATE OR REPLACE TRIGGER apikit_usage_no_delete BEFORE DELETE ON apikit_usage_events
    FOR EACH ROW EXECUTE FUNCTION apikit_append_only();
CREATE OR REPLACE TRIGGER apikit_usage_only_duplicates BEFORE UPDATE ON apikit_usage_events
    FOR EACH ROW EXECUTE FUNCTION apikit_usage_guard();
CREATE TABLE IF NOT EXISTS apikit_forward_cursor (
    product TEXT NOT NULL, stream TEXT NOT NULL, seq BIGINT NOT NULL DEFAULT 0, updated_at TEXT NOT NULL,
    PRIMARY KEY (product, stream));
INSERT INTO apikit_schema (version) VALUES (1), (2) ON CONFLICT DO NOTHING;
"""

USAGE_COLUMNS = ('seq', 'event_id', 'product', 'key_id', 'operation', 'units', 'status', 'request_id',
                 'occurred_at', 'day', 'duplicates')
AUDIT_COLUMNS = ('seq', 'event_id', 'product', 'occurred_at', 'actor', 'action', 'target', 'outcome',
                 'request_id', 'detail', 'prev_hash', 'hash')
GENESIS = '0' * 64


class QuotaStore(Protocol):
    def quota_consume(self, product: str, key_id: str, checks: Sequence[tuple[str, str, int, int]],
                      now: float) -> tuple[bool, str | None, dict[str, int]]: ...
    def quota_used(self, product: str, key_id: str, period: str, bucket: str) -> int: ...
    def quota_reset(self, product: str, key_id: str | None = None) -> None: ...
    def quota_prune(self, product: str, period: str, before_bucket: str) -> int: ...


class UsageStore(Protocol):
    def usage_insert(self, event: dict[str, Any]) -> bool: ...
    def usage_rollup(self, product: str, day: str) -> list[tuple]: ...
    def usage_export(self, product: str, after_seq: int, limit: int) -> list[tuple]: ...


class AuditStore(Protocol):
    def audit_append(self, product: str, build: Callable[[str], dict[str, Any]]) -> tuple: ...
    def audit_list(self, product: str, after_seq: int, limit: int) -> list[tuple]: ...


class CursorStore(Protocol):
    def cursor_get(self, product: str, stream: str) -> int: ...
    def cursor_set(self, product: str, stream: str, seq: int) -> int: ...


class Store(QuotaStore, UsageStore, AuditStore, CursorStore, Protocol):
    """Everything the kit needs from storage. Both SQL adapters implement all of it."""

    def migrate(self) -> None: ...


class _Refused(Exception):
    def __init__(self, period: str):
        super().__init__(period)
        self.period = period


class _SQLStore:
    """Shared SQL for both dialects. SQL is written with ``?``; the Postgres adapter swaps in ``%s``."""

    placeholder = '?'

    def _tx(self) -> AbstractContextManager[Any]:
        raise NotImplementedError

    def _audit_lock(self, conn: Any, product: str) -> None:
        """Serialise chain appends per product (SQLite: BEGIN IMMEDIATE already does)."""

    def _x(self, conn: Any, sql: str, args: Sequence[Any] = ()) -> Any:
        if self.placeholder != '?':
            sql = sql.replace('?', self.placeholder)
        return conn.execute(sql, tuple(args))

    # --- quota -------------------------------------------------------------------------------------------

    def quota_consume(self, product: str, key_id: str, checks: Sequence[tuple[str, str, int, int]],
                      now: float) -> tuple[bool, str | None, dict[str, int]]:
        """Add ``units`` to every (period, bucket) when all stay within their limit, else change nothing.

        Returns (allowed, the first period that refused, used per period after the call or as it stands).
        """
        try:
            with self._tx() as c:
                used: dict[str, int] = {}
                for period, bucket, limit, units in checks:
                    self._x(c, 'INSERT INTO apikit_quota (product, key_id, period, bucket, used, updated_at) '
                               'VALUES (?, ?, ?, ?, 0, ?) ON CONFLICT (product, key_id, period, bucket) DO NOTHING',
                            (product, key_id, period, bucket, now))
                    row = self._x(c, 'UPDATE apikit_quota SET used = used + ?, updated_at = ? WHERE product = ? '
                                     'AND key_id = ? AND period = ? AND bucket = ? AND used + ? <= ? RETURNING used',
                                  (units, now, product, key_id, period, bucket, units, limit)).fetchone()
                    if row is None:
                        raise _Refused(period)
                    used[period] = int(row[0])
                return True, None, used
        except _Refused as refused:
            current = {p: self.quota_used(product, key_id, p, b) for p, b, _, _ in checks}
            return False, refused.period, current

    def quota_used(self, product: str, key_id: str, period: str, bucket: str) -> int:
        with self._tx() as c:
            row = self._x(c, 'SELECT used FROM apikit_quota WHERE product = ? AND key_id = ? AND period = ? '
                             'AND bucket = ?', (product, key_id, period, bucket)).fetchone()
        return int(row[0]) if row else 0

    def quota_reset(self, product: str, key_id: str | None = None) -> None:
        with self._tx() as c:
            if key_id is None:
                self._x(c, 'DELETE FROM apikit_quota WHERE product = ?', (product,))
            else:
                self._x(c, 'DELETE FROM apikit_quota WHERE product = ? AND key_id = ?', (product, key_id))

    def quota_prune(self, product: str, period: str, before_bucket: str) -> int:
        with self._tx() as c:
            cur = self._x(c, 'DELETE FROM apikit_quota WHERE product = ? AND period = ? AND bucket < ?',
                          (product, period, before_bucket))
            return int(cur.rowcount or 0)

    # --- usage -------------------------------------------------------------------------------------------

    def usage_insert(self, event: dict[str, Any]) -> bool:
        """True for a new event; False when (product, key_id, operation, request_id) exists (duplicates goes up)."""
        with self._tx() as c:
            row = self._x(c, 'INSERT INTO apikit_usage_events (event_id, product, key_id, operation, units, status, '
                             'request_id, occurred_at, day) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?) '
                             'ON CONFLICT (product, key_id, operation, request_id) DO NOTHING RETURNING seq',
                          tuple(event[k] for k in ('event_id', 'product', 'key_id', 'operation', 'units', 'status',
                                                   'request_id', 'occurred_at', 'day'))).fetchone()
            if row is not None:
                return True
            self._x(c, 'UPDATE apikit_usage_events SET duplicates = duplicates + 1 WHERE product = ? AND key_id = ? '
                       'AND operation = ? AND request_id = ?',
                    (event['product'], event['key_id'], event['operation'], event['request_id']))
            return False

    def usage_rollup(self, product: str, day: str) -> list[tuple]:
        with self._tx() as c:
            self._x(c, 'DELETE FROM apikit_usage_daily WHERE product = ? AND day = ?', (product, day))
            self._x(c, 'INSERT INTO apikit_usage_daily (product, day, key_id, operation, status_class, calls, units, '
                       'duplicates) SELECT product, day, key_id, operation, (status / 100) * 100, COUNT(*), '
                       'SUM(units), SUM(duplicates) FROM apikit_usage_events WHERE product = ? AND day = ? '
                       'GROUP BY product, day, key_id, operation, (status / 100) * 100', (product, day))
            rows = self._x(c, 'SELECT key_id, operation, status_class, calls, units, duplicates FROM apikit_usage_daily '
                              'WHERE product = ? AND day = ? ORDER BY key_id, operation, status_class',
                           (product, day)).fetchall()
        return [tuple(r) for r in rows]

    def usage_export(self, product: str, after_seq: int, limit: int) -> list[tuple]:
        with self._tx() as c:
            rows = self._x(c, f'SELECT {", ".join(USAGE_COLUMNS)} FROM apikit_usage_events WHERE product = ? '
                              'AND seq > ? ORDER BY seq LIMIT ?', (product, after_seq, limit)).fetchall()
        return [tuple(r) for r in rows]

    # --- audit -------------------------------------------------------------------------------------------

    def audit_append(self, product: str, build: Callable[[str], dict[str, Any]]) -> tuple:
        """``build(prev_hash)`` returns the row (all AUDIT_COLUMNS but seq), computed inside the transaction."""
        with self._tx() as c:
            self._audit_lock(c, product)
            last = self._x(c, 'SELECT hash FROM apikit_audit WHERE product = ? ORDER BY seq DESC LIMIT 1',
                           (product,)).fetchone()
            row = build(last[0] if last else GENESIS)
            cols = AUDIT_COLUMNS[1:]
            seq = self._x(c, f'INSERT INTO apikit_audit ({", ".join(cols)}) VALUES ({", ".join("?" for _ in cols)}) '
                             'RETURNING seq', tuple(row[k] for k in cols)).fetchone()[0]
        return (int(seq), *(row[k] for k in cols))

    def audit_list(self, product: str, after_seq: int, limit: int) -> list[tuple]:
        with self._tx() as c:
            rows = self._x(c, f'SELECT {", ".join(AUDIT_COLUMNS)} FROM apikit_audit WHERE product = ? AND seq > ? '
                              'ORDER BY seq LIMIT ?', (product, after_seq, limit)).fetchall()
        return [tuple(r) for r in rows]


    # --- forward cursors ---------------------------------------------------------------------------------

    def cursor_get(self, product: str, stream: str) -> int:
        with self._tx() as c:
            row = self._x(c, 'SELECT seq FROM apikit_forward_cursor WHERE product = ? AND stream = ?',
                          (product, stream)).fetchone()
        return int(row[0]) if row else 0

    def cursor_set(self, product: str, stream: str, seq: int) -> int:
        """Move the cursor to ``seq`` unless it is already further; returns the stored value."""
        if isinstance(seq, bool) or not isinstance(seq, int) or seq < 0:
            raise ValueError('cursor must be a non-negative integer')
        with self._tx() as c:
            row = self._x(c, 'INSERT INTO apikit_forward_cursor (product, stream, seq, updated_at) VALUES (?, ?, ?, ?) '
                             'ON CONFLICT (product, stream) DO UPDATE SET seq = CASE WHEN excluded.seq > '
                             'apikit_forward_cursor.seq THEN excluded.seq ELSE apikit_forward_cursor.seq END, '
                             'updated_at = excluded.updated_at RETURNING seq',
                          (product, stream, seq, utc_stamp())).fetchone()
        return int(row[0])


class SQLiteStore(_SQLStore):
    """SQLite adapter. Either owns a database file (``path``) or uses the product's own transactions.

    ``transaction`` must be a zero-argument context manager factory yielding a ``sqlite3.Connection`` inside one
    write transaction (``BEGIN IMMEDIATE`` ... ``COMMIT``, rolled back on error). That lets a product keep one
    connection and one lock for its own tables and the kit's. Such a product registers ``schema_sql()`` with its
    own schema step, or calls ``migrate()``.
    """

    def __init__(self, path: str | None = None, *,
                 transaction: Callable[[], AbstractContextManager[sqlite3.Connection]] | None = None) -> None:
        if (path is None) == (transaction is None):
            raise ValueError('give exactly one of path or transaction')
        self._factory = transaction
        self._lock = threading.RLock()
        self._conn: sqlite3.Connection | None = None
        if path is not None:
            self._conn = sqlite3.connect(path, check_same_thread=False, isolation_level=None)
            self._conn.execute('PRAGMA journal_mode=WAL')
            self.migrate()

    @staticmethod
    def schema_sql() -> str:
        return ';\n'.join(SQLITE_STATEMENTS) + ';\n'

    @contextmanager
    def _own_tx(self) -> Iterator[sqlite3.Connection]:
        assert self._conn is not None
        with self._lock:
            self._conn.execute('BEGIN IMMEDIATE')
            try:
                yield self._conn
            except BaseException:
                self._conn.execute('ROLLBACK')
                raise
            self._conn.execute('COMMIT')

    def _tx(self) -> AbstractContextManager[Any]:
        return self._factory() if self._factory is not None else self._own_tx()

    def migrate(self) -> None:
        """Idempotent and additive: CREATE ... IF NOT EXISTS only."""
        with self._tx() as c:
            for statement in SQLITE_STATEMENTS:
                c.execute(statement)

    def close(self) -> None:
        if self._conn is not None:
            self._conn.close()
            self._conn = None


class PostgresStore(_SQLStore):
    """PostgreSQL adapter (psycopg 3 pool). Run ``migrate()`` as an explicit release step, never at startup."""

    placeholder = '%s'

    def __init__(self, dsn: str, *, max_size: int = 4, timeout: float = 10.0) -> None:
        from psycopg_pool import ConnectionPool

        self._pool = ConnectionPool(dsn, min_size=0, max_size=max_size, timeout=timeout, open=True,
                                    check=ConnectionPool.check_connection)

    @contextmanager
    def _tx(self) -> Iterator[Any]:
        with self._pool.connection() as conn, conn.transaction():
            yield conn

    def _audit_lock(self, conn: Any, product: str) -> None:
        conn.execute("SELECT pg_advisory_xact_lock(hashtext('apikit_audit:' || %s))", (product,))

    def migrate(self) -> None:
        with self._tx() as c:
            c.execute("SELECT pg_advisory_xact_lock(hashtext('apikit_migrate'))")
            c.execute(POSTGRES_SCHEMA)

    def close(self) -> None:
        self._pool.close()


class MemoryQuotaStore:
    """In-process quota counters: the fail-open fallback (and a test double). Not durable by design."""

    def __init__(self) -> None:
        self._lock = threading.Lock()
        self._counts: dict[tuple[str, str, str, str], int] = {}

    def quota_consume(self, product: str, key_id: str, checks: Sequence[tuple[str, str, int, int]],
                      now: float) -> tuple[bool, str | None, dict[str, int]]:
        with self._lock:
            for period, bucket, limit, units in checks:
                if self._counts.get((product, key_id, period, bucket), 0) + units > limit:
                    return False, period, {p: self._counts.get((product, key_id, p, b), 0) for p, b, _, _ in checks}
            used = {}
            for period, bucket, _limit, units in checks:
                k = (product, key_id, period, bucket)
                self._counts[k] = used[period] = self._counts.get(k, 0) + units
            return True, None, used

    def quota_used(self, product: str, key_id: str, period: str, bucket: str) -> int:
        with self._lock:
            return self._counts.get((product, key_id, period, bucket), 0)

    def quota_reset(self, product: str, key_id: str | None = None) -> None:
        with self._lock:
            for k in [k for k in self._counts if k[0] == product and (key_id is None or k[1] == key_id)]:
                del self._counts[k]

    def quota_prune(self, product: str, period: str, before_bucket: str) -> int:
        with self._lock:
            old = [k for k in self._counts if k[0] == product and k[2] == period and k[3] < before_bucket]
            for k in old:
                del self._counts[k]
            return len(old)


def utc_stamp(ts: float | None = None) -> str:
    """Fixed-width UTC ISO 8601 with microseconds, so text order is time order."""
    ts = time.time() if ts is None else ts
    return time.strftime('%Y-%m-%dT%H:%M:%S', time.gmtime(ts)) + f'.{int((ts % 1) * 1_000_000):06d}Z'
