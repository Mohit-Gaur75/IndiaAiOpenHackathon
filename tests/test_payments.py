import json
import pytest
from tests.conftest import sign_webhook


@pytest.mark.asyncio
async def test_payment_webhook_signature_replay_and_idempotency(client):
    actors = (
        await client.post(
            "/api/eval/actors",
            json={"riders": 0, "restaurants": 1, "customers": 1, "near": {"lat": 12.97, "lng": 77.59}},
        )
    ).json()
    rest, cust = actors["restaurants"][0], actors["customers"][0]
    order = (
        await client.post(
            "/api/orders",
            headers={"Authorization": f"Bearer {cust['token']}", "Idempotency-Key": "pay-1"},
            json={"restaurant_id": rest["id"], "total": 100.0, "dropoff_lat": 12.98, "dropoff_lng": 77.60},
        )
    ).json()

    payload = {"id": "evt_pay_1", "type": "payment.succeeded", "data": {"order_id": order["id"], "amount": 100.0}}

    # Forged signature -> 401
    raw_bad, _ = sign_webhook(payload, secret="wrong_secret")
    forged = await client.post(
        "/api/payments/webhook",
        content=raw_bad,
        headers={"X-Signature": "t=1700000000,v1=deadbeef", "Content-Type": "application/json"},
    )
    assert forged.status_code == 401

    # Expired timestamp replay -> 401
    raw_old, sig_old = sign_webhook(payload, ts=1000000)
    replayed = await client.post(
        "/api/payments/webhook",
        content=raw_old,
        headers={"X-Signature": sig_old, "Content-Type": "application/json"},
    )
    assert replayed.status_code == 401
    assert replayed.json()["error"]["code"] == "WEBHOOK_TIMESTAMP_EXPIRED"

    # Valid signature -> 200 processed
    raw, sig = sign_webhook(payload)
    ok = await client.post("/api/payments/webhook", content=raw, headers={"X-Signature": sig, "Content-Type": "application/json"})
    assert ok.status_code == 200
    assert ok.json()["status"] == "processed"
    assert ok.json()["order_status"] == "ACCEPTED"

    # Duplicate event.id -> 200 already_processed
    dup = await client.post("/api/payments/webhook", content=raw, headers={"X-Signature": sig, "Content-Type": "application/json"})
    assert dup.status_code == 200
    assert dup.json()["status"] == "already_processed"
