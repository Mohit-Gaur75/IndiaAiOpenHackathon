import json
from datetime import datetime, timezone
from typing import Any
import httpx
from fastapi import APIRouter, Depends, status
from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession
from app.auth import AppError, CurrentUser, get_current_user
from app.config import settings
from app.database import get_db
from app.models import (
    DispatchOffer,
    OfferStatus,
    Order,
    OrderEvent,
    OrderStatus,
    PaymentStatus,
    Rider,
    UserRole,
)
from app.redis_client import get_redis
from app.schemas import SupportAskRequest, SupportAskResponse

router = APIRouter(prefix="/api/support", tags=["AI Support"])


async def _tool_get_order_details(order_id: str, db: AsyncSession) -> dict[str, Any]:
    order = await db.scalar(select(Order).where(Order.id == order_id))
    if order is None:
        return {"found": False}
    return {
        "found": True,
        "order_id": order.id,
        "status": order.status.value,
        "payment_status": order.payment_status.value,
        "rider_id": order.rider_id,
        "eta_seconds": order.eta_seconds,
        "total": order.total,
        "created_at": order.created_at.isoformat() if order.created_at else None,
        "accepted_at": order.accepted_at.isoformat() if order.accepted_at else None,
        "ready_at": order.ready_at.isoformat() if order.ready_at else None,
        "picked_up_at": order.picked_up_at.isoformat() if order.picked_up_at else None,
        "delivered_at": order.delivered_at.isoformat() if order.delivered_at else None,
        "cancelled_at": order.cancelled_at.isoformat() if order.cancelled_at else None,
    }


async def _tool_get_rider_status(rider_id: str | None, db: AsyncSession) -> dict[str, Any]:
    if not rider_id:
        return {"assigned": False}
    rider = await db.scalar(select(Rider).where(Rider.id == rider_id))
    if rider is None:
        return {"assigned": True, "found": False}
    redis = await get_redis()
    alive = bool(await redis.exists(f"rider:alive:{rider_id}"))
    return {
        "assigned": True,
        "found": True,
        "rider_id": rider.id,
        "name": rider.name,
        "is_online": alive and rider.is_online,
        "lat": rider.lat,
        "lng": rider.lng,
        "last_ping_at": rider.last_ping_at.isoformat() if rider.last_ping_at else None,
    }


async def _tool_get_dispatch_history(order_id: str, db: AsyncSession) -> dict[str, Any]:
    offers = (
        await db.scalars(
            select(DispatchOffer)
            .where(DispatchOffer.order_id == order_id)
            .order_by(DispatchOffer.created_at.asc())
        )
    ).all()
    events = (
        await db.scalars(
            select(OrderEvent)
            .where(OrderEvent.order_id == order_id)
            .order_by(OrderEvent.created_at.asc())
        )
    ).all()
    return {
        "offers_count": len(offers),
        "expired_offers": sum(1 for o in offers if o.status == OfferStatus.EXPIRED),
        "pending_offers": sum(1 for o in offers if o.status == OfferStatus.PENDING),
        "events": [{"type": e.event_type, "at": e.created_at.isoformat()} for e in events[-10:]],
    }


def _classify_delay(
    order_data: dict[str, Any],
    rider_data: dict[str, Any],
    dispatch_data: dict[str, Any],
) -> str:
    st = order_data["status"]
    now = datetime.now(timezone.utc)

    if st == OrderStatus.DELIVERED.value:
        return "DELIVERED"
    if st == OrderStatus.CANCELLED.value:
        return "ORDER_CANCELLED"
    if order_data["payment_status"] != PaymentStatus.PAID.value and st == OrderStatus.PLACED.value:
        return "PAYMENT_PENDING"

    if st == OrderStatus.ACCEPTED.value and order_data["accepted_at"]:
        accepted_dt = datetime.fromisoformat(order_data["accepted_at"])
        if accepted_dt.tzinfo is None:
            accepted_dt = accepted_dt.replace(tzinfo=timezone.utc)
        if (now - accepted_dt).total_seconds() > 900:
            return "PREP_DELAY"

    if st == OrderStatus.READY.value and not order_data["rider_id"]:
        if dispatch_data["expired_offers"] > 0 or dispatch_data["offers_count"] == 0:
            return "NO_RIDER_AVAILABLE"

    if rider_data.get("assigned") and not rider_data.get("is_online"):
        return "RIDER_OFFLINE"

    if st == OrderStatus.PICKED_UP.value and order_data["picked_up_at"]:
        picked_dt = datetime.fromisoformat(order_data["picked_up_at"])
        if picked_dt.tzinfo is None:
            picked_dt = picked_dt.replace(tzinfo=timezone.utc)
        if (now - picked_dt).total_seconds() > 1800:
            return "TRANSIT_DELAY"

    return "NONE"


def _build_grounded_answer(
    question: str,
    order_data: dict[str, Any],
    rider_data: dict[str, Any],
    dispatch_data: dict[str, Any],
    delay_class: str,
) -> str:
    st = order_data["status"]
    eta = order_data["eta_seconds"]
    eta_text = f" Estimated arrival is in about {max(1, eta // 60)} minute(s) ({eta}s)." if eta else ""

    if st == OrderStatus.PLACED.value:
        base = f"Your order {order_data['order_id']} is currently PLACED (payment status: {order_data['payment_status']})."
    elif st == OrderStatus.ACCEPTED.value:
        base = f"Your order {order_data['order_id']} has been ACCEPTED by the restaurant and is being prepared.{eta_text}"
    elif st == OrderStatus.READY.value:
        if rider_data.get("assigned"):
            loc = f" at ({rider_data['lat']:.4f}, {rider_data['lng']:.4f})" if rider_data.get("lat") is not None else ""
            base = (
                f"Your order {order_data['order_id']} is READY for pickup. "
                f"Rider {rider_data.get('name', rider_data['rider_id'])} is assigned{loc}.{eta_text}"
            )
        else:
            base = (
                f"Your order {order_data['order_id']} is READY at the restaurant and awaiting rider assignment "
                f"({dispatch_data['pending_offers']} pending offer(s), {dispatch_data['expired_offers']} expired offer(s)).{eta_text}"
            )
    elif st == OrderStatus.PICKED_UP.value:
        loc = f" at ({rider_data['lat']:.4f}, {rider_data['lng']:.4f})" if rider_data.get("lat") is not None else ""
        base = (
            f"Your order {order_data['order_id']} has been PICKED_UP by rider "
            f"{rider_data.get('name', order_data['rider_id'])}{loc} and is on the way.{eta_text}"
        )
    elif st == OrderStatus.DELIVERED.value:
        base = f"Your order {order_data['order_id']} was DELIVERED."
    else:
        base = f"Your order {order_data['order_id']} is CANCELLED."

    delay_notes = {
        "PAYMENT_PENDING": " Reason: payment has not been confirmed yet.",
        "PREP_DELAY": " Delay reason: restaurant preparation is taking longer than usual.",
        "NO_RIDER_AVAILABLE": " Delay reason: waiting for an available nearby rider to accept the dispatch offer.",
        "RIDER_OFFLINE": " Delay reason: assigned rider's GPS signal has been offline for over 60 seconds.",
        "TRANSIT_DELAY": " Delay reason: delivery transit is taking longer than expected.",
    }
    return base + delay_notes.get(delay_class, "")


async def _maybe_llm_answer(
    question: str,
    order_data: dict[str, Any],
    rider_data: dict[str, Any],
    dispatch_data: dict[str, Any],
    delay_class: str,
) -> str | None:
    if not settings.GEMINI_API_KEY:
        return None
    prompt = (
        "You are Tomato Live support. Answer the customer's question using ONLY the verified tool outputs below. "
        "Never invent any status, ETA, or location not present in the JSON.\n"
        f"Question: {question}\n"
        f"Order Tool Output: {json.dumps(order_data)}\n"
        f"Rider Tool Output: {json.dumps(rider_data)}\n"
        f"Dispatch History Output: {json.dumps(dispatch_data)}\n"
        f"Ops Delay Classification: {delay_class}\n"
        "Give a concise 1-3 sentence answer."
    )
    url = f"https://generativelanguage.googleapis.com/v1beta/models/gemini-2.0-flash:generateContent?key={settings.GEMINI_API_KEY}"
    try:
        async with httpx.AsyncClient(timeout=5.0) as client:
            resp = await client.post(url, json={"contents": [{"parts": [{"text": prompt}]}]})
            if resp.status_code == 200:
                data = resp.json()
                text = data["candidates"][0]["content"]["parts"][0]["text"].strip()
                if text:
                    return text
    except Exception:
        pass
    return None


@router.post("/ask", response_model=SupportAskResponse)
async def ask_support(
    payload: SupportAskRequest,
    user: CurrentUser = Depends(get_current_user),
    db: AsyncSession = Depends(get_db),
):
    order = await db.scalar(select(Order).where(Order.id == payload.order_id))
    if order is None:
        raise AppError(status.HTTP_404_NOT_FOUND, "ORDER_NOT_FOUND", "Order not found")

    if user.role == UserRole.CUSTOMER and order.customer_id != user.user_id:
        raise AppError(status.HTTP_403_FORBIDDEN, "FORBIDDEN", "Not authorized to query support for this order")

    # Execute real tool calls
    tools_used = ["get_order_details", "get_rider_status", "get_dispatch_history"]
    order_data = await _tool_get_order_details(order.id, db)
    rider_data = await _tool_get_rider_status(order.rider_id, db)
    dispatch_data = await _tool_get_dispatch_history(order.id, db)

    delay_class = _classify_delay(order_data, rider_data, dispatch_data)
    llm_text = await _maybe_llm_answer(payload.question, order_data, rider_data, dispatch_data, delay_class)
    answer = llm_text or _build_grounded_answer(
        payload.question, order_data, rider_data, dispatch_data, delay_class
    )

    return SupportAskResponse(
        order_id=order.id,
        answer=answer,
        order_status=order_data["status"],
        eta_seconds=order_data["eta_seconds"],
        delay_classification=delay_class,
        tools_used=tools_used,
    )
