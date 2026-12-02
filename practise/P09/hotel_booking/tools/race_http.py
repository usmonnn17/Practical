from __future__ import annotations

import argparse
import json
import threading
from pathlib import Path

import httpx


def main() -> None:
    parser = argparse.ArgumentParser(description="Fire two concurrent POST /reservations requests")
    parser.add_argument("--url1", default="http://localhost:5080")
    parser.add_argument("--url2", default=None, help="Second instance URL (defaults to --url1)")
    parser.add_argument("--body1", default="docs/requests/maya-r7.json")
    parser.add_argument("--body2", default="docs/requests/omar-r7.json")
    args = parser.parse_args()

    url2 = args.url2 or args.url1
    payload1 = json.loads(Path(args.body1).read_text(encoding="utf-8"))
    payload2 = json.loads(Path(args.body2).read_text(encoding="utf-8"))

    barrier = threading.Barrier(2)
    results: list[tuple[str, int, str]] = []
    lock = threading.Lock()

    def fire(label: str, base_url: str, payload: dict) -> None:
        with httpx.Client(base_url=base_url, timeout=10.0) as client:
            barrier.wait()
            resp = client.post("/reservations", json=payload)
            with lock:
                results.append((label, resp.status_code, resp.text))

    t1 = threading.Thread(target=fire, args=("Maya -> " + args.url1, args.url1, payload1))
    t2 = threading.Thread(target=fire, args=("Omar -> " + url2, url2, payload2))
    t1.start()
    t2.start()
    t1.join()
    t2.join()

    for label, status, body in results:
        print(f"[{status}] {label}: {body}")

    statuses = sorted(status for _, status, _ in results)
    if statuses == [201, 409]:
        print("\nSAFE: exactly one 201 Created and one 409 Conflict.")
    elif statuses == [201, 201]:
        print("\nDOUBLE BOOKING DETECTED: both requests returned 201!")
    else:
        print(f"\nUnexpected statuses: {statuses}")


if __name__ == "__main__":
    main()