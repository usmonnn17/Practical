from __future__ import annotations

import threading
import time
import unittest

from fastapi.testclient import TestClient

from hotel_booking.api import (
    CountingReservationStore,
    CountingRoomCatalog,
    QueryCounter,
    create_app,
)
from hotel_booking.api_cache import InMemoryAvailabilityCache
from hotel_booking.notifications.internal import (
    EmailSender,
    QueuedNotifier,
    SlowNotifier,
)
from hotel_booking.payments.internal import SimulatedPaymentGateway
from hotel_booking.reservations import BookingService, OverlapRejected, Reservation
from hotel_booking.reservations.internal import InMemoryReservationStore
from hotel_booking.rooms import Room, RoomType
from hotel_booking.rooms.internal import InMemoryRoomCatalog


class AlwaysOverlapStore(InMemoryReservationStore):
    """Simulates PostgreSQL raising ExclusionViolation on save_reservation."""

    def save_reservation(self, reservation: Reservation) -> None:
        raise OverlapRejected("Simulated exclusion constraint violation")


class TestHotelBookingApi(unittest.TestCase):
    def setUp(self) -> None:
        self.counter = QueryCounter()
        raw_rooms = InMemoryRoomCatalog()
        raw_rooms.add_room(Room("R7", RoomType.DOUBLE, 120.0))
        raw_rooms.add_room(Room("R8", RoomType.SUITE, 200.0))
        raw_rooms.add_room(Room("R9", RoomType.SINGLE, 80.0))

        self.cache = InMemoryAvailabilityCache(ttl_seconds=30)
        self.service = BookingService(
            rooms=CountingRoomCatalog(raw_rooms, self.counter),
            store=CountingReservationStore(InMemoryReservationStore(), self.counter),
            notifier=EmailSender(),
            payments=SimulatedPaymentGateway(),
        )
        self.counter.db_queries = 0
        self.client = TestClient(
            create_app(self.service, cache=self.cache, counter=self.counter)
        )

    # 1. P07 — Search returns 200 with limit & after pagination
    def test_search_available_rooms_returns_200(self) -> None:
        res = self.client.get(
            "/rooms/available",
            params={"check_in": "2026-12-01", "check_out": "2026-12-04", "limit": 2},
        )
        self.assertEqual(res.status_code, 200)
        body = res.json()
        self.assertEqual([r["room_number"] for r in body["rooms"]], ["R7", "R8"])
        self.assertEqual(body["next_after"], "R8")

        page2 = self.client.get(
            "/rooms/available",
            params={
                "check_in": "2026-12-01",
                "check_out": "2026-12-04",
                "limit": 2,
                "after": body["next_after"],
            },
        )
        self.assertEqual(page2.status_code, 200)
        self.assertEqual([r["room_number"] for r in page2.json()["rooms"]], ["R9"])
        self.assertIsNone(page2.json()["next_after"])

    # 2. P07 — Book returns 201, overlapping clash returns 409
    def test_book_returns_201_then_clash_returns_409(self) -> None:
        maya = {
            "room_number": "R7",
            "guest_id": "G-MAYA",
            "guest_name": "Maya",
            "guest_email": "maya@example.com",
            "check_in": "2026-12-01",
            "check_out": "2026-12-04",
        }
        r1 = self.client.post("/reservations", json=maya)
        self.assertEqual(r1.status_code, 201)
        self.assertEqual(r1.json()["booking_id"], "BK-0001")
        self.assertEqual(r1.json()["total_price"], 360.0)

        omar = {
            "room_number": "R7",
            "guest_id": "G-OMAR",
            "guest_name": "Omar",
            "guest_email": "omar@example.com",
            "check_in": "2026-12-02",
            "check_out": "2026-12-05",
        }
        r2 = self.client.post("/reservations", json=omar)
        self.assertEqual(r2.status_code, 409)

    # 3. P07 — Wrong dates return 400
    def test_wrong_dates_return_400(self) -> None:
        search_res = self.client.get(
            "/rooms/available",
            params={"check_in": "2026-12-05", "check_out": "2026-12-05"},
        )
        self.assertEqual(search_res.status_code, 400)

        book_res = self.client.post(
            "/reservations",
            json={
                "room_number": "R7",
                "guest_id": "G-MAYA",
                "guest_name": "Maya",
                "guest_email": "maya@example.com",
                "check_in": "2026-12-05",
                "check_out": "2026-12-01",
            },
        )
        self.assertEqual(book_res.status_code, 400)

    # 4. P07 — Cancel returns 204, second cancel returns 404
    def test_cancel_returns_204_then_404(self) -> None:
        created = self.client.post(
            "/reservations",
            json={
                "room_number": "R8",
                "guest_id": "G-OMAR",
                "guest_name": "Omar",
                "guest_email": "omar@example.com",
                "check_in": "2026-12-01",
                "check_out": "2026-12-03",
            },
        )
        booking_id = created.json()["booking_id"]

        first_cancel = self.client.delete(f"/reservations/{booking_id}")
        self.assertEqual(first_cancel.status_code, 204)

        second_cancel = self.client.delete(f"/reservations/{booking_id}")
        self.assertEqual(second_cancel.status_code, 404)

    # 5. P08 — Repeat search hits cache without extra DB queries
    def test_repeat_search_hits_cache_and_skips_db(self) -> None:
        self.client.get(
            "/rooms/available",
            params={"check_in": "2026-11-12", "check_out": "2026-11-14"},
        )
        self.client.get(
            "/rooms/available",
            params={"check_in": "2026-11-12", "check_out": "2026-11-14"},
        )

        stats = self.client.get("/stats").json()
        self.assertEqual(stats["cache_misses"], 1)
        self.assertEqual(stats["cache_hits"], 1)
        self.assertEqual(stats["db_queries"], 2)

    # 6. P08 — POST reserve and DELETE cancel invalidate the cache version
    def test_reserve_and_cancel_invalidate_cache(self) -> None:
        params = {"check_in": "2026-12-01", "check_out": "2026-12-04"}
        first = self.client.get("/rooms/available", params=params).json()
        self.assertIn("R7", [r["room_number"] for r in first["rooms"]])
        v1 = self.client.get("/stats").json()["cache_version"]

        created = self.client.post(
            "/reservations",
            json={
                "room_number": "R7",
                "guest_id": "G-MAYA",
                "guest_name": "Maya",
                "guest_email": "maya@example.com",
                "check_in": "2026-12-01",
                "check_out": "2026-12-04",
            },
        )
        self.assertEqual(created.status_code, 201)
        booking_id = created.json()["booking_id"]
        v2 = self.client.get("/stats").json()["cache_version"]
        self.assertEqual(v2, v1 + 1)

        after_book = self.client.get("/rooms/available", params=params).json()
        self.assertNotIn("R7", [r["room_number"] for r in after_book["rooms"]])

        self.client.delete(f"/reservations/{booking_id}")
        v3 = self.client.get("/stats").json()["cache_version"]
        self.assertEqual(v3, v2 + 1)

        after_cancel = self.client.get("/rooms/available", params=params).json()
        self.assertIn("R7", [r["room_number"] for r in after_cancel["rooms"]])

    # 7. P09 — Concurrent bookings for the same room yield exactly one 201 and one 409
    def test_concurrent_bookings_only_one_succeeds(self) -> None:
        rooms = InMemoryRoomCatalog()
        rooms.add_room(Room("R7", RoomType.DOUBLE, 120.0))
        service = BookingService(
            rooms=rooms,
            store=InMemoryReservationStore(),
            notifier=EmailSender(),
            payments=SimulatedPaymentGateway(),
            slow_step_seconds=0.05,
        )
        client = TestClient(create_app(service))

        maya = {
            "room_number": "R7",
            "guest_id": "G-MAYA",
            "guest_name": "Maya",
            "guest_email": "maya@example.com",
            "check_in": "2026-12-01",
            "check_out": "2026-12-04",
        }
        omar = {
            "room_number": "R7",
            "guest_id": "G-OMAR",
            "guest_name": "Omar",
            "guest_email": "omar@example.com",
            "check_in": "2026-12-02",
            "check_out": "2026-12-05",
        }

        barrier = threading.Barrier(2)
        statuses: list[int] = []
        lock = threading.Lock()

        def book(payload: dict) -> None:
            barrier.wait()
            resp = client.post("/reservations", json=payload)
            with lock:
                statuses.append(resp.status_code)

        t1 = threading.Thread(target=book, args=(maya,))
        t2 = threading.Thread(target=book, args=(omar,))
        t1.start()
        t2.start()
        t1.join()
        t2.join()

        self.assertEqual(sorted(statuses), [201, 409])

    # 8. P09 — OverlapRejected from the store (DB exclusion constraint) maps to 409
    def test_store_overlap_rejected_maps_to_409(self) -> None:
        rooms = InMemoryRoomCatalog()
        rooms.add_room(Room("R7", RoomType.DOUBLE, 120.0))
        service = BookingService(
            rooms=rooms,
            store=AlwaysOverlapStore(),
            notifier=EmailSender(),
            payments=SimulatedPaymentGateway(),
        )
        client = TestClient(create_app(service))

        resp = client.post(
            "/reservations",
            json={
                "room_number": "R7",
                "guest_id": "G-OMAR",
                "guest_name": "Omar",
                "guest_email": "omar@example.com",
                "check_in": "2026-12-02",
                "check_out": "2026-12-05",
            },
        )
        self.assertEqual(resp.status_code, 409)

    # 9. P10 — Queued slow sender answers POST /reservations immediately
    def test_queued_slow_notifier_keeps_booking_fast(self) -> None:
        rooms = InMemoryRoomCatalog()
        rooms.add_room(Room("R7", RoomType.DOUBLE, 120.0))
        email = EmailSender()
        queued = QueuedNotifier(SlowNotifier(email, delay_seconds=0.15), maxsize=10)
        service = BookingService(
            rooms=rooms,
            store=InMemoryReservationStore(),
            notifier=queued,
            payments=SimulatedPaymentGateway(),
        )
        client = TestClient(create_app(service, notification_metrics=queued))

        t0 = time.perf_counter()
        resp = client.post(
            "/reservations",
            json={
                "room_number": "R7",
                "guest_id": "G-FAST",
                "guest_name": "Maya",
                "guest_email": "maya@example.com",
                "check_in": "2026-12-01",
                "check_out": "2026-12-02",
            },
        )
        elapsed = time.perf_counter() - t0

        self.assertEqual(resp.status_code, 201)
        self.assertLess(elapsed, 0.10)

        queued.shutdown(timeout=5.0)
        stats = client.get("/stats").json()["notifications"]
        self.assertEqual(stats["sent"], 1)
        self.assertEqual(stats["dropped"], 0)
        self.assertEqual(stats["queued"], 0)

    # 10. P10 — Bounded queue drops excess notifications countably while every booking succeeds
    def test_bounded_queue_drops_excess_but_all_bookings_succeed(self) -> None:
        rooms = InMemoryRoomCatalog()
        rooms.add_room(Room("R7", RoomType.DOUBLE, 120.0))
        email = EmailSender()
        queued = QueuedNotifier(SlowNotifier(email, delay_seconds=0.10), maxsize=2)
        service = BookingService(
            rooms=rooms,
            store=InMemoryReservationStore(),
            notifier=queued,
            payments=SimulatedPaymentGateway(),
        )
        client = TestClient(create_app(service, notification_metrics=queued))

        for day in range(1, 9):
            resp = client.post(
                "/reservations",
                json={
                    "room_number": "R7",
                    "guest_id": f"G-{day}",
                    "guest_name": f"Guest {day}",
                    "guest_email": f"g{day}@example.com",
                    "check_in": f"2027-02-{day:02d}",
                    "check_out": f"2027-02-{day + 1:02d}",
                },
            )
            self.assertEqual(resp.status_code, 201)

        queued.shutdown(timeout=5.0)
        stats = client.get("/stats").json()["notifications"]
        self.assertGreater(stats["dropped"], 0)
        self.assertEqual(stats["sent"] + stats["dropped"], 8)

    # 11. P10 — Lifespan shutdown drains queued confirmations before exit
    def test_lifespan_shutdown_drains_queued_notifications(self) -> None:
        rooms = InMemoryRoomCatalog()
        rooms.add_room(Room("R7", RoomType.DOUBLE, 120.0))
        email = EmailSender()
        queued = QueuedNotifier(SlowNotifier(email, delay_seconds=0.05), maxsize=10)
        service = BookingService(
            rooms=rooms,
            store=InMemoryReservationStore(),
            notifier=queued,
            payments=SimulatedPaymentGateway(),
        )
        app = create_app(
            service,
            notification_metrics=queued,
            on_shutdown=lambda: queued.shutdown(timeout=5.0),
        )

        with TestClient(app) as client:
            for day in range(1, 5):
                resp = client.post(
                    "/reservations",
                    json={
                        "room_number": "R7",
                        "guest_id": f"G-{day}",
                        "guest_name": f"Guest {day}",
                        "guest_email": f"g{day}@example.com",
                        "check_in": f"2027-03-{day:02d}",
                        "check_out": f"2027-03-{day + 1:02d}",
                    },
                )
                self.assertEqual(resp.status_code, 201)

        self.assertEqual(len(email.sent_messages), 4)
        self.assertEqual(queued.counts().sent, 4)
        self.assertEqual(queued.counts().queued, 0)


if __name__ == "__main__":
    unittest.main()