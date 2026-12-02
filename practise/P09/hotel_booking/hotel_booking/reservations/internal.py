from __future__ import annotations

import threading
from typing import Optional

import psycopg

from hotel_booking.rooms import Room, RoomType

from .booking import OverlapRejected
from .domain import BookingStatus, Guest, Reservation


class InMemoryReservationStore:
    def __init__(self) -> None:
        self._lock = threading.Lock()
        self._reservations: list[Reservation] = []
        self._next_seq = 1

    def next_reservation_id(self) -> str:
        with self._lock:
            booking_id = f"BK-{self._next_seq:04d}"
            self._next_seq += 1
            return booking_id

    def save_reservation(self, reservation: Reservation) -> None:
        with self._lock:
            for i, existing in enumerate(self._reservations):
                if existing.booking_id == reservation.booking_id:
                    self._reservations[i] = reservation
                    return

            if reservation.status == BookingStatus.CONFIRMED:
                for existing in self._reservations:
                    if (
                        existing.room.room_number == reservation.room.room_number
                        and existing.overlaps(reservation.check_in, reservation.check_out)
                    ):
                        raise OverlapRejected(
                            f"Room {reservation.room.room_number} already booked."
                        )

            self._reservations.append(reservation)

    def get_reservation(self, booking_id: str) -> Optional[Reservation]:
        with self._lock:
            for reservation in self._reservations:
                if reservation.booking_id == booking_id:
                    return reservation
            return None

    def list_reservations(self) -> list[Reservation]:
        with self._lock:
            return list(self._reservations)


class PostgresReservationStore:
    def __init__(self, dsn: str) -> None:
        self._dsn = dsn

    def next_reservation_id(self) -> str:
        with psycopg.connect(self._dsn) as conn:
            row = conn.execute("SELECT nextval('reservation_id_seq')").fetchone()
        assert row is not None
        return f"BK-{int(row[0]):04d}"

    def save_reservation(self, reservation: Reservation) -> None:
        try:
            with psycopg.connect(self._dsn) as conn:
                conn.execute(
                    """
                    INSERT INTO reservations (
                        booking_id, room_number, guest_id, guest_name, guest_email,
                        guest_phone, check_in, check_out, status, notification_sent, deposit_paid
                    )
                    VALUES (%s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s)
                    ON CONFLICT (booking_id) DO UPDATE SET
                        status = EXCLUDED.status,
                        notification_sent = EXCLUDED.notification_sent,
                        deposit_paid = EXCLUDED.deposit_paid
                    """,
                    (
                        reservation.booking_id,
                        reservation.room.room_number,
                        reservation.guest.guest_id,
                        reservation.guest.name,
                        reservation.guest.email,
                        reservation.guest.phone,
                        reservation.check_in,
                        reservation.check_out,
                        reservation.status.value,
                        reservation.notification_sent,
                        reservation.deposit_paid,
                    ),
                )
        except psycopg.errors.ExclusionViolation as exc:
            raise OverlapRejected(
                f"Room {reservation.room.room_number} already booked."
            ) from exc

    def get_reservation(self, booking_id: str) -> Optional[Reservation]:
        with psycopg.connect(self._dsn) as conn:
            row = conn.execute(
                """
                SELECT r.booking_id, rm.room_number, rm.room_type, rm.nightly_rate,
                       r.guest_id, r.guest_name, r.guest_email, r.guest_phone,
                       r.check_in, r.check_out, r.status, r.notification_sent, r.deposit_paid
                FROM reservations r
                JOIN rooms rm ON rm.room_number = r.room_number
                WHERE r.booking_id = %s
                """,
                (booking_id,),
            ).fetchone()
        return self._row_to_reservation(row) if row is not None else None

    def list_reservations(self) -> list[Reservation]:
        with psycopg.connect(self._dsn) as conn:
            rows = conn.execute(
                """
                SELECT r.booking_id, rm.room_number, rm.room_type, rm.nightly_rate,
                       r.guest_id, r.guest_name, r.guest_email, r.guest_phone,
                       r.check_in, r.check_out, r.status, r.notification_sent, r.deposit_paid
                FROM reservations r
                JOIN rooms rm ON rm.room_number = r.room_number
                ORDER BY r.booking_id
                """
            ).fetchall()
        return [self._row_to_reservation(row) for row in rows]

    @staticmethod
    def _row_to_reservation(row: tuple) -> Reservation:
        return Reservation(
            booking_id=row[0],
            room=Room(
                room_number=row[1],
                room_type=RoomType(row[2]),
                nightly_rate=float(row[3]),
            ),
            guest=Guest(
                guest_id=row[4],
                name=row[5],
                email=row[6],
                phone=row[7],
            ),
            check_in=row[8],
            check_out=row[9],
            status=BookingStatus(row[10]),
            notification_sent=bool(row[11]),
            deposit_paid=float(row[12]),
        )