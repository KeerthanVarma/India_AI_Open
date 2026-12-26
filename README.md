# Tomato delivery backend

FastAPI service for authenticated ordering, payment-gated state transitions, durable asynchronous dispatch, rider location updates, and SSE tracking. The OpenAPI UI is available at `/docs`.

## Live deployment

- Demo frontend: [Tomato Live](https://tomato-live.vercel.app)
- API health: [https://tomato-api-4mcm.onrender.com/health](https://tomato-api-4mcm.onrender.com/health)
- OpenAPI docs: [https://tomato-api-4mcm.onrender.com/docs](https://tomato-api-4mcm.onrender.com/docs)
- Architecture and data model: [ARCHITECTURE.md](./ARCHITECTURE.md)

The frontend URL is public and returns a page, but the last deployment served a bundle that does not match the checked-in `frontend/` files. Vercel reports a completed deployment, yet the live production alias still needs its project/root mapping corrected. Health and docs load without authentication. Order and operations actions require the role-specific bearer tokens described below. The Render free service can sleep when idle, so its first API request may be slow.

## Run locally

```powershell
py -m venv .venv
.\.venv\Scripts\Activate.ps1
pip install -r requirements.txt
$env:JWT_SECRET = "use-a-long-random-secret"
$env:WEBHOOK_SECRET = "local-test-webhook-secret"
$env:ENABLE_EVAL_ACTORS = "true"
uvicorn app.main:app --reload
```

SQLite is the local default. For deployment, set `DATABASE_URL` to a PostgreSQL connection string such as `postgresql+psycopg://user:password@host:5432/tomato`; do not use SQLite for multiple service processes. Tables are created at startup.

For a local PostgreSQL-backed deployment, set the secrets in `.env` and run `docker compose up --build`; the app is exposed on port 8000. The compose file includes development-only database credentials—replace them and set strong secrets before any public deployment.
Start from `.env.example` (`Copy-Item .env.example .env` in PowerShell), then replace the sample database password, JWT secret, webhook secret, and admin bootstrap token. `JWT_SECRET` must be at least 32 bytes and `WEBHOOK_SECRET` at least 16 bytes; the app refuses to start without either. Compose requires these secrets rather than silently using unsafe defaults. The container runs as a non-root user, and `/health` checks database readiness.

### Render evaluation deployment

The root [`render.yaml`](./render.yaml) defines a free evaluation-only deployment in Singapore with generated JWT/admin secrets, PostgreSQL, health checks, and the required evaluation hooks. In Render, create a Blueprint from this public repository and review its resources before syncing. This template intentionally sets the test webhook secret and enables actor creation; do not use it for real payments or production traffic. Render's free web service can sleep when idle, and its free PostgreSQL database expires after 30 days. The `render-keep-warm` GitHub Actions workflow pings `/health` every 5 minutes to reduce cold starts. Keeping the service warm continuously can use about 720 of the workspace's 750 monthly free instance-hours, and scheduled jobs can be delayed, so this is not a hard latency guarantee. Upgrade both plans and replace the webhook secret before any durable/public production use. The app automatically adapts Render's `postgres://`/`postgresql://` database URL to the installed psycopg driver.

### Vercel frontend
The static demo UI source is in `frontend/`. The intended Vercel Root Directory is `frontend/`, with server-side environment variables `TOMATO_API_ORIGIN=https://tomato-api-4mcm.onrender.com` and `WEBHOOK_SECRET=whsec_aiopen_r2_test`. The last Vercel check for `main` completed, but the public production alias served a different HTML bundle than the checked-in source. Correct the Vercel project/root and production-domain mapping before treating the live URL as this repository's current frontend. The demo payment function keeps the webhook secret on the server and only signs payment events for orders owned by the authenticated customer. This mock payment setup is evaluation-only; do not use it as a real payment flow.

The page's **Live operations** section reads actual recent orders, delivery coordinates, rider locations, freshness, and capacity from the admin-only `GET /api/ops/dashboard` endpoint. Connect with an admin JWT; the browser keeps it in `sessionStorage` and polls every five seconds only while the tab is visible. For first-time setup or session recovery, enter the backend's `ADMIN_BOOTSTRAP_TOKEN` in the page. The key creates the first admin through the one-time bootstrap route or mints a fresh seven-day JWT for an existing admin. Copy and store that JWT securely if you need to reconnect after the tab session ends. Treat the backend key as a privileged secret; never put it in Vercel's public frontend environment or source code. OpenStreetMap tiles require a network connection; tables remain available if the map service is unavailable. The separate demo workflow still creates evaluation actors and simulated rider movement, and is explicitly labeled as a demo.

Important environment settings:

| Variable | Purpose |
| --- | --- |
| `DATABASE_URL` | SQLAlchemy database URL |
| `POSTGRES_PASSWORD` | Compose PostgreSQL password; use alphanumeric characters so it is safe in the connection URL |
| `JWT_SECRET` | Required HS256 bearer token signing key (at least 32 bytes) |
| `WEBHOOK_SECRET` | Required payment webhook HMAC secret (at least 16 bytes); use `whsec_aiopen_r2_test` only for the evaluation deployment |
| `ENABLE_EVAL_ACTORS` | Set to `true` only in the evaluation deployment to enable `/api/eval/actors` |
| `ADMIN_BOOTSTRAP_TOKEN` | Privileged secret for first-admin bootstrap and admin session recovery; required by Compose |
| `DISPATCH_RADIUS_KM` | Rider search radius (default 5 km) |

After bootstrapping the first admin, create restaurants and riders through `POST /api/admin/users`. Customers can self-register through `POST /api/auth/register`. Both return a bearer token. Rider registration by an admin requires an initial `latitude` and `longitude`.

### Evaluation test logins

The evaluation deployment enables `POST /api/eval/actors`. Call it to create fresh customer, restaurant, and rider test identities; its response contains one JWT per identity. Keep the returned tokens private and send them as `Authorization: Bearer <token>`. This endpoint creates new rows each time, and is disabled by default outside the evaluation deployment. There are no fixed test passwords or JWTs in the repository.

```powershell
$actors = Invoke-RestMethod -Method Post `
  -Uri "https://tomato-api-4mcm.onrender.com/api/eval/actors" `
  -ContentType "application/json" `
  -Body (@{
    riders = 1
    restaurants = 1
    customers = 1
    near = @{ lat = 23.0; lng = 72.5 }
    rider_capacity = 2
  } | ConvertTo-Json -Depth 4)
$actors | ConvertTo-Json -Depth 5
```

## API outline

- `POST /api/orders` — customer bearer token, `Idempotency-Key`, restaurant ID, line items, and delivery coordinates (top-level `delivery_latitude`/`delivery_longitude` or `delivery_address: {lat, lng}`). Returns `id`, `status`, and `total`.
- `POST /api/payments/webhook` — signed `payment.succeeded` event. The signature is `X-Signature: t=<unix seconds>,v1=<hex HMAC-SHA256(secret, "<t>.<raw body>")>`. Replays with the same event ID and body are idempotent; signatures older than five minutes are rejected.
- `POST /api/orders/{id}/status` — restaurant/admin moves an order to `ACCEPTED` and `READY`; only the assigned rider/admin can move it to `PICKED_UP` and `DELIVERED`. Customers and restaurants may cancel before `READY`. Acceptance and readiness require successful payment.
- `POST /api/riders/{id}/location` — rider bearer token; updates the rider's current coordinate and last-seen time. A rider with no ping for 60 seconds is excluded from dispatch.
- `GET /api/riders/{id}/offers` and `POST /api/riders/{id}/offers/{offerId}/accept` — list and accept a rider's live offers. Offers expire after 30 seconds; late acceptance returns `409` and the order is re-queued.
- `GET /api/orders/{id}` — authorized order details.
- `POST /api/auth/bootstrap-admin` — first-admin bootstrap guarded by `X-Bootstrap-Token`.
- `POST /api/auth/admin-session` — returns a fresh admin JWT only when the privileged `X-Bootstrap-Token` matches and an admin already exists.
- `GET /api/ops/dashboard?limit=100` — admin-only live operational summary, most recent orders, and rider positions/availability. `limit` is bounded from 1 to 200; sensitive delivery coordinates are never exposed by this route to unauthenticated users or non-admin roles.
- `GET /api/orders/{id}/track` — authenticated Server-Sent Events. Send `Authorization: Bearer <token>` and optionally `Last-Event-ID`; event payloads include status, rider coordinates, and a distance-based ETA when available.
- `POST /api/support/ask` — customer-only, order-grounded answers to tracking and delay questions. Answers and operations delay classifications use database lookup tools and explicitly report when order data does not establish a cause.

All errors use `{"error":{"code":"...","message":"..."}}`; validation errors additionally include `details`.

## Feature status

| Requirement | Status | Implementation |
| --- | --- | --- |
| M1 authentication, roles, validation, shared errors | Implemented | HS256 JWTs, role checks, Pydantic request validation, and one error envelope. Admins provision restaurant and rider accounts. |
| M2 order state machine and idempotency | Implemented | Legal transitions are enforced; order keys are unique per customer and bound to a request hash. |
| M3 location ingestion and offline riders | Implemented | Pings replace the current rider coordinate and timestamp; riders older than 60 seconds are excluded. |
| M4 asynchronous dispatch and capacity safety | Implemented | A database-backed worker runs outside HTTP requests; PostgreSQL row locks and a unique live-offer index guard concurrent workers. |
| M5 realtime tracking and ETA | Implemented | Authenticated SSE streams status and rider updates; ETA is a straight-line estimate. |
| M6 signed, idempotent payment webhook | Implemented with mock payments | HMAC signatures, a five-minute timestamp window, event-ID deduplication, and amount checks are enforced. |
| M7 order-grounded support and delay classification | Implemented with deterministic tools | `lookup_order` and `classify_delay` read order data; no external LLM is called. |
| G1 dispatch race integration tests | Implemented | PostgreSQL tests cover competing workers and parallel acceptances; SQLite skips lock-dependent tests. |
| G2 300-order / 100-rider simulator | Implemented | `simulator.py` exercises the delivery flow and five-second location pings. |
| Bonus batching and surge pricing | Not implemented | No batching or surge assignment logic is present. |

The simulator and database-lock design are intended for the evaluation workload, but the Render free plan cannot guarantee a seconds-level dispatch SLA. Run `python simulator.py --base-url <api-origin>` against an always-on PostgreSQL deployment to measure the target in that environment.

## AI usage log

- Development: AI coding assistance was used to help implement and review the backend, troubleshoot tests, and write documentation. The API's factual answers are grounded in stored order data as described above.
- Runtime support: `POST /api/support/ask` calls the exact internal tools `lookup_order` and `classify_delay`. The answer's status comes from the stored order; the service does not call an external AI model or invent an unobserved status.

## Dispatch and concurrency

Changing an order to `READY` writes a dispatch job in the same transaction. A service-lifecycle worker polls this durable queue outside the HTTP request. PostgreSQL row locks with `SKIP LOCKED` claim work, lock a candidate rider before reserving capacity, and serialize changes to the order. The partial unique index allows at most one live offer per order. An outstanding offer reserves a rider-capacity slot; on acceptance, that reservation becomes an assigned active order, with the rider row locked while freshness and capacity are checked. The dispatch job is rescheduled for the earlier of the offer timeout and the rider's 60-second freshness cutoff. A rider who goes offline has the offer withdrawn and must ping again before accepting; late or offline acceptance returns `409` and re-queues the order. Thus a late offer cannot be accepted, and another worker cannot create a second live offer for the same order.

Rider pings overwrite the current coordinate, geohash cell, and freshness timestamp on the rider row rather than accumulating a location-history row per ping. An index on the geohash cell narrows the indexed search to cells covering the coordinate bounding box; dispatch then ranks the remaining fresh riders by Haversine distance. The queue is persisted in the same database, so no separate broker is required for this single-service deployment.

The browser tracking client reconnects after a dropped stream and resumes from the last received event ID. The scheduled keep-warm ping reduces Render Free cold starts, but schedule delays and the Free plan's resource limits mean it cannot guarantee the brief's seconds-level dispatch latency; use an always-on plan for a hard SLA.

The browser demo uses a route simulator: after a rider marks an order picked up, it sends a location ping every five seconds along the configured route and enables delivery completion once the simulated trip ends. The map is deliberately labeled schematic, and the ETA is a straight-line distance estimate—not street routing or live traffic. The demo payment endpoint and evaluation actor endpoint are for testing only. A production launch still needs a real payment provider, a rider app with user-consented device GPS, an approved mapping/routing provider, durable always-on hosting/database capacity, and operational monitoring. The evaluation Render blueprint intentionally uses a public test webhook secret, enables unauthenticated test-actor creation, and provisions expiring Free database resources; it is not production-safe.

For production, run against PostgreSQL and use a strong `JWT_SECRET`, `WEBHOOK_SECRET`, and `ADMIN_BOOTSTRAP_TOKEN`. Multiple service processes can safely share the queue through database row locking. The worker is intentionally in the application lifecycle for a single deployable; the queue can later be moved to Redis Streams without changing the order HTTP contract.

## Test

```powershell
pip install -r requirements.txt
pytest -q
```

The PostgreSQL concurrency tests cover parallel offer acceptance against rider capacity and competing dispatch workers for one order; they are skipped on SQLite because SQLite does not implement row-level `FOR UPDATE` locks. Set `TOMATO_TEST_DATABASE_URL` to a dedicated PostgreSQL test database to run them. `python simulator.py --base-url http://localhost:8000` simulates the 300-order/100-rider evaluation target with five-second rider location pings and requires all orders to be delivered within two minutes. The order and rider counts and deadline can be overridden with `--orders`, `--riders`, and `--deadline-seconds`.

GitHub Actions runs the complete test suite against a temporary PostgreSQL 16 service on pushes and pull requests.
