"""Wheelchair shuttle booking: HTTP surface and the full operational closure.

The suite exercises the real HTTP server over an ephemeral port with a
durable JSON state file per test (same pattern as test_fulfillment.py).  A real
issued tactile foldout is published through the existing leaflet service and
every platform guidance binding names its issue number, orientation and sign
marker, so the pages returned on itinerary legs are the layout engine's actual
pages.

Covers: timetable registration/all-or-nothing/fixed-day validation and foldout
page resolution; the arrival -> fewest-trips -> lexicographic tie-break;
per-adjacent-pair wheelchair capacity and FIFO atomic refill; suspension
half-open intervals, independent revocation and boarded-leg immunity; missed
boarding with boarded-prefix continuation; the 5-minute transfer and 3-trip
limits; boarding version/segment rules; cancellation eligibility; completion;
idempotency; restart durability; and concurrent ordering invariants.

Run:
    python3 -m unittest tests.test_shuttle -v
or from /workspace:
    python3 -m unittest discover -s tests -v
"""

from __future__ import annotations

import json
import tempfile
import threading
import unittest
import urllib.error
import urllib.request
from pathlib import Path

import sys

ROOT = Path(__file__).resolve().parent.parent
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

from support import SAMPLE_TABLES, face_payloads, sample_route  # noqa: E402

from tactile.server import make_server  # noqa: E402
from tactile.service import Service  # noqa: E402


def publish_issue(service: Service) -> str:
    """Publish the built-in sample leaflet and return its issue number."""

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


def stop(
    station: str,
    platform: str,
    *,
    minute: int | None = None,
    arrive: int | None = None,
    depart: int | None = None,
    sign: str = "L_platform_gate",
    orientation: str = "origin",
    issue: str,
) -> dict:
    data: dict = {"station": station, "platform": platform,
                  "guide": guide(issue, sign, orientation)}
    if minute is not None:
        data["minute"] = minute
    else:
        if arrive is not None:
            data["arrive_minute"] = arrive
        if depart is not None:
            data["depart_minute"] = depart
    return data


def standard_timetable(issue: str, day: str = "2026-12-02") -> dict:
    """Seven-trip network around 中央站 / 会展中心 / 市民广场 / 机场."""

    return {
        "day": day,
        "trips": [
            {
                "trip_no": "W1", "wheelchair_capacity": 2,
                "stops": [
                    stop("中央站", "P-CEN-N", arrive=480, depart=482,
                         sign="L_platform_north", issue=issue),
                    stop("会展中心", "P-EXPO", arrive=490, depart=492,
                         sign="L_concourse", issue=issue),
                    stop("市民广场", "P-CIVIC", arrive=500, depart=502,
                         sign="L_platform_gate", issue=issue),
                    stop("机场", "P-AIR", arrive=512, sign="L_arrive", issue=issue),
                ],
            },
            {
                "trip_no": "W2", "wheelchair_capacity": 1,
                "stops": [
                    stop("中央站", "P-CEN-S", arrive=485, depart=487,
                         sign="L_platform_south", issue=issue),
                    stop("市民广场", "P-CIVIC", arrive=505, depart=507,
                         sign="L_platform_gate", issue=issue),
                    stop("机场", "P-AIR", arrive=518, sign="L_arrive", issue=issue),
                ],
            },
            {
                "trip_no": "W3", "wheelchair_capacity": 1,
                "stops": [
                    stop("中央站", "P-CEN-N", arrive=470, depart=472,
                         sign="L_platform_north", issue=issue),
                    stop("会展中心", "P-EXPO", arrive=480, depart=482,
                         sign="L_concourse", issue=issue),
                ],
            },
            {
                "trip_no": "W4", "wheelchair_capacity": 2,
                "stops": [
                    stop("会展中心", "P-EXPO", arrive=495, depart=497,
                         sign="L_concourse", issue=issue),
                    stop("市民广场", "P-CIVIC", arrive=505, depart=507,
                         sign="L_platform_gate", issue=issue),
                    stop("机场", "P-AIR", arrive=520, sign="L_arrive", issue=issue),
                ],
            },
            {
                "trip_no": "W5", "wheelchair_capacity": 1,
                "stops": [
                    stop("市民广场", "P-CIVIC", arrive=510, depart=512,
                         sign="L_platform_gate", issue=issue),
                    stop("机场", "P-AIR", arrive=525, sign="L_arrive", issue=issue),
                ],
            },
            {
                "trip_no": "W6", "wheelchair_capacity": 2,
                "stops": [
                    stop("中央站", "P-CEN-N", arrive=540, depart=542,
                         sign="L_platform_north", issue=issue),
                    stop("机场", "P-AIR", arrive=560, sign="L_arrive", issue=issue),
                ],
            },
            {
                "trip_no": "W8", "wheelchair_capacity": 2,
                "stops": [
                    stop("会展中心", "P-EXPO", arrive=505, depart=510,
                         sign="L_concourse", issue=issue),
                    stop("机场", "P-AIR", arrive=530, sign="L_arrive", issue=issue),
                ],
            },
        ],
    }


def chain_day_timetable(issue: str, day: str) -> dict:
    """O -> X via W3, X -> D via W4 (gap 17) and W8 (later alternative)."""

    return {"trips": [
        {"trip_no": "W3", "wheelchair_capacity": 2, "stops": [
            stop("O站", "PO", minute=472, sign="L_platform_north", issue=issue),
            stop("X站", "PX", arrive=480, depart=480, sign="L_concourse", issue=issue)]},
        {"trip_no": "W4", "wheelchair_capacity": 1, "stops": [
            stop("X站", "PX2", arrive=497, depart=497, sign="L_concourse", issue=issue),
            stop("D站", "PD", minute=520, sign="L_arrive", issue=issue)]},
        {"trip_no": "W8", "wheelchair_capacity": 2, "stops": [
            stop("X站", "PX3", arrive=510, depart=510, sign="L_concourse", issue=issue),
            stop("D站", "PD", minute=530, sign="L_arrive", issue=issue)]},
    ]}


class ShuttleCase(unittest.TestCase):
    def setUp(self) -> None:
        self.state_dir = tempfile.TemporaryDirectory()
        self.state_path = str(Path(self.state_dir.name) / "state.json")
        self.service = Service(state_path=self.state_path)
        self.issue = publish_issue(self.service)
        self.server = make_server("127.0.0.1", 0, service=self.service)
        self.port = self.server.server_address[1]
        self.thread = threading.Thread(target=self.server.serve_forever, daemon=True)
        self.thread.start()
        self.base = f"http://127.0.0.1:{self.port}"

    def tearDown(self) -> None:
        self.server.shutdown()
        self.server.server_close()
        self.thread.join(timeout=5)
        self.state_dir.cleanup()

    def restart(self) -> None:
        self.server.shutdown()
        self.server.server_close()
        self.thread.join(timeout=5)
        self.service = Service(state_path=self.state_path)
        self.server = make_server("127.0.0.1", 0, service=self.service)
        self.port = self.server.server_address[1]
        self.thread = threading.Thread(target=self.server.serve_forever, daemon=True)
        self.thread.start()
        self.base = f"http://127.0.0.1:{self.port}"

    def call(self, method: str, path: str, body=None, key: str | None = None):
        data = None if body is None else json.dumps(body).encode("utf-8")
        headers = {"Content-Type": "application/json"}
        if key is not None:
            headers["Idempotency-Key"] = key
        request = urllib.request.Request(
            self.base + path, data=data, method=method, headers=headers
        )
        try:
            with urllib.request.urlopen(request, timeout=10) as response:
                return response.status, json.loads(response.read().decode("utf-8"))
        except urllib.error.HTTPError as error:
            return error.code, json.loads(error.read().decode("utf-8"))

    def register_standard(self, day: str = "2026-12-02", *, expect: int = 201):
        status, body = self.call(
            "POST", f"/api/shuttle/days/{day}/timetable",
            standard_timetable(self.issue, day),
        )
        self.assertEqual(status, expect, body)
        return body

    def page(self, sign: str, orientation: str = "origin") -> int:
        read = self.service.store.read_issue(
            self.issue, orientation=orientation, page=None, marker=sign
        )
        return read["marker"]["page"]

    def book_cen_air(self, day: str = "2026-12-02", **over):
        body = {
            "origin_station": "中央站", "destination_station": "机场",
            "earliest_minute": 470, "wheelchairs": 1,
        }
        body.update(over)
        status, booking = self.call(
            "POST", f"/api/shuttle/days/{day}/bookings", body
        )
        self.assertEqual(status, 201, booking)
        return booking

    def clock(self, day: str, **body):
        status, result = self.call("POST", f"/api/shuttle/days/{day}/clock", body)
        self.assertEqual(status, 200, result)
        return result

    def suspend(self, day: str, platform: str, start: int, end: int, **extra):
        body = {"platform": platform, "start_minute": start, "end_minute": end}
        body.update(extra)
        status, result = self.call(
            "POST", f"/api/shuttle/days/{day}/suspensions", body
        )
        self.assertEqual(status, 201, result)
        return result

    def revoke(self, day: str, sid: str, *, expect: int = 200):
        status, result = self.call(
            "POST", f"/api/shuttle/days/{day}/suspensions/{sid}/revoke", {}
        )
        self.assertEqual(status, expect, result)
        return status, result

    def register_dual_direct(self, day: str = "2026-12-06") -> dict:
        """Two O->D direct trips on distinct platforms with fixed pages."""

        payload = {"trips": [
            {"trip_no": "W1", "wheelchair_capacity": 2, "stops": [
                stop("O站", "PO", arrive=480, depart=482,
                     sign="L_platform_north", issue=self.issue),
                stop("D站", "PD", arrive=512, sign="L_arrive", issue=self.issue)]},
            {"trip_no": "W2", "wheelchair_capacity": 2, "stops": [
                stop("O站", "PQ", arrive=485, depart=487,
                     sign="L_platform_south", issue=self.issue),
                stop("D站", "PD", arrive=518, sign="L_arrive", issue=self.issue)]},
        ]}
        status, body = self.call(
            "POST", f"/api/shuttle/days/{day}/timetable", payload
        )
        self.assertEqual(status, 201, body)
        return payload

    def board(self, bid: str, segment_id: str, version: int, *, expect: int = 200,
              key: str | None = None):
        return self.call(
            "POST", f"/api/shuttle/bookings/{bid}/board",
            {"segment_id": segment_id, "version": version}, key=key,
        )

    def get_booking(self, bid: str):
        status, body = self.call("GET", f"/api/shuttle/bookings/{bid}")
        self.assertEqual(status, 200, body)
        return body


class SchemaAndValidationTests(ShuttleCase):
    def test_health_schema_and_index(self):
        status, health = self.call("GET", "/health")
        self.assertEqual((status, health), (200, {"status": "ok"}))
        status, schema = self.call("GET", "/api/shuttle/schema")
        self.assertEqual(status, 200)
        self.assertIn("ordering", schema["rules"])
        self.assertIn("recovery", schema["rules"])
        status, index = self.call("GET", "/api/shuttle")
        self.assertEqual(status, 200)
        self.assertTrue(any("/bookings/{booking_id}/board" in e for e in index["endpoints"]))

    def test_timetable_registration_returns_real_foldout_pages(self):
        body = self.register_standard()
        self.assertEqual(body["timetable"]["trip_count"], 7)
        self.assertEqual(body["clock_minute"], 0)

        status, tt = self.call("GET", "/api/shuttle/days/2026-12-02/timetable")
        self.assertEqual(status, 200)
        self.assertEqual(len(tt["timetable"]["trips"]), 7)

        booking = self.book_cen_air()
        self.assertEqual(booking["status"], "booked")
        self.assertEqual(booking["version"], 1)
        self.assertEqual(booking["itinerary"]["trip_numbers"], ["W1"])
        seg = booking["reserved_segments"][0]
        self.assertEqual(seg["trip_no"], "W1")
        self.assertEqual((seg["board_stop_seq"], seg["alight_stop_seq"]), (0, 3))
        self.assertEqual(seg["boarding"]["platform"], "P-CEN-N")
        self.assertEqual(seg["alighting"]["platform"], "P-AIR")
        # Pages are the layout engine's actual pages for the bound markers.
        self.assertEqual(seg["boarding"]["guide"]["page"], self.page("L_platform_north"))
        self.assertEqual(seg["alighting"]["guide"]["page"], self.page("L_arrive"))
        self.assertEqual(seg["boarding"]["guide"]["page"], 2)
        self.assertEqual(seg["alighting"]["guide"]["page"], 3)
        self.assertEqual(seg["boarding"]["guide"]["issue"], self.issue)
        self.assertEqual(seg["boarding"]["guide"]["orientation"], "origin")

    def test_guide_binding_must_resolve_and_registration_is_atomic(self):
        bad_sign = standard_timetable(self.issue, "2026-12-20")
        bad_sign["trips"][0]["stops"][0]["guide"]["sign"] = "L_DOES_NOT_EXIST"
        status, body = self.call(
            "POST", "/api/shuttle/days/2026-12-20/timetable", bad_sign
        )
        self.assertEqual(status, 422)
        self.assertEqual(body["error"]["code"], "guide_unresolved")
        self.assertEqual(body["error"]["details"][0]["reason"], "guide_unresolved")
        # Nothing was stored.
        status, _ = self.call("GET", "/api/shuttle/days/2026-12-20")
        self.assertEqual(status, 404)

        bad_issue = standard_timetable(self.issue, "2026-12-21")
        bad_issue["trips"][0]["stops"][0]["guide"]["issue"] = "NO-SUCH-ISSUE-000"
        status, body = self.call(
            "POST", "/api/shuttle/days/2026-12-21/timetable", bad_issue
        )
        self.assertEqual(status, 422)
        self.assertEqual(body["error"]["details"][0]["cause_code"], "not_found")

    def test_timetable_shape_validation_and_fixed_day(self):
        self.register_standard()
        # Duplicate registration is refused: the enabled timetable is fixed.
        status, body = self.call(
            "POST", "/api/shuttle/days/2026-12-02/timetable",
            standard_timetable(self.issue),
        )
        self.assertEqual(status, 409)
        self.assertEqual(body["error"]["code"], "timetable_already_enabled")

        # Duplicate trip number.
        dup = standard_timetable(self.issue, "2026-12-22")
        dup["trips"][1]["trip_no"] = "W1"
        status, body = self.call(
            "POST", "/api/shuttle/days/2026-12-22/timetable", dup
        )
        self.assertEqual(status, 400)
        self.assertIn("duplicate trip number", body["error"]["message"])

        # Non-decreasing times.
        bad_time = standard_timetable(self.issue, "2026-12-23")
        bad_time["trips"][0]["stops"][2]["arrive_minute"] = 600
        status, body = self.call(
            "POST", "/api/shuttle/days/2026-12-23/timetable", bad_time
        )
        self.assertEqual(status, 400)

        # Unknown orientation.
        bad_ori = standard_timetable(self.issue, "2026-12-24")
        bad_ori["trips"][0]["stops"][0]["guide"]["orientation"] = "sideways"
        status, body = self.call(
            "POST", "/api/shuttle/days/2026-12-24/timetable", bad_ori
        )
        self.assertEqual(status, 400)

        # Bad day format.
        status, body = self.call(
            "POST", "/api/shuttle/not-a-date/timetable",
            standard_timetable(self.issue, "not-a-date"),
        )
        self.assertEqual(status, 400)

    def test_booking_request_validation(self):
        self.register_standard()
        cases = [
            ({"origin_station": "中央站", "destination_station": "中央站",
              "earliest_minute": 470, "wheelchairs": 1}, "same station"),
            ({"origin_station": "月亮站", "destination_station": "机场",
              "earliest_minute": 470, "wheelchairs": 1}, "unknown station"),
            ({"origin_station": "中央站", "destination_station": "机场",
              "earliest_minute": 470, "wheelchairs": 0}, "wheelchairs"),
            ({"origin_station": "中央站", "destination_station": "机场",
              "earliest_minute": 1500, "wheelchairs": 1}, "earliest"),
            ({"origin_station": "中央站", "destination_station": "机场",
              "wheelchairs": 1}, "earliest missing"),
        ]
        for payload, label in cases:
            status, body = self.call(
                "POST", "/api/shuttle/days/2026-12-02/bookings", payload
            )
            self.assertEqual(status, 400, (label, body))

        # Malformed day is a 400 even before timetable lookup.
        status, body = self.call(
            "POST", "/api/shuttle/days/2026-13-01/bookings",
            {"origin_station": "中央站", "destination_station": "机场",
             "earliest_minute": 470, "wheelchairs": 1},
        )
        self.assertEqual(status, 400)

        # A valid day with no enabled timetable is a 404.
        status, body = self.call(
            "POST", "/api/shuttle/days/2026-12-15/bookings",
            {"origin_station": "中央站", "destination_station": "机场",
             "earliest_minute": 470, "wheelchairs": 1},
        )
        self.assertEqual(status, 404)
        self.assertEqual(body["error"]["code"], "operating_day_not_found")


class OrderingTests(ShuttleCase):
    def _network_day(self, day: str, trips: list[dict]) -> None:
        status, body = self.call(
            "POST", f"/api/shuttle/days/{day}/timetable", {"trips": trips}
        )
        self.assertEqual(status, 201, body)

    def _g(self, sign="L_arrive"):
        return guide(self.issue, sign)

    def test_earliest_arrival_wins(self):
        day = "2026-12-20"
        self._network_day(day, [
            {"trip_no": "FAST", "wheelchair_capacity": 2, "stops": [
                stop("O", "PO", minute=470, issue=self.issue, sign="L_platform_north"),
                stop("D", "PD", minute=500, issue=self.issue)]},
            {"trip_no": "SLOW", "wheelchair_capacity": 2, "stops": [
                stop("O", "PO2", minute=460, issue=self.issue, sign="L_platform_south"),
                stop("D", "PD", minute=540, issue=self.issue)]},
        ])
        status, booking = self.call(
            "POST", f"/api/shuttle/days/{day}/bookings",
            {"origin_station": "O", "destination_station": "D",
             "earliest_minute": 460, "wheelchairs": 1},
        )
        self.assertEqual(status, 201, booking)
        self.assertEqual([s["trip_no"] for s in booking["segments"]], ["FAST"])
        self.assertEqual(booking["itinerary"]["arrival_minute"], 500)

    def test_fewest_trips_wins_at_equal_arrival(self):
        day = "2026-12-21"
        self._network_day(day, [
            {"trip_no": "DIRECT", "wheelchair_capacity": 2, "stops": [
                stop("O", "P1", minute=490, issue=self.issue),
                stop("D", "PD", minute=520, issue=self.issue)]},
            {"trip_no": "H1", "wheelchair_capacity": 2, "stops": [
                stop("O", "P2", minute=470, issue=self.issue),
                stop("X", "PX", minute=480, issue=self.issue)]},
            {"trip_no": "H2", "wheelchair_capacity": 2, "stops": [
                stop("X", "PX2", minute=485, issue=self.issue),
                stop("D", "PD", minute=520, issue=self.issue)]},
        ])
        status, booking = self.call(
            "POST", f"/api/shuttle/days/{day}/bookings",
            {"origin_station": "O", "destination_station": "D",
             "earliest_minute": 0, "wheelchairs": 1},
        )
        self.assertEqual(status, 201, booking)
        self.assertEqual(booking["itinerary"]["trip_count"], 1)
        self.assertEqual([s["trip_no"] for s in booking["segments"]], ["DIRECT"])

    def test_lexicographic_trip_number_tiebreak(self):
        day = "2026-12-22"
        self._network_day(day, [
            {"trip_no": "TB", "wheelchair_capacity": 2, "stops": [
                stop("O", "P2", minute=490, issue=self.issue),
                stop("D", "PD", minute=520, issue=self.issue)]},
            {"trip_no": "TA", "wheelchair_capacity": 2, "stops": [
                stop("O", "P1", minute=485, issue=self.issue),
                stop("D", "PD", minute=520, issue=self.issue)]},
        ])
        status, booking = self.call(
            "POST", f"/api/shuttle/days/{day}/bookings",
            {"origin_station": "O", "destination_station": "D",
             "earliest_minute": 0, "wheelchairs": 1},
        )
        self.assertEqual(status, 201, booking)
        self.assertEqual([s["trip_no"] for s in booking["segments"]], ["TA"])

    def test_transfer_requires_five_minutes_and_max_three_legs(self):
        # Gap of 3 is infeasible via the early connector; the gap-5 connector wins.
        day = "2026-12-23"
        self._network_day(day, [
            {"trip_no": "T1", "wheelchair_capacity": 1, "stops": [
                stop("A", "PA", minute=480, issue=self.issue),
                stop("B", "PB", minute=490, issue=self.issue)]},
            {"trip_no": "T2EARLY", "wheelchair_capacity": 1, "stops": [
                stop("B", "PB2", minute=493, issue=self.issue),
                stop("C", "PC", minute=500, issue=self.issue)]},
            {"trip_no": "T2OK", "wheelchair_capacity": 1, "stops": [
                stop("B", "PB3", minute=495, issue=self.issue),
                stop("C", "PC", minute=505, issue=self.issue)]},
        ])
        status, booking = self.call(
            "POST", f"/api/shuttle/days/{day}/bookings",
            {"origin_station": "A", "destination_station": "C",
             "earliest_minute": 0, "wheelchairs": 1},
        )
        self.assertEqual(status, 201, booking)
        self.assertEqual([s["trip_no"] for s in booking["segments"]],
                         ["T1", "T2OK"])

        # A four-leg chain is beyond the max of three -> waitlist.
        day2 = "2026-12-24"
        self._network_day(day2, [
            {"trip_no": "T1", "wheelchair_capacity": 1, "stops": [
                stop("A", "PA", minute=480, issue=self.issue),
                stop("B", "PB", minute=490, issue=self.issue)]},
            {"trip_no": "T2", "wheelchair_capacity": 1, "stops": [
                stop("B", "PB", arrive=496, depart=496, issue=self.issue),
                stop("C", "PC", minute=506, issue=self.issue)]},
            {"trip_no": "T3", "wheelchair_capacity": 1, "stops": [
                stop("C", "PC", arrive=512, depart=512, issue=self.issue),
                stop("D", "PD", minute=522, issue=self.issue)]},
            {"trip_no": "T4", "wheelchair_capacity": 1, "stops": [
                stop("D", "PD", arrive=528, depart=528, issue=self.issue),
                stop("E", "PE", minute=538, issue=self.issue)]},
        ])
        status, four = self.call(
            "POST", f"/api/shuttle/days/{day2}/bookings",
            {"origin_station": "A", "destination_station": "E",
             "earliest_minute": 0, "wheelchairs": 1},
        )
        self.assertEqual(status, 201, four)
        self.assertEqual(four["status"], "waitlist")
        self.assertIsNone(four["itinerary"])
        # The same network can serve A->D with exactly three legs.
        status, three = self.call(
            "POST", f"/api/shuttle/days/{day2}/bookings",
            {"origin_station": "A", "destination_station": "D",
             "earliest_minute": 0, "wheelchairs": 1},
        )
        self.assertEqual(three["status"], "booked")
        self.assertEqual([s["trip_no"] for s in three["segments"]],
                         ["T1", "T2", "T3"])


class CapacityAndFifoTests(ShuttleCase):
    def _cap_day(self, day: str = "2026-12-30"):
        status, body = self.call(
            "POST", f"/api/shuttle/days/{day}/timetable",
            {"trips": [{"trip_no": "CAP", "wheelchair_capacity": 1, "stops": [
                stop("A", "PA", minute=480, issue=self.issue),
                stop("B", "PB", minute=490, issue=self.issue),
                stop("C", "PC", minute=500, issue=self.issue)]}]},
        )
        self.assertEqual(status, 201, body)
        return day

    def _book(self, day, origin, dest, n=1):
        status, b = self.call(
            "POST", f"/api/shuttle/days/{day}/bookings",
            {"origin_station": origin, "destination_station": dest,
             "earliest_minute": 0, "wheelchairs": n},
        )
        self.assertEqual(status, 201, b)
        return b

    def test_adjacent_pairs_accounted_separately_and_groups_together(self):
        day = self._cap_day()
        ab = self._book(day, "A", "B")   # occupies pair A-B only
        bc = self._book(day, "B", "C")   # occupies pair B-C only
        ac = self._book(day, "A", "C")   # needs both pairs
        self.assertEqual(ab["status"], "booked")
        self.assertEqual(bc["status"], "booked")
        self.assertEqual(ac["status"], "waitlist")
        # Cancel A->B frees pair 0; FIFO sweep completes B->C (already complete)
        # and A->C still lacks pair B-C held by B->C.
        status, cancelled = self.call(
            "POST", f"/api/shuttle/bookings/{ab['booking_id']}/cancel",
            {"reason": "changed plan"},
        )
        self.assertEqual(status, 200, cancelled)
        ac = self.get_booking(ac["booking_id"])
        self.assertEqual(ac["status"], "waitlist")
        # Cancel B->C frees pair 1; A->C is completed atomically.
        self.call("POST", f"/api/shuttle/bookings/{bc['booking_id']}/cancel", {})
        ac = self.get_booking(ac["booking_id"])
        self.assertEqual(ac["status"], "booked")
        self.assertEqual([s["trip_no"] for s in ac["segments"]], ["CAP"])
        self.assertEqual((ac["segments"][0]["board_stop_seq"],
                         ac["segments"][0]["alight_stop_seq"]), (0, 2))

    def test_fifo_order_and_no_partial_seat_holding(self):
        day = self._cap_day("2026-12-31")
        holder = self._book(day, "A", "B")      # holds pair 0
        waiter_ab = self._book(day, "A", "B")  # wants pair 0
        waiter_ac = self._book(day, "A", "C")  # wants pairs 0+1
        self.assertEqual(waiter_ab["status"], "waitlist")
        self.assertEqual(waiter_ac["status"], "waitlist")
        self.assertEqual(waiter_ab["segments"], [])
        self.assertEqual(waiter_ac["segments"], [])

        self.call("POST", f"/api/shuttle/bookings/{holder['booking_id']}/cancel", {})
        # Original order: waiter_ab is served first on the freed pair 0;
        # waiter_ac cannot be fully built and stays waitlist with no segments.
        waiter_ab = self.get_booking(waiter_ab["booking_id"])
        waiter_ac = self.get_booking(waiter_ac["booking_id"])
        self.assertEqual(waiter_ab["status"], "booked")
        self.assertEqual(waiter_ac["status"], "waitlist")
        self.assertEqual(waiter_ac["segments"], [])

        self.call("POST", f"/api/shuttle/bookings/{waiter_ab['booking_id']}/cancel", {})
        waiter_ac = self.get_booking(waiter_ac["booking_id"])
        self.assertEqual(waiter_ac["status"], "booked")

    def test_group_size_consumes_spaces_on_every_pair(self):
        day = self._cap_day("2026-12-28")
        # Capacity is 1 but the group needs 2 -> no itinerary ever fits.
        big = self._book(day, "A", "C", n=2)
        self.assertEqual(big["status"], "waitlist")
        # A capacity-2 trip accepts the same group.
        status, body = self.call(
            "POST", f"/api/shuttle/days/{day}/timetable",
            {"trips": [{"trip_no": "CAP2", "wheelchair_capacity": 2, "stops": [
                stop("A", "PA2", minute=481, issue=self.issue),
                stop("B", "PB2", minute=491, issue=self.issue),
                stop("C", "PC2", minute=501, issue=self.issue)]}]},
        )
        # Day already has a timetable -> fixed; use a fresh day instead.
        self.assertEqual(status, 409)
        day2 = "2026-12-27"
        status, _ = self.call(
            "POST", f"/api/shuttle/days/{day2}/timetable",
            {"trips": [{"trip_no": "CAP2", "wheelchair_capacity": 2, "stops": [
                stop("A", "PA", minute=480, issue=self.issue),
                stop("C", "PC", minute=500, issue=self.issue)]}]},
        )
        self.assertEqual(status, 201)
        status, big2 = self.call(
            "POST", f"/api/shuttle/days/{day2}/bookings",
            {"origin_station": "A", "destination_station": "C",
             "earliest_minute": 0, "wheelchairs": 2},
        )
        self.assertEqual(status, 201, big2)
        self.assertEqual(big2["status"], "booked")
        self.assertEqual(big2["reserved_segments"][0]["wheelchairs"], 2)


class SuspensionTests(ShuttleCase):
    def test_suspension_replans_unboarded_leg_and_bumps_version(self):
        day = "2026-12-06"
        self.register_dual_direct(day)
        status, booking = self.call(
            "POST", f"/api/shuttle/days/{day}/bookings",
            {"origin_station": "O站", "destination_station": "D站",
             "earliest_minute": 470, "wheelchairs": 1},
        )
        self.assertEqual(status, 201, booking)
        bid = booking["booking_id"]
        old_sid = booking["current_segment_id"]
        self.assertEqual(booking["version"], 1)
        self.assertEqual(booking["reserved_segments"][0]["trip_no"], "W1")

        result = self.suspend(day, "PO", 480, 490,
                              reason="platform lift maintenance")
        self.assertIn(bid, result["changes"]["affected_bookings"])
        self.assertEqual(result["changes"]["reallocated"][0]["booking_id"], bid)

        updated = self.get_booking(bid)
        self.assertEqual(updated["status"], "booked")
        self.assertEqual(updated["version"], 2)
        new_seg = updated["reserved_segments"][0]
        self.assertEqual(new_seg["trip_no"], "W2")
        self.assertEqual(new_seg["boarding"]["platform"], "PQ")
        self.assertEqual(new_seg["boarding"]["minute"], 487)
        states = [(s["trip_no"], s["state"], s["released_reason"])
                  for s in updated["segments"]]
        self.assertIn(("W1", "released", "suspension"), states)
        self.assertEqual(updated["current_segment_id"], new_seg["segment_id"])

        # Old version + old segment cannot confirm after reconfiguration.
        status, body = self.board(bid, old_sid, 1)
        self.assertEqual(status, 409)
        self.assertEqual(body["error"]["code"], "stale_version")
        self.assertEqual(body["error"]["details"][0]["current_version"], 2)

        # Correct version + new segment at the departure minute confirms.
        self.clock(day, minute=487)
        status, boarded = self.board(bid, new_seg["segment_id"], 2)
        self.assertEqual(status, 200, boarded)
        self.assertEqual(boarded["status"], "in_progress")
        self.assertEqual(boarded["boarded_segments"][0]["segment_id"],
                         new_seg["segment_id"])
        self.clock(day, minute=518)
        done = self.get_booking(bid)
        self.assertEqual(done["status"], "completed")

    def test_interval_is_left_closed_right_open(self):
        for index, (start, end, blocks) in enumerate([
            (482, 490, True),   # exactly the boarding minute is covered
            (483, 490, False),  # boarding minute before the interval
            (480, 482, False),  # right-open end excludes the boarding minute
        ]):
            day = f"2026-12-{20 + index}"
            status, _ = self.call(
                "POST", f"/api/shuttle/days/{day}/timetable",
                {"trips": [{"trip_no": "T", "wheelchair_capacity": 1, "stops": [
                    stop("O", "P", minute=482, issue=self.issue),
                    stop("D", "Q", minute=500, issue=self.issue)]}]},
            )
            self.assertEqual(status, 201)
            status, booking = self.call(
                "POST", f"/api/shuttle/days/{day}/bookings",
                {"origin_station": "O", "destination_station": "D",
                 "earliest_minute": 0, "wheelchairs": 1},
            )
            self.assertEqual(status, 201)
            self.suspend(day, "P", start, end)
            after = self.get_booking(booking["booking_id"])
            if blocks:
                self.assertEqual(after["status"], "waitlist", (start, end, after))
            else:
                self.assertEqual(after["status"], "booked", (start, end, after))

    def test_boarded_leg_keeps_its_connection_under_later_suspension(self):
        self.register_standard()
        booking = self.book_cen_air()
        bid = booking["booking_id"]
        sid = booking["current_segment_id"]
        self.clock("2026-12-02", minute=482)
        status, boarded = self.board(bid, sid, 1)
        self.assertEqual(status, 200, boarded)

        # Suspensions covering both the boarded boarding minute and its alight
        # minute are recorded, but the boarded leg is untouched.
        self.suspend("2026-12-02", "P-CEN-N", 482, 490)
        self.suspend("2026-12-02", "P-AIR", 510, 520, reason="arrival platform")
        after = self.get_booking(bid)
        self.assertEqual(after["status"], "in_progress")
        self.assertEqual(after["version"], 1)
        self.assertEqual(after["current_segment_id"], None)
        self.assertEqual(len(after["boarded_segments"]), 1)
        self.assertEqual(after["boarded_segments"][0]["trip_no"], "W1")

        self.clock("2026-12-02", minute=512)
        done = self.get_booking(bid)
        self.assertEqual(done["status"], "completed")
        self.assertTrue(done["boarded_segments"][0]["arrived"])

    def test_revoking_one_record_lifts_only_its_own_effect(self):
        day = "2026-12-05"
        status, _ = self.call(
            "POST", f"/api/shuttle/days/{day}/timetable",
            {"trips": [
                {"trip_no": "W1", "wheelchair_capacity": 2, "stops": [
                    stop("O", "PO", arrive=480, depart=482, issue=self.issue,
                         sign="L_platform_north"),
                    stop("D", "PD", arrive=512, issue=self.issue)]},
                {"trip_no": "W2", "wheelchair_capacity": 2, "stops": [
                    stop("O", "PQ", arrive=485, depart=487, issue=self.issue,
                         sign="L_platform_south"),
                    stop("D", "PD", arrive=518, issue=self.issue)]},
            ]},
        )
        self.assertEqual(status, 201)
        status, booking = self.call(
            "POST", f"/api/shuttle/days/{day}/bookings",
            {"origin_station": "O", "destination_station": "D",
             "earliest_minute": 470, "wheelchairs": 1},
        )
        self.assertEqual(status, 201)
        bid = booking["booking_id"]

        s1 = self.suspend(day, "PO", 480, 490)["suspension"]["id"]
        updated = self.get_booking(bid)
        self.assertEqual(updated["reserved_segments"][0]["trip_no"], "W2")
        s2 = self.suspend(day, "PO", 481, 489)["suspension"]["id"]
        s3 = self.suspend(day, "PQ", 485, 490)["suspension"]["id"]
        updated = self.get_booking(bid)
        self.assertEqual(updated["status"], "waitlist")

        # Revoke only S1: S2 still blocks W1 and S3 blocks W2.
        self.revoke(day, s1)
        self.assertEqual(self.get_booking(bid)["status"], "waitlist")
        # Revoke S2: W1 is usable again (S3 only covers PQ/W2) -> rebook W1 v3.
        self.revoke(day, s2)
        updated = self.get_booking(bid)
        self.assertEqual(updated["status"], "booked")
        self.assertEqual(updated["version"], 3)
        self.assertEqual(updated["reserved_segments"][0]["trip_no"], "W1")
        # Revoke S3: the now-complete W1 reservation is preserved, not reoptimized.
        self.revoke(day, s3)
        updated = self.get_booking(bid)
        self.assertEqual(updated["status"], "booked")
        self.assertEqual(updated["version"], 3)
        self.assertEqual(updated["reserved_segments"][0]["trip_no"], "W1")

        # Unknown suspension and double revoke are rejected.
        status, body = self.revoke(day, "SP-9999", expect=404)
        self.assertEqual(body["error"]["code"], "suspension_not_found")
        status, body = self.call(
            "POST", f"/api/shuttle/days/{day}/suspensions/{s1}/revoke", {}
        )
        self.assertEqual(status, 409)
        self.assertEqual(body["error"]["code"], "suspension_already_revoked")

    def test_suspension_on_alighting_platform_blocks_unboarded_leg(self):
        self.register_standard()
        booking = self.book_cen_air()  # W1 alights P-AIR at 512
        # P-AIR interval covering 512 blocks the unboarded W1 leg.
        result = self.suspend("2026-12-02", "P-AIR", 511, 513)
        self.assertIn(booking["booking_id"], result["changes"]["affected_bookings"])
        updated = self.get_booking(booking["booking_id"])
        # W2 alights P-AIR at 518, outside [511,513); W2 becomes the replacement.
        self.assertEqual(updated["reserved_segments"][0]["trip_no"], "W2")


class MissedBoardingTests(ShuttleCase):
    def test_missed_first_leg_replans_from_origin(self):
        self.register_standard()
        booking = self.book_cen_air()
        bid = booking["booking_id"]
        old_sid = booking["current_segment_id"]

        result = self.clock("2026-12-02", minute=483)  # W1 departs 482
        self.assertIn(bid, result["changes"]["missed_bookings"])
        updated = self.get_booking(bid)
        self.assertEqual(updated["version"], 2)
        new_seg = updated["reserved_segments"][0]
        self.assertEqual(new_seg["trip_no"], "W2")
        self.assertEqual(new_seg["boarding"]["minute"], 487)
        old = next(s for s in updated["segments"] if s["segment_id"] == old_sid)
        self.assertEqual(old["state"], "released")
        self.assertEqual(old["released_reason"], "missed")

        status, body = self.board(bid, old_sid, 1)
        self.assertEqual(status, 409)
        self.assertEqual(body["error"]["code"], "stale_version")

        self.clock("2026-12-02", minute=487)
        status, boarded = self.board(bid, new_seg["segment_id"], 2)
        self.assertEqual(status, 200, boarded)
        self.clock("2026-12-02", minute=518)
        self.assertEqual(self.get_booking(bid)["status"], "completed")

    def test_missed_second_leg_keeps_boarded_prefix_and_continues(self):
        day = "2026-12-10"
        status, _ = self.call(
            "POST", f"/api/shuttle/days/{day}/timetable",
            chain_day_timetable(self.issue, day),
        )
        self.assertEqual(status, 201)
        status, booking = self.call(
            "POST", f"/api/shuttle/days/{day}/bookings",
            {"origin_station": "O站", "destination_station": "D站",
             "earliest_minute": 470, "wheelchairs": 1},
        )
        self.assertEqual(status, 201, booking)
        self.assertEqual([s["trip_no"] for s in booking["segments"]],
                         ["W3", "W4"])
        bid = booking["booking_id"]
        leg1 = booking["segments"][0]["segment_id"]
        leg2 = booking["segments"][1]["segment_id"]

        self.clock(day, minute=472)
        status, boarded = self.board(bid, leg1, 1)
        self.assertEqual(status, 200, boarded)

        # 498 is past W4's 497 departure; W3 arrives X at 480.
        result = self.clock(day, minute=498)
        self.assertIn(bid, result["changes"]["missed_bookings"])
        updated = self.get_booking(bid)
        self.assertEqual(updated["status"], "in_progress")
        self.assertEqual(updated["version"], 2)
        states = {s["trip_no"]: s for s in updated["segments"]}
        self.assertEqual(states["W3"]["state"], "boarded")
        self.assertTrue(states["W3"]["arrived"])
        self.assertEqual(states["W4"]["state"], "released")
        self.assertEqual(states["W4"]["released_reason"], "missed")
        self.assertEqual(states["W8"]["state"], "held")
        self.assertEqual(updated["current_next_segment"]["trip_no"], "W8")
        new_sid = updated["current_segment_id"]

        # Stale confirmation naming the old second leg and old version fails.
        status, body = self.board(bid, leg2, 1)
        self.assertEqual(status, 409)
        self.assertEqual(body["error"]["code"], "stale_version")

        self.clock(day, minute=510)
        status, continued = self.board(bid, new_sid, 2)
        self.assertEqual(status, 200, continued)
        self.clock(day, minute=530)
        done = self.get_booking(bid)
        self.assertEqual(done["status"], "completed")
        self.assertEqual(len(done["boarded_segments"]), 2)
        self.assertEqual([s["trip_no"] for s in done["boarded_segments"]],
                         ["W3", "W8"])


class BoardingAndCancellationTests(ShuttleCase):
    def test_boarding_must_name_current_segment_and_version(self):
        day = "2026-12-10"
        status, _ = self.call(
            "POST", f"/api/shuttle/days/{day}/timetable",
            chain_day_timetable(self.issue, day),
        )
        self.assertEqual(status, 201)
        status, booking = self.call(
            "POST", f"/api/shuttle/days/{day}/bookings",
            {"origin_station": "O站", "destination_station": "D站",
             "earliest_minute": 470, "wheelchairs": 1},
        )
        bid = booking["booking_id"]
        leg1 = booking["segments"][0]["segment_id"]
        leg2 = booking["segments"][1]["segment_id"]

        # Unknown segment.
        status, body = self.board(bid, "SG-999999", 1)
        self.assertEqual(status, 404)
        self.assertEqual(body["error"]["code"], "not_found")

        # Wrong version.
        status, body = self.board(bid, leg1, 99)
        self.assertEqual(status, 409)
        self.assertEqual(body["error"]["code"], "stale_version")

        # Naming the future second leg while leg 1 is current.
        status, body = self.board(bid, leg2, 1)
        self.assertEqual(status, 409)
        self.assertEqual(body["error"]["code"], "segment_not_next")

        # Correct confirmation at the departure minute, with the staff actor.
        self.clock(day, minute=472)
        status, ok = self.call(
            "POST", f"/api/shuttle/bookings/{bid}/board",
            {"segment_id": leg1, "version": 1, "actor": "station-staff-7"},
        )
        self.assertEqual(status, 200, ok)
        self.assertEqual(ok["boarded_segments"][0]["boarded_by"], "station-staff-7")

        # Re-confirming the same leg without an idempotency key is refused.
        status, body = self.board(bid, leg1, 1)
        self.assertEqual(status, 409)
        self.assertEqual(body["error"]["code"], "segment_not_boardable")

    def test_boarding_is_idempotent_under_key(self):
        self.register_standard()
        booking = self.book_cen_air()
        bid = booking["booking_id"]
        sid = booking["current_segment_id"]
        self.clock("2026-12-02", minute=482)
        payload = {"segment_id": sid, "version": 1}
        s1, r1 = self.call(
            "POST", f"/api/shuttle/bookings/{bid}/board", payload, key="board-key-1"
        )
        s2, r2 = self.call(
            "POST", f"/api/shuttle/bookings/{bid}/board", payload, key="board-key-1"
        )
        self.assertEqual((s1, s2), (200, 200))
        self.assertEqual(r1, r2)
        self.assertEqual(r2["boarded_segments"][0]["state"], "boarded")

    def test_cancel_before_boarding_releases_seats_and_refills(self):
        day = "2026-12-30"
        status, _ = self.call(
            "POST", f"/api/shuttle/days/{day}/timetable",
            {"trips": [{"trip_no": "CAP", "wheelchair_capacity": 1, "stops": [
                stop("A", "PA", minute=480, issue=self.issue),
                stop("B", "PB", minute=490, issue=self.issue)]}]},
        )
        self.assertEqual(status, 201)
        _, holder = self.call(
            "POST", f"/api/shuttle/days/{day}/bookings",
            {"origin_station": "A", "destination_station": "B",
             "earliest_minute": 0, "wheelchairs": 1},
        )
        _, waiter = self.call(
            "POST", f"/api/shuttle/days/{day}/bookings",
            {"origin_station": "A", "destination_station": "B",
             "earliest_minute": 0, "wheelchairs": 1},
        )
        self.assertEqual(waiter["status"], "waitlist")

        status, cancelled = self.call(
            "POST", f"/api/shuttle/bookings/{holder['booking_id']}/cancel",
            {"reason": "passenger no longer travels"},
        )
        self.assertEqual(status, 200, cancelled)
        self.assertEqual(cancelled["status"], "cancelled")
        self.assertEqual(cancelled["segments"][0]["state"], "released")
        self.assertEqual(cancelled["segments"][0]["released_reason"], "cancelled")

        waiter = self.get_booking(waiter["booking_id"])
        self.assertEqual(waiter["status"], "booked")

        status, body = self.call(
            "POST", f"/api/shuttle/bookings/{holder['booking_id']}/cancel", {}
        )
        self.assertEqual(status, 409)
        self.assertEqual(body["error"]["code"], "booking_already_cancelled")

    def test_cancel_while_riding_refused_but_allowed_after_previous_alight(self):
        day = "2026-12-10"
        status, _ = self.call(
            "POST", f"/api/shuttle/days/{day}/timetable",
            chain_day_timetable(self.issue, day),
        )
        self.assertEqual(status, 201)
        status, booking = self.call(
            "POST", f"/api/shuttle/days/{day}/bookings",
            {"origin_station": "O站", "destination_station": "D站",
             "earliest_minute": 470, "wheelchairs": 1},
        )
        bid = booking["booking_id"]
        leg1 = booking["segments"][0]["segment_id"]
        leg2 = booking["segments"][1]["segment_id"]

        self.clock(day, minute=472)
        self.board(bid, leg1, 1)
        # At 475 the group is still on W3 (alights X at 480).
        self.clock(day, minute=475)
        status, body = self.call(
            "POST", f"/api/shuttle/bookings/{bid}/cancel", {}
        )
        self.assertEqual(status, 409)
        self.assertEqual(body["error"]["code"], "cancel_not_allowed")

        # At 480 the previous leg's scheduled alighting time is reached; the
        # unperformed W4 leg can be cancelled and its seat released.
        self.clock(day, minute=480)
        status, cancelled = self.call(
            "POST", f"/api/shuttle/bookings/{bid}/cancel", {"reason": "stop here"}
        )
        self.assertEqual(status, 200, cancelled)
        self.assertEqual(cancelled["status"], "cancelled")
        kept = {s["trip_no"]: s for s in cancelled["segments"]}
        self.assertEqual(kept["W3"]["state"], "boarded")
        self.assertEqual(kept["W4"]["state"], "released")
        self.assertEqual(kept["W4"]["released_reason"], "cancelled")
        # Boarding after cancellation is refused.
        status, body = self.board(bid, leg2, 1)
        self.assertEqual(status, 409)
        self.assertEqual(body["error"]["code"], "booking_cancelled")

    def test_completed_booking_is_terminal(self):
        self.register_standard()
        booking = self.book_cen_air()
        bid = booking["booking_id"]
        sid = booking["current_segment_id"]
        self.clock("2026-12-02", minute=482)
        self.board(bid, sid, 1)
        self.clock("2026-12-02", minute=512)
        done = self.get_booking(bid)
        self.assertEqual(done["status"], "completed")
        status, body = self.call(
            "POST", f"/api/shuttle/bookings/{bid}/cancel", {}
        )
        self.assertEqual(status, 409)
        self.assertEqual(body["error"]["code"], "booking_completed")


class QueryAndIdempotencyTests(ShuttleCase):
    def test_query_reports_boarded_reserved_and_guidance(self):
        self.register_standard()
        booking = self.book_cen_air()
        bid = booking["booking_id"]
        sid = booking["current_segment_id"]

        status, listed = self.call("GET", "/api/shuttle/days/2026-12-02/bookings")
        self.assertEqual(status, 200)
        self.assertEqual([b["booking_id"] for b in listed["bookings"]], [bid])

        self.clock("2026-12-02", minute=482)
        self.board(bid, sid, 1)
        self.clock("2026-12-02", minute=490)  # W1 is between EXPO and CIVIC

        view = self.get_booking(bid)
        self.assertEqual(view["status"], "in_progress")
        self.assertEqual(len(view["boarded_segments"]), 1)
        self.assertEqual(view["reserved_segments"], [])
        boarded = view["boarded_segments"][0]
        self.assertFalse(boarded["arrived"])
        self.assertIn("page", boarded["boarding"]["guide"])
        self.assertIn("page", boarded["alighting"]["guide"])
        self.assertIsNone(view["current_next_segment"])

        status, body = self.call("GET", "/api/shuttle/bookings/BK-9999")
        self.assertEqual(status, 404)

    def test_booking_idempotency_key_replay_and_conflict(self):
        self.register_standard()
        payload = {
            "origin_station": "中央站", "destination_station": "机场",
            "earliest_minute": 470, "wheelchairs": 1,
        }
        s1, b1 = self.call(
            "POST", "/api/shuttle/days/2026-12-02/bookings", payload,
            key="booking-key-1",
        )
        s2, b2 = self.call(
            "POST", "/api/shuttle/days/2026-12-02/bookings", payload,
            key="booking-key-1",
        )
        self.assertEqual((s1, s2), (201, 201))
        self.assertEqual(b1["booking_id"], b2["booking_id"])

        different = dict(payload, wheelchairs=2)
        status, body = self.call(
            "POST", "/api/shuttle/days/2026-12-02/bookings", different,
            key="booking-key-1",
        )
        self.assertEqual(status, 409)
        self.assertEqual(body["error"]["code"], "idempotency_conflict")

    def test_clock_must_be_monotonic_and_accepts_delta(self):
        self.register_standard()
        r1 = self.clock("2026-12-02", advance=10)
        self.assertEqual(r1["clock_minute"], 10)
        r2 = self.clock("2026-12-02", minute=30)
        self.assertEqual(r2["clock_minute"], 30)
        status, body = self.call(
            "POST", "/api/shuttle/days/2026-12-02/clock", {"minute": 20}
        )
        self.assertEqual(status, 409)
        self.assertEqual(body["error"]["code"], "clock_rewind")
        status, body = self.call(
            "POST", "/api/shuttle/days/2026-12-02/clock", {"minute": 30, "advance": 5}
        )
        self.assertEqual(status, 400)


class DurabilityAndOrderingTests(ShuttleCase):
    def test_full_lifecycle_survives_restart(self):
        day = "2026-12-06"
        dual_payload = self.register_dual_direct(day)
        status, booking = self.call(
            "POST", f"/api/shuttle/days/{day}/bookings",
            {"origin_station": "O站", "destination_station": "D站",
             "earliest_minute": 470, "wheelchairs": 1},
        )
        self.assertEqual(status, 201, booking)
        bid = booking["booking_id"]
        old_sid = booking["current_segment_id"]
        self.assertEqual(booking["reserved_segments"][0]["trip_no"], "W1")

        # Restart immediately: the enabled timetable, issued foldout binding
        # and booking are all restored from the state file.
        self.restart()
        view = self.get_booking(bid)
        self.assertEqual(view["version"], 1)
        self.assertEqual(view["reserved_segments"][0]["segment_id"], old_sid)
        self.assertEqual(view["reserved_segments"][0]["boarding"]["guide"]["page"], 2)

        # Suspension drives a reconfiguration; then restart again.
        self.suspend(day, "PO", 480, 490)
        view = self.get_booking(bid)
        self.assertEqual(view["version"], 2)
        new_sid = view["current_segment_id"]
        self.assertEqual(view["reserved_segments"][0]["trip_no"], "W2")

        self.restart()
        view = self.get_booking(bid)
        self.assertEqual(view["version"], 2)
        self.assertEqual(view["current_segment_id"], new_sid)

        # The audit log is durable and ordered.
        status, events = self.call("GET", f"/api/shuttle/events?day={day}")
        self.assertEqual(status, 200)
        seqs = [e["seq"] for e in events["events"]]
        self.assertEqual(seqs, sorted(seqs))
        self.assertEqual(len(seqs), len(set(seqs)))
        kinds = [e["kind"] for e in events["events"]]
        self.assertIn("timetable.enabled", kinds)
        self.assertIn("booking.created", kinds)
        self.assertIn("suspension.registered", kinds)

        # Continue the lifecycle after restart.
        self.clock(day, minute=487)
        status, boarded = self.board(bid, new_sid, 2)
        self.assertEqual(status, 200, boarded)
        self.restart()
        view = self.get_booking(bid)
        self.assertEqual(view["status"], "in_progress")
        self.assertEqual(view["boarded_segments"][0]["trip_no"], "W2")
        self.clock(day, minute=518)
        self.assertEqual(self.get_booking(bid)["status"], "completed")

        # The fixed timetable cannot be re-registered after restart.
        status, body = self.call(
            "POST", f"/api/shuttle/days/{day}/timetable", dual_payload
        )
        self.assertEqual(status, 409)

    def test_concurrent_bookings_respect_capacity_and_event_order(self):
        day = "2026-12-08"
        status, _ = self.call(
            "POST", f"/api/shuttle/days/{day}/timetable",
            {"trips": [{"trip_no": "CAP", "wheelchair_capacity": 1, "stops": [
                stop("A", "PA", minute=600, issue=self.issue),
                stop("B", "PB", minute=620, issue=self.issue)]}]},
        )
        self.assertEqual(status, 201)

        results: list[tuple[int, dict]] = []
        barrier = threading.Barrier(12)

        def create_one():
            barrier.wait()
            results.append(self.call(
                "POST", f"/api/shuttle/days/{day}/bookings",
                {"origin_station": "A", "destination_station": "B",
                 "earliest_minute": 0, "wheelchairs": 1},
            ))

        threads = [threading.Thread(target=create_one) for _ in range(12)]
        for t in threads:
            t.start()
        for t in threads:
            t.join(timeout=15)

        self.assertEqual(len(results), 12)
        self.assertTrue(all(status == 201 for status, _ in results), results)

        status, day_view = self.call("GET", f"/api/shuttle/days/{day}")
        self.assertEqual(status, 200)
        active = [
            seg for booking in day_view["bookings"]
            for seg in booking["segments"]
            if seg["state"] in ("held", "boarded")
        ]
        # Pair 0 of CAP has capacity 1 and every booking needs exactly 1.
        occupied = sum(seg["wheelchairs"] for seg in active)
        self.assertLessEqual(occupied, 1)
        booked = [b for b in day_view["bookings"] if b["status"] == "booked"]
        self.assertEqual(len(booked), 1)

        status, events = self.call("GET", f"/api/shuttle/events?day={day}")
        seqs = [e["seq"] for e in events["events"]]
        self.assertEqual(seqs, sorted(seqs))
        self.assertEqual(len(seqs), len(set(seqs)))

    def test_board_and_clock_race_has_one_coherent_total_order(self):
        day = "2026-12-02"
        self.register_standard(day)
        booking = self.book_cen_air(day)
        bid = booking["booking_id"]
        sid = booking["current_segment_id"]  # W1 board 482, version 1

        outcomes: list[tuple[str, int, dict]] = []
        barrier = threading.Barrier(2)

        def confirm():
            barrier.wait()
            status, body = self.board(bid, sid, 1)
            outcomes.append(("board", status, body))

        def advance():
            barrier.wait()
            status, body = self.call(
                "POST", f"/api/shuttle/days/{day}/clock", {"minute": 483}
            )
            outcomes.append(("clock", status, body))

        t1 = threading.Thread(target=confirm)
        t2 = threading.Thread(target=advance)
        t1.start(); t2.start()
        t1.join(timeout=15); t2.join(timeout=15)

        board_outcomes = [o for o in outcomes if o[0] == "board"]
        clock_outcomes = [o for o in outcomes if o[0] == "clock"]
        self.assertEqual(len(board_outcomes), 1)
        self.assertEqual(len(clock_outcomes), 1)
        self.assertEqual(clock_outcomes[0][1], 200, clock_outcomes[0][2])
        board_status, board_body = board_outcomes[0][1], board_outcomes[0][2]
        view = self.get_booking(bid)

        # Exactly one of the two serialized orders must hold.
        if board_status == 200:
            # Confirmation committed first: W1 is boarded and stays valid.
            self.assertEqual(view["version"], 1)
            self.assertEqual(view["status"], "in_progress")
            self.assertEqual(view["boarded_segments"][0]["trip_no"], "W1")
            self.assertEqual(view["boarded_segments"][0]["state"], "boarded")
        else:
            # Clock advance committed first: W1 missed and reconfigured to W2.
            self.assertEqual(board_status, 409)
            self.assertEqual(board_body["error"]["code"], "stale_version")
            self.assertEqual(view["version"], 2)
            self.assertEqual(view["reserved_segments"][0]["trip_no"], "W2")
            w1 = next(s for s in view["segments"] if s["trip_no"] == "W1")
            self.assertEqual(w1["state"], "released")
            self.assertEqual(w1["released_reason"], "missed")


if __name__ == "__main__":
    unittest.main(verbosity=2)
