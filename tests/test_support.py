import pytest
from app.workers.dispatch_worker import dispatch_order_job
from tests.conftest import sign_webhook


@pytest.mark.asyncio
async def test_support_ask_grounded_and_delay_classification(client):
    actors = (
        await client.post(
            "/api/eval/actors",
            json={"riders": 1, "restaurants": 1, "customers": 1, "near": {"lat": 12.97, "lng": 77.59}},
        )
    ).json()
    rest, cust, rider = actors["restaurants"][0], actors["customers"][0], actors["riders"][0]

    order = (
        await client.post(
            "/api/orders",
            headers={"Authorization": f"Bearer {cust['token']}", "Idempotency-Key": "sup-1"},
            json={"restaurant_id": rest["id"], "total": 120.0, "dropoff_lat": 12.98, "dropoff_lng": 77.60},
        )
    ).json()

    # Before payment -> PLACED + PAYMENT_PENDING
    ans1 = (
        await client.post(
            "/api/support/ask",
            headers={"Authorization": f"Bearer {cust['token']}"},
            json={"order_id": order["id"], "question": "Where is my order and why is it late?"},
        )
    ).json()
    assert ans1["order_status"] == "PLACED"
    assert ans1["delay_classification"] == "PAYMENT_PENDING"
    assert "get_order_details" in ans1["tools_used"]

    # Pay, READY, dispatch, accept, PICKED_UP
    raw, sig = sign_webhook({"id": "evt_sup_1", "type": "payment.succeeded", "data": {"order_id": order["id"], "amount": 120.0}})
    await client.post("/api/payments/webhook", content=raw, headers={"X-Signature": sig, "Content-Type": "application/json"})
    await client.post(f"/api/orders/{order['id']}/status", headers={"Authorization": f"Bearer {rest['token']}"}, json={"status": "READY"})
    offer_id = await dispatch_order_job(order["id"])
    await client.post(f"/api/riders/{rider['id']}/offers/{offer_id}/accept", headers={"Authorization": f"Bearer {rider['token']}"})
    await client.post(f"/api/orders/{order['id']}/status", headers={"Authorization": f"Bearer {rider['token']}"}, json={"status": "PICKED_UP"})

    ans2 = (
        await client.post(
            "/api/support/ask",
            headers={"Authorization": f"Bearer {cust['token']}"},
            json={"order_id": order["id"], "question": "Where is my order?"},
        )
    ).json()
    assert ans2["order_status"] == "PICKED_UP"
    assert "PICKED_UP" in ans2["answer"]
    assert ans2["eta_seconds"] is not None
