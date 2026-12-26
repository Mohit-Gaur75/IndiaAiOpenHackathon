from datetime import datetime
from typing import Any
from pydantic import BaseModel, Field, field_validator
from app.models import OrderStatus, PaymentStatus, UserRole


class ErrorDetail(BaseModel):
    code: str
    message: str
    details: Any = None


class ErrorResponse(BaseModel):
    error: ErrorDetail


class RegisterRequest(BaseModel):
    email: str = Field(..., min_length=3, max_length=255)
    name: str = Field(..., min_length=1, max_length=255)
    password: str = Field(..., min_length=4, max_length=128)
    role: UserRole = UserRole.CUSTOMER
    lat: float | None = Field(default=None, ge=-90, le=90)
    lng: float | None = Field(default=None, ge=-180, le=180)
    capacity: int = Field(default=2, ge=1, le=10)


class LoginRequest(BaseModel):
    email: str
    password: str


class AuthResponse(BaseModel):
    access_token: str
    token_type: str = "bearer"
    user_id: str
    role: UserRole
    actor_id: str | None = None


class OrderItem(BaseModel):
    name: str = Field(..., min_length=1, max_length=200)
    quantity: int = Field(..., ge=1, le=100)
    price: float = Field(..., gt=0)


class CreateOrderRequest(BaseModel):
    restaurant_id: str = Field(..., min_length=1)
    items: list[OrderItem] = Field(default_factory=list)
    total: float | None = Field(default=None, gt=0)
    dropoff_lat: float | None = Field(default=None, ge=-90, le=90)
    dropoff_lng: float | None = Field(default=None, ge=-180, le=180)

    @field_validator("total")
    @classmethod
    def check_total(cls, v: float | None) -> float | None:
        if v is not None and v <= 0:
            raise ValueError("total must be positive")
        return v


class OrderResponse(BaseModel):
    id: str
    customer_id: str
    restaurant_id: str
    rider_id: str | None = None
    status: OrderStatus
    payment_status: PaymentStatus
    total: float
    items: list[dict[str, Any]] = Field(default_factory=list)
    pickup_lat: float
    pickup_lng: float
    dropoff_lat: float
    dropoff_lng: float
    eta_seconds: int | None = None
    created_at: datetime
    updated_at: datetime


class UpdateOrderStatusRequest(BaseModel):
    status: OrderStatus


class RiderLocationRequest(BaseModel):
    lat: float = Field(..., ge=-90, le=90)
    lng: float = Field(..., ge=-180, le=180)
    heading: float | None = Field(default=None, ge=0, le=360)
    speed_kmh: float | None = Field(default=None, ge=0, le=200)


class RiderLocationResponse(BaseModel):
    rider_id: str
    lat: float
    lng: float
    is_online: bool
    active_orders: int
    capacity: int
    updated_at: datetime


class OfferItem(BaseModel):
    offer_id: str
    order_id: str
    expires_at: datetime | None = None


class RiderOffersResponse(BaseModel):
    offers: list[OfferItem]


class AcceptOfferResponse(BaseModel):
    status: str
    offer_id: str
    order_id: str
    rider_id: str


class PaymentWebhookData(BaseModel):
    order_id: str
    amount: float | None = None


class PaymentWebhookPayload(BaseModel):
    id: str
    type: str
    data: PaymentWebhookData


class LatLng(BaseModel):
    lat: float = Field(..., ge=-90, le=90)
    lng: float = Field(..., ge=-180, le=180)


class EvalActorsRequest(BaseModel):
    riders: int = Field(default=0, ge=0, le=500)
    restaurants: int = Field(default=0, ge=0, le=200)
    customers: int = Field(default=0, ge=0, le=500)
    near: LatLng
    rider_capacity: int = Field(default=2, ge=1, le=10)


class EvalRiderOut(BaseModel):
    id: str
    token: str
    capacity: int


class EvalActorOut(BaseModel):
    id: str
    token: str


class EvalActorsResponse(BaseModel):
    riders: list[EvalRiderOut]
    restaurants: list[EvalActorOut]
    customers: list[EvalActorOut]


class SupportAskRequest(BaseModel):
    order_id: str = Field(..., min_length=1)
    question: str = Field(..., min_length=1, max_length=1000)


class SupportAskResponse(BaseModel):
    order_id: str
    answer: str
    order_status: str
    eta_seconds: int | None = None
    delay_classification: str
    tools_used: list[str]
