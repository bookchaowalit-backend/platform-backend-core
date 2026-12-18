"""Admin surface kept apart from the public API, with a migration path off a static admin token.

Two surfaces, chosen by ``<PREFIX>ADMIN_MODE``:

=========  ===============================================  ===================================================
mode       public ``/v1/admin/*`` (static token header)     internal admin surface (host-gated, owner JWT)
=========  ===============================================  ===================================================
legacy     on (today's behaviour; the default)              off (404)
both       on                                               on   (migration: prove the new path works)
internal   off (404, also with the right token)             on   (cutover done)
=========  ===============================================  ===================================================

The internal surface answers only when the request's Host is in ``<PREFIX>ADMIN_HOSTS`` (the service's private
host name, e.g. ``api.railway.internal``; a public edge never routes that host to the service) and carries an
RS256 bearer token from platform-identity, verified with ``platform_backend_core.TokenVerifier`` (exact issuer and
audience), whose subject is in ``<PREFIX>ADMIN_ACTORS`` and, when set, has scope ``<PREFIX>ADMIN_SCOPE``. A person's
own token only: a delegated or service token (claims ``act``, ``via`` or ``client_id``, which platform-identity puts
on client_credentials and delegated exchanges) is refused even when its subject is listed. Deny by default: no hosts, no verifier settings or no actors means nobody gets in. Every refusal is audited.
"""
import base64
import enum
import hmac
import json
import logging
import os
import threading
from collections.abc import Callable, Mapping
from dataclasses import dataclass, field
from typing import Any

from fastapi import Header, HTTPException, Request

from ..auth import AuthenticationError, TokenVerifier
from .audit import AuditLog

_LOG = logging.getLogger('platform_backend_core.apikit.admin')
# Claims platform-identity sets on service (client_credentials) and delegated tokens; never on a person's own token.
NOT_A_PERSON_CLAIMS = frozenset({'act', 'via', 'client_id'})


def _person_token(authorization: str | None) -> bool:
    """Called only after ``TokenVerifier.verify`` succeeded on the same header (signature, issuer, audience and times
    are already checked); this only reads the payload's claim names: no delegation or service claims."""
    try:
        payload = (authorization or '').split(' ', 1)[1].split('.')[1]
        claims = json.loads(base64.urlsafe_b64decode(payload + '=' * (-len(payload) % 4)))
    except Exception:  # noqa: BLE001  unreadable here means refuse
        return False
    return isinstance(claims, dict) and not (NOT_A_PERSON_CLAIMS & claims.keys())


class AdminMode(enum.StrEnum):
    LEGACY = 'legacy'
    BOTH = 'both'
    INTERNAL = 'internal'


@dataclass(frozen=True)
class AdminPrincipal:
    actor: str  # identity subject (UUID) for the internal surface; 'static-token' for the legacy one
    method: str  # 'jwt' or 'static-token'


def _split(value: str | None) -> frozenset[str]:
    return frozenset(v.strip().lower() for v in (value or '').split(',') if v.strip())


@dataclass(frozen=True)
class AdminConfig:
    mode: AdminMode = AdminMode.LEGACY
    static_token: str | None = None
    issuer: str | None = None
    audience: str | None = None
    jwks_url: str | None = None
    public_key: str | None = None
    allowed_actors: frozenset[str] = field(default_factory=frozenset)
    required_scope: str | None = None
    internal_hosts: frozenset[str] = field(default_factory=frozenset)

    @classmethod
    def from_env(cls, prefix: str, environ: Mapping[str, str] | None = None) -> 'AdminConfig':
        env = os.environ if environ is None else environ

        def get(name: str) -> str | None:
            return (env.get(prefix + name) or '').strip() or None

        raw_mode = (get('ADMIN_MODE') or 'legacy').lower()
        try:
            mode = AdminMode(raw_mode)
        except ValueError:
            _LOG.warning('unknown %sADMIN_MODE; keeping legacy', prefix)
            mode = AdminMode.LEGACY
        return cls(mode=mode, static_token=get('ADMIN_TOKEN'), issuer=get('ADMIN_JWT_ISSUER'),
                   audience=get('ADMIN_JWT_AUDIENCE'), jwks_url=get('ADMIN_JWT_JWKS_URL'),
                   public_key=get('ADMIN_JWT_PUBLIC_KEY'), allowed_actors=_split(get('ADMIN_ACTORS')),
                   required_scope=get('ADMIN_SCOPE'), internal_hosts=_split(get('ADMIN_HOSTS')))


def _host_of(request: Request) -> str:
    host = (request.headers.get('host') or '').strip().lower()
    if host.startswith('[') and ']' in host:  # [::1]:8000
        return host[:host.index(']') + 1]
    return host.rsplit(':', 1)[0] if host.count(':') == 1 else host


class AdminGuard:
    """FastAPI dependencies for both admin surfaces. ``config`` is read per request (env changes apply)."""

    def __init__(self, config: Callable[[], AdminConfig], audit: AuditLog | None = None) -> None:
        self.config, self.audit = config, audit
        self._verifiers: dict[tuple, TokenVerifier] = {}
        self._lock = threading.Lock()

    def _verifier(self, cfg: AdminConfig) -> TokenVerifier | None:
        if not cfg.issuer or not cfg.audience or not (cfg.jwks_url or cfg.public_key):
            return None
        cache_key = (cfg.issuer, cfg.audience, cfg.jwks_url, cfg.public_key)
        with self._lock:
            verifier = self._verifiers.get(cache_key)
            if verifier is None:
                if cfg.jwks_url:
                    verifier = TokenVerifier(issuer=cfg.issuer, audience=cfg.audience, jwks_url=cfg.jwks_url)
                else:
                    verifier = TokenVerifier(issuer=cfg.issuer, audience=cfg.audience, public_key=cfg.public_key)
                self._verifiers = {cache_key: verifier}  # keep only the current configuration's verifier
            return verifier

    def _deny(self, request: Request, surface: str, reason: str, actor: str = 'anonymous') -> None:
        if self.audit is not None:
            # The route template (/v1/admin/keys/{name}), never the raw path: path segments are caller input.
            template = getattr(request.scope.get('route'), 'path', None) or '(unmatched)'
            self.audit.record(actor=actor, action='admin.auth.denied', target=str(template)[:500],
                              outcome='denied', detail={'surface': surface, 'reason': reason,
                                                        'method': request.method})

    def legacy(self) -> Callable[..., AdminPrincipal]:
        """Dependency for the public ``/v1/admin/*`` routes: the static ``X-Admin-Token`` header."""

        def require_static_token(request: Request, x_admin_token: str | None = Header(default=None)) -> AdminPrincipal:
            cfg = self.config()
            if cfg.mode is AdminMode.INTERNAL or not cfg.static_token:
                raise HTTPException(404, 'not found')
            if not x_admin_token or not hmac.compare_digest(x_admin_token.encode(), cfg.static_token.encode()):
                self._deny(request, 'public', 'static-token')
                raise HTTPException(401, 'bad admin token')
            principal = AdminPrincipal('static-token', 'static-token')
            request.state.admin = principal
            return principal

        return require_static_token

    def internal(self) -> Callable[..., AdminPrincipal]:
        """Dependency for the internal admin surface: private host + owner/service JWT + actor allow-list."""

        def require_owner_token(request: Request) -> AdminPrincipal:
            cfg = self.config()
            if cfg.mode is AdminMode.LEGACY:
                raise HTTPException(404, 'not found')
            if _host_of(request) not in cfg.internal_hosts:
                self._deny(request, 'internal', 'host')
                raise HTTPException(404, 'not found')
            verifier = self._verifier(cfg)
            if verifier is None:
                raise HTTPException(503, 'admin sign-in is not configured')
            try:
                token_principal = verifier.verify(request.headers.get('authorization'))
            except AuthenticationError:
                self._deny(request, 'internal', 'token')
                raise HTTPException(401, 'unauthorized', headers={'WWW-Authenticate': 'Bearer'}) from None
            actor = str(token_principal.actor).lower()
            if not _person_token(request.headers.get('authorization')):
                self._deny(request, 'internal', 'delegated', actor)
                raise HTTPException(403, 'forbidden')
            if actor not in cfg.allowed_actors:
                self._deny(request, 'internal', 'actor', actor)
                raise HTTPException(403, 'forbidden')
            if cfg.required_scope and cfg.required_scope not in token_principal.scopes:
                self._deny(request, 'internal', 'scope', actor)
                raise HTTPException(403, 'forbidden')
            principal = AdminPrincipal(actor, 'jwt')
            request.state.admin = principal
            return principal

        return require_owner_token


def admin_of(request: Request) -> AdminPrincipal:
    """The principal a guard dependency put on the request (handlers shared by both surfaces read it)."""
    principal: Any = getattr(request.state, 'admin', None)
    if not isinstance(principal, AdminPrincipal):
        raise HTTPException(500, 'admin principal missing')
    return principal
