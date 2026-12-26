# Tomato Live — Order Dispatch & Live Tracking Backend

Production-grade backend for **Tomato Live**: real-time order state machine, idempotent order creation, Redis GEO rider tracking with 60s offline detection, async queue-driven dispatch with 30s offer timeouts, atomic concurrency-safe offer acceptance, live SSE tracking with dynamic ETA, signed payment webhooks, and grounded tool-calling AI support.

## Architecture

```
  Client / Rider / Restaurant / Webhook
                 │
                 ▼
       FastAPI Gateway (:8000)
   ┌─────┬───────┼────────┬──────────┐
   ▼     ▼       ▼        ▼          ▼
 Auth  Orders  Riders  Payments  AI Support
         │       │        │          │
         ▼       ▼        ▼          ▼
   PostgreSQL / SQLite (ACID state & atomic claims)
                 │
                 ▼
     Redis (GEO, 60s Heartbeat TTL, Dispatch Queue, Pub/Sub, Rate Limit)
                 │
         ┌───────┴───────┐
         ▼               ▼
  Async Dispatch    SSE Tracking
  Worker + Sweeper  (/api/orders/:id/track)
```

### Walkthrough Key Questions

1. **How double assignment is prevented**:
   - The async dispatch worker acquires a per-order Redis distributed lock (`SET lock:dispatch:{order_id} 1 NX EX 10`) before selecting a rider and creating an offer.
   - On `POST /api/riders/:id/offers/:offerId/accept`, the DB transaction performs two atomic conditional updates:
     - `UPDATE riders SET active_orders = active_orders + 1 WHERE id = :rider_id AND active_orders < capacity` (enforces capacity).
     - `UPDATE orders SET rider_id = :rider_id WHERE id = :order_id AND rider_id IS NULL AND status = 'READY'` (guarantees at most one rider claims the order).
     - If either conditional update affects 0 rows, the transaction rolls back and returns `409 Conflict` (`RIDER_AT_CAPACITY` or `ORDER_ALREADY_ASSIGNED`).

2. **What happens when a rider accepts after the 30s timeout**:
   - `accept_offer` checks `now > offer.expires_at`. If expired, it marks the offer `EXPIRED` and returns `409 OFFER_EXPIRED`.
   - Meanwhile, the background offer sweeper (`sweep_expired_offers`) runs every 1s, marks timed-out `PENDING` offers as `EXPIRED`, records the rider in `order:tried_riders:{order_id}`, and re-enqueues the `READY` order onto `dispatch:queue` so it moves to the next nearest available rider.

3. **How location writes scale**:
   - `POST /api/riders/:id/location` writes coordinates to **Redis GEO** (`GEOADD riders:geo lng lat rider_id`) and refreshes a 60-second TTL key (`SETEX rider:alive:{rider_id} 60 <ts>`).
   - `GEOSEARCH` queries run in O(N+log(M)) in-memory in Redis.
   - Riders silent for >60s automatically lose their `rider:alive:{id}` key and are excluded from dispatch and pruned from `riders:geo`.

## Quickstart

### Option 1: Docker Compose (PostgreSQL + Redis + API + Worker)

```bash
docker compose up --build
```

OpenAPI docs: `http://localhost:8000/docs`

### Option 2: Local Python

```bash
python -m venv .venv
.venv\Scripts\activate  # Windows
pip install -r requirements.txt
cp .env.example .env
# Set USE_MEMORY_REDIS=true in .env if Redis is not running locally
uvicorn app.main:app --reload --port 8000
```

## Key Endpoints

- `POST /api/orders` (requires `Idempotency-Key` header)
- `GET /api/orders/:id`
- `POST /api/orders/:id/status` (`PLACED → ACCEPTED → READY → PICKED_UP → DELIVERED`, plus `CANCELLED`)
- `GET /api/orders/:id/track` (Server-Sent Events `text/event-stream`, supports `Authorization: Bearer <token>` or `?token=<jwt>`)
- `POST /api/riders/:id/location`
- `GET /api/riders/:id/offers`
- `POST /api/riders/:id/offers/:offerId/accept`
- `POST /api/payments/webhook` (`X-Signature: t=<unix>,v1=<hex HMAC-SHA256>`, default secret `whsec_aiopen_r2_test`)
- `POST /api/support/ask` (tool-calling grounded AI support + ops delay classification)
- `POST /api/eval/actors` (enabled via `ENABLE_EVAL_HOOKS=true`)
- `GET /docs` (OpenAPI / Swagger UI)

## Bonus Features Implemented

- **Route-aware Batching**: Riders with `capacity >= 2` and 1 active order can be batched with a second order whose dropoff is within 4 km detour.
- **Surge-aware Assignment**: Dynamically expands dispatch search radius when `READY` orders outnumber available riders.
- **Rate Limiting**: Redis-backed fixed-window rate limiter (`429 RATE_LIMITED` with `Retry-After` header), keyed per authenticated actor (or IP for unauthenticated requests).

## Feature Status

| Requirement | Status | Implementation |
|---|---|---|
| M1 Auth, roles, validation, consistent errors | Done | `app/auth.py`, `app/routers/auth.py`, `app/main.py` |
| M2 Order state machine & idempotency | Done | `app/routers/orders.py`, `app/models.py` |
| M3 Rider locations (Redis GEO) & 60s offline | Done | `app/routers/riders.py`, `app/workers/dispatch_worker.py` |
| M4 Async queue dispatch, 30s timeout, race safety | Done | `app/workers/dispatch_worker.py`, `app/routers/riders.py` |
| M5 Live SSE tracking & dynamic ETA | Done | `GET /api/orders/:id/track`, `app/eta.py` |
| M6 Signed payment webhook & idempotency | Done | `POST /api/payments/webhook`, `app/routers/payments.py` |
| M7 Grounded AI support & ops delay classification | Done | `POST /api/support/ask`, `app/routers/support.py` |
| G1 Concurrency race integration tests | Done | `tests/test_dispatch_races.py` |
| G2 200-order / 100-rider simulator | Done | `scripts/simulate.py` |
| Bonus: Route batching, surge radius, rate limiting | Done | `app/workers/dispatch_worker.py`, `app/middleware/rate_limit.py` |

## Test Logins & Seeding

You can create test actors in two ways:
1. **Eval Hook** (`ENABLE_EVAL_HOOKS=true`): `POST /api/eval/actors` returns ready-to-use JWTs for `riders`, `restaurants`, and `customers`.
2. **Auth Endpoints**: `POST /api/auth/register` and `POST /api/auth/login` with any email/password and role (`customer`, `restaurant`, `rider`, `admin`).

## AI Usage Log

- Used AI coding assistance to scaffold FastAPI routers, SQLAlchemy models, Pydantic schemas, `InMemoryRedis` test double, concurrency race tests, and documentation.
- Manually reviewed and verified all state-machine transitions, atomic SQL conditional updates (`active_orders < capacity`, `rider_id IS NULL`), HMAC-SHA256 webhook verification, and SSE streaming behavior via `pytest`.

## Running Tests & Simulator

```bash
# Run unit & concurrency race integration tests
pytest -v

# Run 200-order, 100-moving-rider simulator against running server
python scripts/simulate.py --base-url http://localhost:8000 --orders 200 --riders 100
```
