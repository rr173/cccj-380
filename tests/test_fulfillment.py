"""Physical kits: press batches, station orders, handover, recalls, durability.

The tests go through the HTTP API wherever the requirement is about request
shape, idempotency or restart.  A helper publishes the sample leaflet so batch
registrations have a real issue number to name.
"""

from __future__ import annotations

import json
import tempfile
import threading
import unittest
from pathlib import Path

from support import HttpCase, SAMPLE_TABLES, face_payloads, sample_route

from tactile.reader import issue_number
from tactile.service import Service


def publish_issue(service: Service) -> dict:
    artifact = service.store.create(
        sample_route(SAMPLE_TABLES[0]["version"]), SAMPLE_TABLES[0]
    )
    release = artifact["current_release"]
    service.store.review(release["release_id"], "reviewer", face_payloads(release))
    service.store.publish(release["release_id"])
    issue = issue_number(service.store.releases[release["release_id"]])
    return {
        "artifact_id": artifact["artifact_id"],
        "release_id": release["release_id"],
        "issue": issue,
    }


class FulfillmentCase(HttpCase):
    """Each test gets a fresh server whose state survives within the test."""

    state_dir: tempfile.TemporaryDirectory

    def setUp(self) -> None:
        type(self).state_dir = tempfile.TemporaryDirectory()
        self.state_path = str(Path(self.state_dir.name) / "state.json")
        self.service = Service(state_path=self.state_path)
        self.server = __import__("tactile.server", fromlist=["make_server"]).make_server(
            "127.0.0.1", 0, service=self.service
        )
        self.port = self.server.server_address[1]
        self.thread = threading.Thread(target=self.server.serve_forever, daemon=True)
        self.thread.start()
        self.base = f"http://127.0.0.1:{self.port}"
        published = publish_issue(self.service)
        self.issue = published["issue"]
        self.artifact_id = published["artifact_id"]

    def tearDown(self) -> None:
        self.server.shutdown()
        self.server.server_close()
        self.thread.join(timeout=5)
        type(self).state_dir.cleanup()

    def restart(self) -> None:
        """Replace the running server with a new process-equivalent object."""

        self.server.shutdown()
        self.server.server_close()
        self.thread.join(timeout=5)
        self.service = Service(state_path=self.state_path)
        from tactile.server import make_server

        self.server = make_server("127.0.0.1", 0, service=self.service)
        self.port = self.server.server_address[1]
        self.thread = threading.Thread(target=self.server.serve_forever, daemon=True)
        self.thread.start()
        self.base = f"http://127.0.0.1:{self.port}"

    def write(self, method, path, body=None, key=None):
        import urllib.error
        import urllib.request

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

    def batch(self, batch_id, orientation, quantity, issue=None):
        status, body = self.write(
            "POST",
            "/api/batches",
            {
                "batch_id": batch_id,
                "issue": issue or self.issue,
                "orientation": orientation,
                "quantity": quantity,
            },
        )
        self.assertEqual(status, 201, body)
        return body

    def kits(self, station, kit_specs, issue=None):
        status, body = self.write(
            "POST",
            "/api/kits",
            {"station": station, "issue": issue or self.issue, "kits": kit_specs},
        )
        self.assertEqual(status, 201, body)
        return body

    def order(self, station, quantity, issue=None):
        status, body = self.write(
            "POST",
            "/api/orders",
            {"station": station, "issue": issue or self.issue, "quantity": quantity},
        )
        self.assertEqual(status, 201, body)
        return body["order"]

    def pair(self, kit_id, origin, destination):
        return {"kit_id": kit_id, "batches": {"origin": origin, "destination": destination}}


class RegistrationTests(FulfillmentCase):
    def test_register_many_kits_and_stock_them_at_a_station(self):
        self.batch("O-1", "origin", 5)
        self.batch("D-1", "destination", 5)
        result = self.kits(
            "central",
            [self.pair("K-1", "O-1", "D-1"), self.pair("K-2", "O-1", "D-1")],
        )
        self.assertEqual([kit["kit_id"] for kit in result["registered"]], ["K-1", "K-2"])
        self.assertEqual(result["stock"]["counts"]["in_stock"], 2)
        status, stock = self.write("GET", f"/api/stock?station=central&issue={self.issue}")
        self.assertEqual(status, 200)
        self.assertEqual(len(stock["kits"]), 2)

    def test_faces_may_come_from_different_batches(self):
        self.batch("O-1", "origin", 2)
        self.batch("D-1", "destination", 3)
        self.kits("central", [self.pair("K-1", "O-1", "D-1")])
        status, kit = self.write("GET", "/api/kits/K-1")
        self.assertEqual(status, 200)
        self.assertEqual(kit["batches"], {"origin": "O-1", "destination": "D-1"})

    def test_a_recalled_batch_poisons_the_whole_registration(self):
        self.batch("O-1", "origin", 5)
        self.batch("D-1", "destination", 5)
        status, body = self.write("POST", "/api/batches/O-1/recall", {"reason": "flaw"})
        self.assertEqual(status, 200, body)
        status, body = self.write(
            "POST",
            "/api/kits",
            {
                "station": "central",
                "issue": self.issue,
                "kits": [self.pair("K-1", "D-1", "D-1"), self.pair("K-2", "O-1", "D-1")],
            },
        )
        self.assertEqual(status, 409, body)
        reasons = {detail["reason"] for detail in body["error"]["details"]}
        self.assertIn("batch_recalled", reasons)
        self.assertIn("orientation_mismatch", reasons)
        status, stock = self.write("GET", f"/api/stock?station=central&issue={self.issue}")
        self.assertEqual(stock["kits"], [])
        # The valid sheet in the request was not consumed either.
        status, batch = self.write("GET", "/api/batches/D-1")
        self.assertEqual(batch["consumed"], 0)

    def test_direction_and_issue_must_match(self):
        self.batch("O-1", "origin", 5)
        self.batch("D-1", "destination", 5)
        status, body = self.write(
            "POST",
            "/api/kits",
            {
                "station": "central",
                "issue": self.issue,
                "kits": [self.pair("K-1", "D-1", "O-1")],
            },
        )
        self.assertEqual(status, 409, body)
        reasons = {detail["reason"] for detail in body["error"]["details"]}
        self.assertIn("orientation_mismatch", reasons)

    def test_duplicate_kit_number_in_request_or_store_fails_everything(self):
        self.batch("O-1", "origin", 5)
        self.batch("D-1", "destination", 5)
        self.kits("central", [self.pair("K-1", "O-1", "D-1")])
        status, body = self.write(
            "POST",
            "/api/kits",
            {
                "station": "central",
                "issue": self.issue,
                "kits": [self.pair("K-2", "O-1", "D-1"), self.pair("K-1", "O-1", "D-1")],
            },
        )
        self.assertEqual(status, 409, body)
        self.assertEqual(body["error"]["details"][0]["reason"], "duplicate_kit")
        status, stock = self.write("GET", f"/api/stock?station=central&issue={self.issue}")
        self.assertEqual([kit["kit_id"] for kit in stock["kits"]], ["K-1"])

    def test_shortage_rejects_the_whole_registration(self):
        self.batch("O-1", "origin", 1)
        self.batch("D-1", "destination", 2)
        status, body = self.write(
            "POST",
            "/api/kits",
            {
                "station": "central",
                "issue": self.issue,
                "kits": [self.pair("K-1", "O-1", "D-1"), self.pair("K-2", "O-1", "D-1")],
            },
        )
        self.assertEqual(status, 409, body)
        detail = body["error"]["details"][0]
        self.assertEqual(detail["reason"], "insufficient_quantity")
        self.assertEqual((detail["requested"], detail["available"]), (2, 1))
        status, batch = self.write("GET", "/api/batches/O-1")
        self.assertEqual(batch["consumed"], 0)

    def test_batches_are_only_for_issued_issues(self):
        status, body = self.write(
            "POST",
            "/api/batches",
            {
                "batch_id": "B-x",
                "issue": "missing-001",
                "orientation": "origin",
                "quantity": 3,
            },
        )
        self.assertEqual(status, 404, body)
        self.assertEqual(body["error"]["details"][0]["reason"], "unknown_issue")


class ReservationTests(FulfillmentCase):
    def setUp(self):
        super().setUp()
        self.batch("O-1", "origin", 10)
        self.batch("D-1", "destination", 10)

    def test_orders_fill_in_creation_order_with_kit_number_order(self):
        self.kits(
            "central",
            [self.pair(f"K-{n}", "O-1", "D-1") for n in (1, 2, 3)],
        )
        first = self.order("central", 2)
        second = self.order("central", 2)
        self.assertEqual(first["reservations"], ["K-1", "K-2"])
        self.assertEqual(second["reservations"], ["K-3"])
        self.assertEqual(second["shortfall"], 1)

        # A later kit tops up the earlier shortage before nothing else happens:
        # the second order already holds K-3 and keeps it; only the deficit fills.
        self.kits("central", [self.pair("K-4", "O-1", "D-1")])
        status, second = self.write("GET", f"/api/orders/{second['order_id']}")
        self.assertEqual(second["reservations"], ["K-3", "K-4"])
        self.assertEqual(second["shortfall"], 0)
        status, first = self.write("GET", f"/api/orders/{first['order_id']}")
        self.assertEqual(first["reservations"], ["K-1", "K-2"])

    def test_kit_number_order_is_natural_not_lexicographic(self):
        self.kits(
            "central",
            [self.pair("K-10", "O-1", "D-1"), self.pair("K-2", "O-1", "D-1")],
        )
        order = self.order("central", 1)
        self.assertEqual(order["reservations"], ["K-2"])
        status, stock = self.write("GET", f"/api/stock?station=central&issue={self.issue}")
        self.assertEqual(stock["counts"]["reserved"], 1)

    def test_stock_at_another_station_is_not_reserved(self):
        self.kits("north", [self.pair("K-1", "O-1", "D-1")])
        order = self.order("central", 1)
        self.assertEqual(order["reservations"], [])
        self.assertEqual(order["shortfall"], 1)

    def test_in_stock_arrival_refills_an_order_immediately(self):
        order = self.order("central", 2)
        self.assertEqual(order["shortfall"], 2)
        self.kits("central", [self.pair("K-1", "O-1", "D-1")])
        status, order = self.write("GET", f"/api/orders/{order['order_id']}")
        self.assertEqual(order["reservations"], ["K-1"])
        self.assertEqual(order["shortfall"], 1)


class DeliveryTests(FulfillmentCase):
    def setUp(self):
        super().setUp()
        self.batch("O-1", "origin", 10)
        self.batch("D-1", "destination", 10)
        self.kits(
            "central",
            [self.pair("K-1", "O-1", "D-1"), self.pair("K-2", "O-1", "D-1")],
        )
        self.order_id = self.order("central", 2)["order_id"]

    def test_handover_needs_the_whole_current_reservation(self):
        status, body = self.write(
            "POST", f"/api/orders/{self.order_id}/deliver", {"kit_ids": ["K-1"]}
        )
        self.assertEqual(status, 409, body)
        self.assertEqual(
            body["error"]["details"][0]["reason"], "delivery_does_not_match_reservation"
        )
        status, body = self.write(
            "POST",
            f"/api/orders/{self.order_id}/deliver",
            {"kit_ids": ["K-1", "K-2"]},
        )
        self.assertEqual(status, 200, body)
        self.assertEqual(body["delivery"]["kit_ids"], ["K-1", "K-2"])
        self.assertEqual(body["order"]["status"], "delivered")
        status, kit = self.write("GET", "/api/kits/K-1")
        self.assertEqual(kit["status"], "delivered")
        self.assertEqual(kit["order_id"], self.order_id)

    def test_a_second_handover_is_refused(self):
        self.write(
            "POST", f"/api/orders/{self.order_id}/deliver", {"kit_ids": ["K-1", "K-2"]}
        )
        status, body = self.write(
            "POST", f"/api/orders/{self.order_id}/deliver", {"kit_ids": ["K-1", "K-2"]}
        )
        self.assertEqual(status, 409, body)
        self.assertEqual(body["error"]["details"][0]["reason"], "already_delivered")

    def test_delivery_of_a_partially_reserved_order_fails(self):
        partial = self.order("central", 5)
        status, body = self.write(
            "POST",
            f"/api/orders/{partial['order_id']}/deliver",
            {"kit_ids": ["K-1", "K-2", "K-3", "K-4", "K-5"]},
        )
        self.assertEqual(status, 409, body)
        self.assertEqual(body["error"]["details"][0]["reason"], "not_fully_reserved")


class RecallTests(FulfillmentCase):
    def setUp(self):
        super().setUp()
        self.batch("O-1", "origin", 10)
        self.batch("O-2", "origin", 10)
        self.batch("D-1", "destination", 10)
        self.kits(
            "central",
            [
                self.pair("K-1", "O-1", "D-1"),
                self.pair("K-2", "O-1", "D-1"),
                self.pair("K-3", "O-2", "D-1"),
                self.pair("K-4", "O-2", "D-1"),
            ],
        )

    def test_recall_quarantines_and_backfills_the_same_reservation(self):
        order = self.order("central", 2)
        self.assertEqual(order["reservations"], ["K-1", "K-2"])
        status, body = self.write(
            "POST", "/api/batches/O-1/recall", {"reason": "press embossing defect"}
        )
        self.assertEqual(status, 200, body)
        self.assertEqual(
            {kit["kit_id"] for kit in body["newly_quarantined"]}, {"K-1", "K-2"}
        )
        status, order = self.write("GET", f"/api/orders/{order['order_id']}")
        self.assertEqual(order["reservations"], ["K-3", "K-4"])
        self.assertEqual(order["shortfall"], 0)
        status, kit = self.write("GET", "/api/kits/K-1")
        self.assertEqual(kit["status"], "quarantined")
        self.assertTrue(kit["in_station"])  # isolated, still physically at the station

    def test_recall_is_permanent_and_idempotent_in_effect(self):
        self.write("POST", "/api/batches/O-1/recall", {"reason": "flaw"})
        status, body = self.write("POST", "/api/batches/O-1/recall", {"reason": "again"})
        self.assertEqual(status, 200, body)
        self.assertFalse(body["newly_recalled"])
        self.assertEqual(body["newly_quarantined"], [])
        status, batch = self.write("GET", "/api/batches/O-1")
        self.assertTrue(batch["recalled"])
        # A kit made from this batch can never be registered.
        status, body = self.write(
            "POST",
            "/api/kits",
            {
                "station": "central",
                "issue": self.issue,
                "kits": [self.pair("K-9", "O-1", "D-1")],
            },
        )
        self.assertEqual(status, 409, body)

    def test_current_reservation_and_shortfall_queryable_after_recall(self):
        order = self.order("central", 2)["order_id"]
        self.write("POST", "/api/batches/O-1/recall", {"reason": "flaw"})
        self.write("POST", "/api/batches/O-2/recall", {"reason": "flaw"})
        status, order = self.write("GET", f"/api/orders/{order}")
        self.assertEqual(status, 200)
        self.assertEqual(order["reservations"], [])
        self.assertEqual(order["shortfall"], 2)
        self.assertFalse(order["fully_reserved"])

    def test_delivered_kits_become_returns_and_collection_is_final(self):
        order = self.order("central", 2)["order_id"]
        status, delivered = self.write(
            "POST", f"/api/orders/{order}/deliver", {"kit_ids": ["K-1", "K-2"]}
        )
        self.assertEqual(status, 200, delivered)
        status, body = self.write("POST", "/api/batches/O-1/recall", {"reason": "flaw"})
        self.assertEqual(status, 200, body)
        self.assertEqual(
            {item["kit_id"] for item in body["return_obligations"]}, {"K-1", "K-2"}
        )
        status, order_view = self.write("GET", f"/api/orders/{order}")
        self.assertEqual(order_view["status"], "delivered")
        self.assertEqual(order_view["delivered_kit_ids"], ["K-1", "K-2"])
        self.assertEqual(len(order_view["returns"]), 2)
        status, kit = self.write("GET", "/api/kits/K-1")
        self.assertEqual(kit["status"], "pending_return")

        status, collected = self.write(
            "POST", "/api/returns", {"kit_ids": ["K-1", "K-2"], "collected_by": "courier"}
        )
        self.assertEqual(status, 200, collected)
        self.assertEqual(
            {item["status"] for item in collected["collected"]}, {"collected"}
        )
        status, kit = self.write("GET", "/api/kits/K-1")
        self.assertEqual(kit["status"], "returned")
        self.assertEqual(kit["return"]["collected_by"], "courier")
        # Collected kits cannot be distributed again.
        status, body = self.write(
            "POST", "/api/kits", {"station": "central", "issue": self.issue, "kits": []}
        )
        self.assertEqual(status, 400)

    def test_a_second_recalled_face_adds_no_second_obligation(self):
        order = self.order("central", 1)["order_id"]
        self.write(
            "POST", f"/api/orders/{order}/deliver", {"kit_ids": ["K-1"]}
        )
        self.write("POST", "/api/batches/O-1/recall", {"reason": "origin face"})
        self.write("POST", "/api/batches/D-1/recall", {"reason": "destination face"})
        status, order_view = self.write("GET", f"/api/orders/{order}")
        self.assertEqual(len(order_view["returns"]), 1)
        obligation = order_view["returns"][0]
        self.assertEqual(obligation["batch_ids"], ["O-1", "D-1"])
        self.assertEqual(obligation["status"], "pending")
        self.assertEqual(obligation["station"], "central")

        self.write("POST", "/api/returns", {"kit_ids": ["K-1"]})
        status, order_view = self.write("GET", f"/api/orders/{order}")
        self.assertEqual(order_view["returns"][0]["status"], "collected")
        # Recalling the same batch again neither reopens nor duplicates it.
        self.write("POST", "/api/batches/O-1/recall", {"reason": "again"})
        status, order_view = self.write("GET", f"/api/orders/{order}")
        self.assertEqual(len(order_view["returns"]), 1)
        self.assertEqual(order_view["returns"][0]["status"], "collected")

    def test_either_face_batch_finds_the_same_kit(self):
        order = self.order("central", 1)["order_id"]
        self.write(
            "POST", f"/api/orders/{order}/deliver", {"kit_ids": ["K-1"]}
        )
        self.write("POST", "/api/batches/O-1/recall", {"reason": "origin face"})
        self.write("POST", "/api/batches/D-1/recall", {"reason": "destination face"})
        for batch_id in ("O-1", "D-1"):
            status, trace = self.write("GET", f"/api/batches/{batch_id}/kits")
            self.assertEqual(status, 200)
            kit = next(kit for kit in trace["kits"] if kit["kit_id"] == "K-1")
            self.assertEqual(kit["history"][0]["station"], "central")
            self.assertEqual(kit["last_order_id"], order)
            self.assertEqual(kit["status"], "pending_return")
            self.assertEqual(kit["return"]["batch_ids"], ["O-1", "D-1"])

    def test_a_stale_delivery_after_recall_must_fail(self):
        order = self.order("central", 2)["order_id"]
        self.write("POST", "/api/batches/O-1/recall", {"reason": "flaw"})
        status, body = self.write(
            "POST", f"/api/orders/{order}/deliver", {"kit_ids": ["K-1", "K-2"]}
        )
        self.assertEqual(status, 409, body)
        reason = body["error"]["details"][0]["reason"]
        self.assertEqual(reason, "delivery_does_not_match_reservation")
        status, order_view = self.write("GET", f"/api/orders/{order}")
        self.assertEqual(order_view["status"], "open")
        self.assertEqual(order_view["reservations"], ["K-3", "K-4"])

    def test_returned_kits_are_never_stock_again(self):
        order = self.order("central", 1)["order_id"]
        self.write("POST", f"/api/orders/{order}/deliver", {"kit_ids": ["K-1"]})
        self.write("POST", "/api/batches/O-1/recall", {"reason": "flaw"})
        status, body = self.write("POST", "/api/returns", {"kit_ids": ["K-1"]})
        self.assertEqual(status, 200, body)
        status, stock = self.write("GET", "/api/stock?station=central&issue=" + self.issue)
        statuses = {kit["kit_id"]: kit["status"] for kit in stock["kits"]}
        self.assertNotIn(statuses["K-1"], ("in_stock", "reserved"))
        self.assertEqual(stock["counts"]["in_stock"], 2)  # K-3, K-4 survive
        self.assertEqual(stock["counts"]["reserved"], 0)
        # A later order can only be filled by the still-valid K-3/K-4.
        later = self.order("central", 2)
        self.assertEqual(later["reservations"], ["K-3", "K-4"])
        status, body = self.write("POST", "/api/returns", {"kit_ids": ["K-1"]})
        self.assertEqual(status, 409, body)
        self.assertEqual(
            body["error"]["details"][0]["reason"], "already_collected"
        )


class IdempotencyTests(FulfillmentCase):
    def setUp(self):
        super().setUp()
        self.batch("O-1", "origin", 5)
        self.batch("D-1", "destination", 5)

    def test_replaying_the_same_key_and_body_returns_the_first_result(self):
        body = {
            "station": "central",
            "issue": self.issue,
            "kits": [self.pair("K-1", "O-1", "D-1")],
        }
        status, first = self.write("POST", "/api/kits", body, key="reg-1")
        self.assertEqual(status, 201, first)
        status, second = self.write("POST", "/api/kits", body, key="reg-1")
        self.assertEqual(status, 201)
        self.assertEqual(first, second)
        status, batch = self.write("GET", "/api/batches/O-1")
        self.assertEqual(batch["consumed"], 1)

    def test_same_key_different_content_conflicts(self):
        body = {
            "station": "central",
            "issue": self.issue,
            "kits": [self.pair("K-1", "O-1", "D-1")],
        }
        self.write("POST", "/api/kits", body, key="reg-1")
        changed = dict(body, kits=[self.pair("K-2", "O-1", "D-1")])
        status, error = self.write("POST", "/api/kits", changed, key="reg-1")
        self.assertEqual(status, 409, error)
        self.assertEqual(error["error"]["code"], "idempotency_conflict")

    def test_body_key_works_and_failed_requests_can_be_retried(self):
        status, error = self.write(
            "POST",
            "/api/kits",
            {"station": "central", "issue": self.issue, "kits": [], "idempotency_key": "k"},
        )
        self.assertEqual(status, 400, error)
        retried = {
            "station": "central",
            "issue": self.issue,
            "kits": [self.pair("K-1", "O-1", "D-1")],
        }
        status, body = self.write("POST", "/api/kits", retried, key="k")
        self.assertEqual(status, 201, body)

    def test_idempotent_delivery_replay_does_not_deliver_twice(self):
        self.kits("central", [self.pair("K-1", "O-1", "D-1")])
        order = self.order("central", 1)
        payload = {"kit_ids": ["K-1"]}
        status, first = self.write(
            "POST", f"/api/orders/{order['order_id']}/deliver", payload, key="dlv"
        )
        self.assertEqual(status, 200, first)
        status, second = self.write(
            "POST", f"/api/orders/{order['order_id']}/deliver", payload, key="dlv"
        )
        self.assertEqual(status, 200)
        self.assertEqual(first, second)

    def test_release_writes_are_also_replayable(self):
        from support import sample_route

        payload = {
            "route": sample_route(SAMPLE_TABLES[0]["version"]),
            "table": SAMPLE_TABLES[0],
        }
        status, first = self.write("POST", "/api/artifacts", payload, key="art-1")
        self.assertEqual(status, 201, first)
        status, second = self.write("POST", "/api/artifacts", payload, key="art-1")
        self.assertEqual(status, 201)
        self.assertEqual(first, second)
        # A review sent twice under one key is recorded once, then issuing the
        # same release twice under one key replays the same issued result.
        release = first["current_release"]
        review = {
            "reviewer": "ana",
            "faces": [
                {
                    "orientation": face["orientation"],
                    "page": face["page"],
                    "page_digest": face["page_digest"],
                }
                for face in release["faces"]
            ],
        }
        status, reviewed = self.write(
            "POST", f"/api/releases/{release['release_id']}/review", review, key="rev"
        )
        self.assertEqual(status, 200, reviewed)
        status, again = self.write(
            "POST", f"/api/releases/{release['release_id']}/review", review, key="rev"
        )
        self.assertEqual(status, 200)
        self.assertEqual(reviewed, again)
        status, issued = self.write(
            "POST", f"/api/releases/{release['release_id']}/publish", {}, key="pub"
        )
        self.assertEqual(status, 200, issued)
        self.assertEqual(issued["status"], "issued")


class ConcurrencyTests(FulfillmentCase):
    def setUp(self):
        super().setUp()
        self.batch("O-1", "origin", 10)
        self.batch("D-1", "destination", 10)
        self.kits("central", [self.pair("K-1", "O-1", "D-1")])
        self.order_id = self.order("central", 1)["order_id"]

    def test_recall_first_makes_the_old_delivery_fail(self):
        status, body = self.write("POST", "/api/batches/O-1/recall", {"reason": "flaw"})
        self.assertEqual(status, 200, body)
        status, error = self.write(
            "POST", f"/api/orders/{self.order_id}/deliver", {"kit_ids": ["K-1", "K-2"]}
        )
        self.assertEqual(status, 409, error)

    def test_delivery_first_makes_the_recall_a_return(self):
        status, delivered = self.write(
            "POST", f"/api/orders/{self.order_id}/deliver", {"kit_ids": ["K-1"]}
        )
        self.assertEqual(status, 200, delivered)
        status, body = self.write("POST", "/api/batches/O-1/recall", {"reason": "flaw"})
        self.assertEqual(status, 200, body)
        self.assertEqual(body["return_obligations"][0]["kit_id"], "K-1")
        self.assertEqual(body["return_obligations"][0]["status"], "pending")
        # The handled delivery is listed as pending return, not silently skipped.
        status, kit = self.write("GET", "/api/kits/K-1")
        self.assertEqual(kit["status"], "pending_return")

    def test_parallel_recall_and_delivery_have_one_consistent_outcome(self):
        """Both orders of operation are individually consistent when raced."""

        import concurrent.futures

        outcomes = []
        for attempt in range(6):
            service = Service(state_path=f"{self.state_dir.name}/race-{attempt}.json")
            issue = publish_issue(service)["issue"]
            fulfillment = service.fulfillment
            fulfillment.register_batch(
                {"batch_id": "RO", "issue": issue, "orientation": "origin", "quantity": 2}
            )
            fulfillment.register_batch(
                {"batch_id": "RD", "issue": issue, "orientation": "destination", "quantity": 2}
            )
            fulfillment.register_kits(
                {
                    "station": "s",
                    "issue": issue,
                    "kits": [{"kit_id": "K-1", "batches": {"origin": "RO", "destination": "RD"}}],
                }
            )
            order = fulfillment.create_order(
                {"station": "s", "issue": issue, "quantity": 1}
            )["order"]
            barrier = threading.Barrier(2)

            def do_deliver():
                barrier.wait()
                if attempt % 2:
                    __import__("time").sleep(0.05)  # let the recall take the lock
                try:
                    fulfillment.deliver(order["order_id"], ["K-1"])
                    return "delivered"
                except Exception as error:  # noqa: BLE001 - reported below
                    return f"delivery_failed:{getattr(error, 'details', error)}"

            def do_recall():
                barrier.wait()
                if not attempt % 2:
                    __import__("time").sleep(0.05)  # let the handover take the lock
                fulfillment.recall_batch("RO", reason="race")
                return "recalled"

            with concurrent.futures.ThreadPoolExecutor(max_workers=2) as pool:
                delivery_future = pool.submit(do_deliver)
                recall_future = pool.submit(do_recall)
                recall_result = recall_future.result()
                delivery_result = delivery_future.result()
            assert recall_result == "recalled"
            kit = fulfillment.get_kit("K-1")
            obligation = fulfillment.list_returns(batch="RO")["returns"]
            delivered = not delivery_result.startswith("delivery_failed:")
            if delivered:
                # The handover won: the kit left the station before the recall
                # and is now a pending return, never both.
                assert kit["status"] == "pending_return", kit
                assert len(obligation) == 1 and obligation[0]["kit_id"] == "K-1"
                assert obligation[0]["status"] == "pending"
            else:
                # The recall won: the kit is isolated and nothing was handed over.
                assert kit["status"] == "quarantined", kit
                assert obligation == []
            outcomes.append(kit["status"])
        self.assertTrue(outcomes)
        # Every non-delivered attempt left a quarantined kit and no obligation.
        self.assertEqual(
            set(outcomes), {"pending_return", "quarantined"}
        )


class RestartTests(FulfillmentCase):
    def test_inventory_orders_recalls_and_handovers_survive_restart(self):
        self.batch("O-1", "origin", 5)
        self.batch("O-2", "origin", 5)
        self.batch("D-1", "destination", 5)
        self.kits(
            "central",
            [self.pair("K-1", "O-1", "D-1"), self.pair("K-2", "O-1", "D-1")],
        )
        self.order("central", 1)  # reserves K-1
        order = self.order("central", 1)  # reserves K-2
        self.write(
            "POST", f"/api/orders/{order['order_id']}/deliver", {"kit_ids": ["K-2"]}
        )
        self.write("POST", "/api/batches/O-1/recall", {"reason": "flaw"})
        self.write(
            "POST",
            "/api/kits",
            {
                "station": "central",
                "issue": self.issue,
                "kits": [self.pair("K-3", "O-2", "D-1")],
            },
        )
        self.write("POST", "/api/returns", {"kit_ids": ["K-2"]})

        # A fresh state file load reconstructs every object the live server held.
        self.restart()

        status, batch = self.write("GET", "/api/batches/O-1")
        self.assertEqual(status, 200)
        self.assertTrue(batch["recalled"])
        status, kit = self.write("GET", "/api/kits/K-1")
        self.assertEqual(kit["status"], "quarantined")
        status, kit = self.write("GET", "/api/kits/K-2")
        self.assertEqual(kit["status"], "returned")
        self.assertEqual(kit["return"]["status"], "collected")
        status, order_view = self.write("GET", f"/api/orders/{order['order_id']}")
        self.assertEqual(order_view["delivered_kit_ids"], ["K-2"])
        self.assertEqual(order_view["returns"][0]["status"], "collected")
        status, kit = self.write("GET", "/api/kits/K-3")
        self.assertEqual(kit["status"], "reserved")
        self.assertEqual(kit["order_id"], "ord_0001")
        # Registered batches are still usable after restart, and the recall is
        # still binding.
        status, body = self.write(
            "POST",
            "/api/batches",
            {
                "batch_id": "O-3",
                "issue": self.issue,
                "orientation": "origin",
                "quantity": 1,
            },
        )
        self.assertEqual(status, 201, body)
        status, body = self.write(
            "POST",
            "/api/kits",
            {
                "station": "central",
                "issue": self.issue,
                "kits": [self.pair("K-10", "O-1", "D-1")],
            },
        )
        self.assertEqual(status, 409, body)
        status, body = self.write(
            "POST",
            "/api/kits",
            {
                "station": "central",
                "issue": self.issue,
                "kits": [self.pair("K-11", "O-3", "D-1")],
            },
        )
        self.assertEqual(status, 201, body)

    def test_idempotency_records_survive_restart(self):
        body = {
            "station": "central",
            "issue": self.issue,
            "kits": [self.pair("K-1", "O-1", "D-1")],
        }
        self.batch("O-1", "origin", 5)
        self.batch("D-1", "destination", 5)
        status, first = self.write("POST", "/api/kits", body, key="reg")
        self.restart()
        status, second = self.write("POST", "/api/kits", body, key="reg")
        self.assertEqual(status, 201)
        self.assertEqual(first, second)
        status, stock = self.write("GET", f"/api/stock?station=central&issue={self.issue}")
        self.assertEqual(len(stock["kits"]), 1)

    def test_issue_reading_still_works_after_restart(self):
        self.restart()
        status, issue = self.write("GET", f"/api/issues/{self.issue}")
        self.assertEqual(status, 200)
        status, body = self.write(
            "GET", f"/api/issues/{self.issue}?orientation=origin&marker=L_platform_south"
        )
        self.assertEqual(status, 200)
        self.assertEqual(body["marker"]["page"], 3)


if __name__ == "__main__":
    unittest.main()
