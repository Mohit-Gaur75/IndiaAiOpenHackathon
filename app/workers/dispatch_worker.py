import asyncio
import json
import logging
from datetime import datetime, timedelta, timezone
from sqlalchemy import func, select, update
from app.config import settings
from app.database import AsyncSessionLocal
from app.eta import compute_surge_multiplier, haversine_km
from app.models import (
    DispatchOffer,
    OfferStatus,
    Order,
    OrderEvent,
    OrderStatus,
    Rider,
    new_uuid,
)
from app.redis_client import get_redis

logger = logging.getLogger("tomato.dispatch")


def _utcnow() -> datetime:
    return datetime.now(timezone.utc)


async def dispatch_order_job(order_id: str) -> str | None:
    """
    Process a single dispatch job for a READY, unassigned order.
    Returns the created offer_id if an offer was sent, or None.
    """
    redis = await get_redis()
    lock_key = f"lock:dispatch:{order_id}"
    acquired = await redis.set(lock_key, "1", nx=True, ex=10)
    if not acquired:
        return None

    try:
        async with AsyncSessionLocal() as db:
            order = await db.scalar(select(Order).where(Order.id == order_id))
            if order is None or order.status != OrderStatus.READY or order.rider_id is not None:
                return None

            # Skip if there is already an active PENDING offer for this order
            now = _utcnow()
            existing_pending = await db.scalar(
                select(DispatchOffer).where(
                    DispatchOffer.order_id == order_id,
                    DispatchOffer.status == OfferStatus.PENDING,
                    DispatchOffer.expires_at > now,
                )
            )
            if existing_pending is not None:
                return existing_pending.id

            # Surge-aware radius expansion (Bonus)
            pending_ready_count = await db.scalar(
                select(func.count(Order.id)).where(
                    Order.status == OrderStatus.READY,
                    Order.rider_id.is_(None),
                )
            ) or 0
            online_riders_count = await db.scalar(
                select(func.count(Rider.id)).where(
                    Rider.is_online.is_(True),
                    Rider.active_orders < Rider.capacity,
                )
            ) or 0
            surge = compute_surge_multiplier(pending_ready_count, online_riders_count)
            search_radius_km = (
                settings.DISPATCH_SURGE_RADIUS_KM if surge > 1.0 else settings.DISPATCH_RADIUS_KM
            )

            geo_candidates = await redis.geosearch(
                "riders:geo",
                longitude=order.pickup_lng,
                latitude=order.pickup_lat,
                radius=search_radius_km,
                unit="km",
                sort="ASC",
                withdist=True,
                withcoord=True,
                count=50,
            )

            tried_riders = await redis.smembers(f"order:tried_riders:{order_id}")

            # Score candidates: prefer idle riders, then batchable riders on same route
            scored_candidates: list[tuple[float, str]] = []
            for entry in geo_candidates:
                rider_id = str(entry[0])
                dist_km = float(entry[1])

                if rider_id in tried_riders:
                    continue

                # Check 60s heartbeat
                alive = await redis.exists(f"rider:alive:{rider_id}")
                if not alive:
                    await redis.zrem("riders:geo", rider_id)
                    await db.execute(update(Rider).where(Rider.id == rider_id).values(is_online=False))
                    continue

                rider = await db.scalar(select(Rider).where(Rider.id == rider_id))
                if rider is None or rider.active_orders >= rider.capacity:
                    continue

                # Check if rider already has a pending offer for this order
                dup_offer = await db.scalar(
                    select(DispatchOffer).where(
                        DispatchOffer.order_id == order_id,
                        DispatchOffer.rider_id == rider_id,
                        DispatchOffer.status == OfferStatus.PENDING,
                    )
                )
                if dup_offer is not None:
                    continue

                # Bonus: Route-aware batching penalty/bonus when rider already has 1 active order
                score = dist_km
                if rider.active_orders > 0:
                    active_order = await db.scalar(
                        select(Order).where(
                            Order.rider_id == rider_id,
                            Order.status.in_([OrderStatus.READY, OrderStatus.PICKED_UP]),
                        )
                    )
                    if active_order is not None:
                        detour_km = haversine_km(
                            active_order.dropoff_lat,
                            active_order.dropoff_lng,
                            order.dropoff_lat,
                            order.dropoff_lng,
                        )
                        # Only batch if dropoffs are reasonably aligned (<= 4 km)
                        if detour_km > 4.0:
                            continue
                        score = dist_km + 0.5 * detour_km + 0.5  # slight preference for idle riders

                scored_candidates.append((score, rider_id))

            if not scored_candidates:
                # If all nearby riders were already tried, clear tried set and retry later
                if tried_riders:
                    await redis.delete(f"order:tried_riders:{order_id}")
                await db.commit()
                return None

            scored_candidates.sort(key=lambda x: x[0])
            chosen_rider_id = scored_candidates[0][1]

            offer = DispatchOffer(
                id=new_uuid(),
                order_id=order_id,
                rider_id=chosen_rider_id,
                status=OfferStatus.PENDING,
                created_at=now,
                expires_at=now + timedelta(seconds=settings.OFFER_TTL_SECONDS),
            )
            db.add(offer)
            db.add(
                OrderEvent(
                    id=new_uuid(),
                    order_id=order_id,
                    event_type="OFFER_SENT",
                    actor_role="dispatch_worker",
                    actor_id=chosen_rider_id,
                    details_json=json.dumps({"offer_id": offer.id, "surge": surge}),
                )
            )
            await db.commit()
            return offer.id
    finally:
        await redis.delete(lock_key)


async def sweep_expired_offers() -> int:
    """Mark expired PENDING offers as EXPIRED and re-enqueue unassigned READY orders."""
    now = _utcnow()
    requeued = 0
    redis = await get_redis()

    async with AsyncSessionLocal() as db:
        expired_offers = (
            await db.scalars(
                select(DispatchOffer).where(
                    DispatchOffer.status == OfferStatus.PENDING,
                    DispatchOffer.expires_at <= now,
                )
            )
        ).all()

        if not expired_offers:
            return 0

        for offer in expired_offers:
            offer.status = OfferStatus.EXPIRED
            offer.responded_at = now
            await redis.sadd(f"order:tried_riders:{offer.order_id}", offer.rider_id)

            order = await db.scalar(select(Order).where(Order.id == offer.order_id))
            if order and order.status == OrderStatus.READY and order.rider_id is None:
                job = json.dumps(
                    {
                        "order_id": order.id,
                        "pickup_lat": order.pickup_lat,
                        "pickup_lng": order.pickup_lng,
                        "dropoff_lat": order.dropoff_lat,
                        "dropoff_lng": order.dropoff_lng,
                        "enqueued_at": now.isoformat(),
                    }
                )
                await redis.lpush("dispatch:queue", job)
                requeued += 1

        await db.commit()
    return requeued


async def sweep_offline_riders() -> int:
    """Mark riders silent for >60s as offline and remove from Redis GEO."""
    cutoff = _utcnow() - timedelta(seconds=settings.RIDER_OFFLINE_SECONDS)
    redis = await get_redis()
    marked = 0

    async with AsyncSessionLocal() as db:
        stale_riders = (
            await db.scalars(
                select(Rider).where(
                    Rider.is_online.is_(True),
                    Rider.last_ping_at < cutoff,
                )
            )
        ).all()
        for rider in stale_riders:
            alive = await redis.exists(f"rider:alive:{rider.id}")
            if not alive:
                rider.is_online = False
                await redis.zrem("riders:geo", rider.id)
                marked += 1
        if marked:
            await db.commit()
    return marked


async def run_dispatch_worker_loop(stop_event: asyncio.Event) -> None:
    logger.info("Dispatch worker started")
    redis = await get_redis()
    while not stop_event.is_set():
        try:
            item = await redis.brpop(["dispatch:queue"], timeout=1)
            if item is not None:
                _, raw_job = item
                job = json.loads(raw_job)
                order_id = job["order_id"]
                await dispatch_order_job(order_id)
        except asyncio.CancelledError:
            break
        except Exception as exc:
            logger.exception("Error in dispatch worker loop: %s", exc)
            await asyncio.sleep(0.5)


async def run_sweeper_loop(stop_event: asyncio.Event) -> None:
    logger.info("Offer & rider sweeper started")
    tick = 0
    while not stop_event.is_set():
        try:
            await sweep_expired_offers()
            if tick % 10 == 0:
                await sweep_offline_riders()
            tick += 1
            await asyncio.sleep(1.0)
        except asyncio.CancelledError:
            break
        except Exception as exc:
            logger.exception("Error in sweeper loop: %s", exc)
            await asyncio.sleep(1.0)
