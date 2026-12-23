from datetime import timedelta
from uuid import uuid4

from fastapi.testclient import TestClient

from app.auth import issue_token
from app.db import SessionLocal
from app.main import app
from app.models import Order, User, utcnow


def test_customer_support_and_ops_delay_are_grounded_in_order_data():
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
        customer = actors["customers"][0]
        restaurant = actors["restaurants"][0]
        created = client.post(
            "/api/orders",
            headers={
                "Authorization": f"Bearer {customer['token']}",
                "Idempotency-Key": "support-grounded-order",
            },
            json={
                "restaurant_id": restaurant["id"],
                "items": [{"name": "Meal", "quantity": 1, "unit_price": "10.00"}],
                "delivery_address": {"lat": 23.0005, "lng": 72.5},
            },
        )
        assert created.status_code == 201
        order = created.json()

        with SessionLocal() as db:
            db_order = db.get(Order, order["id"])
            assert db_order is not None
            db_order.created_at = utcnow() - timedelta(minutes=31)
            admin = User(id=str(uuid4()), role="admin")
            db.add(admin)
            db.commit()
            admin_token = issue_token(admin)

        customer_headers = {"Authorization": f"Bearer {customer['token']}"}
        where = client.post(
            "/api/support/ask",
            headers=customer_headers,
            json={"order_id": order["id"], "question": "Where is my order?"},
        )
        assert where.status_code == 200
        assert "placed" in where.json()["answer"]
        assert "a rider has not been assigned" in where.json()["answer"]
        assert where.json()["source"] == "order_data"

        why = client.post(
            "/api/support/ask",
            headers=customer_headers,
            json={"order_id": order["id"], "question": "Why is it late?"},
        )
        assert why.status_code == 200
        assert "restaurant preparation delay" in why.json()["answer"]
        assert "more than 30 minutes" in why.json()["answer"]

        ops = client.get(
            f"/api/ops/orders/{order['id']}/delay",
            headers={"Authorization": f"Bearer {admin_token}"},
        )
        assert ops.status_code == 200
        assert ops.json() == {
            "reason": "restaurant_preparation_delay",
            "basis": "Order is not READY more than 30 minutes after creation.",
        }
