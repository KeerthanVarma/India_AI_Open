import asyncio
import hashlib
import hmac
import json
import logging
import time
from contextlib import asynccontextmanager
from datetime import timedelta
from decimal import Decimal
from uuid import uuid4

from fastapi import Depends, FastAPI, Header, HTTPException, Query, Request
from fastapi.responses import StreamingResponse
from fastapi.exceptions import RequestValidationError
from sqlalchemy import func, select
from sqlalchemy.exc import IntegrityError, SQLAlchemyError
from sqlalchemy.orm import Session
from starlette.exceptions import HTTPException as StarletteHTTPException

from app.auth import current_user, issue_token, new_user, require_roles
from app.config import (
    ADMIN_BOOTSTRAP_TOKEN,
    ENABLE_EVAL_ACTORS,
    RIDER_OFFLINE_SECONDS,
    WEBHOOK_SECRET,
)
from app.db import Base, SessionLocal, engine, get_db
from app.dispatch import _capacity_in_use, _dispatch_one, enqueue_dispatch
from app.geo import distance_km, eta_minutes, geohash_encode
from app.models import DispatchJob, IdempotencyKey, Offer, Order, TrackingEvent, User, WebhookEvent, utcnow
from app.schemas import AdminCreateUser, EvalActorsRequest, LocationUpdate, OrderCreate, RegisterRequest, StatusUpdate, SupportAsk
from app.support import run_tool

logger = logging.getLogger("tomato")
VALID_TRANSITIONS = {
    "PLACED": {"ACCEPTED", "CANCELLED"},
    "ACCEPTED": {"READY", "CANCELLED"},
    "READY": {"PICKED_UP"},
    "PICKED_UP": {"DELIVERED"},
    "DELIVERED": set(),
    "CANCELLED": set(),
}


def order_json(order: Order) -> dict:
    return {
        "id": order.id,
        "status": order.status,
        "total": float(order.total),
        "payment_status": order.payment_status,
        "rider_id": order.rider_id,
        "created_at": order.created_at.isoformat() + "Z",
    }


def fail(status: int, code: str, message: str):
    raise HTTPException(status_code=status, detail={"code": code, "message": message})


def emit_event(db: Session, order: Order, event_type: str, data: dict | None = None):
    event_data = {"status": order.status}
    if order.rider_id:
        rider = db.get(User, order.rider_id)
        if (
            rider
            and rider.latitude is not None
            and rider.longitude is not None
            and rider.last_seen_at is not None
            and rider.last_seen_at >= utcnow() - timedelta(seconds=60)
        ):
            distance = distance_km(
                float(rider.latitude),
                float(rider.longitude),
                float(order.delivery_latitude),
                float(order.delivery_longitude),
            )
            event_data.update(
                {
                    "rider": {
                        "id": rider.id,
                        "latitude": float(rider.latitude),
                        "longitude": float(rider.longitude),
                    },
                    "eta_minutes": eta_minutes(distance),
                }
            )
    if data:
        event_data.update(data)
    db.add(TrackingEvent(order_id=order.id, event_type=event_type, data=event_data))


def dispatch_once() -> bool:
    with SessionLocal() as db:
        try:
            return _dispatch_one(db)
        except Exception:
            db.rollback()
            logger.exception("Dispatch worker iteration failed")
            return False


async def worker_loop():
    while True:
        processed = await asyncio.to_thread(dispatch_once)
        if not processed:
            await asyncio.sleep(0.5)


@asynccontextmanager
async def lifespan(_app: FastAPI):
    Base.metadata.create_all(bind=engine)
    for index in Order.__table__.indexes:
        if index.name == "ix_orders_created_at":
            index.create(bind=engine, checkfirst=True)
            break
    worker = asyncio.create_task(worker_loop(), name="dispatch-worker")
    try:
        yield
    finally:
        worker.cancel()
        try:
            await worker
        except asyncio.CancelledError:
            pass


app = FastAPI(title="Tomato Delivery API", version="1.0.0", lifespan=lifespan)


@app.exception_handler(StarletteHTTPException)
async def http_exception_handler(_request: Request, exc: StarletteHTTPException):
    detail = exc.detail
    if isinstance(detail, dict) and "code" in detail and "message" in detail:
        error = detail
    else:
        error = {"code": "http_error", "message": str(detail)}
    from fastapi.responses import JSONResponse

    return JSONResponse(status_code=exc.status_code, content={"error": error}, headers=exc.headers)


@app.exception_handler(IntegrityError)
async def integrity_exception_handler(_request: Request, exc: IntegrityError):
    logger.info("Database constraint rejected request: %s", exc.orig)
    from fastapi.responses import JSONResponse

    return JSONResponse(
        status_code=409,
        content={"error": {"code": "conflict", "message": "Request conflicts with existing data"}},
    )


@app.exception_handler(Exception)
async def unhandled_exception_handler(_request: Request, exc: Exception):
    from fastapi.responses import JSONResponse

    logger.error(
        "Unhandled API exception",
        exc_info=(type(exc), exc, exc.__traceback__),
    )
    return JSONResponse(
        status_code=500,
        content={
            "error": {
                "code": "internal_error",
                "message": "An unexpected server error occurred",
            }
        },
    )


@app.exception_handler(RequestValidationError)
async def validation_exception_handler(_request: Request, exc: RequestValidationError):
    from fastapi.responses import JSONResponse

    details = [
        {"field": ".".join(str(part) for part in error["loc"]), "message": error["msg"]}
        for error in exc.errors()
    ]
    return JSONResponse(
        status_code=422,
        content={
            "error": {
                "code": "validation_error",
                "message": "Request validation failed",
                "details": details,
            }
        },
    )


@app.get("/health")
def health(db: Session = Depends(get_db)):
    try:
        db.execute(select(1))
    except SQLAlchemyError:
        logger.exception("Readiness check could not reach the database")
        fail(503, "database_unavailable", "Database is unavailable")
    return {"status": "ok"}


@app.post("/api/auth/register", status_code=201)
def register(payload: RegisterRequest, db: Session = Depends(get_db)):
    if payload.role != "customer":
        fail(403, "registration_restricted", "Only customer self-registration is available")
    user = new_user(payload.role, payload.latitude, payload.longitude, payload.capacity)
    db.add(user)
    db.commit()
    return {"id": user.id, "token": issue_token(user)}


@app.post("/api/auth/bootstrap-admin", status_code=201)
def bootstrap_admin(
    x_bootstrap_token: str = Header(alias="X-Bootstrap-Token"),
    db: Session = Depends(get_db),
):
    if not ADMIN_BOOTSTRAP_TOKEN or not hmac.compare_digest(
        x_bootstrap_token, ADMIN_BOOTSTRAP_TOKEN
    ):
        fail(401, "invalid_bootstrap_token", "Admin bootstrap token is invalid")
    if db.scalar(select(User.id).where(User.role == "admin").limit(1)) is not None:
        fail(409, "admin_already_exists", "Admin bootstrap has already been used")
    admin = new_user("admin")
    db.add(admin)
    db.commit()
    return {"id": admin.id, "token": issue_token(admin)}


@app.post("/api/auth/admin-session")
def admin_session(
    x_bootstrap_token: str = Header(alias="X-Bootstrap-Token"),
    db: Session = Depends(get_db),
):
    if not ADMIN_BOOTSTRAP_TOKEN or not hmac.compare_digest(
        x_bootstrap_token, ADMIN_BOOTSTRAP_TOKEN
    ):
        fail(401, "invalid_bootstrap_token", "Admin recovery token is invalid")
    admin = db.scalar(
        select(User).where(User.role == "admin").order_by(User.id).limit(1)
    )
    if admin is None:
        fail(404, "admin_not_initialized", "Create the first admin before requesting a session")
    return {"id": admin.id, "token": issue_token(admin)}


@app.post("/api/admin/users", status_code=201)
def admin_create_user(
    payload: AdminCreateUser,
    _admin: User = Depends(require_roles("admin")),
    db: Session = Depends(get_db),
):
    user = new_user(payload.role, payload.latitude, payload.longitude, payload.capacity)
    db.add(user)
    db.commit()
    return {"id": user.id, "token": issue_token(user)}


@app.post("/api/orders", status_code=201)
def create_order(
    payload: OrderCreate,
    idempotency_key: str = Header(alias="Idempotency-Key", min_length=1, max_length=255),
    customer: User = Depends(require_roles("customer")),
    db: Session = Depends(get_db),
):
    restaurant = db.get(User, payload.restaurant_id)
    if restaurant is None or restaurant.role != "restaurant":
        fail(404, "restaurant_not_found", "Restaurant was not found")
    canonical = json.dumps(payload.model_dump(mode="json"), sort_keys=True, separators=(",", ":"))
    request_hash = hashlib.sha256(canonical.encode()).hexdigest()
    existing = db.scalar(
        select(IdempotencyKey).where(
            IdempotencyKey.customer_id == customer.id,
            IdempotencyKey.key == idempotency_key,
        )
    )
    if existing:
        if existing.request_hash != request_hash:
            fail(409, "idempotency_conflict", "This Idempotency-Key was used for a different request")
        return order_json(db.get(Order, existing.order_id))

    items = [item.model_dump(mode="json") for item in payload.items]
    total = sum((item.unit_price * item.quantity for item in payload.items), Decimal("0.00"))
    if total > Decimal("99999999.99"):
        fail(422, "invalid_total", "Order total exceeds the maximum supported amount")
    order = Order(
        id=str(uuid4()),
        customer_id=customer.id,
        restaurant_id=restaurant.id,
        status="PLACED",
        total=total,
        items=items,
        delivery_latitude=payload.delivery_latitude,
        delivery_longitude=payload.delivery_longitude,
        payment_status="PENDING",
    )
    db.add(order)
    db.flush()
    db.add(
        IdempotencyKey(
            customer_id=customer.id,
            key=idempotency_key,
            request_hash=request_hash,
            order_id=order.id,
        )
    )
    emit_event(db, order, "order_created")
    try:
        db.commit()
    except IntegrityError:
        db.rollback()
        existing = db.scalar(
            select(IdempotencyKey).where(
                IdempotencyKey.customer_id == customer.id,
                IdempotencyKey.key == idempotency_key,
            )
        )
        if existing and existing.request_hash == request_hash:
            return order_json(db.get(Order, existing.order_id))
        fail(409, "idempotency_conflict", "This Idempotency-Key was used for a different request")
    return order_json(order)


@app.post("/api/orders/{order_id}/status")
def update_order_status(
    order_id: str,
    payload: StatusUpdate,
    user: User = Depends(current_user),
    db: Session = Depends(get_db),
):
    order = db.scalar(select(Order).where(Order.id == order_id).with_for_update())
    if order is None:
        fail(404, "order_not_found", "Order was not found")
    target = payload.status
    if target not in VALID_TRANSITIONS.get(order.status, set()):
        fail(409, "invalid_transition", f"Cannot move an order from {order.status} to {target}")
    if target in ("ACCEPTED", "READY") and user.role not in ("restaurant", "admin"):
        fail(403, "forbidden", "Only the restaurant or an admin can accept or ready an order")
    if target in ("PICKED_UP", "DELIVERED"):
        if user.role != "admin" and (user.role != "rider" or order.rider_id != user.id):
            fail(403, "forbidden", "Only the assigned rider or an admin can update this status")
    if target == "CANCELLED":
        if user.role == "customer" and order.customer_id != user.id:
            fail(403, "forbidden", "Customers may cancel only their own orders")
        if user.role not in ("customer", "restaurant", "admin"):
            fail(403, "forbidden", "Role is not allowed to cancel this order")
        if user.role == "restaurant" and order.restaurant_id != user.id:
            fail(403, "forbidden", "Restaurants may cancel only their own orders")
    if target == "ACCEPTED" and order.payment_status != "SUCCEEDED":
        fail(409, "payment_required", "Payment must succeed before the restaurant accepts the order")
    if target == "READY":
        if order.payment_status != "SUCCEEDED":
            fail(409, "payment_required", "Payment must succeed before the order is ready")
        if user.role == "restaurant" and user.id != order.restaurant_id:
            fail(403, "forbidden", "Restaurants may update only their own orders")
    if target == "ACCEPTED" and user.role == "restaurant" and user.id != order.restaurant_id:
        fail(403, "forbidden", "Restaurants may update only their own orders")
    order.status = target
    order.updated_at = utcnow()
    if target == "READY":
        enqueue_dispatch(db, order.id)
    if target == "CANCELLED":
        for offer in db.scalars(
            select(Offer).where(Offer.order_id == order.id, Offer.status == "OFFERED")
        ):
            offer.status = "CANCELLED"
        job = db.get(DispatchJob, order.id)
        if job is not None:
            job.state = "DONE"
    emit_event(db, order, "status_changed")
    db.commit()
    return order_json(order)


@app.post("/api/riders/{rider_id}/location")
def update_location(
    rider_id: str,
    payload: LocationUpdate,
    rider: User = Depends(require_roles("rider")),
    db: Session = Depends(get_db),
):
    if rider_id != rider.id:
        fail(403, "forbidden", "Riders may update only their own location")
    rider.latitude = payload.latitude
    rider.longitude = payload.longitude
    rider.location_cell = geohash_encode(payload.latitude, payload.longitude)
    rider.last_seen_at = utcnow()
    rider.available = True
    active_orders = db.scalars(
        select(Order).where(
            Order.rider_id == rider.id,
            Order.status.in_(("READY", "PICKED_UP")),
        )
    ).all()
    for order in active_orders:
        emit_event(db, order, "rider_location")
    db.commit()
    return {"rider_id": rider.id, "last_seen_at": rider.last_seen_at.isoformat() + "Z"}


@app.get("/api/riders/{rider_id}/offers")
def rider_offers(
    rider_id: str,
    rider: User = Depends(require_roles("rider")),
    db: Session = Depends(get_db),
):
    if rider_id != rider.id:
        fail(403, "forbidden", "Riders may view only their own offers")
    now = utcnow()
    offers = db.scalars(
        select(Offer).where(
            Offer.rider_id == rider.id,
            Offer.status == "OFFERED",
            Offer.expires_at > now,
        )
    ).all()
    if (
        not rider.available
        or rider.last_seen_at is None
        or rider.last_seen_at < now - timedelta(seconds=RIDER_OFFLINE_SECONDS)
    ):
        offers = []
    return {"offers": [{"offer_id": offer.id, "order_id": offer.order_id} for offer in offers]}


@app.post("/api/riders/{rider_id}/offers/{offer_id}/accept")
def accept_offer(
    rider_id: str,
    offer_id: str,
    rider: User = Depends(require_roles("rider")),
    db: Session = Depends(get_db),
):
    if rider_id != rider.id:
        fail(403, "forbidden", "Riders may accept only their own offers")
    offer_reference = db.get(Offer, offer_id)
    if offer_reference is None or offer_reference.rider_id != rider.id:
        fail(404, "offer_not_found", "Offer was not found")
    job = db.scalar(
        select(DispatchJob)
        .where(DispatchJob.order_id == offer_reference.order_id)
        .with_for_update()
    )
    if job is None:
        fail(409, "offer_unavailable", "Dispatch job is no longer available")
    order = db.scalar(
        select(Order).where(Order.id == offer_reference.order_id).with_for_update()
    )
    offer = db.scalar(select(Offer).where(Offer.id == offer_id).with_for_update())
    if offer is None or offer.rider_id != rider.id:
        fail(404, "offer_not_found", "Offer was not found")
    now = utcnow()
    if offer.status != "OFFERED" or offer.expires_at <= now:
        if offer.status == "OFFERED":
            offer.status = "EXPIRED"
            db.commit()
        fail(409, "offer_expired", "Offer has expired or is no longer available")
    if (
        order is None
        or order.id != offer.order_id
        or order.status != "READY"
        or order.rider_id is not None
    ):
        offer.status = "CANCELLED"
        db.commit()
        fail(409, "offer_unavailable", "Order is no longer available")
    locked_rider = db.scalar(
        select(User).where(User.id == rider.id).with_for_update()
    )
    now = utcnow()
    if offer.status != "OFFERED" or offer.expires_at <= now:
        if offer.status == "OFFERED":
            offer.status = "EXPIRED"
            enqueue_dispatch(db, order.id)
            db.commit()
        fail(409, "offer_expired", "Offer has expired or is no longer available")
    if (
        locked_rider is None
        or not locked_rider.available
        or locked_rider.last_seen_at is None
        or locked_rider.last_seen_at < now - timedelta(seconds=RIDER_OFFLINE_SECONDS)
    ):
        if locked_rider is not None:
            locked_rider.available = False
        offer.status = "CANCELLED"
        enqueue_dispatch(db, order.id)
        db.commit()
        fail(409, "rider_offline", "Rider must send a location ping before accepting an offer")
    if locked_rider is None or _capacity_in_use(db, rider.id, now) > locked_rider.capacity:
        offer.status = "CANCELLED"
        enqueue_dispatch(db, order.id)
        db.commit()
        fail(409, "capacity_full", "Rider capacity is full")
    offer.status = "ACCEPTED"
    order.rider_id = rider.id
    job.state = "DONE"
    emit_event(db, order, "rider_assigned")
    db.commit()
    return {"order_id": order.id, "status": order.status, "rider_id": rider.id}
@app.get("/api/orders/{order_id}")
def get_order(
    order_id: str,
    user: User = Depends(current_user),
    db: Session = Depends(get_db),
):
    order = db.get(Order, order_id)
    if order is None:
        fail(404, "order_not_found", "Order was not found")
    if user.role not in ("admin",) and user.id not in (
        order.customer_id,
        order.restaurant_id,
        order.rider_id,
    ):
        fail(403, "forbidden", "User may not view this order")
    return order_json(order)


@app.get("/api/orders/{order_id}/track")
async def track_order(
    order_id: str,
    request: Request,
    last_event_id: str | None = Header(default=None, alias="Last-Event-ID"),
    user: User = Depends(current_user),
    db: Session = Depends(get_db),
):
    order = db.get(Order, order_id)
    if order is None:
        fail(404, "order_not_found", "Order was not found")
    if user.role not in ("admin",) and user.id not in (
        order.customer_id,
        order.restaurant_id,
        order.rider_id,
    ):
        fail(403, "forbidden", "User may not track this order")
    try:
        cursor = max(0, int(last_event_id or 0))
    except ValueError:
        fail(400, "invalid_event_id", "Last-Event-ID must be an integer")
    db.close()

    async def stream():
        nonlocal cursor
        while not await request.is_disconnected():
            with SessionLocal() as stream_db:
                events = stream_db.scalars(
                    select(TrackingEvent)
                    .where(TrackingEvent.order_id == order_id, TrackingEvent.id > cursor)
                    .order_by(TrackingEvent.id)
                    .limit(100)
                ).all()
                for event in events:
                    cursor = event.id
                    body = json.dumps({"type": event.event_type, **event.data}, separators=(",", ":"))
                    yield f"id: {event.id}\nevent: {event.event_type}\ndata: {body}\n\n"
                if not events:
                    yield ": keep-alive\n\n"
            await asyncio.sleep(1)

    return StreamingResponse(
        stream(),
        media_type="text/event-stream",
        headers={"Cache-Control": "no-cache, no-transform", "X-Accel-Buffering": "no"},
    )


@app.post("/api/payments/webhook")
async def payment_webhook(
    request: Request,
    x_signature: str = Header(alias="X-Signature"),
    db: Session = Depends(get_db),
):
    raw_body = await request.body()
    try:
        timestamp_part, signature_part = x_signature.split(",")
        timestamp = int(timestamp_part.removeprefix("t="))
        signature = signature_part.removeprefix("v1=")
    except (ValueError, TypeError):
        fail(401, "invalid_signature", "Webhook signature is malformed")
    if abs(int(time.time()) - timestamp) > 300:
        fail(401, "stale_signature", "Webhook signature timestamp is outside the allowed window")
    signed = str(timestamp).encode() + b"." + raw_body
    expected = hmac.new(WEBHOOK_SECRET.encode(), signed, hashlib.sha256).hexdigest()
    if not hmac.compare_digest(expected, signature):
        fail(401, "invalid_signature", "Webhook signature is invalid")
    try:
        payload = json.loads(raw_body)
        event_id = payload["id"]
        event_type = payload["type"]
        order_id = payload["data"]["order_id"]
        amount = Decimal(str(payload["data"]["amount"]))
    except (ValueError, KeyError, TypeError, json.JSONDecodeError, ArithmeticError):
        fail(422, "invalid_webhook", "Webhook body is missing required payment fields")
    if (
        not isinstance(event_id, str)
        or not event_id
        or not isinstance(order_id, str)
        or not order_id
        or not amount.is_finite()
        or amount < 0
    ):
        fail(422, "invalid_webhook", "Webhook event ID, order ID, or amount is invalid")
    if event_type != "payment.succeeded":
        fail(422, "unsupported_event", "Only payment.succeeded events are supported")
    body_hash = hashlib.sha256(raw_body).hexdigest()
    order = db.scalar(select(Order).where(Order.id == order_id).with_for_update())
    if order is None:
        fail(404, "order_not_found", "Order was not found")
    prior = db.get(WebhookEvent, event_id)
    if prior:
        if prior.body_hash != body_hash:
            fail(409, "event_id_conflict", "Webhook event ID was already used with a different body")
        return {"received": True, "duplicate": True}
    if amount != order.total:
        fail(400, "amount_mismatch", "Payment amount does not match the order total")
    if order.status == "CANCELLED":
        fail(409, "order_cancelled", "Payment cannot be applied to a cancelled order")
    db.add(WebhookEvent(id=event_id, body_hash=body_hash))
    order.payment_status = "SUCCEEDED"
    emit_event(db, order, "payment_succeeded")
    db.commit()
    return {"received": True, "duplicate": False}


@app.post("/api/support/ask")
def support_ask(
    payload: SupportAsk,
    user: User = Depends(require_roles("customer")),
    db: Session = Depends(get_db),
):
    order = db.get(Order, payload.order_id)
    if order is None or order.customer_id != user.id:
        fail(404, "order_not_found", "Order was not found")
    factual_data = run_tool("lookup_order", {"order_id": order.id}, db)
    question = payload.question.casefold()
    if "where" in question or "track" in question or "location" in question:
        if factual_data["status"] in ("DELIVERED", "CANCELLED"):
            answer = f"Your order is {factual_data['status'].lower()}."
        elif "rider_latitude" in factual_data:
            distance = distance_km(
                factual_data["rider_latitude"],
                factual_data["rider_longitude"],
                factual_data["delivery_latitude"],
                factual_data["delivery_longitude"],
            )
            answer = (
                f"Your order is {factual_data['status'].lower()}. "
                f"The rider is {distance:.1f} km from your delivery address; "
                f"estimated travel time is {eta_minutes(distance)} minutes."
            )
        elif factual_data.get("rider_assigned"):
            answer = f"Your order is {factual_data['status'].lower()}; the rider's latest location is temporarily unavailable."
        else:
            answer = f"Your order is {factual_data['status'].lower()}; a rider has not been assigned yet."
    elif "late" in question or "delay" in question or "why" in question:
        reason = run_tool("classify_delay", {"order": factual_data}, db)
        answer = f"Delay assessment: {reason['reason'].replace('_', ' ')}. {reason['basis']}"
    else:
        answer = f"Your order is {factual_data['status'].lower()}."
    return {"order_id": order.id, "answer": answer, "source": "order_data"}


@app.get("/api/ops/orders/{order_id}/delay")
def ops_delay(
    order_id: str,
    _admin: User = Depends(require_roles("admin")),
    db: Session = Depends(get_db),
):
    factual_data = run_tool("lookup_order", {"order_id": order_id}, db)
    if not factual_data["found"]:
        fail(404, "order_not_found", "Order was not found")
    return run_tool("classify_delay", {"order": factual_data}, db)


@app.get("/api/ops/dashboard")
def ops_dashboard(
    limit: int = Query(default=100, ge=1, le=200),
    _admin: User = Depends(require_roles("admin")),
    db: Session = Depends(get_db),
):
    now = utcnow()
    fresh_after = now - timedelta(seconds=RIDER_OFFLINE_SECONDS)
    active_statuses = ("PLACED", "ACCEPTED", "READY", "PICKED_UP")
    active_delivery_statuses = ("READY", "PICKED_UP")

    active_orders = db.scalar(
        select(func.count()).select_from(Order).where(Order.status.in_(active_statuses))
    ) or 0
    unassigned_ready = db.scalar(
        select(func.count())
        .select_from(Order)
        .where(Order.status == "READY", Order.rider_id.is_(None))
    ) or 0
    in_transit = db.scalar(
        select(func.count())
        .select_from(Order)
        .where(Order.status == "PICKED_UP")
    ) or 0
    total_riders = db.scalar(
        select(func.count()).select_from(User).where(User.role == "rider")
    ) or 0
    online_riders = db.scalar(
        select(func.count())
        .select_from(User)
        .where(
            User.role == "rider",
            User.available.is_(True),
            User.last_seen_at >= fresh_after,
        )
    ) or 0

    recent_orders = db.scalars(
        select(Order).order_by(Order.created_at.desc(), Order.id).limit(limit)
    ).all()
    recent_riders = db.scalars(
        select(User)
        .where(User.role == "rider")
        .order_by(User.last_seen_at.desc().nullslast(), User.id)
        .limit(limit)
    ).all()
    rider_loads = dict(
        db.execute(
            select(Order.rider_id, func.count(Order.id))
            .where(
                Order.rider_id.is_not(None),
                Order.status.in_(active_delivery_statuses),
            )
            .group_by(Order.rider_id)
        ).all()
    )

    return {
        "generated_at": now.isoformat() + "Z",
        "summary": {
            "active_orders": active_orders,
            "unassigned_ready": unassigned_ready,
            "in_transit": in_transit,
            "online_riders": online_riders,
            "total_riders": total_riders,
        },
        "orders": [
            {
                "id": order.id,
                "status": order.status,
                "total": float(order.total),
                "payment_status": order.payment_status,
                "customer_id": order.customer_id,
                "restaurant_id": order.restaurant_id,
                "rider_id": order.rider_id,
                "items": order.items,
                "delivery_latitude": float(order.delivery_latitude),
                "delivery_longitude": float(order.delivery_longitude),
                "created_at": order.created_at.isoformat() + "Z",
                "updated_at": order.updated_at.isoformat() + "Z",
            }
            for order in recent_orders
        ],
        "riders": [
            {
                "id": rider.id,
                "latitude": float(rider.latitude) if rider.latitude is not None else None,
                "longitude": float(rider.longitude) if rider.longitude is not None else None,
                "capacity": rider.capacity,
                "active_orders": rider_loads.get(rider.id, 0),
                "available": rider.available,
                "online": (
                    rider.available
                    and rider.last_seen_at is not None
                    and rider.last_seen_at >= fresh_after
                ),
                "last_seen_at": (
                    rider.last_seen_at.isoformat() + "Z"
                    if rider.last_seen_at is not None
                    else None
                ),
            }
            for rider in recent_riders
        ],
    }


@app.post("/api/eval/actors")
def eval_actors(payload: EvalActorsRequest, db: Session = Depends(get_db)):
    if not ENABLE_EVAL_ACTORS:
        fail(404, "not_found", "Endpoint is disabled")
    try:
        near_lat = float(payload.near["lat"])
        near_lng = float(payload.near["lng"])
    except (KeyError, TypeError, ValueError):
        fail(422, "invalid_location", "near must include numeric lat and lng")
    if not -90 <= near_lat <= 90 or not -180 <= near_lng <= 180:
        fail(422, "invalid_location", "near coordinates are outside valid ranges")

    results = {"riders": [], "restaurants": [], "customers": []}
    created = []
    for index in range(payload.riders):
        user = new_user("rider", near_lat + index * 0.00001, near_lng, payload.rider_capacity)
        created.append(("riders", user))
    for _ in range(payload.restaurants):
        created.append(("restaurants", new_user("restaurant", near_lat, near_lng)))
    for _ in range(payload.customers):
        created.append(("customers", new_user("customer", near_lat, near_lng)))
    for group, user in created:
        db.add(user)
        db.flush()
        item = {"id": user.id, "token": issue_token(user)}
        if group == "riders":
            item["capacity"] = user.capacity
        results[group].append(item)
    db.commit()
    return results
