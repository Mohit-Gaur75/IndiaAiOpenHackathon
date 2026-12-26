"""
G2 Simulator: 200 orders and 100 moving riders against a running Tomato Live server.
Usage:
    python scripts/simulate.py --base-url http://localhost:8000 --orders 200 --riders 100
"""

import argparse
import asyncio
import hashlib
import hmac
import json
import random
import time
import uuid
import httpx


def sign_webhook(payload: dict, secret: str) -> tuple[bytes, str]:
    raw = json.dumps(payload).encode("utf-8")
    t = str(int(time.time()))
    sig = hmac.new(secret.encode("utf-8"), f"{t}.".encode("utf-8") + raw, hashlib.sha256).hexdigest()
    return raw, f"t={t},v1={sig}"


async def run_simulation(base_url: str, num_orders: int, num_riders: int, webhook_secret: str) -> None:
    limits = httpx.Limits(max_connections=200, max_keepalive_connections=100)
    async with httpx.AsyncClient(base_url=base_url, timeout=30.0, limits=limits) as client:
        t0 = time.perf_counter()
        print(f"Seeding {num_riders} riders, 10 restaurants, 50 customers...")
        actors = (
            await client.post(
                "/api/eval/actors",
                json={
                    "riders": num_riders,
                    "restaurants": 10,
                    "customers": 50,
                    "near": {"lat": 12.9716, "lng": 77.5946},
                    "rider_capacity": 2,
                },
            )
        ).json()
        riders = actors["riders"]
        restaurants = actors["restaurants"]
        customers = actors["customers"]

        # Track rider positions
        rider_pos = {
            r["id"]: [12.9716 + random.uniform(-0.02, 0.02), 77.5946 + random.uniform(-0.02, 0.02)]
            for r in riders
        }
        stop_riders = asyncio.Event()
        assigned_orders: dict[str, str] = {}
        double_assignments = 0

        async def rider_loop(r: dict):
            nonlocal double_assignments
            rid = r["id"]
            headers = {"Authorization": f"Bearer {r['token']}"}
            while not stop_riders.is_set():
                lat, lng = rider_pos[rid]
                lat += random.uniform(-0.0008, 0.0008)
                lng += random.uniform(-0.0008, 0.0008)
                rider_pos[rid] = [lat, lng]
                await client.post(f"/api/riders/{rid}/location", headers=headers, json={"lat": lat, "lng": lng})

                offers_resp = await client.get(f"/api/riders/{rid}/offers", headers=headers)
                if offers_resp.status_code == 200:
                    for off in offers_resp.json().get("offers", []):
                        acc = await client.post(f"/api/riders/{rid}/offers/{off['offer_id']}/accept", headers=headers)
                        if acc.status_code == 200:
                            oid = off["order_id"]
                            if oid in assigned_orders and assigned_orders[oid] != rid:
                                double_assignments += 1
                            assigned_orders[oid] = rid
                            await client.post(f"/api/orders/{oid}/status", headers=headers, json={"status": "PICKED_UP"})
                            await client.post(f"/api/orders/{oid}/status", headers=headers, json={"status": "DELIVERED"})
                await asyncio.sleep(0.5)

        rider_tasks = [asyncio.create_task(rider_loop(r)) for r in riders]

        async def submit_order(idx: int):
            cust = customers[idx % len(customers)]
            rest = restaurants[idx % len(restaurants)]
            idem = f"sim-{uuid.uuid4()}"
            o_resp = await client.post(
                "/api/orders",
                headers={"Authorization": f"Bearer {cust['token']}", "Idempotency-Key": idem},
                json={
                    "restaurant_id": rest["id"],
                    "total": 250.0,
                    "dropoff_lat": 12.9716 + random.uniform(-0.02, 0.02),
                    "dropoff_lng": 77.5946 + random.uniform(-0.02, 0.02),
                },
            )
            o_resp.raise_for_status()
            order = o_resp.json()
            raw, sig = sign_webhook(
                {"id": f"sim_evt_{order['id']}", "type": "payment.succeeded", "data": {"order_id": order["id"], "amount": 250.0}},
                webhook_secret,
            )
            await client.post("/api/payments/webhook", content=raw, headers={"X-Signature": sig, "Content-Type": "application/json"})
            await client.post(
                f"/api/orders/{order['id']}/status",
                headers={"Authorization": f"Bearer {rest['token']}"},
                json={"status": "READY"},
            )
            return order["id"]

        print(f"Creating & dispatching {num_orders} orders...")
        sem = asyncio.Semaphore(25)

        async def bounded_order(i: int):
            async with sem:
                return await submit_order(i)

        order_ids = await asyncio.gather(*[bounded_order(i) for i in range(num_orders)])

        # Wait up to 30s for all orders to be assigned/delivered
        deadline = time.time() + 30
        while len(assigned_orders) < len(order_ids) and time.time() < deadline:
            await asyncio.sleep(0.5)

        stop_riders.set()
        await asyncio.gather(*rider_tasks, return_exceptions=True)
        elapsed = time.perf_counter() - t0
        print(
            f"Simulation complete in {elapsed:.2f}s | "
            f"Orders created: {len(order_ids)} | Assigned/Delivered: {len(assigned_orders)} | "
            f"Double assignments: {double_assignments}"
        )


if __name__ == "__main__":
    parser = argparse.ArgumentParser()
    parser.add_argument("--base-url", default="http://localhost:8000")
    parser.add_argument("--orders", type=int, default=200)
    parser.add_argument("--riders", type=int, default=100)
    parser.add_argument("--webhook-secret", default="whsec_aiopen_r2_test")
    args = parser.parse_args()
    asyncio.run(run_simulation(args.base_url, args.orders, args.riders, args.webhook_secret))
