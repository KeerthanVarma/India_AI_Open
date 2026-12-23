from datetime import timedelta

from sqlalchemy.orm import Session

from app.geo import distance_km, eta_minutes
from app.models import Order, User, utcnow


def lookup_order(db: Session, order_id: str) -> dict:
    order = db.get(Order, order_id)
    if order is None:
        return {"found": False}
    result = {
        "found": True,
        "id": order.id,
        "status": order.status,
        "created_at": order.created_at,
        "rider_id": order.rider_id,
        "delivery_latitude": float(order.delivery_latitude),
        "delivery_longitude": float(order.delivery_longitude),
        "restaurant_id": order.restaurant_id,
    }
    if order.rider_id:
        rider = db.get(User, order.rider_id)
        result["rider_assigned"] = True
        if (
            rider
            and rider.latitude is not None
            and rider.longitude is not None
            and rider.last_seen_at is not None
            and rider.last_seen_at >= utcnow() - timedelta(seconds=60)
        ):
            result["rider_latitude"] = float(rider.latitude)
            result["rider_longitude"] = float(rider.longitude)
    return result


def classify_delay(order: dict) -> dict:
    if not order["found"]:
        return {"reason": "unknown_order", "basis": "No order record was found."}
    age = utcnow() - order["created_at"]
    if order["status"] in ("PLACED", "ACCEPTED") and age > timedelta(minutes=30):
        return {"reason": "restaurant_preparation_delay", "basis": "Order is not READY more than 30 minutes after creation."}
    if order["status"] == "READY" and not order["rider_id"] and age > timedelta(minutes=5):
        return {"reason": "dispatch_delay", "basis": "Order is READY without an assigned rider more than 5 minutes after creation."}
    if order["status"] == "PICKED_UP" and order.get("rider_latitude") is not None:
        distance = distance_km(
            order["rider_latitude"],
            order["rider_longitude"],
            order["delivery_latitude"],
            order["delivery_longitude"],
        )
        if eta_minutes(distance) > 20:
            return {"reason": "rider_transit_delay", "basis": f"Current rider location is {distance:.1f} km from the delivery address."}
    return {"reason": "no_confirmed_delay", "basis": "Current order data does not establish a delay."}


def run_tool(name: str, arguments: dict, db: Session) -> dict:
    tools = {"lookup_order": lookup_order, "classify_delay": classify_delay}
    if name not in tools:
        raise ValueError(f"Unknown support tool: {name}")
    if name == "lookup_order":
        return tools[name](db, **arguments)
    return tools[name](arguments["order"])
