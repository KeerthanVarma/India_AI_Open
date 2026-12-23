from decimal import Decimal
from typing import Literal

from pydantic import BaseModel, ConfigDict, Field, model_validator


class ItemIn(BaseModel):
    name: str = Field(min_length=1, max_length=120)
    quantity: int = Field(ge=1, le=50)
    unit_price: Decimal = Field(gt=0, max_digits=8, decimal_places=2)


class OrderCreate(BaseModel):
    restaurant_id: str
    items: list[ItemIn] = Field(min_length=1, max_length=50)
    delivery_address: dict | str = Field(default_factory=dict)
    delivery_latitude: float | None = Field(default=None, ge=-90, le=90)
    delivery_longitude: float | None = Field(default=None, ge=-180, le=180)

    @model_validator(mode="before")
    @classmethod
    def normalize_delivery_location(cls, values):
        if not isinstance(values, dict):
            return values
        values = dict(values)
        if "delivery_address" not in values and "delivery_location" in values:
            values["delivery_address"] = values["delivery_location"]
        address = values.get("delivery_address")
        if isinstance(address, dict):
            values.setdefault("delivery_latitude", address.get("latitude", address.get("lat")))
            values.setdefault("delivery_longitude", address.get("longitude", address.get("lng")))
        if values.get("delivery_latitude") is None or values.get("delivery_longitude") is None:
            raise ValueError("delivery latitude and longitude are required")
        return values


class StatusUpdate(BaseModel):
    status: Literal["ACCEPTED", "READY", "PICKED_UP", "DELIVERED", "CANCELLED"]


class LocationUpdate(BaseModel):
    latitude: float = Field(ge=-90, le=90)
    longitude: float = Field(ge=-180, le=180)


class RegisterRequest(BaseModel):
    role: Literal["customer", "restaurant", "rider"] = "customer"
    latitude: float | None = Field(default=None, ge=-90, le=90)
    longitude: float | None = Field(default=None, ge=-180, le=180)
    capacity: int = Field(default=1, ge=1, le=20)

    @model_validator(mode="after")
    def validate_coordinates(self):
        if (self.latitude is None) != (self.longitude is None):
            raise ValueError("latitude and longitude must be supplied together")
        return self


class RegisterOut(BaseModel):
    id: str
    token: str


class AdminCreateUser(BaseModel):
    role: Literal["restaurant", "rider"]
    latitude: float | None = Field(default=None, ge=-90, le=90)
    longitude: float | None = Field(default=None, ge=-180, le=180)
    capacity: int = Field(default=1, ge=1, le=20)

    @model_validator(mode="after")
    def validate_coordinates(self):
        if (self.latitude is None) != (self.longitude is None):
            raise ValueError("latitude and longitude must be supplied together")
        if self.role == "rider" and self.latitude is None:
            raise ValueError("riders require an initial location")
        return self


class SupportAsk(BaseModel):
    order_id: str
    question: str = Field(min_length=1, max_length=500)


class EvalActorsRequest(BaseModel):
    riders: int = Field(ge=0, le=1000)
    restaurants: int = Field(ge=0, le=100)
    customers: int = Field(ge=0, le=1000)
    near: dict
    rider_capacity: int = Field(default=2, ge=1, le=20)


class OrderOut(BaseModel):
    model_config = ConfigDict(from_attributes=True)

    id: str
    status: str
    total: Decimal
    payment_status: str
    rider_id: str | None
    created_at: str
