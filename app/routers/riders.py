import json
from datetime import datetime, timezone
from fastapi import APIRouter, Depends, status
from sqlalchemy import select, update
from sqlalchemy.ext.asyncio import AsyncSession
from app.auth import AppError, CurrentUser, require_roles
from app.config import settings
from app.database import get_db
from app.eta import estimate_eta_seconds
from app.models import (
    DispatchOffer,
    OfferStatus,
    Order,
    OrderEvent,
    OrderStatus,
    Rider,
    UserRole,
    new_uuid,
)
from app.redis_client import get_redis
from app.schemas import (
    AcceptOfferResponse,
    OfferItem,
    RiderLocationRequest,
    RiderLocationResponse,
    RiderOffersResponse,
)
from app.services.tracking import publish_order_tracking

router = APIRouter(prefix="/api/riders", tags=["Riders"])


def _utcnow() -> datetime:
    return datetime.now(timezone.utc)


def _assert_rider_access(rider_id: str, user: CurrentUser) -> None:
    if user.role != UserRole.ADMIN and user.actor_id != rider_id:
        raise AppError(status.HTTP_403_FORBIDDEN, "FORBIDDEN", "Cannot act on behalf of another rider")


@router.post("/{rider_id}/location", response_model=RiderLocationResponse)
async def update_rider_location(
    rider_id: str,
    payload: RiderLocationRequest,
    user: CurrentUser = Depends(require_roles(UserRole.RIDER)),
    db: AsyncSession = Depends(get_db),
):
    _assert_rider_access(rider_id, user)

    rider = await db.scalar(select(Rider).where(Rider.id == rider_id))
    if rider is None:
        raise AppError(status.HTTP_404_NOT_FOUND, "RIDER_NOT_FOUND", "Rider not found")

    now = _utcnow()
    rider.lat = payload.lat
    rider.lng = payload.lng
    rider.is_online = True
    rider.last_ping_at = now

    # Update Redis GEO + 60s heartbeat TTL
    redis = await get_redis()
    await redis.geoadd("riders:geo", [payload.lng, payload.lat, rider_id])
    await redis.setex(f"rider:alive:{rider_id}", settings.RIDER_OFFLINE_SECONDS, str(now.timestamp()))
    await redis.hset(
        f"rider:meta:{rider_id}",
        mapping={
            "lat": str(payload.lat),
            "lng": str(payload.lng),
            "updated_at": now.isoformat(),
        },
    )

    # Recalculate ETA & publish live tracking for active orders assigned to this rider
    active_orders = (
        await db.scalars(
            select(Order).where(
                Order.rider_id == rider_id,
                Order.status.in_([OrderStatus.READY, OrderStatus.PICKED_UP]),
            )
        )
    ).all()

    for order in active_orders:
        order.eta_seconds = estimate_eta_seconds(
            order.status,
            order.pickup_lat,
            order.pickup_lng,
            order.dropoff_lat,
            order.dropoff_lng,
            payload.lat,
            payload.lng,
        )
        order.updated_at = now

    await db.commit()

    for order in active_orders:
        await publish_order_tracking(order, rider_lat=payload.lat, rider_lng=payload.lng, event="location_update")

    return RiderLocationResponse(
        rider_id=rider.id,
        lat=payload.lat,
        lng=payload.lng,
        is_online=True,
        active_orders=rider.active_orders,
        capacity=rider.capacity,
        updated_at=now,
    )


@router.get("/{rider_id}/offers", response_model=RiderOffersResponse)
async def get_rider_offers(
    rider_id: str,
    user: CurrentUser = Depends(require_roles(UserRole.RIDER)),
    db: AsyncSession = Depends(get_db),
):
    _assert_rider_access(rider_id, user)
    now = _utcnow()
    offers = (
        await db.scalars(
            select(DispatchOffer).where(
                DispatchOffer.rider_id == rider_id,
                DispatchOffer.status == OfferStatus.PENDING,
                DispatchOffer.expires_at > now,
            )
        )
    ).all()
    return RiderOffersResponse(
        offers=[OfferItem(offer_id=o.id, order_id=o.order_id, expires_at=o.expires_at) for o in offers]
    )


@router.post("/{rider_id}/offers/{offer_id}/accept", response_model=AcceptOfferResponse)
async def accept_offer(
    rider_id: str,
    offer_id: str,
    user: CurrentUser = Depends(require_roles(UserRole.RIDER)),
    db: AsyncSession = Depends(get_db),
):
    _assert_rider_access(rider_id, user)
    now = _utcnow()

    offer = await db.scalar(
        select(DispatchOffer).where(
            DispatchOffer.id == offer_id,
            DispatchOffer.rider_id == rider_id,
        )
    )
    if offer is None:
        raise AppError(status.HTTP_404_NOT_FOUND, "OFFER_NOT_FOUND", "Offer not found for this rider")

    if offer.status != OfferStatus.PENDING:
        raise AppError(
            status.HTTP_409_CONFLICT,
            "OFFER_NOT_PENDING",
            f"Offer is already {offer.status.value}",
        )

    expires_at = offer.expires_at
    if expires_at.tzinfo is None:
        expires_at = expires_at.replace(tzinfo=timezone.utc)
    if now > expires_at:
        offer.status = OfferStatus.EXPIRED
        offer.responded_at = now
        await db.commit()
        raise AppError(status.HTTP_409_CONFLICT, "OFFER_EXPIRED", "Offer has expired")

    # 1. Atomic conditional increment of rider's active_orders (enforces capacity under concurrency)
    rider_res = await db.execute(
        update(Rider)
        .where(Rider.id == rider_id, Rider.active_orders < Rider.capacity)
        .values(active_orders=Rider.active_orders + 1)
    )
    if rider_res.rowcount == 0:
        raise AppError(status.HTTP_409_CONFLICT, "RIDER_AT_CAPACITY", "Rider has reached maximum order capacity")

    # 2. Atomic conditional claim on order (prevents double assignment under concurrency)
    order_res = await db.execute(
        update(Order)
        .where(
            Order.id == offer.order_id,
            Order.rider_id.is_(None),
            Order.status == OrderStatus.READY,
        )
        .values(rider_id=rider_id, updated_at=now)
    )
    if order_res.rowcount == 0:
        await db.rollback()
        raise AppError(
            status.HTTP_409_CONFLICT,
            "ORDER_ALREADY_ASSIGNED",
            "Order was already assigned to another rider or is no longer READY",
        )

    # 3. Mark this offer ACCEPTED and supersede any other pending offers for this order
    offer.status = OfferStatus.ACCEPTED
    offer.responded_at = now
    await db.execute(
        update(DispatchOffer)
        .where(
            DispatchOffer.order_id == offer.order_id,
            DispatchOffer.id != offer.id,
            DispatchOffer.status == OfferStatus.PENDING,
        )
        .values(status=OfferStatus.SUPERSEDED, responded_at=now)
    )

    order = await db.scalar(select(Order).where(Order.id == offer.order_id))
    rider = await db.scalar(select(Rider).where(Rider.id == rider_id))

    if order and rider:
        order.eta_seconds = estimate_eta_seconds(
            order.status,
            order.pickup_lat,
            order.pickup_lng,
            order.dropoff_lat,
            order.dropoff_lng,
            rider.lat,
            rider.lng,
        )
        db.add(
            OrderEvent(
                id=new_uuid(),
                order_id=order.id,
                event_type="RIDER_ASSIGNED",
                actor_role=UserRole.RIDER.value,
                actor_id=rider_id,
                details_json=json.dumps({"offer_id": offer.id, "rider_id": rider_id}),
            )
        )

    await db.commit()

    if order and rider:
        await publish_order_tracking(order, rider_lat=rider.lat, rider_lng=rider.lng, event="rider_assigned")

    return AcceptOfferResponse(
        status="accepted",
        offer_id=offer.id,
        order_id=offer.order_id,
        rider_id=rider_id,
    )
