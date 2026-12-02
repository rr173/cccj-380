#!/usr/bin/env python3
"""Runnable end-to-end walkthrough for the wheelchair shuttle HTTP service.

Starts the real stdlib HTTP server on an ephemeral port with a durable state
file, publishes the built-in tactile foldout through the existing leaflet
service, then drives the shuttle API through the main operational stories:

  1. register a day timetable whose platforms bind real foldout signs,
  2. book -> optimize -> query actual foldout pages,
  3. advance the operating clock and confirm boarding with the version,
  4. a suspension forces an atomic reconfiguration (old version rejected),
  5. per-pair capacity + FIFO refill / cancellation,
  6. state survives a process-equivalent restart.

Every step asserts the expected result; the script exits non-zero on any
mismatch.  It is both the executable API usage example and a rerunnable smoke
test:

    python3 scripts/shuttle_demo.py
    python3 scripts/shuttle_demo.py --keep-state /tmp/shuttle-demo-state.json
"""

from __future__ import annotations

import argparse
import json
import sys
import tempfile
import threading
import urllib.error
import urllib.request
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

from tactile.samples import SAMPLE_TABLES, sample_route  # noqa: E402

from tactile.server import make_server  # noqa: E402
from tactile.service import Service  # noqa: E402


def face_payloads(release: dict) -> list[dict]:
    return [
        {"orientation": face["orientation"], "page": face["page"],
         "page_digest": face["page_digest"]}
        for face in release["faces"]
    ]


class DemoClient:
    def __init__(self, base: str):
        self.base = base
        self.failures: list[str] = []

    def call(self, method: str, path: str, body=None, key=None):
        data = None if body is None else json.dumps(body).encode("utf-8")
        headers = {"Content-Type": "application/json"}
        if key:
            headers["Idempotency-Key"] = key
        request = urllib.request.Request(
            self.base + path, data=data, method=method, headers=headers
        )
        try:
            with urllib.request.urlopen(request, timeout=10) as response:
                return response.status, json.loads(response.read().decode("utf-8"))
        except urllib.error.HTTPError as error:
            return error.code, json.loads(error.read().decode("utf-8"))

    def expect(self, label: str, condition: bool, detail: object = "") -> None:
        mark = "PASS" if condition else "FAIL"
        print(f"  [{mark}] {label}")
        if not condition:
            self.failures.append(f"{label}: {detail}")
            print(f"         detail: {json.dumps(detail, ensure_ascii=False)[:400]}")

    def get(self, path):
        return self.call("GET", path)

    def post(self, path, body=None, key=None):
        return self.call("POST", path, body, key=key)


def publish_foldout(service: Service) -> str:
    artifact = service.store.create(
        sample_route(SAMPLE_TABLES[0]["version"]), SAMPLE_TABLES[0]
    )
    release = artifact["current_release"]
    service.store.review(release["release_id"], "reviewer", face_payloads(release))
    service.store.publish(release["release_id"])
    from tactile.reader import issue_number

    return issue_number(service.store.releases[release["release_id"]])


def guide(issue: str, sign: str, orientation: str = "origin") -> dict:
    return {"issue": issue, "orientation": orientation, "sign": sign}


def st(station, platform, issue, *, minute=None, arrive=None, depart=None,
       sign="L_platform_gate"):
    data = {"station": station, "platform": platform, "guide": guide(issue, sign)}
    if minute is not None:
        data["minute"] = minute
    else:
        if arrive is not None:
            data["arrive_minute"] = arrive
        if depart is not None:
            data["depart_minute"] = depart
    return data


def dual_direct_timetable(issue: str) -> dict:
    return {"trips": [
        {"trip_no": "W1", "wheelchair_capacity": 2, "stops": [
            st("O站", "PO", issue, arrive=480, depart=482, sign="L_platform_north"),
            st("D站", "PD", issue, arrive=512, sign="L_arrive")]},
        {"trip_no": "W2", "wheelchair_capacity": 2, "stops": [
            st("O站", "PQ", issue, arrive=485, depart=487, sign="L_platform_south"),
            st("D站", "PD", issue, arrive=518, sign="L_arrive")]},
    ]}


def cap_timetable(issue: str) -> dict:
    return {"trips": [{"trip_no": "CAP", "wheelchair_capacity": 1, "stops": [
        st("A", "PA", issue, minute=480),
        st("B", "PB", issue, minute=490),
        st("C", "PC", issue, minute=500)]}]}


def main(argv=None) -> int:
    parser = argparse.ArgumentParser(description="Shuttle service walkthrough")
    parser.add_argument("--keep-state", default=None,
                        help="keep the state file at this path (default: temp dir)")
    args = parser.parse_args(argv)

    if args.keep_state:
        state_path = args.keep_state
        Path(state_path).parent.mkdir(parents=True, exist_ok=True)
        cleanup = None
    else:
        temp_dir = tempfile.TemporaryDirectory()
        state_path = str(Path(temp_dir.name) / "shuttle-state.json")
        cleanup = temp_dir

    print(f"== wheelchair shuttle walkthrough (state: {state_path}) ==")
    service = Service(state_path=state_path)
    issue = publish_foldout(service)
    print(f"published foldout issue: {issue}")

    server = make_server("127.0.0.1", 0, service=service)
    port = server.server_address[1]
    thread = threading.Thread(target=server.serve_forever, daemon=True)
    thread.start()
    client = DemoClient(f"http://127.0.0.1:{port}")
    print(f"server listening on http://127.0.0.1:{port}\n")

    try:
        # 0. health / schema
        status, health = client.get("/health")
        client.expect("GET /health is ok", status == 200 and health == {"status": "ok"})
        status, schema = client.get("/api/shuttle/schema")
        client.expect("shuttle schema documents ordering",
                      status == 200 and "ordering" in schema["rules"])

        # 1. day 2026-12-02: dual-direct network, happy boarding + completion
        day = "2026-12-02"
        status, registered = client.post(
            f"/api/shuttle/days/{day}/timetable", dual_direct_timetable(issue)
        )
        client.expect("register enabled timetable (201)", status == 201, registered)
        page_north = service.store.read_issue(
            issue, orientation="origin", page=None, marker="L_platform_north"
        )["marker"]["page"]
        page_arrive = service.store.read_issue(
            issue, orientation="origin", page=None, marker="L_arrive"
        )["marker"]["page"]

        status, booking = client.post(f"/api/shuttle/days/{day}/bookings", {
            "origin_station": "O站", "destination_station": "D站",
            "earliest_minute": 470, "wheelchairs": 1,
        })
        client.expect("booking created and optimally assigned W1",
                      status == 201 and booking["status"] == "booked"
                      and booking["itinerary"]["trip_numbers"] == ["W1"], booking)
        bid = booking["booking_id"]
        seg = booking["reserved_segments"][0]
        client.expect("itinerary returns real foldout pages",
                      seg["boarding"]["guide"]["page"] == page_north == 2
                      and seg["alighting"]["guide"]["page"] == page_arrive == 3,
                      seg)
        print(f"  booking {bid}: W1 {seg['boarding']['time_text']}->"
              f"{seg['alighting']['time_text']}, guide pages "
              f"{seg['boarding']['guide']['page']} / {seg['alighting']['guide']['page']}")

        status, clock = client.post(f"/api/shuttle/days/{day}/clock", {"minute": 482})
        client.expect("advance clock to W1 departure 08:02", status == 200, clock)
        sid = booking["current_segment_id"]
        status, boarded = client.post(f"/api/shuttle/bookings/{bid}/board",
                                      {"segment_id": sid, "version": 1,
                                       "actor": "station-staff"})
        client.expect("staff confirms whole group boarding (v1)",
                      status == 200 and boarded["status"] == "in_progress", boarded)

        # A later suspension covering the boarded alighting does not break it.
        status, sus = client.post(f"/api/shuttle/days/{day}/suspensions", {
            "platform": "PD", "start_minute": 510, "end_minute": 520,
            "reason": "airport platform temporary pause"})
        client.expect("register suspension on destination platform",
                      status == 201, sus)
        status, view = client.get(f"/api/shuttle/bookings/{bid}")
        client.expect("boarded passenger keeps original connection (v1, W1)",
                      view["status"] == "in_progress" and view["version"] == 1
                      and view["boarded_segments"][0]["trip_no"] == "W1", view)

        client.post(f"/api/shuttle/days/{day}/clock", {"minute": 512})
        status, done = client.get(f"/api/shuttle/bookings/{bid}")
        client.expect("booking completed at destination 08:32",
                      done["status"] == "completed", done)

        # 2. day 2026-12-03: suspension before boarding forces reconfiguration
        day2 = "2026-12-03"
        client.post(f"/api/shuttle/days/{day2}/timetable", dual_direct_timetable(issue))
        _, b2 = client.post(f"/api/shuttle/days/{day2}/bookings", {
            "origin_station": "O站", "destination_station": "D站",
            "earliest_minute": 470, "wheelchairs": 1})
        bid2 = b2["booking_id"]
        old_sid = b2["current_segment_id"]
        client.post(f"/api/shuttle/days/{day2}/suspensions", {
            "platform": "PO", "start_minute": 480, "end_minute": 490})
        _, replanned = client.get(f"/api/shuttle/bookings/{bid2}")
        client.expect("suspension replans W1 -> W2 with version 2",
                      replanned["version"] == 2
                      and replanned["reserved_segments"][0]["trip_no"] == "W2"
                      and replanned["segments"][0]["state"] == "released",
                      replanned)
        new_sid = replanned["current_segment_id"]
        status, stale = client.post(f"/api/shuttle/bookings/{bid2}/board",
                                    {"segment_id": old_sid, "version": 1})
        client.expect("old version confirmation rejected 409 stale_version",
                      status == 409
                      and stale["error"]["code"] == "stale_version", stale)
        client.post(f"/api/shuttle/days/{day2}/clock", {"minute": 487})
        status, ok = client.post(f"/api/shuttle/bookings/{bid2}/board",
                                {"segment_id": new_sid, "version": 2})
        client.expect("new version confirmation succeeds", status == 200, ok)
        client.post(f"/api/shuttle/days/{day2}/clock", {"minute": 518})
        _, finished2 = client.get(f"/api/shuttle/bookings/{bid2}")
        client.expect("reconfigured journey completes",
                      finished2["status"] == "completed", finished2)

        # 3. day 2026-12-04: per-pair capacity and FIFO refill
        day3 = "2026-12-04"
        client.post(f"/api/shuttle/days/{day3}/timetable", cap_timetable(issue))
        _, ab = client.post(f"/api/shuttle/days/{day3}/bookings", {
            "origin_station": "A", "destination_station": "B",
            "earliest_minute": 0, "wheelchairs": 1})
        _, bc = client.post(f"/api/shuttle/days/{day3}/bookings", {
            "origin_station": "B", "destination_station": "C",
            "earliest_minute": 0, "wheelchairs": 1})
        _, ac = client.post(f"/api/shuttle/days/{day3}/bookings", {
            "origin_station": "A", "destination_station": "C",
            "earliest_minute": 0, "wheelchairs": 1})
        client.expect("A-B and B-C share the trip on disjoint pairs; A-C waits",
                      ab["status"] == "booked" and bc["status"] == "booked"
                      and ac["status"] == "waitlist",
                      {"ab": ab["status"], "bc": bc["status"], "ac": ac["status"]})
        client.post(f"/api/shuttle/bookings/{ab['booking_id']}/cancel", {})
        _, ac_after = client.get(f"/api/shuttle/bookings/{ac['booking_id']}")
        client.expect("cancelling A-B alone does not complete A-C (B-C still holds)",
                      ac_after["status"] == "waitlist", ac_after)
        client.post(f"/api/shuttle/bookings/{bc['booking_id']}/cancel", {})
        _, ac_done = client.get(f"/api/shuttle/bookings/{ac['booking_id']}")
        client.expect("releasing the last pair refills A-C atomically",
                      ac_done["status"] == "booked"
                      and ac_done["itinerary"]["trip_numbers"] == ["CAP"], ac_done)

        # 4. restart durability (new Service + server on the same state file)
        server.shutdown(); server.server_close(); thread.join(timeout=5)
        service2 = Service(state_path=state_path)
        server2 = make_server("127.0.0.1", 0, service=service2)
        port2 = server2.server_address[1]
        thread2 = threading.Thread(target=server2.serve_forever, daemon=True)
        thread2.start()
        client2 = DemoClient(f"http://127.0.0.1:{port2}")
        status, restored = client2.get(f"/api/shuttle/bookings/{bid}")
        client.expect("completed booking survives restart",
                      status == 200 and restored["status"] == "completed"
                      and restored["booking_id"] == bid, restored)
        status, events = client2.get("/api/shuttle/events")
        seqs = [e["seq"] for e in events["events"]]
        client.expect("monotonic total-order event log survives restart",
                      seqs == sorted(seqs) and len(seqs) == len(set(seqs))
                      and len(seqs) >= 15, {"count": len(seqs)})
        server2.shutdown(); server2.server_close(); thread2.join(timeout=5)
    finally:
        server.shutdown()
        server.server_close()
        thread.join(timeout=5)
        if cleanup is not None:
            cleanup.cleanup()

    print()
    if client.failures:
        print(f"WALKTHROUGH FAILED: {len(client.failures)} check(s) failed")
        for failure in client.failures:
            print(" -", failure)
        return 1
    print("WALKTHROUGH OK: every scenario check passed; API usage is documented "
          "in SHUTTLE.md and covered by tests/test_shuttle.py.")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
