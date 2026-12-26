import asyncio
import json
import socket
import pytest
import uvicorn
import httpx
from app.main import app
from app.workers.dispatch_worker import dispatch_order_job
from tests.conftest import sign_webhook


def _free_port() -> int:
    with socket.socket(socket.AF_INET, socket.SOCK_STREAM) as s:
        s.bind(("127.0.0.1", 0))
        return s.getsockname()[1]


@pytest.mark.asyncio
async def test_live_tracking_sse_publishes_eta_updates(client, test_env):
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
            headers={"Authorization": f"Bearer {cust['token']}", "Idempotency-Key": "sse-1"},
            json={"restaurant_id": rest["id"], "total": 180.0, "dropoff_lat": 12.99, "dropoff_lng": 77.61},
        )
    ).json()
    raw, sig = sign_webhook({"id": "evt_sse_1", "type": "payment.succeeded", "data": {"order_id": order["id"], "amount": 180.0}})
    await client.post("/api/payments/webhook", content=raw, headers={"X-Signature": sig, "Content-Type": "application/json"})
    await client.post(f"/api/orders/{order['id']}/status", headers={"Authorization": f"Bearer {rest['token']}"}, json={"status": "READY"})
    offer_id = await dispatch_order_job(order["id"])
    await client.post(f"/api/riders/{rider['id']}/offers/{offer_id}/accept", headers={"Authorization": f"Bearer {rider['token']}"})

    port = _free_port()
    config = uvicorn.Config(app, host="127.0.0.1", port=port, log_level="error")
    server = uvicorn.Server(config)
    server_task = asyncio.create_task(server.serve())

    try:
        while not server.started:
            await asyncio.sleep(0.05)

        received_events: list[dict] = []
        async with httpx.AsyncClient(base_url=f"http://127.0.0.1:{port}", timeout=10.0) as http_client:
            async def read_sse():
                async with http_client.stream(
                    "GET",
                    f"/api/orders/{order['id']}/track",
                    headers={"Authorization": f"Bearer {cust['token']}"},
                ) as resp:
                    assert resp.status_code == 200
                    async for line in resp.aiter_lines():
                        if line.startswith("data: "):
                            received_events.append(json.loads(line[6:]))
                            if len(received_events) >= 2:
                                break

            reader_task = asyncio.create_task(read_sse())
            await asyncio.sleep(0.2)

            await http_client.post(
                f"/api/riders/{rider['id']}/location",
                headers={"Authorization": f"Bearer {rider['token']}"},
                json={"lat": 12.975, "lng": 77.595},
            )

            await asyncio.wait_for(reader_task, timeout=4.0)

        assert len(received_events) >= 2
        assert received_events[0]["event"] == "snapshot"
        assert received_events[1]["event"] == "location_update"
        assert received_events[1]["rider_location"]["lat"] == 12.975
        assert received_events[1]["eta_seconds"] > 0
    finally:
        server.should_exit = True
        await server_task
