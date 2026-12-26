# Tomato Live — Architecture

## System Diagram

```
                  ┌──────────────────────────────────────────┐
                  │         Clients & External Hooks         │
                  │  Customer · Restaurant · Rider · Webhook │
                  └────────────────────┬─────────────────────┘
                                       │ HTTPS / SSE
                                       ▼
┌──────────────────────────────────────────────────────────────────────────────┐
│                         FastAPI Application (:8000)                          │
│                                                                              │
│  ┌────────────────┐  ┌──────────────┐  ┌──────────────┐  ┌────────────────┐  │
│  │ Rate Limiter   │  │ Auth & RBAC  │  │ Order & Eval │  │ Payment        │  │
│  │ (Redis Window) │─▶│ (JWT Roles)  │─▶│ API Routers  │  │ Webhook (HMAC) │  │
│  └────────────────┘  └──────────────┘  └──────┬───────┘  └───────┬────────┘  │
│                                               │                  │           │
│  ┌────────────────────────────────────────────▼──────────────────▼────────┐  │
│  │                     Service & Data Access Layer                        │  │
│  │   Idempotency · State Machine · ETA Calculator · AI Support Tools      │  │
│  └───────────┬───────────────────────────────────────────┬────────────────┘  │
└──────────────┼───────────────────────────────────────────┼───────────────────┘
               │                                           │
               ▼                                           ▼
┌──────────────────────────────┐            ┌──────────────────────────────────┐
│   PostgreSQL / SQLite (ACID) │            │              Redis               │
│  - users, restaurants        │            │  - GEO: riders:geo               │
│  - riders (capacity, load)   │            │  - TTL: rider:alive:{id} (60s)   │
│  - orders, order_events      │            │  - Queue: dispatch:queue         │
│  - dispatch_offers           │            │  - Lock: lock:dispatch:{order}   │
│  - payment_events            │            │  - Pub/Sub: order:track:{id}     │
│  - idempotency_records       │            │  - Rate limit counters           │
└──────────────▲───────────────┘            └──────────────▲───────────────────┘
               │                                           │
               └───────────────┬───────────────────────────┘
                               │
                ┌──────────────┴──────────────┐
                │   Async Dispatch Worker     │
                │  - BRPOP dispatch:queue     │
                │  - Surge & batching scorer  │
                │  - 30s offer timeout sweep  │
                │  - 60s offline rider sweep  │
                └─────────────────────────────┘
```

## Data Model

| Table | Key Columns | Purpose |
|---|---|---|
| `users` | `id`, `email` (unique), `role` (`customer`, `restaurant`, `rider`, `admin`) | Authentication & role-based access control |
| `restaurants` | `id`, `owner_id`, `lat`, `lng` | Pickup coordinates & restaurant ownership |
| `riders` | `id`, `user_id`, `capacity`, `active_orders`, `is_online`, `lat`, `lng`, `last_ping_at` | Capacity enforcement & latest known position |
| `orders` | `id`, `customer_id`, `restaurant_id`, `rider_id`, `status`, `payment_status`, `total`, `eta_seconds` | Core order lifecycle & assignment state |
| `dispatch_offers` | `id`, `order_id`, `rider_id`, `status` (`PENDING`, `ACCEPTED`, `EXPIRED`, `SUPERSEDED`), `expires_at` | 30s timed offers to riders |
| `order_events` | `id`, `order_id`, `event_type`, `actor_role`, `actor_id`, `details_json` | Immutable audit log for tracking & AI support |
| `payment_events` | `id`, `event_id` (unique), `event_type`, `order_id`, `amount` | Webhook deduplication & idempotency |
| `idempotency_records` | `id`, `user_id`, `idempotency_key` (unique pair), `request_hash`, `status_code`, `response_json` | Idempotent `POST /api/orders` |

## Key Design Decisions & Trade-offs

1. **Preventing Double Assignment & Capacity Overflow**:
   - **Choice**: Two-layer protection — a Redis distributed lock (`SET lock:dispatch:{order_id} 1 NX EX 10`) in the async worker, plus **atomic conditional SQL updates** in `POST /api/riders/:id/offers/:offerId/accept`:
     1. `UPDATE riders SET active_orders = active_orders + 1 WHERE id = :rider_id AND active_orders < capacity`
     2. `UPDATE orders SET rider_id = :rider_id WHERE id = :order_id AND rider_id IS NULL AND status = 'READY'`
   - **Trade-off**: Relies on database ACID row locking rather than purely optimistic Redis state. This adds ~1–2 ms per accept but guarantees zero double assignments and zero capacity violations even under heavy concurrent races or worker restarts.

2. **Scaling High-Frequency Location Writes (5s Pings)**:
   - **Choice**: Rider pings (`POST /api/riders/:id/location`) update Redis GEO (`GEOADD riders:geo lng lat id`) and refresh a 60s TTL key (`SETEX rider:alive:{id} 60`). Nearest-rider dispatch queries `GEOSEARCH` in-memory.
   - **Trade-off**: Redis GEO + TTL keeps geospatial queries sub-millisecond and automatically expires silent riders after 60s. When a rider has active orders, we also update their order ETA and publish to Redis Pub/Sub (`order:track:{id}`) for SSE subscribers.

3. **30-Second Offer Timeout & Late Accepts**:
   - **Choice**: Each `DispatchOffer` stores an `expires_at` timestamp (`created_at + 30s`). Both the accept endpoint (checking `now > expires_at`) and a 1s background sweeper enforce the deadline.
   - **Trade-off**: A 1s sweeper interval means worst-case re-offer latency after timeout is ~31s rather than exact millisecond precision, which is simple, stateless, and avoids per-offer timer proliferation.

4. **SSE vs. WebSockets for Live Tracking**:
   - **Choice**: Server-Sent Events (`GET /api/orders/:id/track`) backed by Redis Pub/Sub.
   - **Trade-off**: Tracking is unidirectional (server → customer). SSE works over standard HTTP/HTTPS without WebSocket upgrade proxies, reconnects natively in browsers, and supports both `Authorization: Bearer` and `?token=` query auth.

5. **Grounded AI Support (`POST /api/support/ask`)**:
   - **Choice**: Always executes real DB/Redis tool calls (`get_order_details`, `get_rider_status`, `get_dispatch_history`) before generating an answer, with an optional Gemini LLM layer and a deterministic grounded fallback.
   - **Trade-off**: Zero hallucinated order statuses or ETAs even when no external LLM key is configured.
