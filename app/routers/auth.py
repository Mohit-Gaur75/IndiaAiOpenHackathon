from fastapi import APIRouter, Depends, status
from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession
from app.auth import AppError, create_access_token, hash_password, verify_password
from app.database import get_db
from app.models import Restaurant, Rider, User, UserRole, new_uuid
from app.schemas import AuthResponse, LoginRequest, RegisterRequest

router = APIRouter(prefix="/api/auth", tags=["Auth"])


@router.post("/register", response_model=AuthResponse, status_code=status.HTTP_201_CREATED)
async def register(payload: RegisterRequest, db: AsyncSession = Depends(get_db)):
    existing = await db.scalar(select(User).where(User.email == payload.email))
    if existing is not None:
        raise AppError(status.HTTP_409_CONFLICT, "EMAIL_EXISTS", "Email is already registered")

    user = User(
        id=new_uuid(),
        email=payload.email,
        name=payload.name,
        role=payload.role,
        password_hash=hash_password(payload.password),
    )
    db.add(user)

    actor_id = user.id
    if payload.role == UserRole.RESTAURANT:
        rest = Restaurant(
            id=new_uuid(),
            owner_id=user.id,
            name=payload.name,
            lat=payload.lat if payload.lat is not None else 12.9716,
            lng=payload.lng if payload.lng is not None else 77.5946,
        )
        db.add(rest)
        actor_id = rest.id
    elif payload.role == UserRole.RIDER:
        rider = Rider(
            id=new_uuid(),
            user_id=user.id,
            name=payload.name,
            capacity=payload.capacity,
            lat=payload.lat,
            lng=payload.lng,
        )
        db.add(rider)
        actor_id = rider.id

    await db.commit()
    token = create_access_token(user_id=user.id, role=user.role, actor_id=actor_id)
    return AuthResponse(access_token=token, user_id=user.id, role=user.role, actor_id=actor_id)


@router.post("/login", response_model=AuthResponse)
async def login(payload: LoginRequest, db: AsyncSession = Depends(get_db)):
    user = await db.scalar(select(User).where(User.email == payload.email))
    if user is None or not verify_password(payload.password, user.password_hash):
        raise AppError(status.HTTP_401_UNAUTHORIZED, "INVALID_CREDENTIALS", "Invalid email or password")

    actor_id = user.id
    if user.role == UserRole.RESTAURANT:
        rest = await db.scalar(select(Restaurant).where(Restaurant.owner_id == user.id))
        if rest:
            actor_id = rest.id
    elif user.role == UserRole.RIDER:
        rider = await db.scalar(select(Rider).where(Rider.user_id == user.id))
        if rider:
            actor_id = rider.id

    token = create_access_token(user_id=user.id, role=user.role, actor_id=actor_id)
    return AuthResponse(access_token=token, user_id=user.id, role=user.role, actor_id=actor_id)
