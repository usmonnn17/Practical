from __future__ import annotations

import argparse
import os
import threading
from datetime import date
from typing import Optional

import uvicorn
from fastapi import FastAPI

from hotel_booking.api import (
    CountingReservationStore,
    CountingRoomCatalog,
    QueryCounter,
    create_app,
)
from hotel_booking.api_cache import (
    AvailabilityCache,
    InMemoryAvailabilityCache,
    NoOpAvailabilityCache,
    RedisAvailabilityCache,
)
from hotel_booking.notifications import NotificationMetrics, Notifier
from hotel_booking.notifications.internal import (
    CompositeNotifier,
    EmailSender,
    QueuedNotifier,
    SlowNotifier,
    SmsSender,
)
from hotel_booking.payments.internal import SimulatedPaymentGateway
from hotel_booking.reservations import BookingService, Guest
from hotel_booking.reservations.internal import (
    InMemoryReservationStore,
    PostgresReservationStore,
)
from hotel_booking.rooms import Room, RoomType
from hotel_booking.rooms.internal import InMemoryRoomCatalog, PostgresRoomCatalog

DEFAULT_DSN = "postgresql://hotel:hotel@localhost:5433/hotel_booking"
DEFAULT_REDIS_URL = "redis://localhost:6379/0"


def build_notifier(
    mail_delay: float,
    queue_limit: int,
    sync_mail: bool,
) -> tuple[Notifier, Optional[QueuedNotifier]]:
    base: Notifier = CompositeNotifier([EmailSender(), SmsSender()])
    if mail_delay > 0:
        base = SlowNotifier(base, delay_seconds=mail_delay)
    if sync_mail:
        return base, None
    queued = QueuedNotifier(base, maxsize=queue_limit)
    return queued, queued


def build_in_memory_service(
    counter: QueryCounter,
    notifier: Notifier,
    slow_step_seconds: float = 0.0,
) -> BookingService:
    raw_rooms = InMemoryRoomCatalog()
    raw_rooms.add_room(Room("R7", RoomType.DOUBLE, 120.0))
    raw_rooms.add_room(Room("R8", RoomType.SUITE, 200.0))
    raw_rooms.add_room(Room("R9", RoomType.SINGLE, 80.0))

    rooms = CountingRoomCatalog(raw_rooms, counter)
    store = CountingReservationStore(InMemoryReservationStore(), counter)
    payments = SimulatedPaymentGateway()
    return BookingService(
        rooms=rooms,
        store=store,
        notifier=notifier,
        payments=payments,
        slow_step_seconds=slow_step_seconds,
    )


def build_postgres_service(
    dsn: str,
    counter: QueryCounter,
    notifier: Notifier,
    slow_step_seconds: float = 0.0,
) -> BookingService:
    rooms = CountingRoomCatalog(PostgresRoomCatalog(dsn), counter)
    store = CountingReservationStore(PostgresReservationStore(dsn), counter)
    payments = SimulatedPaymentGateway()
    return BookingService(
        rooms=rooms,
        store=store,
        notifier=notifier,
        payments=payments,
        slow_step_seconds=slow_step_seconds,
    )


def build_app(
    no_cache: bool = False,
    invalidate_on_write: bool = True,
) -> FastAPI:
    slow_step = float(os.getenv("HOTEL_SLOW_STEP", "0.0"))
    mail_delay = float(os.getenv("HOTEL_MAIL_DELAY", "0.0"))
    queue_limit = int(os.getenv("HOTEL_QUEUE_LIMIT", "16"))
    sync_mail = os.getenv("HOTEL_SYNC_MAIL", "0") == "1"

    dsn = os.getenv("DATABASE_URL")
    redis_url = os.getenv("REDIS_URL")

    notifier, queued_notifier = build_notifier(mail_delay, queue_limit, sync_mail)
    metrics: Optional[NotificationMetrics] = queued_notifier
    on_shutdown = (
        (lambda: queued_notifier.shutdown(timeout=15.0))
        if queued_notifier is not None
        else None
    )

    counter = QueryCounter()
    if dsn:
        service = build_postgres_service(dsn, counter, notifier, slow_step_seconds=slow_step)
    else:
        service = build_in_memory_service(counter, notifier, slow_step_seconds=slow_step)

    if no_cache:
        cache: AvailabilityCache = NoOpAvailabilityCache()
    elif redis_url:
        cache = RedisAvailabilityCache(redis_url, ttl_seconds=30)
    else:
        cache = InMemoryAvailabilityCache(ttl_seconds=30)

    return create_app(
        service=service,
        cache=cache,
        counter=counter,
        notification_metrics=metrics,
        on_shutdown=on_shutdown,
        invalidate_on_write=invalidate_on_write,
    )


# Module-level ASGI app for `uvicorn main:app --reload` and Docker
app = build_app()


def run_demo() -> None:
    rooms = InMemoryRoomCatalog()
    store = InMemoryReservationStore()
    payments = SimulatedPaymentGateway()
    email = EmailSender()
    sms = SmsSender()
    service = BookingService(
        rooms=rooms,
        store=store,
        notifier=CompositeNotifier([email, sms]),
        payments=payments,
    )

    service.add_room(Room("101", RoomType.SINGLE, 80.0))
    service.add_room(Room("201", RoomType.DOUBLE, 130.0))

    ali = Guest("G1", "Ali Karimov", "ali@example.com", "+998901234567")
    sara = Guest("G2", "Sara Malik", "sara@example.com", "+998907654321")

    free = service.find_available_rooms(date(2026, 12, 1), date(2026, 12, 4))
    print("Available rooms:", [r.room_number for r in free])

    b1 = service.reserve("101", ali, date(2026, 12, 1), date(2026, 12, 4))
    print(
        f"Booked {b1.booking_id}: Room {b1.room.room_number}, "
        f"${b1.total_price:.2f} (deposit ${b1.deposit_paid:.2f})"
    )
    print("Notifications sent:", email.sent_messages[-1], "|", sms.sent_messages[-1])

    try:
        service.reserve("101", sara, date(2026, 12, 2), date(2026, 12, 5))
    except ValueError as err:
        print("Clash refused:", err)

    service.cancel(b1.booking_id)
    print(
        f"Cancelled {b1.booking_id}. Room 101 free again:",
        [r.room_number for r in service.find_available_rooms(date(2026, 12, 1), date(2026, 12, 4))],
    )


def run_race_demo() -> None:
    rooms = InMemoryRoomCatalog()
    store = InMemoryReservationStore()
    service = BookingService(
        rooms=rooms,
        store=store,
        notifier=EmailSender(),
        payments=SimulatedPaymentGateway(),
        slow_step_seconds=0.05,
    )
    service.add_room(Room("301", RoomType.SUITE, 250.0))

    results: list[str] = []
    barrier = threading.Barrier(2)

    def attempt(guest: Guest) -> None:
        barrier.wait()
        try:
            res = service.reserve("301", guest, date(2026, 12, 10), date(2026, 12, 12))
            results.append(f"{guest.name} booked {res.booking_id}")
        except ValueError as err:
            results.append(f"{guest.name} failed: {err}")

    t1 = threading.Thread(target=attempt, args=(Guest("G1", "Ali", "a@x.com"),))
    t2 = threading.Thread(target=attempt, args=(Guest("G2", "Sara", "s@x.com"),))
    t1.start()
    t2.start()
    t1.join()
    t2.join()

    print("\nRace demo results (2 threads, same room & dates):")
    for line in results:
        print(" ", line)
    print("Confirmed bookings stored for Room 301:", len(store.list_reservations()))


def main() -> None:
    parser = argparse.ArgumentParser(description="Hotel Booking App")
    parser.add_argument("--demo", action="store_true", help="Run the console demo")
    parser.add_argument("--race", action="store_true", help="Run the in-process race demo")
    parser.add_argument("--no-cache", action="store_true", help="Disable cache")
    parser.add_argument("--no-invalidate", action="store_true", help="Skip cache invalidation")
    args = parser.parse_args()

    if args.demo:
        run_demo()
        return
    if args.race:
        run_race_demo()
        return

    port = int(os.getenv("HOTEL_PORT", "5080"))
    cli_app = build_app(
        no_cache=args.no_cache,
        invalidate_on_write=not args.no_invalidate,
    )
    uvicorn.run(cli_app, host="0.0.0.0", port=port)


if __name__ == "__main__":
    main()