import pytest
from tests.conftest import sign_webhook


@pytest.mark.asyncio
async def test_idempotent_order_creation_and_state_machine(client):
    actors = (
        await client.post(
            "/api/eval/actors",
            json={"riders": 1, "restaurants": 1, "customers": 1, "near": {"lat": 12.97, "lng": 77.59}, "rider_capacity": 2},
        )
    ).json()
    cust_tok = actors["customers"][0]["token"]
    rest_tok = actors["restaurants"][0]["token"]
    rest_id = actors["restaurants"][0]["id"]

    # Missing Idempotency-Key -> 400
    no_key = await client.post(
        "/api/orders",
        headers={"Authorization": f"Bearer {cust_tok}"},
        json={"restaurant_id": rest_id, "total": 199.0, "dropoff_lat": 12.98, "dropoff_lng": 77.60},
    )
    assert no_key.status_code == 400
    assert no_key.json()["error"]["code"] == "MISSING_IDEMPOTENCY_KEY"

    order_payload = {
        "restaurant_id": rest_id,
        "items": [{"name": "Biryani", "quantity": 1, "price": 299.0}],
        "dropoff_lat": 12.98,
        "dropoff_lng": 77.60,
    }
    r1 = await client.post(
        "/api/orders",
        headers={"Authorization": f"Bearer {cust_tok}", "Idempotency-Key": "order-idem-1"},
        json=order_payload,
    )
    assert r1.status_code == 201
    o1 = r1.json()
    assert o1["status"] == "PLACED"
    assert o1["total"] == 299.0

    # Replay same Idempotency-Key + same payload -> same order ID
    r2 = await client.post(
        "/api/orders",
        headers={"Authorization": f"Bearer {cust_tok}", "Idempotency-Key": "order-idem-1"},
        json=order_payload,
    )
    assert r2.status_code == 201
    assert r2.json()["id"] == o1["id"]

    # Replay same Idempotency-Key + different payload -> 409 conflict
    r3 = await client.post(
        "/api/orders",
        headers={"Authorization": f"Bearer {cust_tok}", "Idempotency-Key": "order-idem-1"},
        json={**order_payload, "dropoff_lat": 12.99},
    )
    assert r3.status_code == 409
    assert r3.json()["error"]["code"] == "IDEMPOTENCY_CONFLICT"

    # Illegal transition: PLACED -> READY directly
    bad_ready = await client.post(
        f"/api/orders/{o1['id']}/status",
        headers={"Authorization": f"Bearer {rest_tok}"},
        json={"status": "READY"},
    )
    assert bad_ready.status_code == 409
    assert bad_ready.json()["error"]["code"] == "INVALID_STATE_TRANSITION"

    # Cannot accept before payment succeeds
    unpaid_accept = await client.post(
        f"/api/orders/{o1['id']}/status",
        headers={"Authorization": f"Bearer {rest_tok}"},
        json={"status": "ACCEPTED"},
    )
    assert unpaid_accept.status_code == 409
    assert unpaid_accept.json()["error"]["code"] == "PAYMENT_REQUIRED"

    # Payment webhook succeeds -> transitions PLACED -> ACCEPTED
    raw, sig = sign_webhook({"id": "evt_1", "type": "payment.succeeded", "data": {"order_id": o1["id"], "amount": 299.0}})
    wh = await client.post("/api/payments/webhook", content=raw, headers={"X-Signature": sig, "Content-Type": "application/json"})
    assert wh.status_code == 200
    assert wh.json()["order_status"] == "ACCEPTED"

    # Restaurant marks READY
    ready_resp = await client.post(
        f"/api/orders/{o1['id']}/status",
        headers={"Authorization": f"Bearer {rest_tok}"},
        json={"status": "READY"},
    )
    assert ready_resp.status_code == 200
    assert ready_resp.json()["status"] == "READY"
