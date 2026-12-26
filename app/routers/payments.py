import hashlib
import hmac
import json
import time
from datetime import datetime, timezone
from fastapi import APIRouter, Depends, Header, Request, status
from sqlalchemy import select
from sqlalchemy.exc import IntegrityError
from sqlalchemy.ext.asyncio import AsyncSession
from app.auth import AppError
from app.config import settings
from app.database import get_db
from app.eta import estimate_eta_seconds
from app.models import (
    Order,
    OrderEvent,
    OrderStatus,
    PaymentEvent,
    PaymentStatus,
    new_uuid,
)
from app.schemas import PaymentWebhookPayload
from app.services.tracking import publish_order_tracking

router = APIRouter(prefix="/api/payments", tags=["Payments"])


def _verify_signature(raw_body: bytes, signature_header: str | None) -> None:
    if not signature_header:
        raise AppError(status.HTTP_401_UNAUTHORIZED, "MISSING_SIGNATURE", "Missing X-Signature header")

    parts = {}
    for segment in signature_header.split(","):
        if "=" in segment:
            k, v = segment.strip().split("=", 1)
            parts[k.strip()] = v.strip()

    t_str = parts.get("t")
    v1 = parts.get("v1")
    if not t_str or not v1:
        raise AppError(status.HTTP_401_UNAUTHORIZED, "INVALID_SIGNATURE", "Malformed X-Signature header")

    try:
        ts = int(t_str)
    except ValueError:
        raise AppError(status.HTTP_401_UNAUTHORIZED, "INVALID_SIGNATURE", "Invalid timestamp in X-Signature")

    now = int(time.time())
    if abs(now - ts) > settings.PAYMENT_WEBHOOK_TOLERANCE_SECONDS:
        raise AppError(
            status.HTTP_401_UNAUTHORIZED,
            "WEBHOOK_TIMESTAMP_EXPIRED",
            "Webhook timestamp outside tolerance window",
        )

    signed_payload = f"{t_str}.".encode("utf-8") + raw_body
    expected_sig = hmac.new(
        settings.PAYMENT_WEBHOOK_SECRET.encode("utf-8"),
        signed_payload,
        hashlib.sha256,
    ).hexdigest()

    if not hmac.compare_digest(expected_sig, v1):
        raise AppError(status.HTTP_401_UNAUTHORIZED, "INVALID_SIGNATURE", "Invalid webhook signature")


@router.post("/webhook")
async def payment_webhook(
    request: Request,
    x_signature: str | None = Header(default=None, alias="X-Signature"),
    db: AsyncSession = Depends(get_db),
):
    raw_body = await request.body()
    _verify_signature(raw_body, x_signature)

    try:
        payload = PaymentWebhookPayload.model_validate_json(raw_body)
    except Exception as exc:
        raise AppError(status.HTTP_400_BAD_REQUEST, "INVALID_WEBHOOK_PAYLOAD", f"Invalid JSON payload: {exc}")

    existing_event = await db.scalar(select(PaymentEvent).where(PaymentEvent.event_id == payload.id))
    if existing_event is not None:
        return {"status": "already_processed", "event_id": payload.id}

    order = await db.scalar(select(Order).where(Order.id == payload.data.order_id))
    if order is None:
        raise AppError(status.HTTP_404_NOT_FOUND, "ORDER_NOT_FOUND", "Order referenced by payment not found")

    db.add(
        PaymentEvent(
            id=new_uuid(),
            event_id=payload.id,
            event_type=payload.type,
            order_id=order.id,
            amount=payload.data.amount if payload.data.amount is not None else order.total,
        )
    )

    now = datetime.now(timezone.utc)
    if payload.type == "payment.succeeded":
        order.payment_status = PaymentStatus.PAID
        if order.status == OrderStatus.PLACED:
            order.status = OrderStatus.ACCEPTED
            order.accepted_at = now
            order.updated_at = now
            order.eta_seconds = estimate_eta_seconds(
                OrderStatus.ACCEPTED,
                order.pickup_lat,
                order.pickup_lng,
                order.dropoff_lat,
                order.dropoff_lng,
            )
            db.add(
                OrderEvent(
                    id=new_uuid(),
                    order_id=order.id,
                    event_type="PAYMENT_SUCCEEDED_AND_ACCEPTED",
                    actor_role="payment_webhook",
                    actor_id=payload.id,
                    details_json=json.dumps({"amount": payload.data.amount}),
                )
            )
    elif payload.type == "payment.failed":
        order.payment_status = PaymentStatus.FAILED
        order.updated_at = now
        db.add(
            OrderEvent(
                id=new_uuid(),
                order_id=order.id,
                event_type="PAYMENT_FAILED",
                actor_role="payment_webhook",
                actor_id=payload.id,
                details_json="{}",
            )
        )

    try:
        await db.commit()
    except IntegrityError:
        await db.rollback()
        return {"status": "already_processed", "event_id": payload.id}

    await db.refresh(order)
    await publish_order_tracking(order, event="payment_updated")
    return {"status": "processed", "event_id": payload.id, "order_status": order.status.value}
