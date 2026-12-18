# API product standard (apikit)

Status: implemented in `platform_backend_core.apikit` (2026-12-18). First adopter: thai-business-api.
Correlation: Platform API step 4 (BOO-475 follow-up), architecture-docs
`systems/architecture/shared-platform-p1-design.md` sections 1, 3 and 4.

Every public API product (customers with their own API keys) uses the same five pieces: request id,
quota, usage metering, audit log and a separate admin surface. This page records what was decided and
why. The adoption guide is [api-product-adoption.md](api-product-adoption.md).

## Where the code lives

`platform-backend-core`, sub-package `platform_backend_core.apikit`.

- It is the existing shared backend library (MIT, public, installed by commit pin). It already holds the
  RS256 `TokenVerifier` the admin surface needs and depends on FastAPI and psycopg already.
- `platform-cellkit` was rejected: it is a framework for `cell.yaml` microservices on Postgres; a product
  like thai-business-api (SQLite, its own routes) would have to take the whole framework.
- `platform-observability` was rejected: it is a telemetry exporter library with no FastAPI auth,
  storage or quota code, and no adopter yet.
- No new repository, service, database or paid dependency. Cost: $0.

## Decisions

| Piece | Decision | Why |
|---|---|---|
| Request id | `X-Request-ID`, rule `[A-Za-z0-9][A-Za-z0-9._:-]{0,127}` (the gateway's). `X-Correlation-Id` accepted as an alias. Invalid, missing or credential-like (key prefixes `tba_ sk_ rk_ pk_ whsec_ eyJ`, JWT shape, over 64 high-entropy characters): new 32-hex id. Always echoed. Put in `request.state.request_id`, a context variable, the log filter (`%(request_id)s`) and the Sentry tag `request_id`. | One name across the gateway, cells and products; the alias keeps cellkit callers working. |
| Quota | Durable counters per product, key id, period and UTC bucket (`minute`, `day`), in the product's own database. All periods are checked and charged in one transaction; a refusal changes nothing. Key id = a stable id derived from the key hash, never a display name. | Survives deploys and is shared by replicas on the same store. A fixed minute can allow two allowances across a boundary, so a product that already promises a rolling 60-second limit keeps that limiter and uses the kit for the daily count (thai-business-api does). |
| Quota on storage failure | Fail-open by default: decide with an in-process counter, log once a minute. `fail_open=False` gives 503. | Keeps today's customer behaviour (the in-memory limiter never failed a call). |
| Metering | Append-only `apikit_usage_events`, one row per key per billable call: product, key id (never the key), operation (route template), units, status, request id, time. Only 2xx outcomes are billable. Unique by (product, key id, operation, request id); a repeat raises `duplicates` instead of adding a row; a retry without a supplied id is two events. Daily rollup table rebuilt from events. Cursor export and a background forwarder (`apikit.forward`, off by default) to platform-credits `POST /v1/usage`, which records usage only (charges nothing). | The owner's rule: request id is correlation, so a repeat is counted and visible, never silently billed twice. Credits dedupes on the same (product, key id, operation, request id) key, so a forwarder resend is harmless. |
| Audit | Append-only `apikit_audit`, hash-chained per product: actor, action, target, outcome, request id, small scalar detail (no keys, tokens or email addresses: refused). Denied admin attempts store the route template, never the raw path. Denied events capped per minute against flooding. Background forwarder (off by default) to platform-security `POST /v1/audit/events` as identifier labels (`<product>.<action>[.<outcome>]`, target label); the event id is the idempotency key. | The local hash-chained row stays the full record; platform-security is the central index. Each producer needs its own identity service client (client_credentials). |
| Admin | Two surfaces by `<PREFIX>ADMIN_MODE`: `legacy` (today, default), `both` (migration), `internal` (cutover). Internal surface: request Host must be the private host, RS256 token from platform-identity (exact issuer and audience), subject in an allow-list, optional scope. Deny by default; every refusal audited. | Separates admin from the public host without a new service. The static token keeps working until the owner flips the mode, so nothing breaks. |
| Forwarding | One daemon thread per product (`build_forwarder(prefix, ...)`), a stream per destination, a local cursor per stream (`apikit_forward_cursor`, schema version 2) that moves only after a 2xx. Backoff with jitter per stream. Events a receiver refuses for good (`conflict`/`rejected` counts) are logged by count and skipped. Service tokens from platform-identity client_credentials (`ServiceTokenSource`), scopes `credits:usage-write` and `audit:write`. | At-least-once without a queue or a new service; never on the request path, so an outage downstream cannot slow or fail a customer call. |
| Storage | `Store` protocol with `SQLiteStore` (own file, or the product's transaction factory) and `PostgresStore` (psycopg pool, `migrate()` as a release step). Tables prefixed `apikit_`, additive only, version in `apikit_schema`. Append-only by triggers in both dialects. | Products keep their database; no shared central database. |

## What is not covered yet

- Charging for forwarded usage: credits records it only; prices, allowances and settlement are a later step.
- Tenant workspaces per API key: a product's usage lands in its service client's workspace, with the key id kept.
- A shared public ingress: deferred until a second public product exists (BOO-475).
- `RateLimit-*` response headers (products keep their documented headers).
- Key rotation as an operation: the audit action `admin.key.rotate` is reserved; products add the endpoint.
