# ADR-004: Decouple Booking Confirmations with a Bounded In-Process Queue and Graceful Drain

- **Status:** Accepted
- **Date:** 2026-12-02

## Context
Sending confirmation emails synchronously inside `POST /reservations` couples booking latency (~3 ms of database work) to an external mail server (~1,000 ms) and makes mail outages degrade the booking path. We need bookings to answer immediately, bound memory under bursts, observe dropped work via `GET /stats`, and drain pending emails on normal shutdown—without adding new infrastructure before we need it.

## Decision
1. **Use a bounded in-process `queue.Queue(maxsize=16)` with a single background worker thread (`QueuedNotifier`).**
2. **Apply non-blocking backpressure (`put_nowait`).** When the queue is full, drop the notification, increment `notifications.dropped`, and allow the booking itself to succeed (`201 Created`, `notification_sent: false`).
3. **Expose four counters on `GET /stats`:** `queued`, `sent`, `dropped`, and `failed`.
4. **Drain on shutdown** via FastAPI's `lifespan` hook (`shutdown(timeout=15.0)`).

## Concurrency Shapes Considered (5 Rejected)

| Shape | Why Rejected |
|---|---|
| **1. Synchronous in-request** | Blocks every booking for ~1 s on SMTP; a slow or dead mail server degrades booking availability. |
| **2. Fire-and-forget thread per booking** | Unbounded thread creation under bursts exhausts OS threads and memory; no backpressure or graceful drain. |
| **3. Unbounded in-process queue** | Keeps request latency low, but grows RAM without limit when arrival rate exceeds mail throughput. |
| **4. Asyncio background tasks (`create_task`) without a bound** | Same unbounded memory problem as an unbounded queue; blocking SMTP libraries also stall the event loop unless offloaded. |
| **5. Transactional Outbox + Durable Broker (RabbitMQ / Kafka)** | Solves crash-safety and multi-instance delivery, but introduces a new broker, outbox poller, and operational overhead that exceeds P10's current scale. |

## Accepted Loss & Consequences
**Positive**
- `POST /reservations` drops from ~1,000 ms to a few milliseconds.
- Memory is strictly bounded (`maxsize`) and drops are visible in `GET /stats`.
- Normal restarts (`Ctrl+C`, rolling deploys with `SIGTERM`) drain in-flight confirmations cleanly.

**Accepted Loss**
- **At-most-once delivery on hard crash:** If the process dies via `SIGKILL` or power loss, confirmations sitting in memory are lost.
- **Explicit drop under overload:** During sustained bursts beyond `maxsize`, excess emails are dropped rather than stalling bookings; the guest still has a confirmed reservation in PostgreSQL and can re-fetch or re-trigger confirmation later.
- **Migration path:** Because `QueuedNotifier` sits behind the `Notifier` protocol in `notifications/internal.py`, swapping it for a PostgreSQL outbox table + broker later requires zero changes to `BookingService`.