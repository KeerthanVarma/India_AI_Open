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
DEFAULT_ORDER_COUNT = 300
DEFAULT_RIDER_COUNT = 100
SIMULATION_DEADLINE_SECONDS = 120
ORDER_CREATION_CONCURRENCY = 10
RIDER_REQUEST_CONCURRENCY = 10
OFFER_ACCEPT_CONCURRENCY = 10
LOCATION_PING_INTERVAL_SECONDS = 5
OFFER_POLL_INTERVAL_SECONDS = 0.5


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


async def run(
    base_url: str,
    order_count: int = DEFAULT_ORDER_COUNT,
    rider_count: int = DEFAULT_RIDER_COUNT,
    deadline_seconds: int = SIMULATION_DEADLINE_SECONDS,
):
    if order_count < 1 or rider_count < 1 or deadline_seconds < 1:
        raise ValueError("orders, riders, and deadline must all be positive")

    started_at = time.monotonic()
    deadline = started_at + deadline_seconds
    timeout = httpx.Timeout(30)
    limits = httpx.Limits(max_connections=300, max_keepalive_connections=100)
    async with httpx.AsyncClient(base_url=base_url, timeout=timeout, limits=limits) as client:
        actors_response = await client.post(
            "/api/eval/actors",
            json={
                "riders": rider_count,
                "restaurants": 1,
                "customers": order_count,
                "near": NEAR,
                "rider_capacity": 2,
            },
        )
        actors_response.raise_for_status()
        actors = actors_response.json()
        if (
            len(actors["riders"]) != rider_count
            or len(actors["customers"]) != order_count
            or len(actors["restaurants"]) != 1
        ):
            raise RuntimeError("Evaluation actor endpoint returned an unexpected actor count")
        restaurant = actors["restaurants"][0]
        order_semaphore = asyncio.Semaphore(ORDER_CREATION_CONCURRENCY)

        async def create_ready_order(index: int, customer: dict) -> dict:
            async with order_semaphore:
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
                    if updated.json()["status"] != status:
                        raise RuntimeError(f"Order {order['id']} did not transition to {status}")
                return order

        orders = await asyncio.gather(
            *(
                create_ready_order(index, customer)
                for index, customer in enumerate(actors["customers"][:order_count])
            )
        )
        pending_order_ids = {order["id"] for order in orders}
        last_location_ping = {}
        rider_request_semaphore = asyncio.Semaphore(RIDER_REQUEST_CONCURRENCY)
        offer_accept_semaphore = asyncio.Semaphore(OFFER_ACCEPT_CONCURRENCY)

        while pending_order_ids and time.monotonic() < deadline:
            async def ping_and_collect(rider: dict, index: int):
                async with rider_request_semaphore:
                    rider_headers = {"Authorization": f"Bearer {rider['token']}"}
                    now = time.monotonic()
                    if (
                        now - last_location_ping.get(rider["id"], 0)
                        >= LOCATION_PING_INTERVAL_SECONDS
                    ):
                        phase = now / LOCATION_PING_INTERVAL_SECONDS + index
                        location_response = await client.post(
                            f"/api/riders/{rider['id']}/location",
                            headers=rider_headers,
                            json={
                                "latitude": NEAR["lat"] + math.sin(phase) * 0.001,
                                "longitude": NEAR["lng"] + math.cos(phase) * 0.001,
                            },
                        )
                        location_response.raise_for_status()
                        last_location_ping[rider["id"]] = time.monotonic()
                    offer_response = await client.get(
                        f"/api/riders/{rider['id']}/offers",
                        headers=rider_headers,
                    )
                    offer_response.raise_for_status()
                    return rider, rider_headers, offer_response.json()["offers"]

            snapshots = await asyncio.gather(
                *(
                    ping_and_collect(rider, index)
                    for index, rider in enumerate(actors["riders"][:rider_count])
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
                async with offer_accept_semaphore:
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
                    if response.json()["order_id"] != offer["order_id"]:
                        raise RuntimeError("Offer acceptance returned a different order")
                    pending_order_ids.discard(offer["order_id"])
                    for status in ("PICKED_UP", "DELIVERED"):
                        updated = await client.post(
                            f"/api/orders/{offer['order_id']}/status",
                            headers={"Authorization": f"Bearer {rider['token']}"},
                            json={"status": status},
                        )
                        updated.raise_for_status()
                        if updated.json()["status"] != status:
                            raise RuntimeError(
                                f"Order {offer['order_id']} did not transition to {status}"
                            )
            if pending_order_ids:
                await asyncio.sleep(OFFER_POLL_INTERVAL_SECONDS)

        completed = len(orders) - len(pending_order_ids)
        elapsed = time.monotonic() - started_at
        print(
            f"Completed {completed}/{order_count} orders with {rider_count} riders "
            f"in {elapsed:.1f}s (limit: {deadline_seconds}s)."
        )
        if pending_order_ids or elapsed > deadline_seconds:
            raise RuntimeError(
                f"Simulator did not complete {order_count} orders within {deadline_seconds} seconds"
            )


def main():
    parser = argparse.ArgumentParser(
        description="Simulate Tomato dispatch at the 300-order/100-rider evaluation target."
    )
    parser.add_argument("--base-url", default="http://localhost:8000")
    parser.add_argument("--orders", type=int, default=DEFAULT_ORDER_COUNT)
    parser.add_argument("--riders", type=int, default=DEFAULT_RIDER_COUNT)
    parser.add_argument(
        "--deadline-seconds",
        type=int,
        default=SIMULATION_DEADLINE_SECONDS,
    )
    args = parser.parse_args()
    asyncio.run(
        run(
            args.base_url.rstrip("/"),
            order_count=args.orders,
            rider_count=args.riders,
            deadline_seconds=args.deadline_seconds,
        )
    )


if __name__ == "__main__":
    main()
