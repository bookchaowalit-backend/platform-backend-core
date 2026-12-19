"""Forwarders: usage to platform-credits, audit to platform-security (off by default, at-least-once, never raise).

Storage runs on both SQLite modes and on PostgreSQL when PLATFORM_TEST_DSN is set (fixture from test_apikit).
"""
import json
import logging
import time
import types
from urllib.parse import parse_qs

import pytest
from cryptography.hazmat.primitives import serialization
from test_apikit import PRODUCT, Clock, store_env  # noqa: F401  (pytest fixture)

from platform_backend_core.apikit import (
    AuditLog,
    ForwardConfig,
    Forwarder,
    ForwardError,
    HttpBatchSender,
    Meter,
    SQLiteStore,
    build_forwarder,
    security_label,
    to_platform_security,
)
from platform_backend_core.apikit.forward import endpoint
from platform_backend_core.service_token import ServiceTokenSource

TOKEN_URL = 'https://identity.example/v1/token'
SECRET_MARK = 'never-in-logs'


@pytest.fixture
def pem(keys):
    private, _ = keys
    return private.private_bytes(serialization.Encoding.PEM, serialization.PrivateFormat.PKCS8,
                                 serialization.NoEncryption()).decode()


class TokenServer:
    """Fake identity /v1/token: records each request's audience and scope, returns a fixed opaque token."""

    def __init__(self, status=200):
        self.status, self.requests = status, []

    def __call__(self, url, form, timeout):
        self.requests.append({k: v[0] for k, v in parse_qs(form.decode()).items()})
        body = {'access_token': f'tok-{SECRET_MARK}-{len(self.requests)}', 'token_type': 'Bearer', 'expires_in': 600}
        return self.status, json.dumps(body).encode()


class Downstream:
    """Fake receiver: answers from a script of statuses (default 200) and remembers every accepted batch."""

    def __init__(self, *statuses, counts=None, raises=False):
        self.statuses, self.counts, self.raises = list(statuses), counts, raises
        self.calls, self.accepted = [], []

    def __call__(self, url, body, headers, timeout):
        self.calls.append((url, headers))
        if self.raises:
            raise OSError('down')
        status = self.statuses.pop(0) if self.statuses else 200
        events = json.loads(body)['events']
        if 200 <= status < 300:
            self.accepted.append(events)
        reply = {'counts': self.counts or {'created': len(events)}}
        return status, json.dumps(reply).encode()


def _meter_with_events(store, n, clock):
    m = Meter(store, PRODUCT, clock=clock)
    for i in range(n):
        assert m.record(key_id=f'k{i % 2}', operation='/v1/x', status=200, request_id=f'r{i}', strict=True)
    return m


class ListSender:
    def __init__(self, fail_times=0):
        self.fail_times, self.batches = fail_times, []

    def send(self, events):
        if self.fail_times:
            self.fail_times -= 1
            raise ForwardError('test: downstream answered HTTP 503')
        self.batches.append(list(events))


# --- cursor ------------------------------------------------------------------------------------------------------

def test_cursor_only_moves_forward_and_survives_a_restart(store_env):  # noqa: F811
    store, reopen = store_env
    assert store.cursor_get(PRODUCT, 'usage') == 0
    assert store.cursor_set(PRODUCT, 'usage', 5) == 5
    assert store.cursor_set(PRODUCT, 'usage', 3) == 5  # an older batch finishing late never moves it back
    assert store.cursor_set(PRODUCT, 'audit', 2) == 2
    assert store.cursor_get('other-api', 'usage') == 0
    assert reopen().cursor_get(PRODUCT, 'usage') == 5
    for bad in (-1, True, 1.5):
        with pytest.raises(ValueError):
            store.cursor_set(PRODUCT, 'usage', bad)


# --- mapping -----------------------------------------------------------------------------------------------------

@pytest.mark.parametrize('raw,label', [
    ('admin.key.create', 'admin.key.create'), ('K_ABC', 'k_abc'), ('/v1/admin/keys/{name}', 'v1_admin_keys_name'),
    ('9lives', 'x_9lives'), ('', 'none'), (None, 'none'), ('a' * 100, 'a' * 64), ('ไทย', 'none'),
])
def test_security_label_fits_the_platform_security_identifier(raw, label):
    assert security_label(raw) == label


def test_audit_mapping_names_product_and_non_success_outcome(tmp_path):
    log = AuditLog(SQLiteStore(str(tmp_path / 'a.db')), PRODUCT)
    denied = log.record(actor='anonymous', action='admin.auth.denied', target='/internal/admin/keys',
                        outcome='denied', strict=True)
    failed = log.record(actor='o', action='admin.key.create', target='k1', outcome='failure', strict=True)
    assert denied is not None and failed is not None
    assert to_platform_security(denied) == {'idempotency_key': denied.event_id,
                                            'action': 'demo-api.admin.auth.denied', 'target': 'internal_admin_keys'}
    assert to_platform_security(failed)['action'] == 'demo-api.admin.key.create.failure'
    long_denied = log.record(actor='o', action='admin.' + 'x' * 55, target='k', outcome='denied', strict=True)
    assert long_denied is not None
    label = to_platform_security(long_denied)['action']
    assert len(label) == 64 and label.endswith('.denied')
    for leaked in ('owner@example.com', 'tba_' + 'a' * 20, 'Bearer abc', 'eyJhbGciOiJSUzI1NiJ9'):
        event = log.record(actor='o', action='admin.key.note', target=leaked, strict=True)
        assert event is not None and to_platform_security(event)['target'] == 'redacted'


# --- forwarder ---------------------------------------------------------------------------------------------------

def test_at_least_once_cursor_moves_only_after_acceptance(store_env):  # noqa: F811
    store, reopen = store_env
    clock = Clock()
    meter = _meter_with_events(store, 5, clock)
    clock.now += 61  # settled
    sender = ListSender(fail_times=1)
    tick = types.SimpleNamespace(now=0.0)
    fwd = Forwarder(store, PRODUCT, interval=10, clock=lambda: tick.now).add_usage(meter, sender, limit=2,
                                                                                 settle_seconds=60)
    status = fwd.run_once()
    assert status.failed == {'usage': 'test: downstream answered HTTP 503'} and store.cursor_get(PRODUCT, 'usage') == 0
    assert fwd.run_once().sent == {}  # backing off: not due yet
    tick.now += 10_000
    assert fwd.run_once().sent == {'usage': 2} and store.cursor_get(PRODUCT, 'usage') == 2
    # A restart (new process, same file/database) carries on from the stored cursor, never from zero.
    again = Forwarder(reopen(), PRODUCT, interval=10, clock=lambda: tick.now).add_usage(meter, sender, limit=10,
                                                                                      settle_seconds=60)
    assert again.run_once().sent == {'usage': 3}
    assert [e['request_id'] for b in sender.batches for e in b] == ['r0', 'r1', 'r2', 'r3', 'r4']
    assert again.run_once(force=True).sent == {'usage': 0}


def test_a_lost_cursor_write_resends_the_same_batch(tmp_path):
    """Accepted downstream, then the cursor write failed (crash, disk): the next pass resends the same events."""
    store = SQLiteStore(str(tmp_path / 'r.db'))
    log = AuditLog(store, PRODUCT)
    for i in range(2):
        log.record(actor='o', action='admin.key.create', target=f'k{i}', strict=True)
    sender = ListSender()
    real_set, calls = store.cursor_set, []

    def flaky_set(product, stream, seq):
        calls.append(seq)
        if len(calls) == 1:
            raise OSError('disk full')
        return real_set(product, stream, seq)

    store.cursor_set = flaky_set  # type: ignore[method-assign]
    fwd = Forwarder(store, PRODUCT, interval=5).add_audit(log, sender)
    assert fwd.run_once().failed == {'audit': 'OSError'} and store.cursor_get(PRODUCT, 'audit') == 0
    assert fwd.run_once(force=True).sent == {'audit': 2} and store.cursor_get(PRODUCT, 'audit') == 2
    first, second = ([e['idempotency_key'] for e in batch] for batch in sender.batches)
    assert first == second  # same idempotency keys: the receiver dedupes the resend


def test_streams_must_belong_to_the_forwarder_product(tmp_path):
    store = SQLiteStore(str(tmp_path / 'p.db'))
    fwd = Forwarder(store, PRODUCT)
    with pytest.raises(ValueError):
        fwd.add_usage(Meter(store, 'other-api'), ListSender())
    with pytest.raises(ValueError):
        fwd.add_audit(AuditLog(store, 'other-api'), ListSender())


def test_a_slow_stop_never_leaves_two_workers(tmp_path):
    import threading
    store = SQLiteStore(str(tmp_path / 's.db'))
    log = AuditLog(store, PRODUCT)
    log.record(actor='o', action='admin.key.create', target='k1', strict=True)
    entered, release = threading.Event(), threading.Event()

    class Blocking:
        def send(self, events):
            entered.set()
            release.wait(5)

    fwd = Forwarder(store, PRODUCT, interval=1).add_audit(log, Blocking())
    fwd.start()
    assert entered.wait(5)
    first = fwd._thread
    fwd.stop(timeout=0.05)  # still inside send()
    assert fwd._thread is first and first is not None and first.is_alive()
    fwd.start()  # refused: the old worker is still running
    assert fwd._thread is first
    release.set()
    fwd.stop()
    assert fwd._thread is None and not first.is_alive()


def test_streams_back_off_independently_and_never_raise(tmp_path, caplog):
    store = SQLiteStore(str(tmp_path / 'f.db'))
    clock = Clock()
    meter = _meter_with_events(store, 1, clock)
    clock.now += 61
    log = AuditLog(store, PRODUCT)
    log.record(actor='o', action='admin.key.create', target='k1', strict=True)

    class Boom:
        def send(self, events):
            raise RuntimeError(f'unexpected {SECRET_MARK}')

    usage = ListSender()
    fwd = Forwarder(store, PRODUCT, interval=5).add_usage(meter, usage).add_audit(log, Boom())
    with caplog.at_level(logging.WARNING):
        status = fwd.run_once()
    assert status.sent == {'usage': 1} and status.failed == {'audit': 'RuntimeError'}
    assert store.cursor_get(PRODUCT, 'audit') == 0
    assert SECRET_MARK not in caplog.text  # only the exception type is logged for unknown errors


def test_full_batch_comes_back_soon_partial_waits_an_interval(tmp_path):
    store = SQLiteStore(str(tmp_path / 'b.db'))
    clock = Clock()
    meter = _meter_with_events(store, 3, clock)
    clock.now += 61
    tick = types.SimpleNamespace(now=100.0)
    fwd = Forwarder(store, PRODUCT, interval=60, clock=lambda: tick.now).add_usage(meter, ListSender(), limit=2)
    fwd.run_once()
    assert fwd.streams['usage'].next_at == 101.0
    tick.now = 101.0
    fwd.run_once()
    assert fwd.streams['usage'].next_at == 161.0
    with pytest.raises(ValueError):
        Forwarder(store, PRODUCT, interval=0)
    with pytest.raises(ValueError):
        Forwarder(store, '', interval=10)


def test_thread_starts_sends_and_stops(tmp_path):
    store = SQLiteStore(str(tmp_path / 't.db'))
    log = AuditLog(store, PRODUCT)
    log.record(actor='o', action='admin.key.create', target='k1', strict=True)
    sender = ListSender()
    fwd = Forwarder(store, PRODUCT, interval=1).add_audit(log, sender)
    fwd.start()
    fwd.start()  # idempotent
    deadline = time.monotonic() + 5
    while not sender.batches and time.monotonic() < deadline:
        time.sleep(0.02)
    fwd.stop()
    assert sender.batches and sender.batches[0][0]['action'] == 'demo-api.admin.key.create'
    Forwarder(store, PRODUCT).start()  # no streams: nothing to run, no thread


# --- HTTP sender -------------------------------------------------------------------------------------------------

def _tokens(pem, server, audience='credits-api', scope='credits:usage-write'):
    return ServiceTokenSource(token_url=TOKEN_URL, client_id='demo-api', private_key_pem=pem, audience=audience,
                              scope=scope, post=server)


def test_sender_posts_a_batch_with_a_service_token(pem):
    server, down = TokenServer(), Downstream()
    HttpBatchSender('https://credits.example/v1/usage', _tokens(pem, server), post=down).send([{'a': 1}])
    url, headers = down.calls[0]
    assert url == 'https://credits.example/v1/usage' and headers['Authorization'].startswith('Bearer tok-')
    assert down.accepted == [[{'a': 1}]]
    assert server.requests[0]['audience'] == 'credits-api' and server.requests[0]['scope'] == 'credits:usage-write'


def test_sender_refusals_raise_without_leaking(pem, caplog):
    server = TokenServer()
    sender = HttpBatchSender('https://credits.example/v1/usage', _tokens(pem, server), post=Downstream(401))
    with pytest.raises(ForwardError, match='HTTP 401'):
        sender.send([{'a': 1}])
    sender.send([{'a': 1}])  # 401 dropped the cached token: a fresh one is fetched
    assert len(server.requests) == 2
    with pytest.raises(ForwardError, match='unreachable'):
        HttpBatchSender('https://x.example/v1/usage', _tokens(pem, server), post=Downstream(raises=True)).send([{}])
    with pytest.raises(ForwardError, match='no service token'):
        HttpBatchSender('https://x.example/v1/usage', _tokens(pem, TokenServer(status=401)),
                        post=Downstream()).send([{}])
    with caplog.at_level(logging.WARNING):
        HttpBatchSender('https://x.example/v1/usage', _tokens(pem, server),
                        post=Downstream(counts={'created': 1, 'conflict': 2, 'rejected': 0})).send([{}, {}, {}])
    assert "{'conflict': 2}" in caplog.text and SECRET_MARK not in caplog.text


@pytest.mark.parametrize('reply', [b'<html>ok</html>', b'', b'{}', b'{"counts": {"created": 2}}',
                                   b'{"counts": {"created": "1"}}', b'{"counts": {"created": -1, "x": 2}}',
                                   b'{"counts": [1]}', b'x' * (300 * 1024), b'{"counts": {"ok": 1}}'])
def test_a_2xx_without_acknowledgement_keeps_the_cursor(pem, tmp_path, reply):
    """A wrong URL that answers 200 (a web page, a proxy) must not swallow the batch."""
    store = SQLiteStore(str(tmp_path / 'ack.db'))
    log = AuditLog(store, PRODUCT)
    log.record(actor='o', action='admin.key.create', target='k1', strict=True)
    sender = HttpBatchSender('https://x.example/v1/audit/events', _tokens(pem, TokenServer()),
                             post=lambda url, body, headers, timeout: (200, reply))
    status = Forwarder(store, PRODUCT, interval=5).add_audit(log, sender).run_once()
    assert 'without acknowledging' in status.failed['audit'] and store.cursor_get(PRODUCT, 'audit') == 0


@pytest.mark.parametrize('url,ok', [
    ('https://credits.example/v1/usage', True), ('http://credits.railway.internal:8080/v1/usage', True),
    ('http://credits.example/v1/usage', False), ('https://u:p@credits.example/v1/usage', False),
    ('https://credits.example/v1/usage?x=1', False), ('ftp://credits.example', False), ('', False),
])
def test_endpoint_rules(url, ok):
    if ok:
        assert endpoint(url) == url
    else:
        with pytest.raises(ValueError):
            endpoint(url)


# --- configuration -----------------------------------------------------------------------------------------------

def test_off_by_default_and_misconfiguration_stays_off(tmp_path, pem, caplog):
    store = SQLiteStore(str(tmp_path / 'c.db'))
    meter, log = Meter(store, PRODUCT), AuditLog(store, PRODUCT)
    assert build_forwarder('TBA_', cursors=store, product=PRODUCT, meter=meter, audit=log, environ={}) is None
    assert build_forwarder('TBA_', cursors=store, product=PRODUCT, meter=meter, audit=log,
                           environ={'TBA_USAGE_FORWARD': 'off', 'TBA_USAGE_FORWARD_URL': 'https://c/v1/usage'}) is None
    with caplog.at_level(logging.ERROR):
        half = build_forwarder('TBA_', cursors=store, product=PRODUCT, meter=meter, audit=log,
                               environ={'TBA_USAGE_FORWARD': 'on', 'TBA_FORWARD_PRIVATE_KEY_PEM': pem})
    assert half is None
    assert 'TBA_USAGE_FORWARD_URL' in caplog.text and 'TBA_FORWARD_CLIENT_ID' in caplog.text
    assert 'PRIVATE KEY' not in caplog.text
    caplog.clear()
    with caplog.at_level(logging.ERROR):
        bad_url = build_forwarder('TBA_', cursors=store, product=PRODUCT, meter=meter, audit=log, environ={
            'TBA_AUDIT_FORWARD': 'on', 'TBA_AUDIT_FORWARD_URL': 'http://public.example/v1/audit/events',
            'TBA_FORWARD_TOKEN_URL': TOKEN_URL, 'TBA_FORWARD_CLIENT_ID': 'demo-api',
            'TBA_FORWARD_PRIVATE_KEY_PEM': pem})
    assert bad_url is None and 'must be an https URL' in caplog.text and 'PRIVATE KEY' not in caplog.text
    assert build_forwarder('TBA_', cursors=store, product=PRODUCT, meter=None, audit=log,
                           environ={'TBA_USAGE_FORWARD': 'on', 'TBA_USAGE_FORWARD_URL': 'https://c.example/v1/usage',
                                    'TBA_FORWARD_TOKEN_URL': TOKEN_URL, 'TBA_FORWARD_CLIENT_ID': 'demo-api',
                                    'TBA_FORWARD_PRIVATE_KEY_PEM': pem}) is None
    assert 'TBA_FORWARD_PRIVATE_KEY_PEM' not in repr(ForwardConfig.from_env('TBA_', {'TBA_FORWARD_PRIVATE_KEY_PEM': pem}))
    assert ForwardConfig.from_env('TBA_', {'TBA_FORWARD_INTERVAL_SECONDS': 'x'}).interval == 60.0


def test_build_forwarder_end_to_end_both_streams(tmp_path, pem):
    store = SQLiteStore(str(tmp_path / 'e.db'))
    clock = Clock()
    meter = _meter_with_events(store, 2, clock)
    clock.now += 61
    log = AuditLog(store, PRODUCT, clock=clock)
    log.record(actor='o', action='admin.key.create', target='k1', strict=True)
    server, down = TokenServer(), Downstream()
    fwd = build_forwarder('TBA_', cursors=store, product=PRODUCT, meter=meter, audit=log, post=down, token_post=server,
                          environ={'TBA_USAGE_FORWARD': 'on', 'TBA_USAGE_FORWARD_URL': 'https://c.example/v1/usage',
                                   'TBA_AUDIT_FORWARD': 'yes',
                                   'TBA_AUDIT_FORWARD_URL': 'https://s.example/v1/audit/events',
                                   'TBA_FORWARD_TOKEN_URL': TOKEN_URL, 'TBA_FORWARD_CLIENT_ID': 'demo-api',
                                   'TBA_FORWARD_PRIVATE_KEY_PEM': pem, 'TBA_FORWARD_INTERVAL_SECONDS': '30'})
    assert fwd is not None and fwd.interval == 30
    status = fwd.run_once()
    assert status.sent == {'usage': 2, 'audit': 1} and not status.failed
    assert sorted((r['audience'], r['scope']) for r in server.requests) == [
        ('credits-api', 'credits:usage-write'), ('security-api', 'audit:write')]
    by_url = {url: down.accepted[i] for i, (url, _) in enumerate(down.calls)}
    assert [e['request_id'] for e in by_url['https://c.example/v1/usage']] == ['r0', 'r1']
    assert by_url['https://s.example/v1/audit/events'][0]['action'] == 'demo-api.admin.key.create'
    # A duplicate delivery (the cursor write lost after acceptance) resends the same idempotency keys.
    store.cursor_set(PRODUCT, 'usage', 0)  # no effect: the cursor never moves back
    assert fwd.run_once(force=True).sent == {'usage': 0, 'audit': 0}
