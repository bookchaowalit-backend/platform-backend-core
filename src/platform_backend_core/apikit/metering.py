"""Usage metering: one append-only event per key per billable call, a daily rollup and an export cursor.

Billable outcome: only successful calls (2xx) are recorded; a failed attempt is never billed and never masks a
later successful retry. Quota still counts every accepted call, as before.

Idempotency: an event is unique by (product, key_id, operation, request_id). A successful call recorded twice for
the same operation and request id (a client retry that reuses its ``X-Request-ID``, a middleware that runs twice,
a forwarder replay) keeps one event and counts the repeat in ``duplicates``, so duplicate processing is visible
instead of silently billed twice. The same id on a different operation is a separate event. A retry that sends no
``X-Request-ID`` gets a new generated id, so it is two events, as two calls always were. Every event also gets a
server-generated ``event_id``; forwarders use that as the idempotency key downstream.

Never stored: the raw API key, request or response bodies, query strings or personal data. ``operation`` is
the route template (``/v1/items/{id}``), not the raw path.
"""
import logging
import re
import time
import uuid
from collections.abc import Callable, Iterable, Sequence
from dataclasses import asdict, dataclass
from typing import Any, Protocol

from .request_id import current_request_id, is_acceptable, new_request_id
from .store import USAGE_COLUMNS, UsageStore, utc_stamp

_LOG = logging.getLogger('platform_backend_core.apikit.metering')
KEY_ID_RE = re.compile(r'[A-Za-z0-9][A-Za-z0-9._:@-]{0,127}')


@dataclass(frozen=True)
class UsageEvent:
    seq: int
    event_id: str
    product: str
    key_id: str
    operation: str
    units: int
    status: int
    request_id: str
    occurred_at: str
    day: str
    duplicates: int


class UsageForwarder(Protocol):
    """Sends a batch downstream (platform-credits ``POST /v1/usage``); raises when it was not accepted."""

    def send(self, events: Sequence[dict[str, Any]]) -> None: ...


class Meter:
    def __init__(self, store: UsageStore, product: str, *, clock: Callable[[], float] = time.time,
                 forbidden_key_prefixes: Iterable[str] = (),
                 billable: Callable[[int], bool] = lambda status: 200 <= status < 300) -> None:
        if not product:
            raise ValueError('product required')
        self.store, self.product, self.clock = store, product, clock
        self.forbidden = tuple(forbidden_key_prefixes)
        self.billable = billable

    def record(self, *, key_id: str, operation: str, status: int, units: int = 1,
               request_id: str | None = None, strict: bool = False) -> bool | None:
        """Store one usage event. True = new, False = duplicate of this request, None = not stored.

        Not billable outcomes (by default anything but 2xx) are skipped silently; invalid input is logged.

        ``strict=False`` (default) never raises: metering must not break a customer call.
        """
        try:
            if not self.billable(int(status)):
                return None
            if not KEY_ID_RE.fullmatch(key_id or '') or key_id.startswith(self.forbidden):
                raise ValueError('key_id must be a key identifier, never the key itself')
            if not isinstance(units, int) or isinstance(units, bool) or units < 0:
                raise ValueError('units must be a non-negative integer')
            rid = request_id or current_request_id() or new_request_id()
            if not is_acceptable(rid):
                raise ValueError('invalid request id')
            now = self.clock()
            event = {'event_id': uuid.uuid4().hex, 'product': self.product, 'key_id': key_id,
                     'operation': (operation or '(unknown)')[:200], 'units': units, 'status': int(status),
                     'request_id': rid, 'occurred_at': utc_stamp(now),
                     'day': time.strftime('%Y-%m-%d', time.gmtime(now))}
            return self.store.usage_insert(event)
        except Exception:
            if strict:
                raise
            _LOG.exception('usage record failed product=%s', self.product)
            return None

    def rollup(self, day: str) -> list[dict[str, Any]]:
        """Rebuild and return the day's totals per key, operation and status class (200/400/500)."""
        names = ('key_id', 'operation', 'status_class', 'calls', 'units', 'duplicates')
        return [dict(zip(names, (*r[:2], *(int(v) for v in r[2:])), strict=True))
                for r in self.store.usage_rollup(self.product, day)]

    def export(self, after_seq: int = 0, limit: int = 500, *,
               settle_seconds: float = 0) -> tuple[list[UsageEvent], int]:
        """Events after the cursor, oldest first, and the next cursor.

        ``settle_seconds`` stops at the first event younger than that: on PostgreSQL a lower ``seq`` can commit
        after a higher one, so a cursor that runs ahead of in-flight transactions could skip an event. Holding
        back recent events (longer than any write transaction can stay open) keeps the cursor behind them.
        """
        if not 1 <= limit <= 5000:
            raise ValueError('limit must be 1..5000')
        if settle_seconds < 0:
            raise ValueError('settle_seconds must be >= 0')
        rows = self.store.usage_export(self.product, max(0, after_seq), limit)
        events = [UsageEvent(**dict(zip(USAGE_COLUMNS, r, strict=True))) for r in rows]
        if settle_seconds:
            horizon = utc_stamp(self.clock() - settle_seconds)
            settled = []
            for event in events:
                if event.occurred_at > horizon:
                    break
                settled.append(event)
            events = settled
        return events, (events[-1].seq if events else after_seq)

    def forward(self, forwarder: UsageForwarder, *, after_seq: int = 0, limit: int = 500,
                workspace_of: Callable[[str], str | None] | None = None, settle_seconds: float = 60) -> int:
        """Send one batch in the platform-credits shape; returns the next cursor (unchanged on failure).

        Only events older than ``settle_seconds`` are sent (see ``export``); downstream dedupes by event_id.
        """
        events, cursor = self.export(after_seq, limit, settle_seconds=settle_seconds)
        if events:
            forwarder.send([to_credits_usage(e, workspace_of(e.key_id) if workspace_of else None) for e in events])
        return cursor


def to_credits_usage(event: UsageEvent, workspace_id: str | None = None) -> dict[str, Any]:
    """One event in the platform-credits ``POST /v1/usage`` batch shape (record only; credits charges nothing).

    Credits dedupes on (workspace, product, key_id, operation, request_id), the same key as here. ``workspace_id``
    is optional: credits takes the workspace from the service token and refuses a different one.
    """
    body: dict[str, Any] = {'product': event.product, 'key_id': event.key_id, 'operation': event.operation,
                            'request_id': event.request_id, 'quantity': event.units, 'unit': 'call',
                            'occurred_at': event.occurred_at, 'source_event_id': event.event_id,
                            'attributes': {'status': event.status, 'duplicates': event.duplicates}}
    if workspace_id is not None:
        body['workspace_id'] = workspace_id
    return body


def event_dict(event: UsageEvent) -> dict[str, Any]:
    return asdict(event)
