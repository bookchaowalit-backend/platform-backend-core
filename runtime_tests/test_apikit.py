"""API product kit: request id, durable quota, idempotent metering, audit and admin separation.

Every storage test runs on SQLite (own file, and through a product's transaction factory, as thai-business-api
uses it) and on PostgreSQL when PLATFORM_TEST_DSN is set (CI provides one).
"""
import logging
import os
import sqlite3
import threading
import time
import types
import uuid
from concurrent.futures import ThreadPoolExecutor
from contextlib import contextmanager
from typing import Any

import jwt
import pytest
from fastapi import APIRouter, Depends, FastAPI, Request
from fastapi.testclient import TestClient

from platform_backend_core.apikit import (
    AdminConfig,
    AdminGuard,
    AdminMode,
    AuditLog,
    MemoryQuotaStore,
    Meter,
    PostgresStore,
    Quota,
    QuotaUnavailable,
    RequestIdLogFilter,
    RequestIdMiddleware,
    SQLiteStore,
    admin_of,
    current_request_id,
    install_log_filter,
    resolve_request_id,
    to_credits_usage,
    to_platform_security,
)
from platform_backend_core.apikit import request_id as rid_module
from platform_backend_core.apikit.store import SQLITE_STATEMENTS

PRODUCT = 'demo-api'


# --- stores ---------------------------------------------------------------------------------------------------

def _sqlite_tx_store(path):
    """A product-owned connection and lock, like thai-business-api's storage.db()."""
    conn = sqlite3.connect(path, check_same_thread=False, isolation_level=None)
    conn.row_factory = sqlite3.Row
    lock = threading.RLock()

    @contextmanager
    def tx():
        with lock:
            conn.execute('BEGIN IMMEDIATE')
            try:
                yield conn
            except BaseException:
                conn.execute('ROLLBACK')
                raise
            conn.execute('COMMIT')

    conn.executescript(SQLiteStore.schema_sql())
    return SQLiteStore(transaction=tx)


@contextmanager
def _postgres():
    admin_dsn = os.environ.get('PLATFORM_TEST_DSN')
    if not admin_dsn:
        pytest.skip('PLATFORM_TEST_DSN required: PostgreSQL adapter not executed')
    from platform_backend_core.testing import temporary_database
    with temporary_database(admin_dsn, prefix='apikit_') as temporary:
        owner = PostgresStore(temporary.admin_dsn)  # migrations run as the owner, as a release step
        owner.migrate()
        owner.migrate()  # idempotent
        owner.close()
        temporary.grant_schema()  # the runtime role gets DML only (no DDL, no RLS bypass)
        store = PostgresStore(temporary.runtime_dsn)
        try:
            yield store, temporary.runtime_dsn
        finally:
            store.close()


@pytest.fixture(params=['sqlite-file', 'sqlite-product-tx', 'postgres'])
def store_env(request, tmp_path):
    """(store, reopen) where reopen() gives a new store on the same data, like a restarted process."""
    path = str(tmp_path / 'kit.db')
    if request.param == 'sqlite-file':
        yield SQLiteStore(path), lambda: SQLiteStore(path)
    elif request.param == 'sqlite-product-tx':
        yield _sqlite_tx_store(path), lambda: _sqlite_tx_store(path)
    else:
        with _postgres() as (store, dsn):
            opened = []

            def reopen():
                opened.append(PostgresStore(dsn))
                return opened[-1]
            yield store, reopen
            for s in opened:
                s.close()


class Clock:
    def __init__(self, now=1_765_000_000.0):  # 2025-12-06T05:46:40Z
        self.now = now

    def __call__(self):
        return self.now


# --- request id -------------------------------------------------------------------------------------------------

def _rid_app(**options):
    app = FastAPI()

    @app.get('/x')
    def x(request: Request):
        logging.getLogger('apikit.test').info('inside')
        return {'state': request.state.request_id, 'ctx': current_request_id()}

    @app.get('/boom')
    def boom():
        raise RuntimeError('unhandled')

    @app.get('/own')
    def own():
        from fastapi.responses import JSONResponse
        return JSONResponse({}, headers={'X-Request-ID': 'app-set'})

    app.add_middleware(RequestIdMiddleware, **options)
    return app


@pytest.mark.parametrize(('headers', 'kept'), [
    ({'X-Request-ID': 'abc-123'}, 'abc-123'),
    ({'X-Correlation-Id': 'corr.1:2'}, 'corr.1:2'),
    ({'X-Request-ID': 'kept', 'X-Correlation-Id': 'alias'}, 'kept'),
    ({'X-Request-ID': 'bad id!', 'X-Correlation-Id': 'alias'}, 'alias'),
])
def test_request_id_accepts_gateway_rule_and_alias(headers, kept):
    r = TestClient(_rid_app()).get('/x', headers=headers)
    assert r.headers['X-Request-ID'] == kept
    assert r.json() == {'state': kept, 'ctx': kept}


CREDENTIAL_LIKE = ['tba_' + 'a' * 20, 'TBA_abc', 'sk_live_' + 'x' * 10, 'rk_test_1', 'pk_1', 'whsec_abc',
                   'eyJhbGciOiJSUzI1NiJ9', 'abcdefghij.klmnopqrstuv.wxyz0123456789ABCDEF',
                   'Zq3Kx9Lm2Pw8Rt5Yv1Bn6Cd4Fg7Hj0Ks3Lq9Wz2Xe5Rc8Vt1By4Nu7Mi0Ok3Pl6Qa9Sd2Fh5Gj8Kl1Zx4Cv7'[:90]]


@pytest.mark.parametrize('value', CREDENTIAL_LIKE)
def test_credential_like_request_ids_are_replaced(value):
    from platform_backend_core.apikit.request_id import is_acceptable
    rid, generated = resolve_request_id([(b'x-request-id', value.encode())])
    assert generated and rid != value
    r = TestClient(_rid_app()).get('/x', headers={'X-Request-ID': value})
    assert r.headers['X-Request-ID'] != value and value not in r.text
    assert not is_acceptable(value)
    assert Meter(MemoryEvents(), PRODUCT).record(  # type: ignore[arg-type]
        key_id='k', operation='/v1/x', status=200, request_id=value) is None


@pytest.mark.parametrize('value', ['abc-123', 'corr.1:2', uuid.uuid4().hex, str(uuid.uuid4()),
                                   'order-2026-12-18.retry:2', 'a' * 128, 'x.y.z', 'client.prod.retry',
                                   'service-a.request-0001.attempt-2'])
def test_ordinary_request_ids_are_kept(value):
    assert resolve_request_id([(b'x-request-id', value.encode())]) == (value, False)


@pytest.mark.parametrize('bad', ['', ' ', 'x' * 129, '-leading', 'a/b', 'ü'])
def test_request_id_invalid_is_replaced_not_echoed(bad):
    rid, generated = resolve_request_id([(b'x-request-id', bad.encode())])
    assert generated and len(rid) == 32 and rid != bad
    r = TestClient(_rid_app()).get('/x', headers={'X-Request-ID': bad.encode('utf-8')})
    assert r.headers['X-Request-ID'] == r.json()['state'] != bad


def test_request_id_generated_when_missing_and_overrides_the_app_header():
    client = TestClient(_rid_app())
    a, b = client.get('/x').headers['X-Request-ID'], client.get('/x').headers['X-Request-ID']
    assert a != b and len(a) == 32
    r = client.get('/own', headers={'X-Request-ID': 'mine'})
    assert r.headers.get_list('X-Request-ID') == ['mine']
    assert current_request_id() is None  # reset after the request


def test_unhandled_errors_keep_the_500_body_and_carry_the_request_id():
    client = TestClient(_rid_app(plain_500=True), raise_server_exceptions=False)
    r = client.get('/boom', headers={'X-Request-ID': 'err-1'})
    assert (r.status_code, r.text, r.headers['X-Request-ID']) == (500, 'Internal Server Error', 'err-1')
    with pytest.raises(RuntimeError):
        TestClient(_rid_app(plain_500=True)).get('/boom')  # still re-raised for the server, logs and Sentry
    default = TestClient(_rid_app(), raise_server_exceptions=False).get('/boom')
    assert default.status_code == 500 and 'X-Request-ID' not in default.headers  # Starlette's own handler answers


def test_request_id_reaches_logs_and_sentry(monkeypatch, caplog):
    tags: dict[str, str] = {}
    scope = types.SimpleNamespace(set_tag=lambda k, v: tags.__setitem__(k, v))
    monkeypatch.setitem(__import__('sys').modules, 'sentry_sdk', types.SimpleNamespace(get_isolation_scope=lambda: scope))
    records: list[logging.LogRecord] = []

    class Collect(logging.Handler):
        def emit(self, record: logging.LogRecord) -> None:
            records.append(record)

    handler = Collect()
    logger = logging.getLogger('apikit.test')
    logger.addHandler(handler)
    previous = logger.level
    logger.setLevel(logging.INFO)
    install_log_filter(logger)
    install_log_filter(logger)  # idempotent
    assert sum(isinstance(f, RequestIdLogFilter) for f in handler.filters) == 1
    try:
        TestClient(_rid_app()).get('/x', headers={'X-Request-ID': 'trace-me'})
    finally:
        logger.removeHandler(handler)
        logger.setLevel(previous)
    assert tags == {'request_id': 'trace-me'}
    assert [getattr(r, 'request_id', None) for r in records] == ['trace-me']
    outside = logging.LogRecord('x', logging.INFO, __file__, 1, 'm', None, None)
    RequestIdLogFilter().filter(outside)
    assert getattr(outside, 'request_id', None) == '-'


def test_sentry_fallback_and_failures_never_break(monkeypatch):
    seen = []
    monkeypatch.setitem(__import__('sys').modules, 'sentry_sdk', types.SimpleNamespace(set_tag=lambda k, v: seen.append(v)))
    rid_module._tag_sentry('a')
    monkeypatch.setitem(__import__('sys').modules, 'sentry_sdk', types.SimpleNamespace(set_tag=lambda k, v: 1 / 0))
    rid_module._tag_sentry('b')
    assert seen == ['a']


def test_request_id_passes_other_scopes_through():
    calls = []

    async def inner(scope, receive, send):
        calls.append(scope['type'])
    import asyncio
    asyncio.run(RequestIdMiddleware(inner)({'type': 'lifespan'}, None, None))
    assert calls == ['lifespan']


# --- quota ------------------------------------------------------------------------------------------------------

def test_quota_limits_atomic_and_per_key(store_env):
    store, _ = store_env
    clock = Clock()
    q = Quota(store, PRODUCT, clock=clock)
    limits = {'minute': 3, 'day': 5}
    assert [q.hit('alice', limits).allowed for _ in range(4)] == [True, True, True, False]
    refused = q.hit('alice', limits)
    assert (refused.refused_period, dict(refused.used)) == ('minute', {'minute': 3, 'day': 3})
    assert refused.retry_after == 60 - int(clock.now % 60)
    assert q.hit('bob', limits).allowed  # bob is not slowed by alice
    clock.now += 60
    assert [q.hit('alice', limits).allowed for _ in range(3)] == [True, True, False]
    day = q.hit('alice', limits)
    assert day.refused_period == 'day' and day.used['minute'] == 2  # the refused call changed nothing
    assert q.used('alice') == 5 and q.used('alice', 'minute') == 2


def test_quota_units_and_day_only_charges(store_env):
    store, _ = store_env
    q = Quota(store, PRODUCT, clock=Clock())
    assert q.hit('k', {'minute': 10, 'day': 10}).allowed
    assert q.hit('k', {'day': 10}, units=8).allowed  # an AI call costing more units
    assert not q.hit('k', {'day': 10}, units=2).allowed
    assert q.hit('k', {'minute': 10, 'day': 10}, units={'minute': 1, 'day': 1}).used == {'minute': 2, 'day': 10}


def test_quota_survives_a_restart(store_env):
    store, reopen = store_env
    clock = Clock()
    Quota(store, PRODUCT, clock=clock).hit('alice', {'day': 2})
    again = Quota(reopen(), PRODUCT, clock=clock)
    assert again.used('alice') == 1
    assert [again.hit('alice', {'day': 2}).allowed for _ in range(2)] == [True, False]


def test_quota_is_atomic_under_concurrency(store_env):
    store, _ = store_env
    q = Quota(store, PRODUCT, clock=Clock())
    with ThreadPoolExecutor(8) as pool:
        results = list(pool.map(lambda _: q.hit('busy', {'minute': 1000, 'day': 20}).allowed, range(60)))
    assert results.count(True) == 20 and q.used('busy') == 20


def test_quota_day_window_resets_at_utc_midnight_and_prunes(store_env):
    store, _ = store_env
    clock = Clock(1_765_065_599.0)  # 23:59:59Z
    q = Quota(store, PRODUCT, clock=clock, prune_every=0)
    assert q.hit('k', {'day': 1}).allowed and not q.hit('k', {'day': 1}).allowed
    clock.now += 1
    assert q.hit('k', {'day': 1}).allowed
    clock.now += 41 * 86400
    assert q.prune() >= 1
    q.reset('k')
    assert q.used('k') == 0


def test_quota_fail_open_and_fail_closed():
    class Broken:
        def __getattr__(self, name):
            def fail(*a, **k):
                raise sqlite3.OperationalError('disk I/O error')
            return fail

    q = Quota(Broken(), PRODUCT, clock=Clock(), prune_every=1)
    d = q.hit('k', {'day': 1})
    assert d.allowed and d.degraded
    assert not q.hit('k', {'day': 1}).allowed  # the fallback still enforces in process
    assert q.used('k') == 1
    with pytest.raises(QuotaUnavailable):
        Quota(Broken(), PRODUCT, fail_open=False).hit('k', {'day': 1})
    with pytest.raises(ValueError):
        q.hit('k', {'hour': 1})
    with pytest.raises(ValueError):
        q.hit('', {'day': 1})
    bad_units: tuple[Any, ...] = (-1, True, 1.5)
    for bad in bad_units:
        with pytest.raises(ValueError):
            q.hit('k', {'day': 10}, units=bad)  # a negative cost would lower the counter
    with pytest.raises(sqlite3.OperationalError):
        q.prune(q.clock() + 41 * 86400)  # the store is down ...
    assert q.fallback.quota_used(PRODUCT, 'k', 'day', '2025-12-06') == 0  # ... but the fallback was pruned
    with pytest.raises(ValueError):
        Quota(MemoryQuotaStore(), '')


# --- metering ---------------------------------------------------------------------------------------------------

def test_metering_is_idempotent_by_request_id(store_env):
    store, _ = store_env
    clock = Clock()
    m = Meter(store, PRODUCT, clock=clock, forbidden_key_prefixes=('tba_',))
    assert m.record(key_id='k_1', operation='/v1/tax/vat', status=200, request_id='r1') is True
    assert m.record(key_id='k_1', operation='/v1/tax/vat', status=200, request_id='r1') is False  # retry
    assert m.record(key_id='k_1', operation='/v1/tax/vat', status=201, request_id='r2') is True
    assert m.record(key_id='k_2', operation='/v1/tax/vat', status=200, request_id='r1') is True  # other key
    assert m.record(key_id='k_1', operation='/v1/ai/x', status=200, units=5, request_id='r3') is True
    events, cursor = m.export()
    assert [(e.key_id, e.request_id, e.duplicates) for e in events] == [
        ('k_1', 'r1', 1), ('k_1', 'r2', 0), ('k_2', 'r1', 0), ('k_1', 'r3', 0)]
    assert cursor == events[-1].seq and m.export(cursor) == ([], cursor)
    day = time.strftime('%Y-%m-%d', time.gmtime(clock.now))
    assert m.rollup(day) == [
        {'key_id': 'k_1', 'operation': '/v1/ai/x', 'status_class': 200, 'calls': 1, 'units': 5, 'duplicates': 0},
        {'key_id': 'k_1', 'operation': '/v1/tax/vat', 'status_class': 200, 'calls': 2, 'units': 2, 'duplicates': 1},
        {'key_id': 'k_2', 'operation': '/v1/tax/vat', 'status_class': 200, 'calls': 1, 'units': 1, 'duplicates': 0}]
    assert m.rollup(day) == m.rollup(day)  # rebuilding is idempotent


def test_metering_identity_includes_the_operation(store_env):
    """One correlation id reused on two operations is two usage events, not one."""
    store, _ = store_env
    m = Meter(store, PRODUCT)
    assert m.record(key_id='k', operation='/v1/tax/vat', status=200, request_id='same') is True
    assert m.record(key_id='k', operation='/v1/baht-text', status=200, request_id='same') is True
    assert m.record(key_id='k', operation='/v1/baht-text', status=200, request_id='same') is False
    assert [(e.operation, e.duplicates) for e in m.export()[0]] == [('/v1/tax/vat', 0), ('/v1/baht-text', 1)]


def test_only_successful_outcomes_are_billed_and_failures_never_mask_a_retry(store_env):
    store, _ = store_env
    m = Meter(store, PRODUCT)
    for status in (400, 401, 422, 429, 500, 502):
        assert m.record(key_id='k', operation='/v1/x', status=status, request_id='retry-1') is None
    assert m.export() == ([], 0)
    assert m.record(key_id='k', operation='/v1/x', status=200, request_id='retry-1') is True  # the retry succeeded
    [event] = m.export()[0]
    assert (event.status, event.duplicates) == (200, 0)
    custom = Meter(store, 'other', billable=lambda status: status < 500)
    assert custom.record(key_id='k', operation='/v1/x', status=422, request_id='r') is True


def test_metering_never_stores_a_raw_key_and_never_raises(store_env):
    store, _ = store_env
    m = Meter(store, PRODUCT, forbidden_key_prefixes=('tba_',))
    assert m.record(key_id='tba_secretvalue', operation='/v1/x', status=200, request_id='r') is None
    assert m.record(key_id='has space', operation='/v1/x', status=200) is None
    assert m.record(key_id='k', operation='/v1/x', status=200, units=-1) is None
    assert m.record(key_id='k', operation='/v1/x', status=200, request_id='bad id') is None
    assert m.record(key_id='k', operation='/v1/x', status='oops') is None  # type: ignore[arg-type]
    assert Meter(store, PRODUCT, billable=lambda s: 1 // 0 > 0).record(key_id='k', operation='/v1/x', status=200) is None
    with pytest.raises(ValueError):
        m.record(key_id='tba_x', operation='/v1/x', status=200, strict=True)
    assert m.export() == ([], 0)
    with pytest.raises(ValueError):
        m.export(limit=0)


def test_metering_uses_the_current_request_id():
    app = FastAPI()
    store = MemoryEvents()
    meter = Meter(store, PRODUCT)  # type: ignore[arg-type]  # insert-only test double

    @app.get('/v1/x')
    def x():
        return {'new': meter.record(key_id='k', operation='/v1/x', status=200)}

    app.add_middleware(RequestIdMiddleware)
    client = TestClient(app)
    assert client.get('/v1/x', headers={'X-Request-ID': 'same'}).json() == {'new': True}
    assert client.get('/v1/x', headers={'X-Request-ID': 'same'}).json() == {'new': False}
    assert client.get('/v1/x').json() == {'new': True}
    assert [e['request_id'] for e in store.events][:1] == ['same']


class MemoryEvents:
    def __init__(self):
        self.events = []

    def usage_insert(self, event):
        if any((e['key_id'], e['request_id']) == (event['key_id'], event['request_id']) for e in self.events):
            return False
        self.events.append(event)
        return True


def test_usage_and_audit_tables_are_append_only(store_env):
    store, _ = store_env
    Meter(store, PRODUCT).record(key_id='k', operation='/v1/x', status=200, request_id='r', strict=True)
    AuditLog(store, PRODUCT).record(actor='owner', action='admin.key.create', target='k', strict=True)
    for statement in ('UPDATE apikit_usage_events SET units = 99', 'DELETE FROM apikit_usage_events',
                      'UPDATE apikit_audit SET actor = ?', 'DELETE FROM apikit_audit'):
        with pytest.raises(Exception, match='append-only'), store._tx() as c:
            store._x(c, statement, ('x',) if '?' in statement else ())


def test_forwarding_maps_to_the_credits_shape(store_env):
    store, _ = store_env
    clock = Clock()
    m = Meter(store, PRODUCT, clock=clock)
    for i in range(3):
        m.record(key_id='k', operation='/v1/x', status=200, request_id=f'r{i}')
    sent: list[dict] = []
    forwarder = types.SimpleNamespace(send=sent.extend)
    assert m.forward(forwarder) == 0 and sent == []  # too recent: held back until settled
    clock.now += 61
    cursor = m.forward(forwarder, limit=2, workspace_of=lambda key: 'ws-1')
    cursor = m.forward(forwarder, after_seq=cursor, limit=2)
    assert m.forward(forwarder, after_seq=cursor) == cursor
    with pytest.raises(ValueError):
        m.export(settle_seconds=-1)
    assert [s['request_id'] for s in sent] == ['r0', 'r1', 'r2']
    assert sent[0]['workspace_id'] == 'ws-1' and 'workspace_id' not in sent[2]
    assert set(sent[2]) == {'product', 'key_id', 'operation', 'request_id', 'quantity', 'unit', 'occurred_at',
                            'source_event_id', 'attributes'}
    assert sent[2]['attributes'] == {'status': 200, 'duplicates': 0} and sent[2]['operation'] == '/v1/x'
    assert to_credits_usage(m.export()[0][0])['quantity'] == 1


# --- audit ------------------------------------------------------------------------------------------------------

def test_audit_chain_records_request_id_and_verifies(store_env):
    store, _ = store_env
    log = AuditLog(store, PRODUCT)
    first = log.record(actor='owner-uuid', action='admin.key.create', target='k_1', detail={'plan': 'starter'},
                       request_id='req-1', strict=True)
    second = log.record(actor='owner-uuid', action='admin.key.disable', target='k_1', strict=True)
    assert first is not None and second is not None
    assert first.request_id == 'req-1' and second.prev_hash == first.hash
    assert [e.action for e in log.list()] == ['admin.key.create', 'admin.key.disable']
    assert log.verify() == {'ok': True, 'checked': 2, 'first_broken_seq': None}
    assert AuditLog(store, 'other-product').verify()['checked'] == 0  # chains are per product
    body = to_platform_security(first)
    assert body == {'idempotency_key': first.event_id, 'action': 'demo-api.admin.key.create', 'target': 'k_1'}


def test_audit_detects_tampering(tmp_path):
    store = SQLiteStore(str(tmp_path / 'a.db'))
    log = AuditLog(store, PRODUCT)
    for i in range(3):
        log.record(actor='o', action='admin.key.create', target=f'k{i}', strict=True)
    with store._tx() as c:
        c.execute('DROP TRIGGER apikit_audit_no_update')
        c.execute("UPDATE apikit_audit SET target = 'forged' WHERE seq = 2")
    assert log.verify() == {'ok': False, 'checked': 1, 'first_broken_seq': 2}


@pytest.mark.parametrize('detail', [{'api_key': 'x'}, {'note': 'shop@example.com'}, {'t': 'Bearer abc'},
                                    {'k': 'tba_abcdefghijkl'}, {'nested': {'a': 1}}, {'big': 'x' * 5000}])
def test_audit_refuses_secrets_and_personal_data(tmp_path, detail):
    log = AuditLog(SQLiteStore(str(tmp_path / 'a.db')), PRODUCT)
    with pytest.raises(ValueError):
        log.record(actor='o', action='admin.key.create', detail=detail, strict=True)
    assert log.record(actor='o', action='admin.key.create', detail=detail) is None  # non-strict never raises
    assert log.list() == []


def test_audit_validation_and_failure_flood_cap(tmp_path, caplog):
    clock = Clock()
    log = AuditLog(SQLiteStore(str(tmp_path / 'a.db')), PRODUCT, clock=clock, failure_events_per_minute=2)
    bad: dict[str, Any]
    for bad in ({'action': 'Bad Action'}, {'outcome': 'maybe'}, {'actor': ''}, {'target': 'x' * 501}):
        kwargs: dict[str, Any] = {'actor': 'o', 'action': 'admin.x', **bad}
        with pytest.raises(ValueError):
            log.record(strict=True, **kwargs)
    stored = [log.record(actor='a', action='admin.auth.denied', outcome='denied') for _ in range(4)]
    assert [e is not None for e in stored] == [True, True, False, False]
    clock.now += 60
    with caplog.at_level(logging.WARNING):
        assert log.record(actor='a', action='admin.auth.denied', outcome='denied') is not None
    assert '2 denied/failed events not stored' in caplog.text
    assert log.record(actor='a', action='admin.key.create') is not None  # successes are never capped
    with pytest.raises(ValueError):
        log.list(limit=0)


# --- admin separation -------------------------------------------------------------------------------------------

ISSUER, AUDIENCE = 'https://identity.example.test', 'demo-api-admin'
OWNER = str(uuid.UUID(int=1))


def _token(private, *, sub=OWNER, scope='demo:admin', aud=AUDIENCE, lifetime=300, **extra):
    now = int(time.time())
    return jwt.encode({'iss': ISSUER, 'aud': aud, 'sub': sub, 'ws': str(uuid.UUID(int=2)), 'iat': now,
                       'exp': now + lifetime, 'jti': uuid.uuid4().hex, 'scope': scope, **extra}, private,
                      algorithm='RS256')


@pytest.fixture
def admin_env(keys, tmp_path):
    private, public = keys
    settings = {'TBA_ADMIN_MODE': 'legacy', 'TBA_ADMIN_TOKEN': 'static-secret', 'TBA_ADMIN_JWT_ISSUER': ISSUER,
                'TBA_ADMIN_JWT_AUDIENCE': AUDIENCE, 'TBA_ADMIN_JWT_PUBLIC_KEY': public.decode(),
                'TBA_ADMIN_ACTORS': OWNER.upper(), 'TBA_ADMIN_SCOPE': 'demo:admin',
                'TBA_ADMIN_HOSTS': 'demo.railway.internal, 127.0.0.1'}
    log = AuditLog(SQLiteStore(str(tmp_path / 'audit.db')), PRODUCT)
    guard = AdminGuard(lambda: AdminConfig.from_env('TBA_', settings), audit=log)
    app = FastAPI()

    def create(request: Request):
        admin = admin_of(request)
        log.record(actor=admin.actor, action='admin.key.create', target='k_new', strict=True)
        return {'actor': admin.actor, 'method': admin.method}

    public_router = APIRouter(dependencies=[Depends(guard.legacy())])
    internal_router = APIRouter(dependencies=[Depends(guard.internal())])
    public_router.add_api_route('/v1/admin/keys', create, methods=['POST'])
    internal_router.add_api_route('/internal/admin/keys', create, methods=['POST'], include_in_schema=False)
    app.include_router(public_router)
    app.include_router(internal_router)

    @app.get('/broken')
    def broken(request: Request):
        return admin_of(request)

    app.add_middleware(RequestIdMiddleware)
    return types.SimpleNamespace(client=TestClient(app), settings=settings, log=log, private=private, app=app)


INTERNAL_HOST = {'Host': 'demo.railway.internal:8080'}


def _internal(env, token=None, host=INTERNAL_HOST):
    headers = dict(host)
    if token:
        headers['Authorization'] = f'Bearer {token}'
    return env.client.post('/internal/admin/keys', headers=headers)


def test_legacy_mode_keeps_todays_behaviour(admin_env):
    c = admin_env.client
    assert c.post('/v1/admin/keys').status_code == 401
    assert c.post('/v1/admin/keys', headers={'X-Admin-Token': 'wrong'}).json() == {'detail': 'bad admin token'}
    ok = c.post('/v1/admin/keys', headers={'X-Admin-Token': 'static-secret', 'X-Request-ID': 'op-1'})
    assert ok.json() == {'actor': 'static-token', 'method': 'static-token'}
    assert _internal(admin_env, _token(admin_env.private)).status_code == 404  # internal surface is off
    del admin_env.settings['TBA_ADMIN_TOKEN']
    assert c.post('/v1/admin/keys', headers={'X-Admin-Token': 'static-secret'}).status_code == 404
    events = admin_env.log.list()
    assert [(e.action, e.outcome) for e in events] == [('admin.auth.denied', 'denied'), ('admin.auth.denied', 'denied'),
                                                       ('admin.key.create', 'success')]
    assert events[2].request_id == 'op-1' and events[0].detail['reason'] == 'static-token'
    assert {e.target for e in events[:2]} == {'/v1/admin/keys'}  # the route template


def test_internal_mode_closes_the_public_surface(admin_env):
    admin_env.settings['TBA_ADMIN_MODE'] = 'internal'
    c = admin_env.client
    assert c.post('/v1/admin/keys', headers={'X-Admin-Token': 'static-secret'}).status_code == 404
    token = _token(admin_env.private)
    public_host = {'Host': 'api-production.up.railway.app'}
    assert _internal(admin_env, token, public_host).status_code == 404  # the public host never serves it
    assert _internal(admin_env).status_code == 401
    assert _internal(admin_env).headers['WWW-Authenticate'] == 'Bearer'
    assert _internal(admin_env, 'not-a-jwt').status_code == 401
    assert _internal(admin_env, _token(admin_env.private, aud='other')).status_code == 401
    assert _internal(admin_env, _token(admin_env.private, sub=str(uuid.uuid4()))).status_code == 403
    assert _internal(admin_env, _token(admin_env.private, scope='other')).status_code == 403
    ok = _internal(admin_env, token)
    assert ok.status_code == 200 and ok.json() == {'actor': OWNER, 'method': 'jwt'}
    assert _internal(admin_env, token, {'Host': '127.0.0.1:8000'}).status_code == 200
    reasons = [e.detail.get('reason') for e in admin_env.log.list() if e.outcome == 'denied']
    assert reasons == ['host', 'token', 'token', 'token', 'token', 'actor', 'scope']
    created = [e for e in admin_env.log.list() if e.action == 'admin.key.create']
    assert [e.actor for e in created] == [OWNER, OWNER]


def test_denied_audit_stores_the_route_template_not_the_raw_path(admin_env):
    secretish = 'tba_' + 'k' * 30
    route = APIRouter(dependencies=[Depends(AdminGuard(lambda: AdminConfig.from_env('TBA_', admin_env.settings),
                                                       audit=admin_env.log).legacy())])
    route.add_api_route('/v1/admin/keys/{name}', lambda name: {}, methods=['PATCH'])
    admin_env.app.include_router(route)
    r = admin_env.client.patch(f'/v1/admin/keys/{secretish}', headers={'X-Admin-Token': 'wrong'})
    assert r.status_code == 401
    [event] = [e for e in admin_env.log.list() if e.action == 'admin.auth.denied']
    assert event.target == '/v1/admin/keys/{name}'
    assert secretish not in repr(admin_env.log.list())


def test_internal_surface_takes_a_persons_own_token_only(admin_env):
    """platform-identity's Google exchange issues iss/aud/sub/ws/iat/exp/jti(/scope); service and delegated tokens
    add client_id, act and via. Those are refused even when their subject is on the allow-list."""
    admin_env.settings['TBA_ADMIN_MODE'] = 'internal'
    extras: list[dict[str, Any]] = [{'client_id': 'some-service'}, {'act': {'sub': str(uuid.uuid4())}, 'via': ['gw']},
                                    {'via': []}, {'act': None}]
    for extra in extras:
        assert _internal(admin_env, _token(admin_env.private, **extra)).status_code == 403
    assert _internal(admin_env, _token(admin_env.private)).status_code == 200
    reasons = [e.detail.get('reason') for e in admin_env.log.list() if e.outcome == 'denied']
    assert reasons == ['delegated'] * 4
    from platform_backend_core.apikit.admin import _person_token
    assert _person_token(None) is False and _person_token('x') is False


def test_both_mode_serves_both_surfaces_during_migration(admin_env):
    admin_env.settings['TBA_ADMIN_MODE'] = 'both'
    assert admin_env.client.post('/v1/admin/keys', headers={'X-Admin-Token': 'static-secret'}).status_code == 200
    assert _internal(admin_env, _token(admin_env.private)).status_code == 200


def test_admin_config_fails_safe(admin_env):
    s = admin_env.settings
    s['TBA_ADMIN_MODE'] = 'bogus'
    assert AdminConfig.from_env('TBA_', s).mode is AdminMode.LEGACY
    s['TBA_ADMIN_MODE'] = 'internal'
    s['TBA_ADMIN_ACTORS'] = ''
    assert _internal(admin_env, _token(admin_env.private)).status_code == 403  # no actors: nobody
    s['TBA_ADMIN_HOSTS'] = ''
    assert _internal(admin_env, _token(admin_env.private)).status_code == 404  # no hosts: nowhere
    s['TBA_ADMIN_HOSTS'] = 'demo.railway.internal'
    del s['TBA_ADMIN_JWT_PUBLIC_KEY']
    assert _internal(admin_env, _token(admin_env.private)).status_code == 503
    assert admin_env.client.get('/broken').status_code == 500
    assert AdminConfig.from_env('X_', {}).mode is AdminMode.LEGACY
    jwks = AdminConfig.from_env('X_', {'X_ADMIN_JWT_ISSUER': ISSUER, 'X_ADMIN_JWT_AUDIENCE': AUDIENCE,
                                       'X_ADMIN_JWT_JWKS_URL': 'https://identity.example.test/jwks'})
    assert AdminGuard(lambda: jwks)._verifier(jwks) is not None
    from platform_backend_core.apikit.admin import _host_of
    req = types.SimpleNamespace(headers={'host': '[::1]:8000'})
    assert _host_of(req) == '[::1]'  # type: ignore[arg-type]


def test_schema_is_additive_and_idempotent(tmp_path):
    path = str(tmp_path / 'm.db')
    conn = sqlite3.connect(path)
    conn.execute('CREATE TABLE existing (id INTEGER PRIMARY KEY, v TEXT)')
    conn.execute("INSERT INTO existing (v) VALUES ('kept')")
    conn.commit()
    conn.close()
    for _ in range(2):
        SQLiteStore(path).migrate()
    conn = sqlite3.connect(path)
    assert conn.execute('SELECT v FROM existing').fetchall() == [('kept',)]
    assert conn.execute('SELECT version FROM apikit_schema ORDER BY version').fetchall() == [(1,), (2,)]
    for statement in SQLITE_STATEMENTS:
        assert 'DROP' not in statement.upper() and 'ALTER' not in statement.upper()
    with pytest.raises(ValueError):
        SQLiteStore()
    store = SQLiteStore(path)
    store.close()
    store.close()
