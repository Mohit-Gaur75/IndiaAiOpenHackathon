import pytest


@pytest.mark.asyncio
async def test_eval_actors_contract_and_auth_roles(client):
    resp = await client.post(
        "/api/eval/actors",
        json={
            "riders": 2,
            "restaurants": 1,
            "customers": 1,
            "near": {"lat": 12.9716, "lng": 77.5946},
            "rider_capacity": 2,
        },
    )
    assert resp.status_code == 200
    data = resp.json()
    assert len(data["riders"]) == 2
    assert len(data["restaurants"]) == 1
    assert len(data["customers"]) == 1
    assert data["riders"][0]["capacity"] == 2
    assert "token" in data["riders"][0]
    assert "token" in data["restaurants"][0]
    assert "token" in data["customers"][0]

    # Unauthenticated request -> consistent error format
    unauth = await client.get("/api/orders/nonexistent")
    assert unauth.status_code == 401
    err = unauth.json()
    assert err["error"]["code"] == "UNAUTHORIZED"

    # Rider cannot place an order (403 FORBIDDEN)
    rider_token = data["riders"][0]["token"]
    rest_id = data["restaurants"][0]["id"]
    forb = await client.post(
        "/api/orders",
        headers={"Authorization": f"Bearer {rider_token}", "Idempotency-Key": "k1"},
        json={
            "restaurant_id": rest_id,
            "total": 250.0,
            "dropoff_lat": 12.98,
            "dropoff_lng": 77.60,
        },
    )
    assert forb.status_code == 403
    assert forb.json()["error"]["code"] == "FORBIDDEN"

    # Validation error -> consistent 422 error format
    cust_token = data["customers"][0]["token"]
    val_err = await client.post(
        "/api/orders",
        headers={"Authorization": f"Bearer {cust_token}", "Idempotency-Key": "k2"},
        json={"restaurant_id": rest_id, "dropoff_lat": 999, "dropoff_lng": 77.6},
    )
    assert val_err.status_code == 422
    assert val_err.json()["error"]["code"] == "VALIDATION_ERROR"
