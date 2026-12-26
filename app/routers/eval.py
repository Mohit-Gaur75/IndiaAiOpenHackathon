from datetime import datetime, timezone
from fastapi import APIRouter, Depends, status
from sqlalchemy.ext.asyncio import AsyncSession
from app.auth import AppError, create_access_token, hash_password
from app.config import settings
from app.database import get_db
from app.models import Restaurant, Rider, User, UserRole, new_uuid
from app.redis_client import get_redis
from app.schemas import EvalActorOut, EvalActorsRequest, EvalActorsResponse, EvalRiderOut

router = APIRouter(prefix="/api/eval", tags=["Eval Hooks"])


@router.post("/actors", response_model=EvalActorsResponse)
async def seed_eval_actors(
    payload: EvalActorsRequest,
    db: AsyncSession = Depends(get_db),
):
    if not settings.ENABLE_EVAL_HOOKS:
        raise AppError(status.HTTP_404_NOT_FOUND, "NOT_FOUND", "Eval hooks are disabled")

    now = datetime.now(timezone.utc)
    redis = await get_redis()

    riders_out: list[EvalRiderOut] = []
    restaurants_out: list[EvalActorOut] = []
    customers_out: list[EvalActorOut] = []

    geo_batch: list = []

    for i in range(payload.riders):
        uid = new_uuid()
        rid = new_uuid()
        jitter = (i % 10) * 0.0005
        lat = payload.near.lat + jitter
        lng = payload.near.lng + jitter

        db.add(
            User(
                id=uid,
                email=f"eval_rider_{rid[:8]}@tomato.local",
                name=f"Eval Rider {i + 1}",
                role=UserRole.RIDER,
                password_hash=hash_password("evalpass"),
            )
        )
        db.add(
            Rider(
                id=rid,
                user_id=uid,
                name=f"Eval Rider {i + 1}",
                capacity=payload.rider_capacity,
                active_orders=0,
                is_online=True,
                lat=lat,
                lng=lng,
                last_ping_at=now,
            )
        )
        geo_batch.extend([lng, lat, rid])
        await redis.setex(f"rider:alive:{rid}", settings.RIDER_OFFLINE_SECONDS, str(now.timestamp()))
        await redis.hset(f"rider:meta:{rid}", mapping={"lat": str(lat), "lng": str(lng), "updated_at": now.isoformat()})

        token = create_access_token(user_id=uid, role=UserRole.RIDER, actor_id=rid)
        riders_out.append(EvalRiderOut(id=rid, token=token, capacity=payload.rider_capacity))

    if geo_batch:
        await redis.geoadd("riders:geo", geo_batch)

    for i in range(payload.restaurants):
        uid = new_uuid()
        rest_id = new_uuid()
        jitter = (i % 10) * 0.0004
        db.add(
            User(
                id=uid,
                email=f"eval_rest_{rest_id[:8]}@tomato.local",
                name=f"Eval Restaurant {i + 1}",
                role=UserRole.RESTAURANT,
                password_hash=hash_password("evalpass"),
            )
        )
        db.add(
            Restaurant(
                id=rest_id,
                owner_id=uid,
                name=f"Eval Restaurant {i + 1}",
                lat=payload.near.lat + jitter,
                lng=payload.near.lng - jitter,
            )
        )
        token = create_access_token(user_id=uid, role=UserRole.RESTAURANT, actor_id=rest_id)
        restaurants_out.append(EvalActorOut(id=rest_id, token=token))

    for i in range(payload.customers):
        uid = new_uuid()
        db.add(
            User(
                id=uid,
                email=f"eval_cust_{uid[:8]}@tomato.local",
                name=f"Eval Customer {i + 1}",
                role=UserRole.CUSTOMER,
                password_hash=hash_password("evalpass"),
            )
        )
        token = create_access_token(user_id=uid, role=UserRole.CUSTOMER, actor_id=uid)
        customers_out.append(EvalActorOut(id=uid, token=token))

    await db.commit()
    return EvalActorsResponse(riders=riders_out, restaurants=restaurants_out, customers=customers_out)
