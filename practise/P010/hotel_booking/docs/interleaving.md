# Concurrency Interleaving & Repair Experiments (P09)

## Step 2 · The Check-Then-Act Interleaving (Before Fix)

Two requests (Maya for `R7`, `2026-12-01..12-04`; Omar for `R7`, `2026-12-02..12-05`) arrive together with `HOTEL_SLOW_STEP=0.3`:

| Time | Request A (Maya) | Request B (Omar) | Database State (`reservations`) |
|---|---|---|---|
| `t0` | `SELECT * FROM reservations` → no overlap found | | 0 rows for `R7` |
| `t1` | | `SELECT * FROM reservations` → no overlap found | 0 rows for `R7` |
| `t2` | `nextval('reservation_id_seq')` → `BK-0001` | | 0 rows |
| `t3` | | `nextval('reservation_id_seq')` → `BK-0002` | 0 rows |
| `t4` | `INSERT INTO reservations ('BK-0001', 'R7', ...)` → **COMMIT (`201`)** | | 1 row (`BK-0001`) |
| `t5` | | `INSERT INTO reservations ('BK-0002', 'R7', ...)` → **COMMIT (`201`)** | **2 overlapping rows (`BK-0001`, `BK-0002`)** |

---

## Step 3 & Step 4 · App Lock vs. Two Instances

- **In-process lock (`python main.py --race`):** `InMemoryReservationStore` holds a `threading.Lock` around the overlap check + append. One thread succeeds, the other fails; **1 booking stored**.
- **Two app instances (`HOTEL_PORT=5080` and `HOTEL_PORT=5081`, without DB constraint):** Each Python process has its own memory and lock. Running `python tools/race_http.py --url1 http://localhost:5080 --url2 http://localhost:5081` reproduces the double booking (`[201, 201]`).

---

## Step 5 · Pessimistic Lock (`SELECT ... FOR UPDATE`) in Two `psql` Terminals

Commands run across Terminal A and Terminal B:
```sql
-- Terminal A:
BEGIN;
SELECT * FROM rooms WHERE room_number = 'R7' FOR UPDATE;
-- (holds row lock for ~5 seconds)

-- Terminal B (at the same time):
\timing on
BEGIN;
SELECT * FROM rooms WHERE room_number = 'R7' FOR UPDATE;
-- blocks until Terminal A runs COMMIT;