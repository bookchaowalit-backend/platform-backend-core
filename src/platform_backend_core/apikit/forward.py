"""Background forwarders: copy usage events to platform-credits and audit events to platform-security.

Off by default. A product switches a stream on with variables (``<PREFIX>USAGE_FORWARD=on``,
``<PREFIX>AUDIT_FORWARD=on``); see ``ForwardConfig``. Guarantees:

- never blocks or fails a customer request: a daemon thread reads the local tables and sends batches;
- at-least-once: the local cursor (``apikit_forward_cursor``) moves only after the downstream answered 2xx, so a
  crash or an outage resends the same batch later; both receivers are idempotent, so a resend is harmless;
- backoff with jitter on failure (up to ``max_backoff`` seconds), per stream, so one outage does not hold up the
  other stream;
- a downstream answer that counts events refused for good (``rejected``/``conflict``) is logged with counts only
  and the cursor moves on: resending those can never succeed.

Service tokens come from platform-identity ``client_credentials`` (``ServiceTokenSource``), one per audience.
Nothing here logs a token, a key, or an event body.
"""
import json
import logging
import os
import random
import threading
import time
from collections.abc import Callable, Mapping, Sequence
from dataclasses import dataclass, field
from typing import Any
from urllib.error import HTTPError
from urllib.parse import urlparse
from urllib.request import HTTPRedirectHandler, ProxyHandler, Request, build_opener

from ..service_token import ServiceTokenError, ServiceTokenSource
from .audit import AuditLog, to_platform_security
from .metering import Meter, to_credits_usage
from .store import CursorStore

_LOG = logging.getLogger('platform_backend_core.apikit.forward')
USAGE, AUDIT = 'usage', 'audit'
USAGE_SCOPE, AUDIT_SCOPE = 'credits:usage-write', 'audit:write'
# Receivers' limits: credits takes up to 500 events per batch (one transaction, a few round trips each), so 200
# keeps a batch well inside its 30 s request budget; security takes 40 and 8 KiB per body, so 30 maximum-size
# audit events (about 6.2 KiB) always fit.
USAGE_BATCH, AUDIT_BATCH = 200, 30
ACK_STATUSES = frozenset({'created', 'duplicate', 'conflict', 'rejected'})
MAX_RESPONSE_BYTES = 256 * 1024
Post = Callable[[str, bytes, Mapping[str, str], float], tuple[int, bytes]]
_ON = frozenset({'1', 'on', 'true', 'yes'})


class ForwardError(Exception):
    """The downstream did not accept the batch; the message holds a status, never a body or a token."""


class _NoRedirect(HTTPRedirectHandler):
    def redirect_request(self, req, fp, code, msg, headers, newurl):
        return None


def _post(url: str, body: bytes, headers: Mapping[str, str], timeout: float) -> tuple[int, bytes]:
    request = Request(url, data=body, method='POST', headers=dict(headers))
    try:
        # No proxies: an HTTP(S)_PROXY variable must never receive the bearer token or the events.
        with build_opener(ProxyHandler({}), _NoRedirect).open(request, timeout=timeout) as response:
            return response.status, response.read(MAX_RESPONSE_BYTES + 1)
    except HTTPError as error:
        error.close()
        return error.code, b''


def endpoint(url: str, name: str = 'url') -> str:
    """HTTPS, or plain HTTP only to a Railway private host (``*.railway.internal``, encrypted by the platform)."""
    parsed = urlparse(url or '')
    host = (parsed.hostname or '').lower()
    if (not host or parsed.username or parsed.password or parsed.fragment or parsed.query
            or not (parsed.scheme == 'https' or (parsed.scheme == 'http' and host.endswith('.railway.internal')))):
        raise ValueError(f'{name} must be an https URL')
    return url


class HttpBatchSender:
    """POSTs ``{"events": [...]}`` with a service bearer token; raises ``ForwardError`` unless the answer is 2xx."""

    def __init__(self, url: str, tokens: ServiceTokenSource, *, timeout: float = 10.0, post: Post | None = None,
                 name: str = 'forward') -> None:
        self.url, self.tokens, self.timeout, self.name = endpoint(url), tokens, timeout, name
        self._post = post or _post

    def send(self, events: Sequence[dict[str, Any]]) -> None:
        try:
            bearer = self.tokens.authorization()
        except ServiceTokenError as exc:
            raise ForwardError(f'{self.name}: no service token ({exc})') from None
        body = json.dumps({'events': list(events)}, separators=(',', ':')).encode()
        headers = {'Content-Type': 'application/json', 'Accept': 'application/json', 'Authorization': bearer}
        try:
            status, raw = self._post(self.url, body, headers, self.timeout)
        except Exception:  # noqa: BLE001  network failure of any kind: retry later
            raise ForwardError(f'{self.name}: downstream unreachable') from None
        if status in (401, 403):
            self.tokens.invalidate()  # a revoked or re-scoped client: fetch a fresh token next time
        if not 200 <= status < 300:
            raise ForwardError(f'{self.name}: downstream answered HTTP {status}')
        self._acknowledged(raw, len(events))

    def _acknowledged(self, raw: bytes, sent: int) -> None:
        """A 2xx counts only with the receivers' acknowledgement: ``counts`` that add up to the events sent.

        Anything else (an HTML page from a wrong URL, a proxy's empty 200, a truncated body) is a failure, so the
        cursor stays and the batch is sent again once the URL is right.
        """
        try:
            data = json.loads(raw) if raw and len(raw) <= MAX_RESPONSE_BYTES else None
        except ValueError:
            data = None
        raw_counts = data.get('counts') if isinstance(data, dict) else None
        counts: dict[str, int] = {}
        if isinstance(raw_counts, dict):
            counts = {str(k): v for k, v in raw_counts.items() if isinstance(v, int) and not isinstance(v, bool)}
        if (not isinstance(raw_counts, dict) or len(counts) != len(raw_counts) or not counts.keys() <= ACK_STATUSES
                or any(v < 0 for v in counts.values())
                or sum(counts.values()) != sent):
            raise ForwardError(f'{self.name}: downstream answered 2xx without acknowledging the batch')
        refused = {k: v for k, v in counts.items() if k in ('rejected', 'conflict') and v > 0}
        if refused:
            _LOG.warning('%s: downstream refused events for good %s (not resent)', self.name, refused)


@dataclass
class _Stream:
    name: str
    batch: Callable[[int], tuple[list[dict[str, Any]], int]]
    sender: Any
    limit: int
    failures: int = 0
    next_at: float = 0.0


@dataclass
class ForwardStatus:
    sent: dict[str, int] = field(default_factory=dict)
    failed: dict[str, str] = field(default_factory=dict)


class Forwarder:
    """Runs the enabled streams: ``run_once()`` for one pass, ``start()``/``stop()`` for the daemon thread."""

    def __init__(self, cursors: CursorStore, product: str, *, interval: float = 60.0, max_backoff: float = 900.0,
                 clock: Callable[[], float] = time.monotonic) -> None:
        if not product:
            raise ValueError('product required')
        if not 1 <= interval <= 3600 or not interval <= max_backoff <= 86400:
            raise ValueError('interval must be 1..3600 s and max_backoff interval..86400 s')
        self.cursors, self.product, self.interval, self.max_backoff, self.clock = (
            cursors, product, interval, max_backoff, clock)
        self.streams: dict[str, _Stream] = {}
        self._stop = threading.Event()
        self._thread: threading.Thread | None = None

    def _same_product(self, product: str) -> None:
        # The cursor is kept per Forwarder product; a meter or log of another product would move the wrong cursor.
        if product != self.product:
            raise ValueError('the meter or audit log belongs to another product')

    def add_usage(self, meter: Meter, sender: Any, *, limit: int = USAGE_BATCH, settle_seconds: float = 60,
                  workspace_of: Callable[[str], str | None] | None = None) -> 'Forwarder':
        """``settle_seconds`` must exceed the longest write transaction on the store (PostgreSQL: a lower ``seq``
        can commit after a higher one); SQLite writes are serialised, so any value is safe there."""
        self._same_product(meter.product)

        def batch(after: int) -> tuple[list[dict[str, Any]], int]:
            events, cursor = meter.export(after, limit, settle_seconds=settle_seconds)
            return [to_credits_usage(e, workspace_of(e.key_id) if workspace_of else None) for e in events], cursor

        self.streams[USAGE] = _Stream(USAGE, batch, sender, limit)
        return self

    def add_audit(self, audit: AuditLog, sender: Any, *, limit: int = AUDIT_BATCH) -> 'Forwarder':
        """Audit appends are serialised per product (lock), so ``seq`` order is commit order: no settle window."""
        self._same_product(audit.product)

        def batch(after: int) -> tuple[list[dict[str, Any]], int]:
            events = audit.list(after, limit)
            return [to_platform_security(e) for e in events], (events[-1].seq if events else after)

        self.streams[AUDIT] = _Stream(AUDIT, batch, sender, limit)
        return self

    def run_once(self, *, force: bool = False) -> ForwardStatus:
        """Send at most one batch per due stream. Never raises; a failure backs off that stream only."""
        status = ForwardStatus()
        for stream in self.streams.values():
            now = self.clock()
            if not force and now < stream.next_at:
                continue
            try:
                after = self.cursors.cursor_get(self.product, stream.name)
                events, cursor = stream.batch(after)
                if events:
                    stream.sender.send(events)
                    self.cursors.cursor_set(self.product, stream.name, cursor)
                status.sent[stream.name] = len(events)
                stream.failures = 0
                # A full batch means more is waiting: come back soon instead of after a whole interval.
                stream.next_at = now + (1.0 if len(events) >= stream.limit else self.interval)
            except Exception as exc:  # noqa: BLE001  forwarding must never take the service down
                stream.failures += 1
                delay = min(self.max_backoff, self.interval * 2 ** min(stream.failures, 16))
                stream.next_at = now + delay * random.uniform(0.8, 1.2)  # nosec B311: jitter, not security
                reason = str(exc) if isinstance(exc, ForwardError) else type(exc).__name__
                status.failed[stream.name] = reason
                _LOG.warning('forward %s failed (attempt %d, next in about %.0fs): %s', stream.name,
                             stream.failures, delay, reason)
        return status

    def start(self) -> None:
        """Start the daemon thread. A previous thread still finishing a request is never joined by a second one."""
        if not self.streams or (self._thread is not None and self._thread.is_alive()):
            return
        stop = self._stop = threading.Event()  # a fresh event per thread: an old thread keeps seeing its own stop
        self._thread = threading.Thread(target=self._loop, args=(stop,), name=f'apikit-forward-{self.product}',
                                        daemon=True)
        self._thread.start()
        _LOG.info('forwarding on for %s: %s', self.product, ', '.join(sorted(self.streams)))

    def stop(self, timeout: float = 5.0) -> None:
        self._stop.set()
        if self._thread is not None:
            self._thread.join(timeout)
            if not self._thread.is_alive():
                self._thread = None

    def _loop(self, stop: threading.Event) -> None:
        while not stop.is_set():
            self.run_once()
            due = min(s.next_at for s in self.streams.values())
            stop.wait(max(1.0, min(self.interval, due - self.clock())))


@dataclass(frozen=True)
class ForwardConfig:
    """``<PREFIX>`` variables. Both streams are off unless switched on; the service identity is shared.

    ===============================  ===========================================================================
    ``USAGE_FORWARD``                ``on`` to send usage to platform-credits (default off)
    ``USAGE_FORWARD_URL``            ``https://<credits host>/v1/usage``
    ``USAGE_FORWARD_AUDIENCE``       default ``credits-api``
    ``AUDIT_FORWARD``                ``on`` to send audit events to platform-security (default off)
    ``AUDIT_FORWARD_URL``            ``https://<security host>/v1/audit/events``
    ``AUDIT_FORWARD_AUDIENCE``       default ``security-api``
    ``FORWARD_TOKEN_URL``            platform-identity ``<issuer>/v1/token``
    ``FORWARD_CLIENT_ID``            the product's registered service client id
    ``FORWARD_PRIVATE_KEY_PEM``      the client's RSA private key (secret; never logged)
    ``FORWARD_INTERVAL_SECONDS``     seconds between passes, default 60 (1..3600)
    ===============================  ===========================================================================
    """

    usage_on: bool = False
    audit_on: bool = False
    usage_url: str | None = None
    usage_audience: str = 'credits-api'
    audit_url: str | None = None
    audit_audience: str = 'security-api'
    token_url: str | None = None
    client_id: str | None = None
    private_key_pem: str | None = field(default=None, repr=False)
    interval: float = 60.0

    @classmethod
    def from_env(cls, prefix: str, environ: Mapping[str, str] | None = None) -> 'ForwardConfig':
        env = os.environ if environ is None else environ

        def get(name: str) -> str | None:
            return (env.get(prefix + name) or '').strip() or None

        try:
            interval = float(get('FORWARD_INTERVAL_SECONDS') or 60)
        except ValueError:
            interval = 60.0
        return cls(usage_on=(get('USAGE_FORWARD') or '').lower() in _ON,
                   audit_on=(get('AUDIT_FORWARD') or '').lower() in _ON,
                   usage_url=get('USAGE_FORWARD_URL'), usage_audience=get('USAGE_FORWARD_AUDIENCE') or 'credits-api',
                   audit_url=get('AUDIT_FORWARD_URL'), audit_audience=get('AUDIT_FORWARD_AUDIENCE') or 'security-api',
                   token_url=get('FORWARD_TOKEN_URL'), client_id=get('FORWARD_CLIENT_ID'),
                   private_key_pem=get('FORWARD_PRIVATE_KEY_PEM'), interval=interval)

    def missing(self, prefix: str) -> list[str]:
        """Names (never values) of the variables an enabled stream still needs."""
        out = []
        if self.usage_on or self.audit_on:
            out += [prefix + n for n, v in (('FORWARD_TOKEN_URL', self.token_url), ('FORWARD_CLIENT_ID', self.client_id),
                                            ('FORWARD_PRIVATE_KEY_PEM', self.private_key_pem)) if not v]
        if self.usage_on and not self.usage_url:
            out.append(prefix + 'USAGE_FORWARD_URL')
        if self.audit_on and not self.audit_url:
            out.append(prefix + 'AUDIT_FORWARD_URL')
        return out


def build_forwarder(prefix: str, *, cursors: CursorStore, product: str, meter: Meter | None = None,
                    audit: AuditLog | None = None, environ: Mapping[str, str] | None = None,
                    post: Post | None = None, token_post: Any = None) -> Forwarder | None:
    """The forwarder the variables ask for, or None: off, or misconfigured (one error line; the service runs on).

    A misconfigured setup turns forwarding off as a whole and names the missing variables, never their values.
    ``post``/``token_post`` replace the HTTP calls in tests.
    """
    cfg = ForwardConfig.from_env(prefix, environ)
    if not (cfg.usage_on or cfg.audit_on):
        return None
    missing = cfg.missing(prefix)
    if cfg.usage_on and meter is None or cfg.audit_on and audit is None:
        missing.append('(product wiring: meter/audit)')
    if missing:
        _LOG.error('forwarding stays off: missing %s', ', '.join(missing))
        return None
    try:
        forwarder = Forwarder(cursors, product, interval=cfg.interval, max_backoff=max(900.0, cfg.interval))

        def tokens(audience: str, scope: str) -> ServiceTokenSource:
            extra: dict[str, Any] = {'post': token_post} if token_post is not None else {}
            return ServiceTokenSource(token_url=cfg.token_url or '', client_id=cfg.client_id or '',
                                      private_key_pem=cfg.private_key_pem or '', audience=audience, scope=scope,
                                      **extra)

        if cfg.usage_on and meter is not None:
            forwarder.add_usage(meter, HttpBatchSender(cfg.usage_url or '', tokens(cfg.usage_audience, USAGE_SCOPE),
                                                       post=post, name='usage->credits'))
        if cfg.audit_on and audit is not None:
            forwarder.add_audit(audit, HttpBatchSender(cfg.audit_url or '', tokens(cfg.audit_audience, AUDIT_SCOPE),
                                                       post=post, name='audit->security'))
    except ValueError as exc:
        # The validators' messages name the setting, never its value.
        _LOG.error('forwarding stays off: %s', exc)
        return None
    return forwarder
