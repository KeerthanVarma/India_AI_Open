# Architecture

Tomato is one FastAPI deployable with separate API, persistence, dispatch, location, payment, and support modules. PostgreSQL is the shared source of truth in deployment. SQLite is provided for local development only.

## Request and dispatch flow

```mermaid
flowchart LR
  Customer[Customer client] -->|POST /api/orders + Idempotency-Key| API[FastAPI order API]
  Restaurant[Restaurant client] -->|ACCEPTED / READY| API
  Rider[Rider app, 5 second pings] -->|POST /api/riders/{id}/location| API
  Payment[Mock payment provider] -->|Signed payment.succeeded webhook| API

  API --> DB[(PostgreSQL)]
  API -->|READY transaction inserts dispatch job| Queue[(dispatch_jobs)]
  Worker[Async dispatch worker] -->|claim job with SKIP LOCKED| Queue
  Worker -->|geohash candidates, distance, locks| DB
  Worker -->|30 second offer| Rider
  Rider -->|accept offer| API
  API -->|tracking events| DB
  Customer -->|GET /api/orders/{id}/track (SSE)| Gateway[Realtime stream]
  Gateway -->|poll tracking_events and emit status, location, ETA| DB
  API -->|lookup_order / classify_delay| Support[Support tools]
  Support --> DB
```

### Order and payment lifecycle

1. A customer creates an order with `POST /api/orders`, an `Idempotency-Key`, item data, and a delivery coordinate. The API stores the order as `PLACED` with payment `PENDING` and returns `id`, `status`, and `total`.
2. The webhook verifies `X-Signature` against the exact raw request body and a timestamp no more than five minutes old. It checks the amount and records the event ID and body hash in the same transaction as the payment update. Replays of the same event are idempotent; a reused ID with a changed body is rejected.
3. Only after payment succeeds can the restaurant move the order to `ACCEPTED` and `READY`. The `READY` transition writes a dispatch job in that same database transaction.
4. The worker claims due jobs outside the HTTP request. It selects fresh riders within the configured radius, orders them by Haversine distance, and reserves a capacity slot by creating one live offer. The rider has 30 seconds to accept. Expiry or stale location causes the job to try the next candidate.
5. Acceptance locks the order and rider rows, rechecks offer expiry, rider freshness, and capacity, then assigns the rider. The partial unique index on live offers prevents a second simultaneous offer for the same order.

## Data model

| Table | Purpose and important constraints |
| --- | --- |
| `users` | Customer, restaurant, rider, and admin identities. Rider rows hold current coordinates, geohash cell, availability, capacity, and last ping time. The role/availability/freshness index supports dispatch filtering. |
| `orders` | Customer and restaurant IDs, optional assigned rider, status, total, line items, delivery coordinate, payment status, and timestamps. |
| `idempotency_keys` | Unique `(customer_id, key)` plus the canonical request hash and resulting order ID. A key reused with different input returns a conflict. |
| `dispatch_jobs` | One durable row per order, with queue state and next eligible time. The primary key prevents duplicate jobs for an order. |
| `offers` | Rider reservation and offer state/expiry. A partial unique index permits at most one row with `OFFERED` state per order. Rider/status/expiry indexes support offer lookup and capacity accounting. |
| `tracking_events` | Append-only status, assignment, and rider-location snapshots consumed by SSE clients using an event ID cursor. |
| `webhook_events` | Unique payment event ID, body hash, and processing time for replay protection. |

## Concurrency and location writes

Every location ping updates one rider row; the service does not store a separate row for each five-second ping. Dispatch filters by a geohash cover and coordinate bounding box, then computes exact Haversine distance for the remaining candidates. A rider is online only when available and seen in the last 60 seconds.

PostgreSQL row locks serialize workers claiming each dispatch job and riders competing for capacity. The offer row reserves one capacity slot; an accepted order then counts as an active assigned order. Offer acceptance locks the job, order, and rider and checks capacity again before assignment. SQLite does not provide the row-lock behavior required for this guarantee, so it is not a multi-process deployment option.

The worker polls the database as part of the service lifecycle, sleeping when no job is due. Queue creation is transactional with the `READY` status change, so a process restart does not lose queued dispatch work. Running more API processes is supported with PostgreSQL row locking, though the free Render plan and a polling worker are not a hard real-time SLA.

## Realtime and support

`GET /api/orders/{id}/track` authenticates the requesting customer, restaurant, assigned rider, or admin. It streams persisted tracking events as Server-Sent Events and accepts `Last-Event-ID` for resume. The stream checks for new events once per second. Rider location events include a rider coordinate and an ETA when the ping is fresh. The ETA assumes 25 km/h over a straight line; it does not include road routing, traffic, or restaurant prep time.

Support uses two database tools with stable names: `lookup_order` returns stored order status and fresh assigned-rider coordinates; `classify_delay` applies explicit rules to that result. A missing or stale rider position is reported as unavailable. The runtime does not call an external LLM.

## Trade-offs and limits

- A relational database queue avoids another service and makes order readiness and queue insertion atomic. At higher throughput, a broker such as Redis Streams could reduce polling load while retaining the same API contract.
- Current rider state is compact and cheap to overwrite. It does not provide a full GPS breadcrumb history; `tracking_events` stores updates for active order tracking, not a general analytics archive.
- Geohash plus SQL bounding filters keeps deployment simple and indexed. PostGIS or Redis GEO may be preferable for more complex spatial workloads or larger geographies.
- SSE and one-second database polling keep the gateway simple for a single deployable. A dedicated pub/sub gateway would reduce repeated database reads at high concurrent connection counts.
- The payment provider is a mock and the configured evaluation webhook secret is public by design. Use a real provider and a private deployment secret before production use.
- The Vercel frontend is a demo client. Production still needs an authenticated rider app, real payment integration, road-routing ETA, monitoring, and explicit data retention policies.
