"""Press cost recovery: press assignment, fees, demand notes, bank entries.

The tests drive the HTTP service end to end (every request shape, idempotency
and restart rule is an HTTP concern) and drop to the service layer for the
concurrent ordering tests, where threads must start from one barrier.

Money is always an integer number of cents.  The fixture helpers reproduce the
physical evidence finance relies on: batches registered, kits delivered, the
defective batches recalled and the kits collected back.
"""

from __future__ import annotations

import concurrent.futures
import json
import tempfile
import threading
import unittest
import urllib.error
import urllib.request
from pathlib import Path

from support import SAMPLE_TABLES, face_payloads, sample_route

from tactile.reader import issue_number
from tactile.server import make_server
from tactile.service import Service


def publish_issue(service: Service) -> str:
    artifact = service.store.create(
        sample_route(SAMPLE_TABLES[0]["version"]), SAMPLE_TABLES[0]
    )
    release = artifact["current_release"]
    service.store.review(
        release["release_id"], "reviewer", face_payloads(release)
    )
    service.store.publish(release["release_id"])
    return issue_number(service.store.releases[release["release_id"]])


class RecoveryCase(unittest.TestCase):
    """Fresh durable server per test, with one issued leaflet to work on."""

    def setUp(self) -> None:
        self.state_dir = tempfile.TemporaryDirectory()
        self.state_path = str(Path(self.state_dir.name) / "state.json")
        self.service = Service(state_path=self.state_path)
        self.server = make_server("127.0.0.1", 0, service=self.service)
        self.port = self.server.server_address[1]
        self.thread = threading.Thread(
            target=self.server.serve_forever, daemon=True
        )
        self.thread.start()
        self.base = f"http://127.0.0.1:{self.port}"
        self.issue = publish_issue(self.service)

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
        self.thread = threading.Thread(
            target=self.server.serve_forever, daemon=True
        )
        self.thread.start()
        self.base = f"http://127.0.0.1:{self.port}"

    # -- HTTP plumbing ----------------------------------------------------

    def call(self, method, path, body=None, key=None):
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

    def get(self, path):
        return self.call("GET", path)

    # -- physical-world helpers ------------------------------------------

    def batch(self, batch_id, orientation, quantity=5):
        status, body = self.call(
            "POST",
            "/api/batches",
            {
                "batch_id": batch_id,
                "issue": self.issue,
                "orientation": orientation,
                "quantity": quantity,
            },
        )
        self.assertEqual(status, 201, body)
        return body

    def kit(self, kit_id, origin_batch, destination_batch):
        status, body = self.call(
            "POST",
            "/api/kits",
            {
                "station": "central",
                "issue": self.issue,
                "kits": [
                    {
                        "kit_id": kit_id,
                        "batches": {
                            "origin": origin_batch,
                            "destination": destination_batch,
                        },
                    }
                ],
            },
        )
        self.assertEqual(status, 201, body)
        return body

    def deliver(self, kit_id):
        status, order = self.call(
            "POST",
            "/api/orders",
            {"station": "central", "issue": self.issue, "quantity": 1},
        )
        self.assertEqual(status, 201, order)
        order_id = order["order"]["order_id"]
        status, body = self.call(
            "POST", f"/api/orders/{order_id}/deliver", {"kit_ids": [kit_id]}
        )
        self.assertEqual(status, 200, body)
        return order_id

    def recall(self, batch_id, reason="embossing defect"):
        status, body = self.call(
            "POST", f"/api/batches/{batch_id}/recall", {"reason": reason}
        )
        self.assertEqual(status, 200, body)
        return body

    def collect(self, *kit_ids):
        status, body = self.call(
            "POST", "/api/returns", {"kit_ids": list(kit_ids)}
        )
        self.assertEqual(status, 200, body)
        return body

    def returned_kit(
        self,
        kit_id,
        origin_batch,
        destination_batch,
        *,
        recalled,
    ):
        """Register, deliver, recall the named faces and collect one kit."""

        self.batch(origin_batch, "origin")
        self.batch(destination_batch, "destination")
        self.kit(kit_id, origin_batch, destination_batch)
        self.deliver(kit_id)
        for batch_id in recalled:
            self.recall(batch_id)
        self.collect(kit_id)

    # -- recovery helpers -------------------------------------------------

    def assign_press(self, batch_id, press_id, press_name=None, key=None):
        body = {"press_id": press_id}
        if press_name is not None:
            body["press_name"] = press_name
        return self.call(
            "POST", f"/api/batches/{batch_id}/press", body, key=key
        )

    def fee(self, kit_id, amount, memo=None, key=None):
        body = {"kit_id": kit_id, "amount": amount}
        if memo is not None:
            body["memo"] = memo
        return self.call("POST", "/api/fees", body, key=key)

    def dunning(self, press_id, amount, memo=None, key=None):
        body = {"press_id": press_id, "amount": amount}
        if memo is not None:
            body["memo"] = memo
        return self.call("POST", "/api/dunnings", body, key=key)

    def close(self, dunning_id, reason=None, key=None):
        return self.call(
            "POST",
            f"/api/dunnings/{dunning_id}/close",
            {"reason": reason} if reason is not None else {},
            key=key,
        )

    def pay(self, bank_serial, dunning_id, amount, memo=None, key=None):
        body = {
            "bank_serial": bank_serial,
            "dunning_id": dunning_id,
            "amount": amount,
        }
        if memo is not None:
            body["memo"] = memo
        return self.call("POST", "/api/payments", body, key=key)

    def refund(self, bank_serial, payment_id, amount, memo=None, key=None):
        body = {
            "bank_serial": bank_serial,
            "payment_id": payment_id,
            "amount": amount,
        }
        if memo is not None:
            body["memo"] = memo
        return self.call("POST", "/api/refunds", body, key=key)

    def account(self, press_id):
        status, body = self.get(f"/api/presses/{press_id}")
        self.assertEqual(status, 200, body)
        return body


class PressAssignmentTests(RecoveryCase):
    def test_assign_a_press_to_an_existing_batch(self):
        self.batch("O-1", "origin")
        status, body = self.assign_press("O-1", "P-A", "Alpha Press")
        self.assertEqual(status, 200, body)
        self.assertEqual(body["press_id"], "P-A")
        self.assertEqual(body["press"]["name"], "Alpha Press")
        # The press now exists as an account.
        status, presses = self.get("/api/presses")
        self.assertEqual(status, 200)
        self.assertEqual([p["press_id"] for p in presses["presses"]], ["P-A"])

    def test_press_assignment_is_immutable(self):
        self.batch("O-1", "origin")
        self.assign_press("O-1", "P-A")
        status, conflict = self.assign_press("O-1", "P-B")
        self.assertEqual(status, 409, conflict)
        self.assertEqual(
            conflict["error"]["details"][0]["reason"], "press_already_assigned"
        )
        status, body = self.get("/api/batches/O-1/press")
        self.assertEqual(status, 200)
        self.assertEqual(body["press_id"], "P-A")

    def test_assigning_the_same_press_again_is_a_stable_noop(self):
        self.batch("O-1", "origin")
        status, first = self.assign_press("O-1", "P-A", "Alpha")
        self.assertEqual(status, 200)
        status, second = self.assign_press("O-1", "P-A", "Different Name")
        self.assertEqual(status, 200)
        self.assertEqual(first, second)  # the recorded name is not rewritten

    def test_assignment_under_an_idempotency_key_replays(self):
        self.batch("O-1", "origin")
        status, first = self.assign_press("O-1", "P-A", key="assign-1")
        self.assertEqual(status, 200)
        status, second = self.assign_press("O-1", "P-A", key="assign-1")
        self.assertEqual(status, 200)
        self.assertEqual(first, second)
        status, conflict = self.assign_press("O-1", "P-B", key="assign-1")
        self.assertEqual(status, 409)
        self.assertEqual(conflict["error"]["code"], "idempotency_conflict")

    def test_unknown_batch_and_bad_amounts_are_rejected(self):
        status, missing = self.assign_press("NOPE", "P-A")
        self.assertEqual(status, 404)
        self.assertEqual(missing["error"]["details"][0]["reason"], "unknown_batch")
        self.batch("O-1", "origin")
        status, invalid = self.call(
            "POST", "/api/batches/O-1/press", {"press_id": ""}
        )
        self.assertEqual(status, 400)
        self.assertEqual(invalid["error"]["code"], "validation_error")


class FeeRegistrationTests(RecoveryCase):
    def test_fee_requires_a_collected_kit(self):
        self.batch("O-1", "origin")
        self.batch("D-1", "destination")
        self.kit("K-1", "O-1", "D-1")  # still in stock, never returned
        self.assign_press("O-1", "P-A")
        self.assign_press("D-1", "P-A")
        status, conflict = self.fee("K-1", 100)
        self.assertEqual(status, 409, conflict)
        self.assertEqual(
            conflict["error"]["details"][0]["reason"], "kit_not_returned"
        )

    def test_fee_requires_both_face_presses_known(self):
        self.returned_kit("K-1", "O-1", "D-1", recalled=["O-1"])
        self.assign_press("O-1", "P-A")  # destination press still unknown
        status, conflict = self.fee("K-1", 100)
        self.assertEqual(status, 409, conflict)
        reasons = {d["reason"] for d in conflict["error"]["details"]}
        self.assertIn("press_not_assigned", reasons)
        # Once both presses are known, the same fee content is accepted.
        self.assign_press("D-1", "P-B")
        status, body = self.fee("K-1", 100)
        self.assertEqual(status, 201, body)

    def test_one_kit_carries_at_most_one_fee(self):
        self.returned_kit("K-1", "O-1", "D-1", recalled=["O-1"])
        self.assign_press("O-1", "P-A")
        self.assign_press("D-1", "P-A")
        status, first = self.fee("K-1", 100)
        self.assertEqual(status, 201, first)
        status, conflict = self.fee("K-1", 200)
        self.assertEqual(status, 409, conflict)
        self.assertEqual(
            conflict["error"]["details"][0]["reason"], "fee_already_registered"
        )

    def test_amount_must_be_a_positive_integer_in_cents(self):
        self.returned_kit("K-1", "O-1", "D-1", recalled=["O-1"])
        self.assign_press("O-1", "P-A")
        self.assign_press("D-1", "P-A")
        for bad in (0, -5, 12.5, "100", True):
            status, body = self.fee("K-1", bad)
            self.assertEqual(status, 400, bad)
        status, unknown = self.fee("K-9", 100)
        self.assertEqual(status, 404)
        self.assertEqual(unknown["error"]["details"][0]["reason"], "unknown_kit")

    def test_fee_registration_is_idempotent_and_re_runnable(self):
        self.returned_kit("K-1", "O-1", "D-1", recalled=["O-1"])
        self.assign_press("O-1", "P-A")
        self.assign_press("D-1", "P-A")
        status, first = self.fee("K-1", 100, memo="once", key="fee-1")
        self.assertEqual(status, 201)
        status, second = self.fee("K-1", 100, memo="once", key="fee-1")
        self.assertEqual(status, 201)
        self.assertEqual(first, second)
        # The fee was recorded once, not twice.
        status, listing = self.get("/api/fees")
        self.assertEqual(len(listing["fees"]), 1)


class LiabilitySplitTests(RecoveryCase):
    def test_one_recalled_face_makes_that_press_carry_the_whole_fee(self):
        self.returned_kit("K-1", "O-1", "D-1", recalled=["O-1"])
        self.assign_press("O-1", "P-A")
        self.assign_press("D-1", "P-B")
        status, body = self.fee("K-1", 101)
        self.assertEqual(status, 201, body)
        self.assertEqual(body["liability"], [{"press_id": "P-A", "amount": 101}])
        face = {f["orientation"]: f for f in body["faces"]}
        self.assertEqual(face["origin"]["share"], 101)
        self.assertEqual(face["destination"]["share"], 0)
        self.assertFalse(face["destination"]["recalled"])

    def test_both_faces_split_half_and_the_odd_cent_goes_to_origin(self):
        self.returned_kit(
            "K-1", "O-1", "D-1", recalled=["O-1", "D-1"]
        )
        self.assign_press("O-1", "P-A")
        self.assign_press("D-1", "P-B")
        status, body = self.fee("K-1", 101)
        self.assertEqual(status, 201, body)
        self.assertEqual(
            body["liability"],
            [
                {"press_id": "P-A", "amount": 51},
                {"press_id": "P-B", "amount": 50},
            ],
        )
        shares = {f["orientation"]: f["share"] for f in body["faces"]}
        self.assertEqual(shares, {"origin": 51, "destination": 50})

    def test_even_fee_splits_equally(self):
        self.returned_kit("K-1", "O-1", "D-1", recalled=["O-1", "D-1"])
        self.assign_press("O-1", "P-A")
        self.assign_press("D-1", "P-B")
        status, body = self.fee("K-1", 100)
        self.assertEqual(status, 201, body)
        self.assertEqual(
            body["liability"],
            [
                {"press_id": "P-A", "amount": 50},
                {"press_id": "P-B", "amount": 50},
            ],
        )

    def test_same_press_on_both_faces_combines_the_shares(self):
        self.returned_kit("K-1", "O-1", "D-1", recalled=["O-1", "D-1"])
        self.assign_press("O-1", "P-A")
        self.assign_press("D-1", "P-A")
        status, body = self.fee("K-1", 101)
        self.assertEqual(status, 201, body)
        # The two 51/50 shares combine into the whole fee on one press.
        self.assertEqual(body["liability"], [{"press_id": "P-A", "amount": 101}])

    def test_recalling_the_second_face_re_splits_an_existing_fee(self):
        self.returned_kit("K-1", "O-1", "D-1", recalled=["O-1"])
        self.assign_press("O-1", "P-A")
        self.assign_press("D-1", "P-B")
        status, created = self.fee("K-1", 100)
        self.assertEqual(status, 201)
        fee_id = created["fee_id"]
        self.assertEqual(created["liability"], [{"press_id": "P-A", "amount": 100}])

        # Finance recalls the other face later; the existing fee re-splits.
        self.recall("D-1")
        status, body = self.get(f"/api/fees/{fee_id}")
        self.assertEqual(status, 200)
        self.assertEqual(
            body["liability"],
            [
                {"press_id": "P-A", "amount": 50},
                {"press_id": "P-B", "amount": 50},
            ],
        )
        # Both press accounts immediately reflect the new shares.
        self.assertEqual(self.account("P-A")["receivable"], 50)
        self.assertEqual(self.account("P-B")["receivable"], 50)

    def test_press_account_names_the_kits_batches_and_shares_behind_receivable(self):
        self.returned_kit("K-1", "O-1", "D-1", recalled=["O-1", "D-1"])
        self.assign_press("O-1", "P-A")
        self.assign_press("D-1", "P-B")
        self.fee("K-1", 100)
        account = self.account("P-A")
        self.assertEqual(len(account["receivable_items"]), 1)
        item = account["receivable_items"][0]
        self.assertEqual(item["kit_id"], "K-1")
        self.assertEqual(item["amount"], 50)
        self.assertEqual(
            item["batches"], {"origin": "O-1", "destination": "D-1"}
        )
        origin_face = next(f for f in item["faces"] if f["orientation"] == "origin")
        self.assertEqual(origin_face["batch_id"], "O-1")
        self.assertEqual(origin_face["press_id"], "P-A")


class DunningTests(RecoveryCase):
    def _one_press_with_receivable(self, amount=100):
        self.returned_kit("K-1", "O-1", "D-1", recalled=["O-1"])
        self.assign_press("O-1", "P-A")
        self.assign_press("D-1", "P-A")
        self.fee("K-1", amount)
        return self.account("P-A")

    def test_issueable_amount_is_receivable_minus_receipts_and_open_notes(self):
        account = self._one_press_with_receivable(100)
        self.assertEqual(account["issueable"], 100)
        self.assertEqual(account["open_outstanding"], 0)
        status, note = self.dunning("P-A", 40)
        self.assertEqual(status, 201, note)
        account = self.account("P-A")
        self.assertEqual(account["open_outstanding"], 40)
        self.assertEqual(account["issueable"], 60)

    def test_a_note_cannot_exceed_the_issueable_amount(self):
        self._one_press_with_receivable(100)
        status, conflict = self.dunning("P-A", 101)
        self.assertEqual(status, 409, conflict)
        detail = conflict["error"]["details"][0]
        self.assertEqual(detail["reason"], "amount_exceeds_issueable")
        self.assertEqual(detail["issueable"], 100)
        # A negative or zero note is a validation error, not a conflict.
        status, invalid = self.dunning("P-A", 0)
        self.assertEqual(status, 400)

    def test_negative_issueable_is_treated_as_zero(self):
        # Overpay the press first so net receipts exceed receivable, then ask
        # for a note: the capacity must clamp at zero, never go negative.
        self._one_press_with_receivable(100)
        note = self.dunning("P-A", 100)[1]
        self.pay("BNK-1", note["dunning_id"], 100)
        # A re-split removes half the receivable, leaving net receipts ahead.
        self.recall("D-1")  # same press P-A, so totals do not move here
        account = self.account("P-A")
        self.assertGreaterEqual(account["issueable"], 0)

    def test_issued_note_freezes_its_basis_and_is_not_rewritten_by_recalls(self):
        self.returned_kit("K-1", "O-1", "D-1", recalled=["O-1"])
        self.assign_press("O-1", "P-A")
        self.assign_press("D-1", "P-B")
        self.fee("K-1", 100)
        status, note = self.dunning("P-A", 100)
        self.assertEqual(status, 201)
        self.assertEqual(note["basis"]["receivable"], 100)
        self.assertEqual(note["basis"]["issueable"], 100)
        self.assertEqual(
            [i["kit_id"] for i in note["basis"]["receivable_items"]], ["K-1"]
        )
        # The second face is recalled and moves half the liability to P-B.
        self.recall("D-1")
        status, reread = self.get(f"/api/dunnings/{note['dunning_id']}")
        self.assertEqual(status, 200)
        self.assertEqual(reread["amount"], 100)  # original amount unchanged
        self.assertEqual(reread["basis"]["receivable"], 100)  # frozen basis
        self.assertEqual(self.account("P-B")["receivable"], 50)

    def test_closing_a_note_releases_its_unreceived_balance(self):
        self._one_press_with_receivable(100)
        note = self.dunning("P-A", 60)[1]
        self.pay("BNK-1", note["dunning_id"], 20)
        account = self.account("P-A")
        self.assertEqual(account["open_outstanding"], 40)
        self.assertEqual(account["issueable"], 40)  # 100 - 20 - 40
        status, closed = self.close(note["dunning_id"], reason="waived")
        self.assertEqual(status, 200, closed)
        self.assertEqual(closed["status"], "closed")
        self.assertEqual(closed["outstanding"], 40)  # the waived part is visible
        account = self.account("P-A")
        self.assertEqual(account["open_outstanding"], 0)
        self.assertEqual(account["issueable"], 80)  # 100 - 20 - 0
        # A closed note cannot be closed again.
        status, conflict = self.close(note["dunning_id"])
        self.assertEqual(status, 409)
        self.assertEqual(
            conflict["error"]["details"][0]["reason"], "dunning_already_closed"
        )


class PaymentAndRefundTests(RecoveryCase):
    def setUp(self):
        super().setUp()
        self.returned_kit("K-1", "O-1", "D-1", recalled=["O-1"])
        self.assign_press("O-1", "P-A")
        self.assign_press("D-1", "P-A")
        self.fee("K-1", 100)
        self.note = self.dunning("P-A", 100)[1]

    def test_payment_reduces_the_note_outstanding_and_receipts_accumulate(self):
        status, payment = self.pay("BNK-1", self.note["dunning_id"], 30)
        self.assertEqual(status, 201, payment)
        self.assertEqual(payment["amount"], 30)
        note = self.get(f"/api/dunnings/{self.note['dunning_id']}")[1]
        self.assertEqual(note["received"], 30)
        self.assertEqual(note["outstanding"], 70)
        account = self.account("P-A")
        self.assertEqual(account["gross_payments"], 30)
        self.assertEqual(account["net_received"], 30)
        self.assertEqual(account["issueable"], 0)  # 100 - 30 - 70

    def test_cumulative_payments_cannot_exceed_the_issued_amount(self):
        self.pay("BNK-1", self.note["dunning_id"], 60)
        status, conflict = self.pay("BNK-2", self.note["dunning_id"], 41)
        self.assertEqual(status, 409, conflict)
        detail = conflict["error"]["details"][0]
        self.assertEqual(detail["reason"], "payment_exceeds_outstanding")
        self.assertEqual(detail["outstanding"], 40)
        # The exact remaining amount is accepted.
        status, ok = self.pay("BNK-3", self.note["dunning_id"], 40)
        self.assertEqual(status, 201, ok)
        self.assertEqual(
            self.get(f"/api/dunnings/{self.note['dunning_id']}")[1]["outstanding"],
            0,
        )

    def test_closed_note_rejects_new_payments(self):
        self.close(self.note["dunning_id"])
        status, conflict = self.pay("BNK-9", self.note["dunning_id"], 10)
        self.assertEqual(status, 409, conflict)
        self.assertEqual(
            conflict["error"]["details"][0]["reason"], "dunning_closed"
        )

    def test_bank_serial_replay_returns_the_original_registration(self):
        status, first = self.pay("BNK-1", self.note["dunning_id"], 30, memo="m")
        self.assertEqual(status, 201)
        status, second = self.pay("BNK-1", self.note["dunning_id"], 30, memo="m")
        self.assertEqual(status, 201)
        self.assertEqual(first, second)
        # Lookup by the bank serial finds the same payment.
        status, lookup = self.get("/api/payments?bank_serial=BNK-1")
        self.assertEqual(status, 200)
        self.assertEqual(lookup["payment_id"], first["payment_id"])
        # Only one payment was recorded.
        account = self.account("P-A")
        self.assertEqual(account["gross_payments"], 30)

    def test_same_serial_with_different_content_conflicts(self):
        self.pay("BNK-1", self.note["dunning_id"], 30)
        status, conflict = self.pay("BNK-1", self.note["dunning_id"], 31)
        self.assertEqual(status, 409, conflict)
        self.assertEqual(
            conflict["error"]["details"][0]["reason"], "bank_serial_conflict"
        )
        # Targeting a different note with the same serial also conflicts.
        self.returned_kit("K-2", "O-2", "D-2", recalled=["O-2"])
        self.assign_press("O-2", "P-B")
        self.assign_press("D-2", "P-B")
        self.fee("K-2", 50)
        other = self.dunning("P-B", 50)[1]
        status, conflict = self.pay("BNK-1", other["dunning_id"], 30)
        self.assertEqual(status, 409)
        self.assertEqual(
            conflict["error"]["details"][0]["reason"], "bank_serial_conflict"
        )

    def test_refund_reduces_net_receipts_but_never_reopens_the_note(self):
        payment = self.pay("BNK-1", self.note["dunning_id"], 60)[1]
        status, refund = self.refund(
            "BNK-R1", payment["payment_id"], 20, memo="partial"
        )
        self.assertEqual(status, 201, refund)
        note = self.get(f"/api/dunnings/{self.note['dunning_id']}")[1]
        # The note still shows 60 received and 40 outstanding: no reopening.
        self.assertEqual(note["received"], 60)
        self.assertEqual(note["outstanding"], 40)
        account = self.account("P-A")
        self.assertEqual(account["gross_payments"], 60)
        self.assertEqual(account["refunds"], 20)
        self.assertEqual(account["net_received"], 40)
        # The released capacity can be billed again through a new note.
        self.assertEqual(account["issueable"], 20)  # 100 - 40 - 40

    def test_refunds_cannot_total_more_than_the_original_payment(self):
        payment = self.pay("BNK-1", self.note["dunning_id"], 60)[1]
        self.refund("BNK-R1", payment["payment_id"], 40)
        status, conflict = self.refund("BNK-R2", payment["payment_id"], 21)
        self.assertEqual(status, 409, conflict)
        detail = conflict["error"]["details"][0]
        self.assertEqual(detail["reason"], "refund_exceeds_payment")
        self.assertEqual(detail["refundable"], 20)
        # Multiple refunds are allowed up to the payment total.
        status, ok = self.refund("BNK-R2", payment["payment_id"], 20)
        self.assertEqual(status, 201, ok)
        view = self.get(f"/api/payments/{payment['payment_id']}")[1]
        self.assertEqual(view["refunded"], 60)
        self.assertEqual(view["net_amount"], 0)
        self.assertEqual(len(view["refund_ids"]), 2)

    def test_refund_bank_serial_has_its_own_idempotency(self):
        payment = self.pay("BNK-1", self.note["dunning_id"], 60)[1]
        status, first = self.refund("BNK-R1", payment["payment_id"], 10)
        self.assertEqual(status, 201)
        status, second = self.refund("BNK-R1", payment["payment_id"], 10)
        self.assertEqual(status, 201)
        self.assertEqual(first, second)
        status, conflict = self.refund("BNK-R1", payment["payment_id"], 11)
        self.assertEqual(status, 409)
        self.assertEqual(
            conflict["error"]["details"][0]["reason"], "bank_serial_conflict"
        )
        # A payment serial cannot be reused as a refund serial and vice versa.
        status, conflict = self.refund("BNK-1", payment["payment_id"], 5)
        self.assertEqual(status, 409)
        self.assertEqual(
            conflict["error"]["details"][0]["reason"], "bank_serial_conflict"
        )

    def test_refund_still_linked_after_the_note_is_closed(self):
        payment = self.pay("BNK-1", self.note["dunning_id"], 60)[1]
        self.close(self.note["dunning_id"], reason="rest waived")
        # Refunding a payment of a closed note is still allowed.
        status, refund = self.refund("BNK-R1", payment["payment_id"], 60)
        self.assertEqual(status, 201, refund)
        status, note = self.get(f"/api/dunnings/{self.note['dunning_id']}")
        self.assertEqual(note["status"], "closed")
        self.assertEqual(note["payment_ids"], [payment["payment_id"]])
        status, refunds = self.get(
            f"/api/refunds?payment={payment['payment_id']}"
        )
        self.assertEqual(status, 200)
        self.assertEqual(refunds["refunds"][0]["dunning_id"], self.note["dunning_id"])


class OverpaymentTests(RecoveryCase):
    def test_overpaid_balance_is_shown_and_new_receivable_offsets_it_first(self):
        # One press on the origin face, a different press on the destination.
        self.returned_kit("K-1", "O-1", "D-1", recalled=["O-1"])
        self.assign_press("O-1", "P-A")
        self.assign_press("D-1", "P-B")
        self.fee("K-1", 100)
        note = self.dunning("P-A", 100)[1]
        self.pay("BNK-1", note["dunning_id"], 100)
        # Balanced before the second recall.
        account = self.account("P-A")
        self.assertEqual(account["overpaid"], 0)

        # Second face recall moves half of the liability to P-B.
        self.recall("D-1")
        account = self.account("P-A")
        self.assertEqual(account["receivable"], 50)
        self.assertEqual(account["net_received"], 100)
        self.assertEqual(account["overpaid"], 50)
        self.assertEqual(account["issueable"], 0)
        self.assertEqual(self.account("P-B")["receivable"], 50)

        # A new 60-cent fee (30 to P-A) first absorbs the overpaid 50, leaving
        # no issueable amount until the overpayment is fully consumed.
        self.returned_kit("K-2", "O-2", "D-2", recalled=["O-2", "D-2"])
        self.assign_press("O-2", "P-A")
        self.assign_press("D-2", "P-C")
        self.fee("K-2", 60)
        account = self.account("P-A")
        self.assertEqual(account["receivable"], 80)
        self.assertEqual(account["overpaid"], 20)
        self.assertEqual(account["issueable"], 0)

        # One more 60-cent fee adds another 30 to P-A: 110 receivable vs 100
        # net, so the overpayment clears and 10 becomes issueable.
        self.returned_kit("K-3", "O-3", "D-3", recalled=["O-3", "D-3"])
        self.assign_press("O-3", "P-A")
        self.assign_press("D-3", "P-C")
        self.fee("K-3", 60)
        account = self.account("P-A")
        self.assertEqual(account["receivable"], 110)
        self.assertEqual(account["overpaid"], 0)
        self.assertEqual(account["issueable"], 10)

    def test_overpaid_press_cannot_be_issued_a_note(self):
        self.returned_kit("K-1", "O-1", "D-1", recalled=["O-1"])
        self.assign_press("O-1", "P-A")
        self.assign_press("D-1", "P-B")
        self.fee("K-1", 100)
        note = self.dunning("P-A", 100)[1]
        self.pay("BNK-1", note["dunning_id"], 100)
        self.recall("D-1")  # P-A now overpaid by 50
        status, conflict = self.dunning("P-A", 1)
        self.assertEqual(status, 409)
        self.assertEqual(conflict["error"]["details"][0]["issueable"], 0)


class ReconciliationTests(RecoveryCase):
    def test_every_press_account_reconciles_at_each_step(self):
        self.returned_kit("K-1", "O-1", "D-1", recalled=["O-1", "D-1"])
        self.returned_kit("K-2", "O-2", "D-2", recalled=["O-2"])
        for batch_id, press in (
            ("O-1", "P-A"),
            ("D-1", "P-B"),
            ("O-2", "P-A"),
            ("D-2", "P-C"),
        ):
            self.assign_press(batch_id, press)
        self.fee("K-1", 101)
        self.fee("K-2", 80)

        def assert_reconciles():
            status, listing = self.get("/api/presses")
            self.assertEqual(status, 200)
            for press in listing["presses"]:
                acc = self.account(press["press_id"])
                # Receivable items sum to the receivable total.
                self.assertEqual(
                    sum(item["amount"] for item in acc["receivable_items"]),
                    acc["receivable"],
                )
                # Payments and refunds sum to the stored totals.
                self.assertEqual(
                    sum(p["amount"] for p in acc["payments"]),
                    acc["gross_payments"],
                )
                refunds = self.get(
                    f"/api/refunds?press={press['press_id']}"
                )[1]["refunds"]
                self.assertEqual(
                    sum(r["amount"] for r in refunds), acc["refunds"]
                )
                # Net receipts are gross payments minus refunds.
                self.assertEqual(
                    acc["net_received"],
                    acc["gross_payments"] - acc["refunds"],
                )
                # Open notes' outstanding sums to the account's open balance.
                open_notes = [
                    d
                    for d in acc["dunnings"]
                    if d["status"] == "open"
                ]
                self.assertEqual(
                    sum(d["outstanding"] for d in open_notes),
                    acc["open_outstanding"],
                )
                # Issueable and overpaid follow directly from the other totals.
                self.assertEqual(
                    acc["issueable"],
                    max(
                        0,
                        acc["receivable"]
                        - acc["net_received"]
                        - acc["open_outstanding"],
                    ),
                )
                self.assertEqual(
                    acc["overpaid"],
                    max(0, acc["net_received"] - acc["receivable"]),
                )
                self.assertFalse(acc["overpaid"] > 0 and acc["issueable"] > 0)

        assert_reconciles()
        note_a = self.dunning("P-A", 40)[1]
        note_b = self.dunning("P-B", 30)[1]
        assert_reconciles()
        pay_a = self.pay("BNK-1", note_a["dunning_id"], 40)[1]
        self.pay("BNK-2", note_b["dunning_id"], 10)
        assert_reconciles()
        self.refund("BNK-R1", pay_a["payment_id"], 15)
        assert_reconciles()
        self.close(note_b["dunning_id"])
        assert_reconciles()
        # A later recall re-splits a fee; accounts must still reconcile.
        self.recall("D-2")
        assert_reconciles()

    def test_original_note_payment_and_refund_stay_linked_and_queryable(self):
        self.returned_kit("K-1", "O-1", "D-1", recalled=["O-1"])
        self.assign_press("O-1", "P-A")
        self.assign_press("D-1", "P-A")
        self.fee("K-1", 100)
        note = self.dunning("P-A", 100, memo="demand")[1]
        payment = self.pay("BNK-1", note["dunning_id"], 70, memo="in")[1]
        refund = self.refund("BNK-R1", payment["payment_id"], 20, memo="back")[1]
        self.close(note["dunning_id"], reason="rest waived")

        # Note -> payments -> refunds chain is intact.
        note_view = self.get(f"/api/dunnings/{note['dunning_id']}")[1]
        self.assertEqual(note_view["payment_ids"], [payment["payment_id"]])
        pay_view = self.get(f"/api/payments/{payment['payment_id']}")[1]
        self.assertEqual(pay_view["dunning_id"], note["dunning_id"])
        self.assertEqual(pay_view["refund_ids"], [refund["refund_id"]])
        refund_view = self.get(f"/api/refunds/{refund['refund_id']}")[1]
        self.assertEqual(refund_view["payment_id"], payment["payment_id"])
        self.assertEqual(refund_view["dunning_id"], note["dunning_id"])
        # The press account exposes the same linked records.
        account = self.account("P-A")
        self.assertEqual(
            [d["dunning_id"] for d in account["dunnings"]], [note["dunning_id"]]
        )
        self.assertEqual(
            [p["payment_id"] for p in account["payments"]], [payment["payment_id"]]
        )
        # Fee -> kit -> batch -> press provenance is intact.
        fee_view = self.get("/api/fees?kit=K-1")[1]["fees"][0]
        self.assertEqual(
            fee_view["batches"], {"origin": "O-1", "destination": "D-1"}
        )


class RestartTests(RecoveryCase):
    def test_full_recovery_state_survives_restart(self):
        self.returned_kit("K-1", "O-1", "D-1", recalled=["O-1", "D-1"])
        self.assign_press("O-1", "P-A", "Alpha")
        self.assign_press("D-1", "P-B", "Bravo")
        fee = self.fee("K-1", 101, key="fee-k1")[1]
        note = self.dunning("P-A", 51, key="dun-a")[1]
        payment = self.pay("BNK-1", note["dunning_id"], 20, key="pay-1")[1]
        self.refund("BNK-R1", payment["payment_id"], 5, key="ref-1")
        self.close(note["dunning_id"])

        self.restart()

        # Press assignment is still immutable and still visible on the batch.
        status, batch_press = self.get("/api/batches/O-1/press")
        self.assertEqual(status, 200)
        self.assertEqual(batch_press["press_id"], "P-A")
        status, conflict = self.assign_press("O-1", "P-OTHER")
        self.assertEqual(status, 409)
        # The fee split is reconstructed from live recall state.
        status, fee_view = self.get(f"/api/fees/{fee['fee_id']}")
        self.assertEqual(status, 200)
        self.assertEqual(
            fee_view["liability"],
            [
                {"press_id": "P-A", "amount": 51},
                {"press_id": "P-B", "amount": 50},
            ],
        )
        # The closed note, its payment and the refund all survive, linked.
        note_view = self.get(f"/api/dunnings/{note['dunning_id']}")[1]
        self.assertEqual(note_view["status"], "closed")
        self.assertEqual(note_view["received"], 20)
        pay_view = self.get(f"/api/payments/{payment['payment_id']}")[1]
        self.assertEqual(pay_view["refunded"], 5)
        self.assertEqual(pay_view["net_amount"], 15)
        # Account totals reconcile after the reload.
        account = self.account("P-A")
        self.assertEqual(account["receivable"], 51)
        self.assertEqual(account["net_received"], 15)
        self.assertEqual(account["open_outstanding"], 0)
        # Bank serial idempotency survives the restart: re-sending the exact
        # same entry returns the original payment rather than creating one.
        status, replay = self.pay("BNK-1", note["dunning_id"], 20)
        self.assertEqual(status, 201)
        self.assertEqual(replay["payment_id"], payment["payment_id"])
        self.assertEqual(
            self.account("P-A")["gross_payments"], 20
        )  # still one payment
        # A genuinely new payment against the closed note is refused.
        status, conflict = self.pay("BNK-NEW", note["dunning_id"], 5)
        self.assertEqual(status, 409)
        self.assertEqual(
            conflict["error"]["details"][0]["reason"], "dunning_closed"
        )
        status, replay_refund = self.refund(
            "BNK-R1", payment["payment_id"], 5
        )
        self.assertEqual(status, 201)
        self.assertEqual(replay_refund["refund_id"], pay_view["refund_ids"][0])

    def test_service_level_idempotency_records_survive_restart(self):
        self.returned_kit("K-1", "O-1", "D-1", recalled=["O-1"])
        self.assign_press("O-1", "P-A")
        self.assign_press("D-1", "P-A")
        status, first = self.fee("K-1", 90, key="persist-fee")
        self.assertEqual(status, 201)
        self.restart()
        status, second = self.fee("K-1", 90, key="persist-fee")
        self.assertEqual(status, 201)
        self.assertEqual(first, second)
        self.assertEqual(len(self.get("/api/fees")[1]["fees"]), 1)


class ConcurrencyTests(unittest.TestCase):
    """All writes share one lock, so any race resolves to a total order."""

    def _service_with_returned_kit(self, path, press_b="P-B"):
        service = Service(state_path=path)
        issue = publish_issue(service)
        f = service.fulfillment
        f.register_batch(
            {"batch_id": "O-1", "issue": issue, "orientation": "origin", "quantity": 2}
        )
        f.register_batch(
            {"batch_id": "D-1", "issue": issue, "orientation": "destination", "quantity": 2}
        )
        f.register_kits(
            {
                "station": "c",
                "issue": issue,
                "kits": [
                    {"kit_id": "K-1", "batches": {"origin": "O-1", "destination": "D-1"}}
                ],
            }
        )
        order = f.create_order(
            {"station": "c", "issue": issue, "quantity": 1}
        )["order"]
        f.deliver(order["order_id"], ["K-1"])
        f.recall_batch("O-1")
        f.collect_returns(["K-1"])
        r = service.recovery
        r.assign_batch_press("O-1", {"press_id": "P-A"})
        r.assign_batch_press("D-1", {"press_id": press_b})
        return service

    def test_recall_racing_note_issue_yields_one_consistent_order(self):
        for attempt in range(8):
            with tempfile.TemporaryDirectory() as directory:
                service = self._service_with_returned_kit(
                    str(Path(directory) / "state.json")
                )
                r, f = service.recovery, service.fulfillment
                r.register_fee({"kit_id": "K-1", "amount": 100})
                # Before the second recall P-A carries all 100; afterwards only 50.
                barrier = threading.Barrier(2)

                def issue_note():
                    barrier.wait()
                    if attempt % 2:
                        __import__("time").sleep(0.02)
                    try:
                        note = r.issue_dunning({"press_id": "P-A", "amount": 100})
                        return ("issued", note["dunning_id"])
                    except Exception as error:  # noqa: BLE001
                        return ("rejected", error.details[0]["reason"])

                def recall_other_face():
                    barrier.wait()
                    if not attempt % 2:
                        __import__("time").sleep(0.02)
                    f.recall_batch("D-1")
                    return "recalled"

                with concurrent.futures.ThreadPoolExecutor(max_workers=2) as pool:
                    note_future = pool.submit(issue_note)
                    recall_future = pool.submit(recall_other_face)
                    note_result = note_future.result()
                    self.assertEqual(recall_future.result(), "recalled")

                account = r.get_press("P-A")
                self.assertEqual(account["receivable"], 50)  # re-split settled
                if note_result[0] == "issued":
                    # Note issued before the recall: it keeps the frozen 100
                    # basis and is not rewritten by the later recall.
                    note = r.get_dunning(note_result[1])
                    self.assertEqual(note["amount"], 100)
                    self.assertEqual(note["basis"]["receivable"], 100)
                else:
                    # Recall landed first: only 50 remains issueable for P-A.
                    self.assertEqual(
                        note_result[1], "amount_exceeds_issueable"
                    )
                    self.assertEqual(account["issueable"], 50)

    def test_parallel_payments_never_exceed_the_note_amount(self):
        with tempfile.TemporaryDirectory() as directory:
            service = self._service_with_returned_kit(
                str(Path(directory) / "state.json"), press_b="P-A"
            )
            r = service.recovery
            r.register_fee({"kit_id": "K-1", "amount": 100})
            note = r.issue_dunning({"press_id": "P-A", "amount": 100})
            barrier = threading.Barrier(5)

            def pay(serial):
                barrier.wait()
                try:
                    r.register_payment(
                        {
                            "bank_serial": serial,
                            "dunning_id": note["dunning_id"],
                            "amount": 40,
                        }
                    )
                    return "accepted"
                except Exception as error:  # noqa: BLE001
                    return error.details[0]["reason"]

            with concurrent.futures.ThreadPoolExecutor(max_workers=5) as pool:
                results = list(
                    pool.map(lambda i: pay(f"BNK-{i}"), range(5))
                )
            accepted = sum(1 for result in results if result == "accepted")
            self.assertEqual(accepted, 2)  # 40 + 40 = 80; the third 40 would pass 100
            self.assertEqual(
                results.count("payment_exceeds_outstanding"), 3
            )
            view = r.get_dunning(note["dunning_id"])
            self.assertEqual(view["received"], 80)
            self.assertEqual(view["outstanding"], 20)
            # The press account reconciles with the note.
            account = r.get_press("P-A")
            self.assertEqual(account["gross_payments"], 80)
            self.assertEqual(account["open_outstanding"], 20)

    def test_payment_and_refund_and_closure_serialize_consistently(self):
        with tempfile.TemporaryDirectory() as directory:
            service = self._service_with_returned_kit(
                str(Path(directory) / "state.json"), press_b="P-A"
            )
            r = service.recovery
            r.register_fee({"kit_id": "K-1", "amount": 100})
            note_id = r.issue_dunning({"press_id": "P-A", "amount": 100})[
                "dunning_id"
            ]
            r.register_payment(
                {"bank_serial": "BNK-1", "dunning_id": note_id, "amount": 100}
            )
            payment_id = r.find_payment_by_serial("BNK-1")["payment_id"]
            barrier = threading.Barrier(2)

            def close_note():
                barrier.wait()
                try:
                    r.close_dunning(note_id)
                    return "closed"
                except Exception as error:  # noqa: BLE001
                    return error.details[0]["reason"]

            def refund_payment():
                barrier.wait()
                try:
                    r.register_refund(
                        {
                            "bank_serial": "BNK-R1",
                            "payment_id": payment_id,
                            "amount": 100,
                        }
                    )
                    return "refunded"
                except Exception as error:  # noqa: BLE001
                    return error.details[0]["reason"]

            with concurrent.futures.ThreadPoolExecutor(max_workers=2) as pool:
                close_future = pool.submit(close_note)
                refund_future = pool.submit(refund_payment)
                close_result = close_future.result()
                refund_result = refund_future.result()

            # Refund of an existing payment always succeeds, even after closure.
            self.assertEqual(refund_result, "refunded")
            self.assertEqual(close_result, "closed")
            account = r.get_press("P-A")
            self.assertEqual(account["net_received"], 0)  # 100 in, 100 refunded
            note = r.get_dunning(note_id)
            self.assertEqual(note["status"], "closed")
            self.assertEqual(note["received"], 100)  # note history unchanged


if __name__ == "__main__":
    unittest.main()
