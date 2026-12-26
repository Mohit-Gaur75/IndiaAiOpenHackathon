import pytest
from app.workers.dispatch_worker import dispatch_order_job, sweep_offline_riders
from tests.conftest import sign_webhook


@pytest.mark.asyncio
async def test_nearest_rider_and_offline_detection(client, test_env):
    actors = (
        await client.post(
            "/api/eval/actors",
            json={"riders": 2, "restaurants": 1, "customers": 1, "near": {"lat": 12.97, "lng": 77.59}, "rider_capacity": 2},
        )
    ).json()
    far_rider = actors["riders"][0]
    near_rider = actors["riders"][1]
    rest = actors["restaurants"][0]
    cust = actors["customers"][0]

    # Move far_rider 5km away, near_rider 100m away
    await client.post(
        f"/api/riders/{far_rider['id']}/location",
        headers={"Authorization": f"Bearer {far_rider['token']}"},
        json={"lat": 13.02, "lng": 77.59},
    )
    await client.post(
        f"/api/riders/{near_rider['id']}/location",
        headers={"Authorization": f"Bearer {near_rider['token']}"},
        json={"lat": 12.9705, "lng": 77.5905},
    )

    # Simulate near_rider going silent > 60s by deleting heartbeat key
    redis = test_env["redis"]
    await redis.delete(f"rider:alive:{near_rider['id']}")

    # Create & pay & mark READY
    o = (
        await client.post(
            "/api/orders",
            headers={"Authorization": f"Bearer {cust['token']}", "Idempotency-Key": "loc-1"},
            json={"restaurant_id": rest["id"], "total": 150.0, "dropoff_lat": 12.98, "dropoff_lng": 77.60},
        )
    ).json()
    raw, sig = sign_webhook({"id": "evt_loc_1", "type": "payment.succeeded", "data": {"order_id": o["id"], "amount": 150.0}})
    await client.post("/api/payments/webhook", content=raw, headers={"X-Signature": sig, "Content-Type": "application/json"})
    await client.post(f"/api/orders/{o['id']}/status", headers={"Authorization": f"Bearer {rest['token']}"}, json={"status": "READY"})

    # Dispatch should skip silent near_rider and offer to far_rider
    offer_id = await dispatch_order_job(o["id"])
    assert offer_id is not None

    near_offers = (await client.get(f"/api/riders/{near_rider['id']}/offers", headers={"Authorization": f"Bearer {near_rider['token']}"})).json()
    far_offers = (await client.get(f"/api/riders/{far_rider['id']}/offers", headers={"Authorization": f"Bearer {far_rider['token']}"})).json()
    assert len(near_offers["offers"]) == 0
    assert len(far_offers["offers"]) == 1
    assert far_offers["offers"][0]["order_id"] == o["id"]
