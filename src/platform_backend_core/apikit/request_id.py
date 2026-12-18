"""One request id per request: accepted or generated, echoed, in the logs and the Sentry scope.

Rule (same as platform-api-gateway ``server.py``): a caller's ``X-Request-ID`` is kept when it matches
``[A-Za-z0-9][A-Za-z0-9._:-]{0,127}``; ``X-Correlation-Id`` (cellkit, edge) is accepted as an alias; otherwise
a new id (32 hex characters) is generated. The response always carries ``X-Request-ID``.

On top of the gateway rule, a value that looks like a credential is replaced too, because the id is written to
logs, Sentry, usage and audit rows: known key prefixes (``tba_``, ``sk_``, ``rk_``, ``pk_``, ``whsec_``, ``eyJ``),
the JWT shape ``a.b.c`` (three base64url segments of 8+ characters, 40+ in all), and long high-entropy strings (over 64 characters with more than 4 bits per character).
"""
import contextlib
import contextvars
import logging
import math
import re
import sys
import uuid
from collections.abc import Iterable
from typing import Any

HEADER = 'X-Request-ID'
REQUEST_ID_RE = re.compile(r'[A-Za-z0-9][A-Za-z0-9._:-]{0,127}')
_SOURCES = (b'x-request-id', b'x-correlation-id')  # in order of preference
_CREDENTIAL_PREFIX = re.compile(r'(?i)^(?:tba|sk|rk|pk|whsec)_|^eyJ')
# A signed token: three base64url segments, long enough to carry a header, claims and a signature (a short
# dotted id such as `client.prod.retry` stays a valid correlation id).
_JWT_SHAPE = re.compile(r'^(?=.{40,}$)[A-Za-z0-9_-]{8,}\.[A-Za-z0-9_-]{8,}\.[A-Za-z0-9_-]{8,}$')
_CURRENT: contextvars.ContextVar[str | None] = contextvars.ContextVar('apikit_request_id', default=None)


def new_request_id() -> str:
    return uuid.uuid4().hex


def _entropy(value: str) -> float:
    counts = {c: value.count(c) for c in set(value)}
    return -sum(n / len(value) * math.log2(n / len(value)) for n in counts.values())


def looks_like_credential(value: str) -> bool:
    """True for a value that could be an API key, provider secret or JWT (never kept as a request id)."""
    return bool(_CREDENTIAL_PREFIX.search(value) or _JWT_SHAPE.fullmatch(value)
                or (len(value) > 64 and _entropy(value) > 4.0))


def is_acceptable(value: str) -> bool:
    """The gateway's charset and length rule, minus anything that looks like a credential."""
    return bool(REQUEST_ID_RE.fullmatch(value)) and not looks_like_credential(value)


def resolve_request_id(headers: Iterable[tuple[bytes, bytes]]) -> tuple[str, bool]:
    """(request id, generated?) from raw ASGI headers. Invalid values are ignored, never echoed."""
    found: dict[bytes, str] = {}
    for name, value in headers:
        lname = name.lower()
        if lname in _SOURCES and lname not in found:
            found[lname] = value.decode('latin-1').strip()
    for source in _SOURCES:
        candidate = found.get(source, '')
        if is_acceptable(candidate):
            return candidate, False
    return new_request_id(), True


def current_request_id() -> str | None:
    """The id of the request being served in this context (None outside a request)."""
    return _CURRENT.get()


def _tag_sentry(request_id: str) -> None:
    sentry = sys.modules.get('sentry_sdk')  # never import Sentry for a service that does not use it
    if sentry is None:
        return
    with contextlib.suppress(Exception):  # error reporting must never break a request
        scope = sentry.get_isolation_scope() if hasattr(sentry, 'get_isolation_scope') else None
        if scope is not None:
            scope.set_tag('request_id', request_id)
        else:
            sentry.set_tag('request_id', request_id)


class RequestIdMiddleware:
    """Pure ASGI middleware. Add it last so it is the outermost user middleware.

    Sets ``scope['state']['request_id']`` (``request.state.request_id`` in Starlette/FastAPI), the context
    variable read by ``current_request_id()`` and the log filter, and the Sentry ``request_id`` tag.

    ``plain_500=True``: on an unhandled error, answer Starlette's own plain ``500 Internal Server Error`` here,
    with the request id, before re-raising. Use it only when the app has no ``debug=True`` and no 500/Exception
    handler, because those run outside user middleware and would no longer get to answer.
    """

    def __init__(self, app: Any, *, sentry: bool = True, plain_500: bool = False) -> None:
        self.app, self.sentry, self.plain_500 = app, sentry, plain_500

    async def __call__(self, scope: dict, receive: Any, send: Any) -> None:
        if scope['type'] not in ('http', 'websocket'):
            await self.app(scope, receive, send)
            return
        request_id, _generated = resolve_request_id(scope.get('headers') or [])
        scope.setdefault('state', {})['request_id'] = request_id
        token = _CURRENT.set(request_id)
        if self.sentry:
            _tag_sentry(request_id)
        raw = request_id.encode()
        started = False

        async def send_with_id(message: dict) -> None:
            nonlocal started
            if message['type'] == 'http.response.start':
                started = True
                headers = [(k, v) for k, v in message.get('headers', []) if k.lower() != b'x-request-id']
                message = {**message, 'headers': [*headers, (b'x-request-id', raw)]}
            await send(message)

        try:
            await self.app(scope, receive, send_with_id)
        except Exception:
            # An unhandled error: answer the same plain 500 Starlette's ServerErrorMiddleware would, but with the
            # request id, then re-raise so the server error middleware, the logs and Sentry still see the error.
            if self.plain_500 and scope['type'] == 'http' and not started:
                await send_with_id({'type': 'http.response.start', 'status': 500,
                                    'headers': [(b'content-type', b'text/plain; charset=utf-8'),
                                                (b'content-length', b'21')]})
                await send_with_id({'type': 'http.response.body', 'body': b'Internal Server Error'})
            raise
        finally:
            _CURRENT.reset(token)


class RequestIdLogFilter(logging.Filter):
    """Adds ``record.request_id`` ('-' outside a request) so a format can use ``%(request_id)s``."""

    def filter(self, record: logging.LogRecord) -> bool:
        if not hasattr(record, 'request_id'):
            record.request_id = current_request_id() or '-'
        return True


def install_log_filter(logger: logging.Logger | None = None) -> RequestIdLogFilter:
    """Attach the filter to every handler of ``logger`` (default: root). Idempotent."""
    target = logger or logging.getLogger()
    log_filter = RequestIdLogFilter()
    for handler in target.handlers:
        if not any(isinstance(f, RequestIdLogFilter) for f in handler.filters):
            handler.addFilter(log_filter)
    return log_filter
