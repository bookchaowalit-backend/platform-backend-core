"""API product kit: the shared standard for public API products (request id, quota, metering, audit, admin).

Storage-agnostic (``SQLiteStore`` now, ``PostgresStore`` for products on Postgres) and framework-light: an
ASGI middleware, FastAPI dependencies for the admin surface, and plain functions/classes for the rest.
See docs/api-product-standard.md for the decisions and docs/api-product-adoption.md for the adoption guide.
"""
from .admin import AdminConfig, AdminGuard, AdminMode, AdminPrincipal, admin_of
from .audit import AuditEvent, AuditForwarder, AuditLog, security_label, to_platform_security
from .forward import ForwardConfig, Forwarder, ForwardError, ForwardStatus, HttpBatchSender, build_forwarder
from .metering import Meter, UsageEvent, UsageForwarder, to_credits_usage
from .quota import Quota, QuotaDecision, QuotaUnavailable
from .request_id import (
    HEADER,
    REQUEST_ID_RE,
    RequestIdLogFilter,
    RequestIdMiddleware,
    current_request_id,
    install_log_filter,
    new_request_id,
    resolve_request_id,
)
from .store import (
    SCHEMA_VERSION,
    AuditStore,
    CursorStore,
    MemoryQuotaStore,
    PostgresStore,
    QuotaStore,
    SQLiteStore,
    Store,
    UsageStore,
)

__all__ = [
    'HEADER',
    'REQUEST_ID_RE',
    'SCHEMA_VERSION',
    'AdminConfig',
    'AdminGuard',
    'AdminMode',
    'AdminPrincipal',
    'AuditEvent',
    'AuditForwarder',
    'AuditLog',
    'AuditStore',
    'CursorStore',
    'ForwardConfig',
    'ForwardError',
    'ForwardStatus',
    'Forwarder',
    'HttpBatchSender',
    'MemoryQuotaStore',
    'Meter',
    'PostgresStore',
    'Quota',
    'QuotaDecision',
    'QuotaStore',
    'QuotaUnavailable',
    'RequestIdLogFilter',
    'RequestIdMiddleware',
    'SQLiteStore',
    'Store',
    'UsageEvent',
    'UsageForwarder',
    'UsageStore',
    'admin_of',
    'build_forwarder',
    'current_request_id',
    'install_log_filter',
    'new_request_id',
    'resolve_request_id',
    'security_label',
    'to_credits_usage',
    'to_platform_security',
]
