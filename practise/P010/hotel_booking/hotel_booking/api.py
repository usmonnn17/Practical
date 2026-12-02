from __future__ import annotations

from collections.abc import AsyncIterator, Callable
from contextlib import asynccontextmanager
from dataclasses import dataclass
from datetime import date
from pathlib import Path
from typing import Optional

from fastapi import FastAPI, HTTPException, Query, Response
from fastapi.responses import FileResponse
from pydantic import BaseModel

from hotel_booking.api_cache import AvailabilityCache, NoOpAvailabilityCache
from hotel_booking.notifications import NotificationCounts, NotificationMetrics
from hotel_booking.reservations import BookingService, Guest, Reservation, ReservationStore
from hotel_booking.rooms import Room, RoomCatalog, RoomType


@dataclass
class QueryCounter:
    db_queries: int = 0

    def increment(self) -> None:
        self.db_queries += 1


class CountingRoomCatalog:
    def __init__(self, inner: RoomCatalog, counter: QueryCounter) -> None:
        self._inner = inner
        self._counter = counter

    def add_room(self, room: Room) -> None:
        self._counter.increment()
        self._inner.add_room(room)

    def get_room(self, room_number: str) -> Optional[Room]:
        self._counter.increment()
        return self._inner.get_room(room_number)

    def list_rooms(self) -> list[Room]:
        self._counter.increment()
        return self._inner.list_rooms()


class CountingReservationStore:
    def __init__(self, inner: ReservationStore, counter: QueryCounter) -> None:
        self._inner = inner
        self._counter = counter

    def next_reservation_id(self) -> str:
        self._counter.increment()
        return self._inner.next_reservation_id()

    def save_reservation(self, reservation: Reservation) -> None:
        self._counter.increment()
        self._inner.save_reservation(reservation)

    def get_reservation(self, booking_id: str) -> Optional[Reservation]:
        self._counter.increment()
        return self._inner.get_reservation(booking_id)

    def list_reservations(self) -> list[Reservation]:
        self._counter.increment()
        return self._inner.list_reservations()


class ReserveRequest(BaseModel):
    room_number: str
    guest_id: str
    guest_name: str
    guest_email: str
    guest_phone: str = ""
    check_in: date
    check_out: date


def create_app(
    service: BookingService,
    cache: Optional[AvailabilityCache] = None,
    counter: Optional[QueryCounter] = None,
    notification_metrics: Optional[NotificationMetrics] = None,
    on_shutdown: Optional[Callable[[], None]] = None,
    openapi_path: Optional[Path] = None,
    invalidate_on_write: bool = True,
) -> FastAPI:
    @asynccontextmanager
    async def lifespan(_app: FastAPI) -> AsyncIterator[None]:
        yield
        if on_shutdown is not None:
            on_shutdown()

    app = FastAPI(title="Hotel Booking API", version="1.0.0", lifespan=lifespan)
    active_cache: AvailabilityCache = cache if cache is not None else NoOpAvailabilityCache()
    active_counter: QueryCounter = counter if counter is not None else QueryCounter()
    spec_file = openapi_path or Path(__file__).resolve().parent.parent / "docs" / "openapi.yaml"

    @app.get("/openapi.yaml", include_in_schema=False)
    def get_openapi_yaml() -> FileResponse:
        if not spec_file.exists():
            raise HTTPException(status_code=404, detail="openapi.yaml not found")
        return FileResponse(spec_file, media_type="application/yaml")

    @app.get("/stats")
    def get_stats() -> dict:
        nc = notification_metrics.counts() if notification_metrics is not None else NotificationCounts()
        return {
            "db_queries": active_counter.db_queries,
            "cache_hits": active_cache.hits,
            "cache_misses": active_cache.misses,
            "cache_version": active_cache.current_version(),
            "notifications": {
                "queued": nc.queued,
                "sent": nc.sent,
                "dropped": nc.dropped,
                "failed": nc.failed,
            },
        }

    @app.get("/rooms/available")
    def search_available_rooms(
        check_in: date,
        check_out: date,
        room_type: Optional[str] = None,
        limit: int = Query(default=10, ge=1, le=100),
        after: Optional[str] = None,
    ) -> dict:
        if check_out <= check_in:
            raise HTTPException(status_code=400, detail="check_out must be strictly after check_in.")

        parsed_type: Optional[RoomType] = None
        if room_type is not None:
            try:
                parsed_type = RoomType(room_type.upper())
            except ValueError as exc:
                raise HTTPException(status_code=400, detail=f"Invalid room_type: {room_type}") from exc

        rooms = active_cache.get(check_in, check_out)
        if rooms is None:
            try:
                rooms = service.find_available_rooms(check_in, check_out)
            except ValueError as exc:
                raise HTTPException(status_code=400, detail=str(exc)) from exc
            active_cache.set(check_in, check_out, rooms)

        filtered = [r for r in rooms if parsed_type is None or r.room_type == parsed_type]
        filtered.sort(key=lambda r: r.room_number)
        if after is not None:
            filtered = [r for r in filtered if r.room_number > after]

        page = filtered[:limit]
        next_after = page[-1].room_number if len(filtered) > limit else None

        return {
            "rooms": [
                {
                    "room_number": r.room_number,
                    "room_type": r.room_type.value,
                    "nightly_rate": r.nightly_rate,
                }
                for r in page
            ],
            "next_after": next_after,
        }

    @app.post("/reservations", status_code=201)
    def create_reservation(payload: ReserveRequest) -> dict:
        guest = Guest(
            guest_id=payload.guest_id,
            name=payload.guest_name,
            email=payload.guest_email,
            phone=payload.guest_phone,
        )
        try:
            res = service.reserve(
                room_number=payload.room_number,
                guest=guest,
                check_in=payload.check_in,
                check_out=payload.check_out,
            )
        except ValueError as exc:
            msg = str(exc)
            if "not available" in msg:
                raise HTTPException(status_code=409, detail=msg) from exc
            if "does not exist" in msg:
                raise HTTPException(status_code=404, detail=msg) from exc
            raise HTTPException(status_code=400, detail=msg) from exc

        if invalidate_on_write:
            active_cache.invalidate()

        return {
            "booking_id": res.booking_id,
            "room_number": res.room.room_number,
            "guest_id": res.guest.guest_id,
            "check_in": res.check_in.isoformat(),
            "check_out": res.check_out.isoformat(),
            "nights": res.nights,
            "total_price": res.total_price,
            "deposit_paid": res.deposit_paid,
            "status": res.status.value,
            "notification_sent": res.notification_sent,
        }

    @app.delete("/reservations/{booking_id}", status_code=204)
    def cancel_reservation(booking_id: str) -> Response:
        try:
            service.cancel(booking_id)
        except ValueError as exc:
            raise HTTPException(status_code=404, detail=str(exc)) from exc

        if invalidate_on_write:
            active_cache.invalidate()

        return Response(status_code=204)

    return app