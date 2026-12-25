from concurrent.futures import ThreadPoolExecutor
from datetime import timedelta
import hashlib
import hmac
import json
import time

import pytest
from fastapi.testclient import TestClient
from sqlalchemy import select

from app.db import SessionLocal, engine
from app.dispatch import _dispatch_one
from app.main import app
from app.models import DispatchJob, Offer, Order, utcnow


pytestmark = pytest.mark.skipif(
    engine.dialect.name != "postgresql",
    reason="PostgreSQL row locks are required to test concurrent dispatch safely",
)


def _sign_event(event):
    body = json.dumps(event, separators=(",", ":")).encode()
    timestamp = str(int(time.time()))
    signature = hmac.new(
        b"whsec_aiopen_r2_test",
        timestamp.encode() + b"." + body,
        hashlib.sha256,
    ).hexdigest()
    return body, {"X-Signature": f"t={timestamp},v1={signature}"}


def test_parallel_accepts_respect_rider_capacity():
    with TestClient(app) as client:
        actors = client.post(
            "/api/eval/actors",
            json={
                "riders": 1,
                "restaurants": 1,
                "customers": 2,
                "near": {"lat": 23.0, "lng": 72.5},
                "rider_capacity": 2,
            },
        ).json()
        rider = actors["riders"][0]
        restaurant = actors["restaurants"][0]
        ready_orders = []
        for index, customer in enumerate(actors["customers"]):
            headers = {
                "Authorization": f"Bearer {customer['token']}",
                "Idempotency-Key": f"parallel-order-{index}",
            }
            response = client.post(
                "/api/orders",
                headers=headers,
                json={
                    "restaurant_id": restaurant["id"],
                    "items": [{"name": "Meal", "quantity": 1, "unit_price": "10.00"}],
                    "delivery_address": {"lat": 23.0005, "lng": 72.5},
                },
            )
            order = response.json()
            event = {
                "id": f"evt_parallel_{index}",
                "type": "payment.succeeded",
                "data": {"order_id": order["id"], "amount": "10.00"},
            }
            body, signature_headers = _sign_event(event)
            assert client.post(
                "/api/payments/webhook", content=body, headers=signature_headers
            ).status_code == 200
            restaurant_headers = {"Authorization": f"Bearer {restaurant['token']}"}
            for status in ("ACCEPTED", "READY"):
                assert client.post(
                    f"/api/orders/{order['id']}/status",
                    headers=restaurant_headers,
                    json={"status": status},
                ).status_code == 200
            ready_orders.append(order["id"])

        rider_headers = {"Authorization": f"Bearer {rider['token']}"}
        offers = []
        deadline = time.time() + 5
        while time.time() < deadline and len(offers) < 2:
            offers = client.get(
                f"/api/riders/{rider['id']}/offers", headers=rider_headers
            ).json()["offers"]
            if len(offers) < 2:
                time.sleep(0.05)
        assert len(offers) == 2

        def accept(offer):
            with TestClient(app) as concurrent_client:
                return concurrent_client.post(
                    f"/api/riders/{rider['id']}/offers/{offer['offer_id']}/accept",
                    headers=rider_headers,
                )

        with ThreadPoolExecutor(max_workers=2) as executor:
            responses = list(executor.map(accept, offers))
        assert all(response.status_code == 200 for response in responses)

        with SessionLocal() as db:
            assigned = db.query(Order).filter(
                Order.rider_id == rider["id"],
                Order.id.in_(ready_orders),
            ).count()
        assert assigned == rider["capacity"] == 2


def test_parallel_dispatch_workers_create_only_one_live_offer_per_order():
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
        customer = actors["customers"][0]
        restaurant = actors["restaurants"][0]
        order_response = client.post(
            "/api/orders",
            headers={
                "Authorization": f"Bearer {customer['token']}",
                "Idempotency-Key": "parallel-dispatch-order",
            },
            json={
                "restaurant_id": restaurant["id"],
                "items": [{"name": "Meal", "quantity": 1, "unit_price": "10.00"}],
                "delivery_address": {"lat": 23.0005, "lng": 72.5},
            },
        )
        assert order_response.status_code == 201
        order = order_response.json()
        body, signature_headers = _sign_event(
            {
                "id": f"evt_parallel_dispatch_{order['id']}",
                "type": "payment.succeeded",
                "data": {"order_id": order["id"], "amount": "10.00"},
            }
        )
        assert client.post(
            "/api/payments/webhook",
            content=body,
            headers=signature_headers,
        ).status_code == 200
        restaurant_headers = {"Authorization": f"Bearer {restaurant['token']}"}
        for status in ("ACCEPTED", "READY"):
            assert client.post(
                f"/api/orders/{order['id']}/status",
                headers=restaurant_headers,
                json={"status": status},
            ).status_code == 200

        with SessionLocal() as db:
            now = utcnow()
            earlier_jobs = db.scalars(
                select(DispatchJob.available_at).where(
                    DispatchJob.state == "QUEUED",
                    DispatchJob.order_id != order["id"],
                )
            ).all()
            job = db.get(DispatchJob, order["id"])
            assert job is not None
            job.available_at = min(earlier_jobs, default=now) - timedelta(seconds=1)
            db.commit()

        def dispatch_once():
            with SessionLocal() as db:
                return _dispatch_one(db)

        with ThreadPoolExecutor(max_workers=2) as executor:
            futures = [executor.submit(dispatch_once) for _ in range(2)]
            [future.result() for future in futures]

        with SessionLocal() as db:
            offers = db.scalars(
                select(Offer).where(
                    Offer.order_id == order["id"],
                    Offer.status == "OFFERED",
                    Offer.expires_at > utcnow(),
                )
            ).all()
        assert len(offers) == 1
