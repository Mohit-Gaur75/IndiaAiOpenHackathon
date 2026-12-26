import json
from datetime import datetime, timezone
from typing import Any
from app.models import Order
from app.redis_client import get_redis


def serialize_order(order: Order) -> dict[str, Any]:
    try:
        items = json.loads(order.items_json or "[]")
    except Exception:
        items = []
    return {
        "id": order.id,
        "customer_id": order.customer_id,
        "restaurant_id": order.restaurant_id,
        "rider_id": order.rider_id,
        "status": order.status.value,
        "payment_status": order.payment_status.value,
        "total": order.total,
        "items": items,
        "pickup_lat": order.pickup_lat,
        "pickup_lng": order.pickup_lng,
        "dropoff_lat": order.dropoff_lat,
        "dropoff_lng": order.dropoff_lng,
        "eta_seconds": order.eta_seconds,
        "created_at": order.created_at.isoformat() if order.created_at else None,
        "updated_at": order.updated_at.isoformat() if order.updated_at else None,
    }


async def publish_order_tracking(
    order: Order,
    rider_lat: float | None = None,
    rider_lng: float | None = None,
    event: str = "update",
) -> None:
    redis = await get_redis()
    payload = {
        "event": event,
        "order_id": order.id,
        "status": order.status.value,
        "payment_status": order.payment_status.value,
        "rider_id": order.rider_id,
        "rider_location": {"lat": rider_lat, "lng": rider_lng}
        if rider_lat is not None and rider_lng is not None
        else None,
        "eta_seconds": order.eta_seconds,
        "timestamp": datetime.now(timezone.utc).isoformat(),
    }
    await redis.publish(f"order:track:{order.id}", json.dumps(payload))
