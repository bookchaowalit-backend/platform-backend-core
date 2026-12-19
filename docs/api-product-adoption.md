# Adopting the API product standard (one page)

For the next public API product. Read [api-product-standard.md](api-product-standard.md) first.

## 1. Install

Pin a reviewed commit (no git needed in the image):

```toml
dependencies = ["platform-backend-core @ https://github.com/bookchaowalit-backend/platform-backend-core/archive/<commit>.tar.gz"]
```

## 2. Storage

```python
from platform_backend_core.apikit import SQLiteStore, PostgresStore
store = SQLiteStore(transaction=my_db_transaction)   # your own SQLite connection and lock
# or: register SQLiteStore.schema_sql() with your schema step / call store.migrate()
store = PostgresStore(dsn)                             # Postgres: run store.migrate() as a release step
```

## 3. Request id (first, outermost)

```python
from platform_backend_core.apikit import RequestIdMiddleware, install_log_filter
logging.basicConfig(format='%(asctime)s %(levelname)s %(name)s %(message)s request_id=%(request_id)s')
install_log_filter()
app.add_middleware(RequestIdMiddleware)   # add it after every other middleware
```

## 4. Quota and metering in the key dependency

```python
quota, meter = Quota(store, 'my-api'), Meter(store, 'my-api', forbidden_key_prefixes=('myk_',))

def require_key(request: Request, x_api_key: str | None = Header(default=None)):
    key = find_key(x_api_key)                      # your key lookup (store only a hash of the key)
    # key.id: stable and unique (derived from the key hash), never a display name
    decision = quota.hit(key.id, {'minute': plan.per_minute, 'day': plan.per_day})
    if not decision.allowed:
        raise HTTPException(429, ..., headers={'Retry-After': str(decision.retry_after)})
    request.state.api_key, request.state.units = key, 1
    return key
```

After the response (an `http` middleware): when `request.state.api_key` is set, call
`meter.record(key_id=key.id, operation=<route template>, status=<status>, units=request.state.units)`.
It never raises and records only 2xx outcomes. Use the route template, never the raw path. A product that
already promises a rolling 60-second limit keeps that limiter and charges only `{'day': ...}` here.

## 5. Audit

`audit = AuditLog(store, 'my-api')`; record key create, disable, enable, rotate, plan change and admin
reads: `audit.record(actor=admin.actor, action='admin.key.disable', target=key_id, detail={'from': 'active'})`.
No email addresses, keys or tokens in `detail` (refused).

## 6. Admin surface

```python
guard = AdminGuard(lambda: AdminConfig.from_env('MYAPI_'), audit=audit)
public = APIRouter(dependencies=[Depends(guard.legacy())])     # only if you have a legacy admin token
internal = APIRouter(dependencies=[Depends(guard.internal())])
internal.add_api_route('/internal/admin/keys', create_key, methods=['POST'], include_in_schema=False)
```

New products start in `internal` mode with no static token. Variables: `MYAPI_ADMIN_MODE`,
`MYAPI_ADMIN_HOSTS` (private host, e.g. `my-api.railway.internal`), `MYAPI_ADMIN_JWT_ISSUER`,
`MYAPI_ADMIN_JWT_AUDIENCE`, `MYAPI_ADMIN_JWT_JWKS_URL`, `MYAPI_ADMIN_ACTORS` (owner subject UUIDs),
optional `MYAPI_ADMIN_SCOPE`. Handlers read the caller with `admin_of(request)`.

## 6b. Forwarding (optional, off by default)

```python
from platform_backend_core.apikit import build_forwarder

FORWARDER = build_forwarder('MYAPI_', cursors=store, product=PRODUCT, meter=meter, audit=audit)
# in the app lifespan: if FORWARDER: FORWARDER.start() ... FORWARDER.stop()
```

Variables (the receiver must list this client: credits `CREDITS_USAGE_PRODUCTS_JSON` binds its subject to the product): `MYAPI_USAGE_FORWARD=on` + `MYAPI_USAGE_FORWARD_URL` (credits `https://.../v1/usage`),
`MYAPI_AUDIT_FORWARD=on` + `MYAPI_AUDIT_FORWARD_URL` (security `https://.../v1/audit/events`), and the service
identity `MYAPI_FORWARD_TOKEN_URL`, `MYAPI_FORWARD_CLIENT_ID`, `MYAPI_FORWARD_PRIVATE_KEY_PEM` (secret store
only). Register the client in platform-identity first (scopes `credits:usage-write`, `audit:write`; audiences
`credits-api`, `security-api`). A missing variable keeps forwarding off and logs the names that are missing.
Run it in one process only (one replica, or one worker), like any cursor-based job.

## 7. Tests to copy

From `runtime_tests/test_apikit.py`: quota survives a restart, refused calls change nothing, concurrency,
duplicate request ids meter once, audit rows carry the request id, the public host never serves the
admin surface, and the admin surface refuses a wrong host, token, actor or scope. From
`runtime_tests/test_apikit_forward.py`: forwarding is off by default, the cursor moves only after acceptance and
survives a restart, one stream's outage does not hold up the other, and nothing secret reaches the logs.

## 8. Checklist before production

- Error shape and limits unchanged for existing customers; OpenAPI lists `X-Request-ID`.
- Migration is additive; old code runs against the new schema (rollback = redeploy the old image).
- Admin mode stays `legacy` (or `internal` for a new product) until the owner switches it.
