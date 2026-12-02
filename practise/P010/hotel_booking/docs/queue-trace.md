# Notification Queue Trace (P10)

## Measurements (1-second simulated mail server, `HOTEL_MAIL_DELAY=1.0`)

| Mode | Requests | Avg (ms) | p95 (ms) | `queued` (after burst) | `sent` | `dropped` | `failed` |
|---|---:|---:|---:|---:|---:|---:|---:|
| **1. Synchronous slow mail** (`HOTEL_SYNC_MAIL=1`) | 5 | ~1,005 | ~1,015 | 0 | 5 | 0 | 0 |
| **2. Unbounded queue** (`HOTEL_QUEUE_LIMIT=0`) | 30 | _fill from run_ | _fill from run_ | ~29 | ~1 | 0 | 0 |
| **3. Bounded queue** (`HOTEL_QUEUE_LIMIT=10`) | 30 | _fill from run_ | _fill from run_ | 10 | ~1 | ~19 | 0 |

---

## Observations

1. **Synchronous mail (Step 1):** Every `POST /reservations` waits ~1,000 ms for the mail server even though PostgreSQL takes ~3 ms.
2. **Unbounded queue (Steps 2–3):** Request latency drops to a few milliseconds, but a burst of 30 bookings piles 29 confirmations into RAM. Under sustained traffic faster than 1 email/second, memory grows without limit until OOM.
3. **Bounded queue / Backpressure (Steps 4–5):** With `HOTEL_QUEUE_LIMIT=10`, all 30 bookings still return **`201 Created`** in milliseconds, memory is strictly capped at 10 queued confirmations, and excess notifications are refused countably (`dropped` increments in `GET /stats`).
4. **Graceful shutdown vs. hard kill (Step 6):**
   - **Covered (`SIGTERM` / `Ctrl+C`):** FastAPI's `lifespan` calls `queued_notifier.shutdown(timeout=15.0)`, closing intake and waiting for the worker to drain all queued items before exit.
   - **Not covered (`SIGKILL`, crash, power loss):** Because the queue lives in process memory, any confirmations still in `queue.Queue` during a hard crash are lost.