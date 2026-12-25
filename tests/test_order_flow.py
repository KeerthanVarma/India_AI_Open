import hashlib
import hmac
import json
import time
from datetime import timedelta
from decimal import Decimal
from uuid import uuid4

from fastapi.testclient import TestClient
from sqlalchemy import select

from app.dispatch import _dispatch_one
from app.main import app
from app.db import SessionLocal
from app.models import DispatchJob, Offer, Order, User, utcnow


def test_payment_gated_idempotent_order_dispatch_and_acceptance():
    with TestClient(app) as client:
        actors = client.post(
            "/api/eval/actors",
            json={
                "riders": 2,
                "restaurants": 1,
                "customers": 1,
                "near": {"lat": 23.0, "lng": 72.5},
                "rider_capacity": 2,
            },
        ).json()
        customer = actors["customers"][0]
        restaurant = actors["restaurants"][0]
        customer_headers = {"Authorization": f"Bearer {customer['token']}"}
        restaurant_headers = {"Authorization": f"Bearer {restaurant['token']}"}
        body = {
            "restaurant_id": restaurant["id"],
            "items": [{"name": "Meal", "quantity": 2, "unit_price": "125.00"}],
            "delivery_address": {"lat": 23.0005, "lng": 72.5},
        }

        created = client.post(
            "/api/orders",
            headers={**customer_headers, "Idempotency-Key": "order-once"},
            json=body,
        )
        assert created.status_code == 201
        order = created.json()
        assert order["status"] == "PLACED"
        assert order["total"] == 250

        repeated = client.post(
            "/api/orders",
            headers={**customer_headers, "Idempotency-Key": "order-once"},
            json=body,
        )
        assert repeated.json()["id"] == order["id"]
        changed_request = {**body, "items": [{"name": "Other", "quantity": 1, "unit_price": "1.00"}]}
        conflict = client.post(
            "/api/orders",
            headers={**customer_headers, "Idempotency-Key": "order-once"},
            json=changed_request,
        )
        assert conflict.status_code == 409

        premature = client.post(
            f"/api/orders/{order['id']}/status",
            headers=restaurant_headers,
            json={"status": "ACCEPTED"},
        )
        assert premature.status_code == 409
        assert premature.json()["error"]["code"] == "payment_required"

        event = {
            "id": "evt_test_1",
            "type": "payment.succeeded",
            "data": {"order_id": order["id"], "amount": "250.00"},
        }
        raw_body = json.dumps(event, separators=(",", ":")).encode()
        timestamp = str(int(time.time()))
        signature = hmac.new(
            b"whsec_aiopen_r2_test",
            timestamp.encode() + b"." + raw_body,
            hashlib.sha256,
        ).hexdigest()
        webhook_headers = {"X-Signature": f"t={timestamp},v1={signature}"}
        assert client.post("/api/payments/webhook", content=raw_body, headers=webhook_headers).status_code == 200
        assert client.post("/api/payments/webhook", content=raw_body, headers=webhook_headers).json()["duplicate"]
        forged_headers = {"X-Signature": f"t={timestamp},v1={'0' * 64}"}
        assert client.post(
            "/api/payments/webhook", content=raw_body, headers=forged_headers
        ).status_code == 401

        assert client.post(
            f"/api/orders/{order['id']}/status",
            headers=restaurant_headers,
            json={"status": "ACCEPTED"},
        ).status_code == 200
        assert client.post(
            f"/api/orders/{order['id']}/status",
            headers=restaurant_headers,
            json={"status": "READY"},
        ).status_code == 200

        offer_rider = None
        offers = []
        deadline = time.time() + 4
        while time.time() < deadline and not offers:
            for candidate in actors["riders"]:
                response = client.get(
                    f"/api/riders/{candidate['id']}/offers",
                    headers={"Authorization": f"Bearer {candidate['token']}"},
                )
                offers = response.json()["offers"]
                if offers:
                    offer_rider = candidate
                    break
            if not offers:
                time.sleep(0.1)
        assert len(offers) == 1
        accepted = client.post(
            f"/api/riders/{offer_rider['id']}/offers/{offers[0]['offer_id']}/accept",
            headers={"Authorization": f"Bearer {offer_rider['token']}"},
        )
        assert accepted.status_code == 200
        assert accepted.json()["rider_id"] == offer_rider["id"]
        assert client.post(
            f"/api/riders/{offer_rider['id']}/offers/{offers[0]['offer_id']}/accept",
            headers={"Authorization": f"Bearer {offer_rider['token']}"},
        ).status_code == 409
        assert client.get(
            f"/api/orders/{order['id']}", headers=customer_headers
        ).json()["rider_id"] == offer_rider["id"]
        for candidate in actors["riders"]:
            available_offers = client.get(
                f"/api/riders/{candidate['id']}/offers",
                headers={"Authorization": f"Bearer {candidate['token']}"},
            ).json()["offers"]
            assert all(item["order_id"] != order["id"] for item in available_offers)


def test_validation_errors_use_the_shared_error_shape():
    with TestClient(app) as client:
        assert client.get("/health").json() == {"status": "ok"}
        response = client.post("/api/eval/actors", json={"riders": -1})
        assert response.status_code == 422
        assert response.json()["error"]["code"] == "validation_error"


def test_dispatch_skips_stale_riders_until_they_ping_again():
    with TestClient(app) as client:
        actors = client.post(
            "/api/eval/actors",
            json={
                "riders": 2,
                "restaurants": 1,
                "customers": 1,
                "near": {"lat": 23.0, "lng": 72.5},
                "rider_capacity": 1,
            },
        ).json()
        stale_rider = actors["riders"][0]
        restaurant = actors["restaurants"][0]
        customer = actors["customers"][0]
        order_id = str(uuid4())

        with SessionLocal() as db:
            for rider in db.scalars(select(User).where(User.role == "rider")):
                rider.available = False
            stale_record = db.get(User, stale_rider["id"])
            assert stale_record is not None
            stale_record.available = True
            stale_record.last_seen_at = utcnow() - timedelta(seconds=61)
            for job in db.scalars(select(DispatchJob)):
                job.state = "DONE"
            order = Order(
                id=order_id,
                customer_id=customer["id"],
                restaurant_id=restaurant["id"],
                status="READY",
                total=Decimal("10.00"),
                items=[],
                delivery_latitude=23.0,
                delivery_longitude=72.5,
                payment_status="SUCCEEDED",
            )
            db.add(order)
            db.flush()
            db.add(DispatchJob(order_id=order_id, available_at=utcnow(), state="QUEUED"))
            db.commit()
            _dispatch_one(db)
            offer = db.scalar(
                select(Offer).where(
                    Offer.order_id == order_id,
                    Offer.status == "OFFERED",
                    Offer.expires_at > utcnow(),
                )
            )
            assert offer is None

        location_response = client.post(
            f"/api/riders/{stale_rider['id']}/location",
            headers={"Authorization": f"Bearer {stale_rider['token']}"},
            json={"latitude": 23.0, "longitude": 72.5},
        )
        assert location_response.status_code == 200

        with SessionLocal() as db:
            job = db.get(DispatchJob, order_id)
            assert job is not None
            job.available_at = utcnow()
            job.state = "QUEUED"
            db.commit()
            _dispatch_one(db)
            offer = db.scalar(
                select(Offer).where(
                    Offer.order_id == order_id,
                    Offer.status == "OFFERED",
                    Offer.expires_at > utcnow(),
                )
            )
            assert offer is not None
            assert offer.rider_id == stale_rider["id"]


def test_offline_rider_cannot_accept_a_live_offer():
    with TestClient(app) as client:
        actors = client.post(
            "/api/eval/actors",
            json={
                "riders": 1,
                "restaurants": 1,
                "customers": 1,
                "near": {"lat": 23.0, "lng": 72.5},
                "rider_capacity": 1,
            },
        ).json()
        rider = actors["riders"][0]
        customer = actors["customers"][0]
        restaurant = actors["restaurants"][0]
        order_id = str(uuid4())
        offer_id = str(uuid4())
        now = utcnow()

        with SessionLocal() as db:
            rider_record = db.get(User, rider["id"])
            assert rider_record is not None
            rider_record.last_seen_at = now - timedelta(seconds=61)
            order = Order(
                id=order_id,
                customer_id=customer["id"],
                restaurant_id=restaurant["id"],
                status="READY",
                total=Decimal("10.00"),
                items=[],
                delivery_latitude=23.0,
                delivery_longitude=72.5,
                payment_status="SUCCEEDED",
            )
            db.add(order)
            db.flush()
            db.add(
                DispatchJob(
                    order_id=order_id,
                    available_at=now + timedelta(seconds=30),
                    state="QUEUED",
                )
            )
            db.add(
                Offer(
                    id=offer_id,
                    order_id=order_id,
                    rider_id=rider["id"],
                    status="OFFERED",
                    offered_at=now,
                    expires_at=now + timedelta(seconds=30),
                )
            )
            db.commit()

        headers = {"Authorization": f"Bearer {rider['token']}"}
        assert client.get(
            f"/api/riders/{rider['id']}/offers", headers=headers
        ).json() == {"offers": []}
        response = client.post(
            f"/api/riders/{rider['id']}/offers/{offer_id}/accept",
            headers=headers,
        )
        assert response.status_code == 409
        assert response.json()["error"]["code"] == "rider_offline"

        with SessionLocal() as db:
            assert db.get(Offer, offer_id).status == "CANCELLED"
            assert db.get(Order, order_id).rider_id is None
            assert db.get(User, rider["id"]).available is False


def test_dispatch_cancels_an_offer_when_its_rider_goes_offline():
    with TestClient(app) as client:
        actors = client.post(
            "/api/eval/actors",
            json={
                "riders": 2,
                "restaurants": 1,
                "customers": 1,
                "near": {"lat": 23.0, "lng": 72.5},
                "rider_capacity": 1,
            },
        ).json()
        stale_rider, next_rider = actors["riders"]
        customer = actors["customers"][0]
        restaurant = actors["restaurants"][0]
        order_id = str(uuid4())
        offer_id = str(uuid4())
        now = utcnow()

        with SessionLocal() as db:
            for existing_rider in db.scalars(select(User).where(User.role == "rider")):
                existing_rider.available = False
            for actor in actors["riders"]:
                rider_record = db.get(User, actor["id"])
                assert rider_record is not None
                rider_record.available = actor["id"] == stale_rider["id"]
            stale_record = db.get(User, stale_rider["id"])
            assert stale_record is not None
            stale_record.last_seen_at = now - timedelta(seconds=61)
            db.add(
                Order(
                    id=order_id,
                    customer_id=customer["id"],
                    restaurant_id=restaurant["id"],
                    status="READY",
                    total=Decimal("10.00"),
                    items=[],
                    delivery_latitude=23.0,
                    delivery_longitude=72.5,
                    payment_status="SUCCEEDED",
                )
            )
            db.flush()
            db.add(
                DispatchJob(order_id=order_id, available_at=now, state="QUEUED")
            )
            db.add(
                Offer(
                    id=offer_id,
                    order_id=order_id,
                    rider_id=stale_rider["id"],
                    status="OFFERED",
                    offered_at=now - timedelta(seconds=5),
                    expires_at=now + timedelta(seconds=25),
                )
            )
            db.commit()
            _dispatch_one(db)

        with SessionLocal() as db:
            assert db.get(Offer, offer_id).status == "CANCELLED"
            replacement = db.scalar(
                select(Offer).where(
                    Offer.order_id == order_id,
                    Offer.status == "OFFERED",
                )
            )
            assert replacement is not None
            assert replacement.rider_id == next_rider["id"]


def test_expired_offer_is_rejected_and_reoffered_to_another_rider():
    with TestClient(app) as client:
        actors = client.post(
            "/api/eval/actors",
            json={
                "riders": 2,
                "restaurants": 1,
                "customers": 1,
                "near": {"lat": 23.0, "lng": 72.5},
                "rider_capacity": 2,
            },
        ).json()
        rider_ids = [rider["id"] for rider in actors["riders"]]
        with SessionLocal() as db:
            existing_riders = db.scalars(
                select(User).where(
                    User.role == "rider",
                    User.id.not_in(rider_ids),
                )
            ).all()
            for rider in existing_riders:
                rider.available = False
            db.commit()
        customer = actors["customers"][0]
        restaurant = actors["restaurants"][0]
        order_response = client.post(
            "/api/orders",
            headers={
                "Authorization": f"Bearer {customer['token']}",
                "Idempotency-Key": "timeout-order",
            },
            json={
                "restaurant_id": restaurant["id"],
                "items": [{"name": "Meal", "quantity": 1, "unit_price": "10.00"}],
                "delivery_address": {"lat": 23.0005, "lng": 72.5},
            },
        )
        order = order_response.json()
        event = {
            "id": "evt_timeout_order",
            "type": "payment.succeeded",
            "data": {"order_id": order["id"], "amount": "10.00"},
        }
        raw_body = json.dumps(event, separators=(",", ":")).encode()
        timestamp = str(int(time.time()))
        signature = hmac.new(
            b"whsec_aiopen_r2_test",
            timestamp.encode() + b"." + raw_body,
            hashlib.sha256,
        ).hexdigest()
        assert client.post(
            "/api/payments/webhook",
            content=raw_body,
            headers={"X-Signature": f"t={timestamp},v1={signature}"},
        ).status_code == 200
        restaurant_headers = {"Authorization": f"Bearer {restaurant['token']}"}
        for status in ("ACCEPTED", "READY"):
            assert client.post(
                f"/api/orders/{order['id']}/status",
                headers=restaurant_headers,
                json={"status": status},
            ).status_code == 200

        first_offer = None
        deadline = time.time() + 4
        while time.time() < deadline and first_offer is None:
            with SessionLocal() as db:
                _dispatch_one(db)
            with SessionLocal() as db:
                first_offer = db.scalar(
                    select(Offer).where(
                        Offer.order_id == order["id"],
                        Offer.status == "OFFERED",
                        Offer.expires_at > utcnow(),
                    )
                )
            time.sleep(0.05)
        assert first_offer is not None
        first_rider = next(
            candidate
            for candidate in actors["riders"]
            if candidate["id"] == first_offer.rider_id
        )

        with SessionLocal() as db:
            offer = db.get(Offer, first_offer.id)
            offer.expires_at = utcnow()
            job = db.get(DispatchJob, order["id"])
            job.available_at = utcnow()
            db.commit()

        late = client.post(
            f"/api/riders/{first_rider['id']}/offers/{first_offer.id}/accept",
            headers={"Authorization": f"Bearer {first_rider['token']}"},
        )
        assert late.status_code == 409
        assert late.json()["error"]["code"] == "offer_expired"

        next_offer = None
        deadline = time.time() + 4
        while time.time() < deadline and next_offer is None:
            with SessionLocal() as db:
                _dispatch_one(db)
            with SessionLocal() as db:
                next_offer = db.scalar(
                    select(Offer).where(
                        Offer.order_id == order["id"],
                        Offer.status == "OFFERED",
                        Offer.expires_at > utcnow(),
                    )
                )
            time.sleep(0.05)
        assert next_offer is not None
        assert next_offer.order_id == order["id"]
        assert next_offer.rider_id != first_rider["id"]
