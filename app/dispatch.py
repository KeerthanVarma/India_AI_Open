import math
from datetime import datetime, timedelta
from uuid import uuid4

from sqlalchemy import func, select
from sqlalchemy.orm import Session

from app.config import DISPATCH_RADIUS_KM, OFFER_TTL_SECONDS, RIDER_OFFLINE_SECONDS
from app.geo import distance_km, geohash_cover
from app.models import DispatchJob, Offer, Order, TrackingEvent, User, utcnow

ACTIVE_ORDER_STATES = ("READY", "PICKED_UP")


def enqueue_dispatch(db: Session, order_id: str, delay_seconds: int = 0):
    job = db.get(DispatchJob, order_id)
    available_at = utcnow() + timedelta(seconds=delay_seconds)
    if job is None:
        db.add(DispatchJob(order_id=order_id, available_at=available_at, state="QUEUED"))
    else:
        job.available_at = available_at
        job.state = "QUEUED"


def _capacity_in_use(db: Session, rider_id: str, now: datetime) -> int:
    open_offers = db.scalar(
        select(func.count()).select_from(Offer).where(
            Offer.rider_id == rider_id,
            Offer.status == "OFFERED",
            Offer.expires_at > now,
        )
    ) or 0
    active_orders = db.scalar(
        select(func.count()).select_from(Order).where(
            Order.rider_id == rider_id,
            Order.status.in_(ACTIVE_ORDER_STATES),
        )
    ) or 0
    return open_offers + active_orders


def _dispatch_one(db: Session) -> bool:
    now = utcnow()
    job = db.scalar(
        select(DispatchJob)
        .where(
            DispatchJob.state == "QUEUED",
            DispatchJob.available_at <= now,
        )
        .order_by(DispatchJob.available_at)
        .with_for_update(skip_locked=True)
        .limit(1)
    )
    if job is None:
        return False

    order = db.scalar(select(Order).where(Order.id == job.order_id).with_for_update())
    if order is None or order.status != "READY" or order.rider_id is not None:
        job.state = "DONE"
        db.commit()
        return True

    open_offer = db.scalar(
        select(Offer).where(
            Offer.order_id == order.id,
            Offer.status == "OFFERED",
            Offer.expires_at > now,
        )
    )
    if open_offer is not None:
        offered_rider = db.scalar(
            select(User).where(User.id == open_offer.rider_id).with_for_update()
        )
        if (
            offered_rider is not None
            and offered_rider.available
            and offered_rider.last_seen_at is not None
            and offered_rider.last_seen_at >= now - timedelta(seconds=RIDER_OFFLINE_SECONDS)
        ):
            offline_at = offered_rider.last_seen_at + timedelta(seconds=RIDER_OFFLINE_SECONDS)
            job.available_at = min(open_offer.expires_at, offline_at)
            db.commit()
            return True
        if offered_rider is not None:
            offered_rider.available = False
        open_offer.status = "CANCELLED"
        db.flush()
    expired_offers = db.scalars(
        select(Offer).where(
            Offer.order_id == order.id,
            Offer.status == "OFFERED",
            Offer.expires_at <= now,
        )
    ).all()
    for offer in expired_offers:
        offer.status = "EXPIRED"
    if expired_offers:
        db.flush()

    previously_offered = set(
        db.scalars(
            select(Offer.rider_id).where(
                Offer.order_id == order.id,
                Offer.status.in_(("EXPIRED", "DECLINED", "CANCELLED")),
            )
        ).all()
    )
    latitude = float(order.delivery_latitude)
    longitude = float(order.delivery_longitude)
    latitude_delta = DISPATCH_RADIUS_KM / 110.574
    longitude_delta = DISPATCH_RADIUS_KM / max(1, 111.320 * abs(math.cos(math.radians(latitude))))
    min_latitude = max(-90, latitude - latitude_delta)
    max_latitude = min(90, latitude + latitude_delta)
    min_longitude = max(-180, longitude - longitude_delta)
    max_longitude = min(180, longitude + longitude_delta)
    cells = geohash_cover(min_latitude, max_latitude, min_longitude, max_longitude)
    candidates = db.scalars(
        select(User).where(
            User.role == "rider",
            User.available.is_(True),
            User.latitude.is_not(None),
            User.longitude.is_not(None),
            User.location_cell.in_(cells),
            User.last_seen_at >= now - timedelta(seconds=RIDER_OFFLINE_SECONDS),
            User.latitude.between(min_latitude, max_latitude),
            User.longitude.between(min_longitude, max_longitude),
        )
    ).all()
    candidates = sorted(
        (
            (distance_km(latitude, longitude, float(rider.latitude), float(rider.longitude)), rider.id)
            for rider in candidates
        ),
        key=lambda item: (item[0], item[1]),
    )

    for distance, rider_id in candidates:
        if distance > DISPATCH_RADIUS_KM or rider_id in previously_offered:
            continue
        rider = db.scalar(
            select(User)
            .where(User.id == rider_id)
            .with_for_update(skip_locked=True)
        )
        if rider is None or not rider.available:
            continue
        if (
            rider.last_seen_at is None
            or rider.last_seen_at < now - timedelta(seconds=RIDER_OFFLINE_SECONDS)
        ):
            rider.available = False
            continue
        if _capacity_in_use(db, rider.id, now) >= rider.capacity:
            continue
        expires_at = now + timedelta(seconds=OFFER_TTL_SECONDS)
        offer = Offer(
            id=str(uuid4()),
            order_id=order.id,
            rider_id=rider.id,
            status="OFFERED",
            offered_at=now,
            expires_at=expires_at,
        )
        db.add(offer)
        job.state = "QUEUED"
        offline_at = rider.last_seen_at + timedelta(seconds=RIDER_OFFLINE_SECONDS)
        job.available_at = min(expires_at, offline_at)
        db.add(
            TrackingEvent(
                order_id=order.id,
                event_type="offer_created",
                data={"status": order.status},
                created_at=now,
            )
        )
        db.commit()
        return True

    job.available_at = now + timedelta(seconds=5)
    db.commit()
    return True
