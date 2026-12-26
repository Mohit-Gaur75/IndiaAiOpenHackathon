import asyncio
import hashlib
import json
from datetime import datetime, timezone
from fastapi import APIRouter, Depends, Header, Request, status
from fastapi.responses import JSONResponse, StreamingResponse
from sqlalchemy import select, update
from sqlalchemy.exc import IntegrityError
from sqlalchemy.ext.asyncio import AsyncSession
from app.auth import AppError, CurrentUser, get_current_user, require_roles
from app.config import settings
from app.database import get_db
from app.eta import estimate_eta_seconds
from app.models import (
    IdempotencyRecord,
    Order,
    OrderEvent,
    OrderStatus,
    PaymentStatus,
    Restaurant,
    Rider,
    UserRole,
    new_uuid,
)
from app.redis_client import get_redis
from app.schemas import CreateOrderRequest, OrderResponse, UpdateOrderStatusRequest
from app.services.tracking import publish_order_tracking, serialize_order

router = APIRouter(prefix="/api/orders", tags=["Orders"])

LEGAL_TRANSITIONS: dict[OrderStatus, set[OrderStatus]] = {
    OrderStatus.PLACED: {OrderStatus.ACCEPTED, OrderStatus.CANCELLED},
    OrderStatus.ACCEPTED: {OrderStatus.READY, OrderStatus.CANCELLED},
    OrderStatus.READY: {OrderStatus.PICKED_UP, OrderStatus.CANCELLED},
    OrderStatus.PICKED_UP: {OrderStatus.DELIVERED},
    OrderStatus.DELIVERED: set(),
    OrderStatus.CANCELLED: set(),
}


def _utcnow() -> datetime:
    return datetime.now(timezone.utc)


def _assert_order_access(order: Order, user: CurrentUser) -> None:
    if user.role == UserRole.ADMIN:
        return
    if user.role == UserRole.CUSTOMER and order.customer_id == user.user_id:
        return
    if user.role == UserRole.RESTAURANT and order.restaurant_id == user.actor_id:
        return
    if user.role == UserRole.RIDER and order.rider_id == user.actor_id:
        return
    raise AppError(status.HTTP_403_FORBIDDEN, "FORBIDDEN", "Not authorized to access this order")


@router.post("", response_model=OrderResponse, status_code=status.HTTP_201_CREATED)
async def create_order(
    payload: CreateOrderRequest,
    idempotency_key: str | None = Header(default=None, alias="Idempotency-Key"),
    user: CurrentUser = Depends(require_roles(UserRole.CUSTOMER)),
    db: AsyncSession = Depends(get_db),
):
    if not idempotency_key or not idempotency_key.strip():
        raise AppError(
            status.HTTP_400_BAD_REQUEST,
            "MISSING_IDEMPOTENCY_KEY",
            "Idempotency-Key header is required",
        )

    canonical_body = json.dumps(payload.model_dump(mode="json"), sort_keys=True)
    request_hash = hashlib.sha256(canonical_body.encode("utf-8")).hexdigest()

    existing_idem = await db.scalar(
        select(IdempotencyRecord).where(
            IdempotencyRecord.user_id == user.user_id,
            IdempotencyRecord.idempotency_key == idempotency_key,
        )
    )
    if existing_idem is not None:
        if existing_idem.request_hash != request_hash:
            raise AppError(
                status.HTTP_409_CONFLICT,
                "IDEMPOTENCY_CONFLICT",
                "Idempotency-Key was already used with a different request payload",
            )
        return JSONResponse(
            status_code=existing_idem.status_code,
            content=json.loads(existing_idem.response_json),
        )

    restaurant = await db.scalar(select(Restaurant).where(Restaurant.id == payload.restaurant_id))
    if restaurant is None:
        raise AppError(status.HTTP_404_NOT_FOUND, "RESTAURANT_NOT_FOUND", "Restaurant not found")

    computed_total = payload.total
    if computed_total is None:
        computed_total = round(sum(item.price * item.quantity for item in payload.items), 2)
    if computed_total <= 0:
        raise AppError(status.HTTP_400_BAD_REQUEST, "INVALID_TOTAL", "Order total must be greater than 0")

    dropoff_lat = payload.dropoff_lat if payload.dropoff_lat is not None else restaurant.lat + 0.01
    dropoff_lng = payload.dropoff_lng if payload.dropoff_lng is not None else restaurant.lng + 0.01

    eta = estimate_eta_seconds(
        OrderStatus.PLACED,
        restaurant.lat,
        restaurant.lng,
        dropoff_lat,
        dropoff_lng,
    )

    order = Order(
        id=new_uuid(),
        customer_id=user.user_id,
        restaurant_id=restaurant.id,
        status=OrderStatus.PLACED,
        payment_status=PaymentStatus.PENDING,
        total=computed_total,
        items_json=json.dumps([i.model_dump() for i in payload.items]),
        pickup_lat=restaurant.lat,
        pickup_lng=restaurant.lng,
        dropoff_lat=dropoff_lat,
        dropoff_lng=dropoff_lng,
        eta_seconds=eta,
    )
    db.add(order)
    db.add(
        OrderEvent(
            id=new_uuid(),
            order_id=order.id,
            event_type="ORDER_PLACED",
            actor_role=user.role.value,
            actor_id=user.user_id,
            details_json=json.dumps({"total": computed_total}),
        )
    )

    response_dict = serialize_order(order)
    # Use created_at/updated_at fallback if not yet flushed
    now_iso = _utcnow().isoformat()
    response_dict["created_at"] = response_dict["created_at"] or now_iso
    response_dict["updated_at"] = response_dict["updated_at"] or now_iso

    idem_record = IdempotencyRecord(
        id=new_uuid(),
        user_id=user.user_id,
        idempotency_key=idempotency_key,
        request_hash=request_hash,
        status_code=status.HTTP_201_CREATED,
        response_json=json.dumps(response_dict),
    )
    db.add(idem_record)

    try:
        await db.commit()
    except IntegrityError:
        await db.rollback()
        existing_idem = await db.scalar(
            select(IdempotencyRecord).where(
                IdempotencyRecord.user_id == user.user_id,
                IdempotencyRecord.idempotency_key == idempotency_key,
            )
        )
        if existing_idem is not None:
            if existing_idem.request_hash != request_hash:
                raise AppError(
                    status.HTTP_409_CONFLICT,
                    "IDEMPOTENCY_CONFLICT",
                    "Idempotency-Key was already used with a different request payload",
                )
            return JSONResponse(
                status_code=existing_idem.status_code,
                content=json.loads(existing_idem.response_json),
            )
        raise

    await db.refresh(order)
    return serialize_order(order)


@router.get("/{order_id}", response_model=OrderResponse)
async def get_order(
    order_id: str,
    user: CurrentUser = Depends(get_current_user),
    db: AsyncSession = Depends(get_db),
):
    order = await db.scalar(select(Order).where(Order.id == order_id))
    if order is None:
        raise AppError(status.HTTP_404_NOT_FOUND, "ORDER_NOT_FOUND", "Order not found")
    _assert_order_access(order, user)
    return serialize_order(order)


@router.post("/{order_id}/status", response_model=OrderResponse)
async def update_order_status(
    order_id: str,
    payload: UpdateOrderStatusRequest,
    user: CurrentUser = Depends(get_current_user),
    db: AsyncSession = Depends(get_db),
):
    order = await db.scalar(select(Order).where(Order.id == order_id))
    if order is None:
        raise AppError(status.HTTP_404_NOT_FOUND, "ORDER_NOT_FOUND", "Order not found")
    _assert_order_access(order, user)

    target = payload.status
    current = order.status
    if target not in LEGAL_TRANSITIONS.get(current, set()):
        raise AppError(
            status.HTTP_409_CONFLICT,
            "INVALID_STATE_TRANSITION",
            f"Cannot transition order from {current.value} to {target.value}",
        )

    # Role-specific transition rules
    if target == OrderStatus.ACCEPTED:
        if user.role not in (UserRole.RESTAURANT, UserRole.ADMIN):
            raise AppError(status.HTTP_403_FORBIDDEN, "FORBIDDEN", "Only restaurant or admin can accept orders")
        if order.payment_status != PaymentStatus.PAID:
            raise AppError(
                status.HTTP_409_CONFLICT,
                "PAYMENT_REQUIRED",
                "Order cannot be accepted before payment succeeds",
            )
        order.accepted_at = _utcnow()
    elif target == OrderStatus.READY:
        if user.role not in (UserRole.RESTAURANT, UserRole.ADMIN):
            raise AppError(status.HTTP_403_FORBIDDEN, "FORBIDDEN", "Only restaurant or admin can mark order READY")
        order.ready_at = _utcnow()
    elif target == OrderStatus.PICKED_UP:
        if user.role not in (UserRole.RIDER, UserRole.ADMIN):
            raise AppError(status.HTTP_403_FORBIDDEN, "FORBIDDEN", "Only assigned rider or admin can mark PICKED_UP")
        if user.role == UserRole.RIDER and order.rider_id != user.actor_id:
            raise AppError(status.HTTP_403_FORBIDDEN, "FORBIDDEN", "Order is not assigned to this rider")
        if order.rider_id is None:
            raise AppError(status.HTTP_409_CONFLICT, "NO_RIDER_ASSIGNED", "Cannot pick up order without assigned rider")
        order.picked_up_at = _utcnow()
    elif target == OrderStatus.DELIVERED:
        if user.role not in (UserRole.RIDER, UserRole.ADMIN):
            raise AppError(status.HTTP_403_FORBIDDEN, "FORBIDDEN", "Only assigned rider or admin can mark DELIVERED")
        if user.role == UserRole.RIDER and order.rider_id != user.actor_id:
            raise AppError(status.HTTP_403_FORBIDDEN, "FORBIDDEN", "Order is not assigned to this rider")
        order.delivered_at = _utcnow()
        if order.rider_id:
            await db.execute(
                update(Rider)
                .where(Rider.id == order.rider_id, Rider.active_orders > 0)
                .values(active_orders=Rider.active_orders - 1)
            )
    elif target == OrderStatus.CANCELLED:
        if user.role == UserRole.RIDER:
            raise AppError(status.HTTP_403_FORBIDDEN, "FORBIDDEN", "Riders cannot cancel orders")
        order.cancelled_at = _utcnow()
        if order.rider_id:
            await db.execute(
                update(Rider)
                .where(Rider.id == order.rider_id, Rider.active_orders > 0)
                .values(active_orders=Rider.active_orders - 1)
            )

    rider_lat, rider_lng = None, None
    if order.rider_id:
        rider = await db.scalar(select(Rider).where(Rider.id == order.rider_id))
        if rider:
            rider_lat, rider_lng = rider.lat, rider.lng

    order.status = target
    order.updated_at = _utcnow()
    order.eta_seconds = estimate_eta_seconds(
        target,
        order.pickup_lat,
        order.pickup_lng,
        order.dropoff_lat,
        order.dropoff_lng,
        rider_lat,
        rider_lng,
    )

    db.add(
        OrderEvent(
            id=new_uuid(),
            order_id=order.id,
            event_type=f"STATUS_{target.value}",
            actor_role=user.role.value,
            actor_id=user.actor_id,
            details_json=json.dumps({"from": current.value, "to": target.value}),
        )
    )
    await db.commit()
    await db.refresh(order)

    # Enqueue async dispatch when READY (never dispatched inside HTTP request)
    if target == OrderStatus.READY:
        redis = await get_redis()
        job = json.dumps(
            {
                "order_id": order.id,
                "pickup_lat": order.pickup_lat,
                "pickup_lng": order.pickup_lng,
                "dropoff_lat": order.dropoff_lat,
                "dropoff_lng": order.dropoff_lng,
                "enqueued_at": _utcnow().isoformat(),
            }
        )
        await redis.lpush("dispatch:queue", job)
        if not settings.RUN_EMBEDDED_WORKER:
            from app.workers.dispatch_worker import dispatch_order_job
            asyncio.create_task(dispatch_order_job(order.id))

    await publish_order_tracking(order, rider_lat=rider_lat, rider_lng=rider_lng, event="status_changed")
    return serialize_order(order)


@router.get("/{order_id}/track")
async def track_order_sse(
    order_id: str,
    request: Request,
    user: CurrentUser = Depends(get_current_user),
    db: AsyncSession = Depends(get_db),
):
    order = await db.scalar(select(Order).where(Order.id == order_id))
    if order is None:
        raise AppError(status.HTTP_404_NOT_FOUND, "ORDER_NOT_FOUND", "Order not found")
    _assert_order_access(order, user)

    rider_lat, rider_lng = None, None
    if order.rider_id:
        rider = await db.scalar(select(Rider).where(Rider.id == order.rider_id))
        if rider:
            rider_lat, rider_lng = rider.lat, rider.lng

    initial_payload = {
        "event": "snapshot",
        "order_id": order.id,
        "status": order.status.value,
        "payment_status": order.payment_status.value,
        "rider_id": order.rider_id,
        "rider_location": {"lat": rider_lat, "lng": rider_lng}
        if rider_lat is not None and rider_lng is not None
        else None,
        "eta_seconds": order.eta_seconds,
        "timestamp": _utcnow().isoformat(),
    }

    redis = await get_redis()
    pubsub = redis.pubsub()
    channel = f"order:track:{order_id}"
    await pubsub.subscribe(channel)

    async def event_generator():
        try:
            yield f"event: snapshot\ndata: {json.dumps(initial_payload)}\n\n"
            last_keepalive = asyncio.get_event_loop().time()
            while True:
                if await request.is_disconnected():
                    break
                msg = await pubsub.get_message(ignore_subscribe_messages=True, timeout=1.0)
                if msg and msg.get("data"):
                    data_str = msg["data"]
                    if isinstance(data_str, bytes):
                        data_str = data_str.decode("utf-8")
                    yield f"event: update\ndata: {data_str}\n\n"
                else:
                    now = asyncio.get_event_loop().time()
                    if now - last_keepalive >= 15.0:
                        yield ": keepalive\n\n"
                        last_keepalive = now
        finally:
            await pubsub.unsubscribe(channel)
            await pubsub.close()

    return StreamingResponse(
        event_generator(),
        media_type="text/event-stream",
        headers={
            "Cache-Control": "no-cache",
            "Connection": "keep-alive",
            "X-Accel-Buffering": "no",
        },
    )
