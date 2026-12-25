from uuid import uuid4

from fastapi.testclient import TestClient

import app.main as main_module
from app.auth import new_user
from app.db import SessionLocal
from app.main import app


def test_ops_dashboard_is_admin_only_and_returns_real_records(monkeypatch):
    with TestClient(app) as client:
        actors_response = client.post(
            "/api/eval/actors",
            json={
                "riders": 1,
                "restaurants": 1,
                "customers": 1,
                "near": {"lat": 23.0, "lng": 72.5},
                "rider_capacity": 2,
            },
        )
        assert actors_response.status_code == 200
        actors = actors_response.json()
        customer = actors["customers"][0]
        restaurant = actors["restaurants"][0]
        rider = actors["riders"][0]
        order_response = client.post(
            "/api/orders",
            headers={
                "Authorization": f"Bearer {customer['token']}",
                "Idempotency-Key": f"ops-dashboard-{uuid4()}",
            },
            json={
                "restaurant_id": restaurant["id"],
                "items": [{"name": "Fresh tomato meal", "quantity": 2, "unit_price": "8.50"}],
                "delivery_address": {"lat": 23.001, "lng": 72.502},
            },
        )
        assert order_response.status_code == 201
        order = order_response.json()

        assert client.get("/api/ops/dashboard").status_code == 401
        assert client.get(
            "/api/ops/dashboard",
            headers={"Authorization": f"Bearer {customer['token']}"},
        ).status_code == 403

        with SessionLocal() as db:
            admin = new_user("admin")
            db.add(admin)
            db.commit()
        recovery_key = "dashboard-test-recovery-key"
        monkeypatch.setattr(main_module, "ADMIN_BOOTSTRAP_TOKEN", recovery_key)
        invalid_session = client.post(
            "/api/auth/admin-session",
            headers={"X-Bootstrap-Token": "invalid"},
        )
        assert invalid_session.status_code == 401
        session_response = client.post(
            "/api/auth/admin-session",
            headers={"X-Bootstrap-Token": recovery_key},
        )
        assert session_response.status_code == 200
        admin_token = session_response.json()["token"]

        dashboard_response = client.get(
            "/api/ops/dashboard?limit=200",
            headers={"Authorization": f"Bearer {admin_token}"},
        )
        assert dashboard_response.status_code == 200
        dashboard = dashboard_response.json()
        assert dashboard["summary"]["active_orders"] >= 1
        assert dashboard["summary"]["online_riders"] >= 1
        assert dashboard["generated_at"]
        assert any(
            row["id"] == order["id"]
            and row["status"] == "PLACED"
            and row["total"] == 17
            and row["delivery_latitude"] == 23.001
            for row in dashboard["orders"]
        )
        assert any(
            row["id"] == rider["id"]
            and row["online"]
            and row["latitude"] == 23.0
            and row["capacity"] == 2
            for row in dashboard["riders"]
        )

        limited = client.get(
            "/api/ops/dashboard?limit=1",
            headers={"Authorization": f"Bearer {admin_token}"},
        )
        assert limited.status_code == 200
        assert len(limited.json()["orders"]) <= 1
        assert len(limited.json()["riders"]) <= 1
