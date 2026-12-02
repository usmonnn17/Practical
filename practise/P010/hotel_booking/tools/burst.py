from __future__ import annotations

import argparse
import statistics
import time
from datetime import date, timedelta

import httpx


def main() -> None:
    parser = argparse.ArgumentParser(description="Send a burst of non-overlapping bookings")
    parser.add_argument("--url", default="http://localhost:5080")
    parser.add_argument("--count", type=int, default=30)
    parser.add_argument("--room", default="R7")
    parser.add_argument("--start-date", default="2027-01-01")
    args = parser.parse_args()

    start = date.fromisoformat(args.start_date)
    latencies_ms: list[float] = []
    created = 0
    conflicts = 0

    with httpx.Client(base_url=args.url, timeout=30.0) as client:
        before = client.get("/stats").json()["notifications"]
        t_all = time.perf_counter()

        for i in range(args.count):
            check_in = start + timedelta(days=i)
            check_out = check_in + timedelta(days=1)
            payload = {
                "room_number": args.room,
                "guest_id": f"G-BURST-{i + 1}",
                "guest_name": f"Guest {i + 1}",
                "guest_email": f"guest{i + 1}@example.com",
                "check_in": check_in.isoformat(),
                "check_out": check_out.isoformat(),
            }
            t0 = time.perf_counter()
            resp = client.post("/reservations", json=payload)
            latencies_ms.append((time.perf_counter() - t0) * 1000.0)
            if resp.status_code == 201:
                created += 1
            elif resp.status_code == 409:
                conflicts += 1

        total_sec = time.perf_counter() - t_all
        after = client.get("/stats").json()["notifications"]

    latencies_ms.sort()
    avg_ms = statistics.mean(latencies_ms)
    p95_ms = latencies_ms[min(len(latencies_ms) - 1, int(len(latencies_ms) * 0.95))]

    print(f"Burst sent:    {args.count} bookings ({created} created, {conflicts} conflicts)")
    print(f"Total time:    {total_sec:.2f} s")
    print(f"Average:       {avg_ms:.2f} ms")
    print(f"p95:           {p95_ms:.2f} ms")
    print(f"Stats before:  {before}")
    print(f"Stats after:   {after}")


if __name__ == "__main__":
    main()