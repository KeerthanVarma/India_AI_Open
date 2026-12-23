import argparse
import asyncio
import hashlib
import hmac
import json
import math
import time
import uuid

import httpx


WEBHOOK_SECRET = "whsec_aiopen_r2_test"
NEAR = {"lat": 23.0, "lng": 72.5}


def signed_event(order_id: str, amount: str) -> tuple[bytes, dict[str, str]]:
    event = {
        "id": f"evt_sim_{uuid.uuid4()}",
        "type": "payment.succeeded",
        "data": {"order_id": order_id, "amount": amount},
    }
    body = json.dumps(event, separators=(",", ":")).encode()
    timestamp = str(int(time.time()))
    signature = hmac.new(
        WEBHOOK_SECRET.encode(),
        timestamp.encode() + b"." + body,
        hashlib.sha256,
    ).hexdigest()
    return body, {"X-Signature": f"t={timestamp},v1={signature}"}


async def run(base_url: str):
    timeout = httpx.Timeout(30)
    limits = httpx.Limits(max_connections=300, max_keepalive_connections=100)
    async with httpx.AsyncClient(base_url=base_url, timeout=timeout, limits=limits) as client:
        actors_response = await client.post(
            "/api/eval/actors",
            json={
                "riders": 100,
                "restaurants": 1,
                "customers": 200,
                "near": NEAR,
                "rider_capacity": 2,
            },
        )
        actors_response.raise_for_status()
        actors = actors_response.json()
        restaurant = actors["restaurants"][0]

        async def create_ready_order(index: int, customer: dict) -> dict:
            response = await client.post(
                "/api/orders",
                headers={
                    "Authorization": f"Bearer {customer['token']}",
                    "Idempotency-Key": f"sim-{uuid.uuid4()}",
                },
                json={
                    "restaurant_id": restaurant["id"],
                    "items": [{"name": "Simulation meal", "quantity": 1, "unit_price": "12.50"}],
                    "delivery_address": {
                        "lat": NEAR["lat"] + (index % 20) * 0.0005,
                        "lng": NEAR["lng"] + (index // 20) * 0.0005,
                    },
                },
            )
            response.raise_for_status()
            order = response.json()
            body, headers = signed_event(order["id"], "12.50")
            payment = await client.post("/api/payments/webhook", content=body, headers=headers)
            payment.raise_for_status()
            auth = {"Authorization": f"Bearer {restaurant['token']}"}
            for status in ("ACCEPTED", "READY"):
                updated = await client.post(
                    f"/api/orders/{order['id']}/status",
                    headers=auth,
                    json={"status": status},
                )
                updated.raise_for_status()
            return order

        orders = await asyncio.gather(
            *(
                create_ready_order(index, customer)
                for index, customer in enumerate(actors["customers"])
            )
        )
        pending_order_ids = {order["id"] for order in orders}
        deadline = time.monotonic() + 120

        while pending_order_ids and time.monotonic() < deadline:
            async def ping_and_collect(rider: dict, index: int):
                rider_headers = {"Authorization": f"Bearer {rider['token']}"}
                phase = time.monotonic() / 4 + index
                location_response = await client.post(
                    f"/api/riders/{rider['id']}/location",
                    headers=rider_headers,
                    json={
                        "latitude": NEAR["lat"] + math.sin(phase) * 0.001,
                        "longitude": NEAR["lng"] + math.cos(phase) * 0.001,
                    },
                )
                location_response.raise_for_status()
                offer_response = await client.get(
                    f"/api/riders/{rider['id']}/offers",
                    headers=rider_headers,
                )
                offer_response.raise_for_status()
                return rider, rider_headers, offer_response.json()["offers"]

            snapshots = await asyncio.gather(
                *(
                    ping_and_collect(rider, index)
                    for index, rider in enumerate(actors["riders"])
                )
            )
            accept_jobs = []
            for rider, headers, offers in snapshots:
                for offer in offers:
                    if offer["order_id"] not in pending_order_ids:
                        continue
                    accept_jobs.append((rider, headers, offer))

            async def accept_offer(job):
                rider, headers, offer = job
                response = await client.post(
                    f"/api/riders/{rider['id']}/offers/{offer['offer_id']}/accept",
                    headers=headers,
                )
                if response.status_code in (200, 409):
                    return response, rider, offer
                response.raise_for_status()
                return response, rider, offer

            if accept_jobs:
                results = await asyncio.gather(*(accept_offer(job) for job in accept_jobs))
                for response, rider, offer in results:
                    if response.status_code != 200:
                        continue
                    pending_order_ids.discard(offer["order_id"])
                    for status in ("PICKED_UP", "DELIVERED"):
                        updated = await client.post(
                            f"/api/orders/{offer['order_id']}/status",
                            headers={"Authorization": f"Bearer {rider['token']}"},
                            json={"status": status},
                        )
                        updated.raise_for_status()
            if pending_order_ids:
                await asyncio.sleep(0.25)

        completed = len(orders) - len(pending_order_ids)
        print(f"Completed {completed}/200 orders; {len(pending_order_ids)} still pending.")
        if pending_order_ids:
            raise RuntimeError("Simulator timed out before all orders were assigned and delivered")


def main():
    parser = argparse.ArgumentParser(description="Simulate 200 Tomato orders and 100 riders.")
    parser.add_argument("--base-url", default="http://localhost:8000")
    args = parser.parse_args()
    asyncio.run(run(args.base_url.rstrip("/")))


if __name__ == "__main__":
    main()
