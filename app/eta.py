import math
from app.models import OrderStatus

AVG_CITY_SPEED_KMH = 25.0
PICKUP_BUFFER_SECONDS = 120


def haversine_km(lat1: float, lng1: float, lat2: float, lng2: float) -> float:
    r = 6371.0
    p1, p2 = math.radians(lat1), math.radians(lat2)
    dp = math.radians(lat2 - lat1)
    dl = math.radians(lng2 - lng1)
    a = math.sin(dp / 2) ** 2 + math.cos(p1) * math.cos(p2) * math.sin(dl / 2) ** 2
    return 2 * r * math.atan2(math.sqrt(a), math.sqrt(1 - a))


def estimate_eta_seconds(
    status: OrderStatus,
    pickup_lat: float,
    pickup_lng: float,
    dropoff_lat: float,
    dropoff_lng: float,
    rider_lat: float | None = None,
    rider_lng: float | None = None,
) -> int | None:
    if status in (OrderStatus.DELIVERED, OrderStatus.CANCELLED):
        return 0

    speed_km_per_sec = AVG_CITY_SPEED_KMH / 3600.0
    rest_to_drop_km = haversine_km(pickup_lat, pickup_lng, dropoff_lat, dropoff_lng)
    rest_to_drop_sec = int(rest_to_drop_km / speed_km_per_sec)

    if status == OrderStatus.PLACED:
        return rest_to_drop_sec + 600  # prep + dispatch estimate
    if status == OrderStatus.ACCEPTED:
        return rest_to_drop_sec + 420
    if status == OrderStatus.READY:
        if rider_lat is not None and rider_lng is not None:
            rider_to_rest_km = haversine_km(rider_lat, rider_lng, pickup_lat, pickup_lng)
            rider_to_rest_sec = int(rider_to_rest_km / speed_km_per_sec)
            return max(60, rider_to_rest_sec + PICKUP_BUFFER_SECONDS + rest_to_drop_sec)
        return max(120, rest_to_drop_sec + 240)
    if status == OrderStatus.PICKED_UP:
        if rider_lat is not None and rider_lng is not None:
            rider_to_drop_km = haversine_km(rider_lat, rider_lng, dropoff_lat, dropoff_lng)
            return max(30, int(rider_to_drop_km / speed_km_per_sec))
        return max(60, rest_to_drop_sec)
    return None


def compute_surge_multiplier(pending_ready_orders: int, available_riders: int) -> float:
    if available_riders <= 0:
        return 2.0
    ratio = pending_ready_orders / available_riders
    if ratio <= 0.8:
        return 1.0
    if ratio <= 1.5:
        return 1.25
    if ratio <= 2.5:
        return 1.5
    return 2.0
