"""Durable per-key quota: fixed UTC windows ('minute', 'day'), atomic, shared by every replica on one store.

A fixed window is never stricter than a 60-second sliding log with the same limit (every call in one minute
bucket is within 60 s of the others), so moving a product from a sliding in-memory limiter to this never refuses
a call the old limiter allowed. It can allow up to twice the per-minute limit across a minute boundary.

Store failure policy (``fail_open``):
- True (default): the call is decided by an in-process fallback counter, logged once per minute, and marked
  ``degraded``. Customers are never refused because our storage failed; limits still apply per process.
- False: ``QuotaUnavailable`` is raised and the product answers 503.
"""
import logging
import threading
import time
from collections.abc import Callable, Mapping
from dataclasses import dataclass

from .store import MemoryQuotaStore, QuotaStore

_LOG = logging.getLogger('platform_backend_core.apikit.quota')

PERIODS: dict[str, tuple[str, int]] = {'minute': ('%Y-%m-%dT%H:%M', 60), 'day': ('%Y-%m-%d', 86400)}
KEEP_BUCKETS = {'minute': 5 * 60, 'day': 40 * 86400}  # pruned after this many seconds


class QuotaUnavailable(RuntimeError):
    """The quota store failed and the product chose fail-closed."""


@dataclass(frozen=True)
class QuotaDecision:
    allowed: bool
    refused_period: str | None
    used: Mapping[str, int]
    limits: Mapping[str, int]
    retry_after: int | None = None  # seconds to the next bucket of the refused period
    degraded: bool = False  # decided by the in-process fallback because the store failed


def bucket_of(period: str, now: float) -> str:
    return time.strftime(PERIODS[period][0], time.gmtime(now))


class Quota:
    def __init__(self, store: QuotaStore, product: str, *, clock: Callable[[], float] = time.time,
                 fail_open: bool = True, prune_every: int = 1000) -> None:
        if not product:
            raise ValueError('product required')
        self.store, self.product, self.clock = store, product, clock
        self.fail_open, self.prune_every = fail_open, prune_every
        self.fallback = MemoryQuotaStore()
        self._calls = 0
        self._lock = threading.Lock()
        self._last_error_log = 0.0

    def hit(self, key_id: str, limits: Mapping[str, int], units: int | Mapping[str, int] = 1) -> QuotaDecision:
        """Count one call (or ``units``) against every period in ``limits``, in that order; refuse atomically."""
        if not key_id:
            raise ValueError('key_id required')
        for period in limits:
            if period not in PERIODS:
                raise ValueError(f'unknown period {period}')
        now = self.clock()
        per = {p: (units[p] if isinstance(units, Mapping) else units) for p in limits}
        for period, cost in per.items():
            if isinstance(cost, bool) or not isinstance(cost, int) or cost < 0:
                raise ValueError(f'units for {period} must be a non-negative integer')
        checks = [(p, bucket_of(p, now), int(limits[p]), int(per[p])) for p in limits]
        degraded = False
        try:
            allowed, refused, used = self.store.quota_consume(self.product, key_id, checks, now)
        except Exception:  # noqa: BLE001  storage failure: apply the documented policy
            if not self.fail_open:
                raise QuotaUnavailable('quota store unavailable') from None
            self._log_store_error(now)
            allowed, refused, used = self.fallback.quota_consume(self.product, key_id, checks, now)
            degraded = True
        retry_after = None
        if refused is not None:
            length = PERIODS[refused][1]
            retry_after = max(1, int(length - now % length))
        self._maybe_prune(now)
        return QuotaDecision(allowed, refused, used, dict(limits), retry_after, degraded)

    def used(self, key_id: str, period: str = 'day') -> int:
        now = self.clock()
        try:
            return self.store.quota_used(self.product, key_id, period, bucket_of(period, now))
        except Exception:  # noqa: BLE001
            self._log_store_error(now)
            return self.fallback.quota_used(self.product, key_id, period, bucket_of(period, now))

    def reset(self, key_id: str | None = None) -> None:
        """Clear counters (operations and tests only)."""
        self.store.quota_reset(self.product, key_id)
        self.fallback.quota_reset(self.product, key_id)

    def prune(self, now: float | None = None) -> int:
        now = self.clock() if now is None else now
        removed = 0
        for period, keep in KEEP_BUCKETS.items():
            # The fallback first: during a store outage it is the one that grows.
            self.fallback.quota_prune(self.product, period, bucket_of(period, now - keep))
        for period, keep in KEEP_BUCKETS.items():
            removed += self.store.quota_prune(self.product, period, bucket_of(period, now - keep))
        return removed

    def _maybe_prune(self, now: float) -> None:
        with self._lock:
            self._calls += 1
            due = self.prune_every > 0 and self._calls % self.prune_every == 0
        if due:
            try:
                self.prune(now)
            except Exception:  # noqa: BLE001  housekeeping never fails a call
                _LOG.warning('quota prune failed product=%s', self.product)

    def _log_store_error(self, now: float) -> None:
        with self._lock:
            if now - self._last_error_log < 60:
                return
            self._last_error_log = now
        _LOG.exception('quota store failed; deciding in process (fail-open) product=%s', self.product)
