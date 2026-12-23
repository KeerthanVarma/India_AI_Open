import hashlib
import hmac
import json
import time

from fastapi.testclient import TestClient
from sqlalchemy import select

from app.main import app
from app.db import SessionLocal
from app.models import DispatchJob, Offer, utcnow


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
        response = client.post("/api/eval/actors", json={"riders": -1})
        assert response.status_code == 422
        assert response.json()["error"]["code"] == "validation_error"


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
        first_rider = None
        deadline = time.time() + 4
        while time.time() < deadline and first_offer is None:
            for candidate in actors["riders"]:
                offers = client.get(
                    f"/api/riders/{candidate['id']}/offers",
                    headers={"Authorization": f"Bearer {candidate['token']}"},
                ).json()["offers"]
                if offers:
                    first_offer, first_rider = offers[0], candidate
                    break
            time.sleep(0.05)
        assert first_offer is not None

        with SessionLocal() as db:
            offer = db.get(Offer, first_offer["offer_id"])
            offer.expires_at = utcnow()
            job = db.get(DispatchJob, order["id"])
            job.available_at = utcnow()
            db.commit()

        late = client.post(
            f"/api/riders/{first_rider['id']}/offers/{first_offer['offer_id']}/accept",
            headers={"Authorization": f"Bearer {first_rider['token']}"},
        )
        assert late.status_code == 409
        assert late.json()["error"]["code"] == "offer_expired"

        next_offer = None
        next_rider = None
        deadline = time.time() + 4
        while time.time() < deadline and next_offer is None:
            for candidate in actors["riders"]:
                if candidate["id"] == first_rider["id"]:
                    continue
                offers = client.get(
                    f"/api/riders/{candidate['id']}/offers",
                    headers={"Authorization": f"Bearer {candidate['token']}"},
                ).json()["offers"]
                if offers:
                    next_offer, next_rider = offers[0], candidate
                    break
            time.sleep(0.05)
        if next_offer is None:
            with SessionLocal() as db:
                job = db.get(DispatchJob, order["id"])
                offer_state = [
                    (item.rider_id, item.status, item.expires_at.isoformat())
                    for item in db.scalars(
                        select(Offer).where(Offer.order_id == order["id"])
                    ).all()
                ]
                queue_state = (
                    job.state,
                    job.available_at.isoformat(),
                ) if job else None
            api_offer_state = []
            for candidate in actors["riders"]:
                response = client.get(
                    f"/api/riders/{candidate['id']}/offers",
                    headers={"Authorization": f"Bearer {candidate['token']}"},
                )
                api_offer_state.append((candidate["id"], response.status_code, response.json()))
        else:
            offer_state = []
            queue_state = None
            api_offer_state = []
        assert next_offer is not None, (
            f"queue={queue_state}; offers={offer_state}; api={api_offer_state}; "
            f"riders={[rider['id'] for rider in actors['riders']]}; first={first_rider['id']}"
        )
        assert next_offer["order_id"] == order["id"]
        assert next_rider["id"] != first_rider["id"]
