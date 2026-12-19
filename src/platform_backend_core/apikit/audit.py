"""Audit log for admin and security events: append-only, hash-chained per product, request id attached.

Events: key create/disable/enable/rotate, plan change, admin authentication failures, admin reads of customer
lists. ``detail`` holds small structured facts (plan names, counts, booleans), never secrets, keys, tokens or
personal data such as email addresses. The local table is the record; ``forward.Forwarder`` copies events to
platform-security ``POST /v1/audit/events`` when the product switches it on (``AuditForwarder`` is its interface).
"""
import hashlib
import json
import logging
import re
import threading
import time
import uuid
from collections.abc import Callable, Mapping, Sequence
from dataclasses import dataclass
from typing import Any, Protocol

from .request_id import current_request_id, is_acceptable
from .store import AUDIT_COLUMNS, GENESIS, AuditStore, utc_stamp

_LOG = logging.getLogger('platform_backend_core.apikit.audit')
NAME_RE = re.compile(r'[a-z][a-z0-9_.:-]{0,63}')
OUTCOMES = frozenset({'success', 'denied', 'failure'})
MAX_DETAIL_BYTES = 4096
_SECRETISH = re.compile(r'(?i)(token|secret|password|api[_-]?key|authorization)')
# Values that look like an email address, a bearer/JWT or a provider key are refused.
_SECRET_VALUE = re.compile(r'@|\beyJ[A-Za-z0-9_-]{5,}|\b(?:tba|sk|rk|pk|whsec)_[A-Za-z0-9_-]{8,}|(?i:bearer\s)')


@dataclass(frozen=True)
class AuditEvent:
    seq: int
    event_id: str
    product: str
    occurred_at: str
    actor: str
    action: str
    target: str | None
    outcome: str
    request_id: str | None
    detail: dict[str, Any]
    prev_hash: str
    hash: str


class AuditForwarder(Protocol):
    def send(self, events: Sequence[dict[str, Any]]) -> None: ...


def _canonical(obj: Any) -> str:
    return json.dumps(obj, sort_keys=True, separators=(',', ':'), ensure_ascii=False, allow_nan=False)


def chain_hash(prev: str, row: Mapping[str, Any]) -> str:
    body = {k: row[k] for k in ('event_id', 'product', 'occurred_at', 'actor', 'action', 'target', 'outcome',
                                'request_id', 'detail')}
    return hashlib.sha256((prev + _canonical(body)).encode()).hexdigest()


def _clean_detail(detail: Mapping[str, Any] | None) -> str:
    detail = dict(detail or {})
    for key, value in detail.items():
        if not isinstance(key, str) or _SECRETISH.search(key):
            raise ValueError(f'audit detail key not allowed: {key!r}')
        if not (value is None or isinstance(value, (bool, int, float, str))):
            raise ValueError('audit detail values must be scalars')
        if isinstance(value, str) and _SECRET_VALUE.search(value):
            raise ValueError(f'audit detail value of {key!r} looks like personal data or a credential')
    text = _canonical(detail)
    if len(text.encode()) > MAX_DETAIL_BYTES:
        raise ValueError('audit detail too large')
    return text


class AuditLog:
    def __init__(self, store: AuditStore, product: str, *, clock: Callable[[], float] = time.time,
                 failure_events_per_minute: int = 60) -> None:
        if not product:
            raise ValueError('product required')
        self.store, self.product, self.clock = store, product, clock
        self.failure_budget = failure_events_per_minute
        self._lock = threading.Lock()
        self._window, self._failures, self._suppressed = 0, 0, 0

    def record(self, *, actor: str, action: str, target: str | None = None, outcome: str = 'success',
               detail: Mapping[str, Any] | None = None, request_id: str | None = None,
               strict: bool = False) -> AuditEvent | None:
        """Append one event. ``strict=False`` logs and returns None on failure instead of raising.

        Denied/failed events are capped per minute (flooding protection); the overflow is counted in the log.
        """
        try:
            if not NAME_RE.fullmatch(action or ''):
                raise ValueError('action must be a lower-case dotted name')
            if outcome not in OUTCOMES:
                raise ValueError('unknown outcome')
            if not actor or len(actor) > 200:
                raise ValueError('actor required (max 200)')
            if target is not None and len(target) > 500:
                raise ValueError('target too long')
            rid = request_id or current_request_id()
            if rid is not None and not is_acceptable(rid):
                rid = None
            detail_json = _clean_detail(detail)
            now = self.clock()
            if outcome != 'success' and not self._within_failure_budget(now):
                return None

            def build(prev: str) -> dict[str, Any]:
                row = {'event_id': uuid.uuid4().hex, 'product': self.product, 'occurred_at': utc_stamp(now),
                       'actor': actor, 'action': action, 'target': target, 'outcome': outcome,
                       'request_id': rid, 'detail': json.loads(detail_json), 'prev_hash': prev}
                row['hash'] = chain_hash(prev, row)
                row['detail'] = detail_json
                return row

            return self._event(self.store.audit_append(self.product, build))
        except Exception:
            if strict:
                raise
            _LOG.exception('audit record failed product=%s action=%s', self.product, action)
            return None

    def list(self, after_seq: int = 0, limit: int = 100) -> list[AuditEvent]:
        if not 1 <= limit <= 1000:
            raise ValueError('limit must be 1..1000')
        return [self._event(r) for r in self.store.audit_list(self.product, max(0, after_seq), limit)]

    def verify(self) -> dict[str, Any]:
        """Recompute the chain; report the first event whose link or content does not match."""
        prev, checked, after = GENESIS, 0, 0
        while True:
            page = self.list(after, 1000)
            for e in page:
                row = {**e.__dict__}
                if e.prev_hash != prev or chain_hash(prev, row) != e.hash:
                    return {'ok': False, 'checked': checked, 'first_broken_seq': e.seq}
                prev, checked = e.hash, checked + 1
            if len(page) < 1000:
                return {'ok': True, 'checked': checked, 'first_broken_seq': None}
            after = page[-1].seq

    def _event(self, row: Sequence[Any]) -> AuditEvent:
        data = dict(zip(AUDIT_COLUMNS, row, strict=True))
        data['detail'] = json.loads(data['detail']) if isinstance(data['detail'], str) else data['detail']
        data['seq'] = int(data['seq'])
        return AuditEvent(**data)

    def _within_failure_budget(self, now: float) -> bool:
        minute = int(now // 60)
        with self._lock:
            if minute != self._window:
                if self._suppressed:
                    _LOG.warning('audit: %d denied/failed events not stored last minute product=%s',
                                 self._suppressed, self.product)
                self._window, self._failures, self._suppressed = minute, 0, 0
            if self._failures >= self.failure_budget:
                self._suppressed += 1
                return False
            self._failures += 1
            return True


_LABEL_BAD = re.compile(r'[^a-z0-9_.-]+')


def security_label(value: str | None, *, fallback: str = 'none') -> str:
    """A platform-security identifier label: ``[a-z][a-z0-9_.-]{0,63}`` (lower-cased, other characters -> ``_``)."""
    text = _LABEL_BAD.sub('_', (value or '').strip().lower()).strip('_')
    if not text or not text[0].isalpha():
        text = f'x_{text}' if text else fallback
    return text[:64]


def to_platform_security(event: AuditEvent) -> dict[str, Any]:
    """One event in the platform-security ``POST /v1/audit/events`` batch shape.

    platform-security keeps identifier labels only (no free text, no detail): ``action`` is
    ``<product>.<action>`` (plus ``.denied``/``.failure`` when that outcome is not already in the name), ``target``
    the event target as a label. The local hash-chained row stays the full record; ``idempotency_key`` (the event
    id) joins the two. Workspace and actor are bound by platform-security from the service token.
    """
    action = f'{event.product}.{event.action}'
    suffix = ''
    if event.outcome != 'success' and not action.endswith('.' + event.outcome):
        suffix = '.' + event.outcome  # kept whole: a long action never loses its outcome to truncation
    action = security_label(action)[:64 - len(suffix)] + suffix
    target = event.target
    if target is not None and _SECRET_VALUE.search(target):
        target = 'redacted'  # an e-mail address, a token or a provider key never leaves the product
    return {'idempotency_key': event.event_id, 'action': action, 'target': security_label(target)}
