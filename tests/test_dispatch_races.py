import asyncio
from datetime import datetime, timedelta, timezone
import pytest
from sqlalchemy import select, update
from app.models import DispatchOffer, OfferStatus, Order
from app.workers.dispatch_worker import dispatch_order_job, sweep_expired_offers
from tests.conftest import sign_webhook


async def _create_ready_order(client, cust_tok: str, rest_tok: str, rest_id: str, idem: str) -> str:
    o = (
        await client.post(
            "/api/orders",
            headers={"Authorization": f"Bearer {cust_tok}", "Idempotency-Key": idem},
            json={"restaurant_id": rest_id, "total": 200.0, "dropoff_lat": 12.975, "dropoff_lng": 77.595},
        )
    ).json()
    raw, sig = sign_webhook({"id": f"evt_{idem}", "type": "payment.succeeded", "data": {"order_id": o["id"], "amount": 200.0}})
    await client.post("/api/payments/webhook", content=raw, headers={"X-Signature": sig, "Content-Type": "application/json"})
    await client.post(f"/api/orders/{o['id']}/status", headers={"Authorization": f"Bearer {rest_tok}"}, json={"status": "READY"})
    return o["id"]


@pytest.mark.asyncio
async def test_concurrent_accept_race_zero_double_assignment(client, test_env):
    actors = (
        await client.post(
            "/api/eval/actors",
            json={"riders": 2, "restaurants": 1, "customers": 1, "near": {"lat": 12.97, "lng": 77.59}, "rider_capacity": 1},
        )
    ).json()
    r1, r2 = actors["riders"][0], actors["riders"][1]
    rest, cust = actors["restaurants"][0], actors["customers"][0]

    order_id = await _create_ready_order(client, cust["token"], rest["token"], rest["id"], "race-1")

    # Create two competing PENDING offers in DB to simulate a race
    async with test_env["session_maker"]() as db:
        now = datetime.now(timezone.utc)
        off1 = DispatchOffer(id="off-r1", order_id=order_id, rider_id=r1["id"], status=OfferStatus.PENDING, expires_at=now + timedelta(seconds=30))
        off2 = DispatchOffer(id="off-r2", order_id=order_id, rider_id=r2["id"], status=OfferStatus.PENDING, expires_at=now + timedelta(seconds=30))
        db.add_all([off1, off2])
        await db.commit()

    # Fire both accepts concurrently
    res1, res2 = await asyncio.gather(
        client.post(f"/api/riders/{r1['id']}/offers/off-r1/accept", headers={"Authorization": f"Bearer {r1['token']}"}),
        client.post(f"/api/riders/{r2['id']}/offers/off-r2/accept", headers={"Authorization": f"Bearer {r2['token']}"}),
    )

    statuses = sorted([res1.status_code, res2.status_code])
    assert statuses == [200, 409]


@pytest.mark.asyncio
async def test_rider_capacity_under_concurrency(client, test_env):
    actors = (
        await client.post(
            "/api/eval/actors",
            json={"riders": 1, "restaurants": 1, "customers": 1, "near": {"lat": 12.97, "lng": 77.59}, "rider_capacity": 1},
        )
    ).json()
    rider = actors["riders"][0]
    rest, cust = actors["restaurants"][0], actors["customers"][0]

    o1 = await _create_ready_order(client, cust["token"], rest["token"], rest["id"], "cap-1")
    o2 = await _create_ready_order(client, cust["token"], rest["token"], rest["id"], "cap-2")

    async with test_env["session_maker"]() as db:
        now = datetime.now(timezone.utc)
        db.add_all([
            DispatchOffer(id="off-c1", order_id=o1, rider_id=rider["id"], status=OfferStatus.PENDING, expires_at=now + timedelta(seconds=30)),
            DispatchOffer(id="off-c2", order_id=o2, rider_id=rider["id"], status=OfferStatus.PENDING, expires_at=now + timedelta(seconds=30)),
        ])
        await db.commit()

    res1, res2 = await asyncio.gather(
        client.post(f"/api/riders/{rider['id']}/offers/off-c1/accept", headers={"Authorization": f"Bearer {rider['token']}"}),
        client.post(f"/api/riders/{rider['id']}/offers/off-c2/accept", headers={"Authorization": f"Bearer {rider['token']}"}),
    )
    assert sorted([res1.status_code, res2.status_code]) == [200, 409]


@pytest.mark.asyncio
async def test_offer_timeout_moves_to_next_rider_and_rejects_late_accept(client, test_env):
    actors = (
        await client.post(
            "/api/eval/actors",
            json={"riders": 2, "restaurants": 1, "customers": 1, "near": {"lat": 12.97, "lng": 77.59}, "rider_capacity": 2},
        )
    ).json()
    r1, r2 = actors["riders"][0], actors["riders"][1]
    rest, cust = actors["restaurants"][0], actors["customers"][0]

    order_id = await _create_ready_order(client, cust["token"], rest["token"], rest["id"], "exp-1")
    offer_id = await dispatch_order_job(order_id)
    assert offer_id is not None

    # Expire the offer in DB
    async with test_env["session_maker"]() as db:
        past = datetime.now(timezone.utc) - timedelta(seconds=5)
        await db.execute(update(DispatchOffer).where(DispatchOffer.id == offer_id).values(expires_at=past))
        await db.commit()
        offer_obj = await db.scalar(select(DispatchOffer).where(DispatchOffer.id == offer_id))
        first_rider_id = offer_obj.rider_id

    first_rider = r1 if r1["id"] == first_rider_id else r2
    second_rider = r2 if first_rider is r1 else r1

    # Late accept by first rider -> 409 OFFER_EXPIRED
    late = await client.post(
        f"/api/riders/{first_rider['id']}/offers/{offer_id}/accept",
        headers={"Authorization": f"Bearer {first_rider['token']}"},
    )
    assert late.status_code == 409
    assert late.json()["error"]["code"] == "OFFER_EXPIRED"

    # Re-dispatch moves to second rider
    # Mark tried rider in redis as sweeper would
    await test_env["redis"].sadd(f"order:tried_riders:{order_id}", first_rider["id"])
    next_offer_id = await dispatch_order_job(order_id)
    assert next_offer_id is not None and next_offer_id != offer_id

    offers_r2 = (
        await client.get(f"/api/riders/{second_rider['id']}/offers", headers={"Authorization": f"Bearer {second_rider['token']}"})
    ).json()
    assert len(offers_r2["offers"]) == 1
    assert offers_r2["offers"][0]["offer_id"] == next_offer_id
