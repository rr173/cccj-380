"""Press cost recovery for recalled tactile kits.

The physical side of the service (:mod:`tactile.fulfillment`) records which
press batches were recalled and which defective kits were collected back.  This
module turns that evidence into money owed by the printing presses.

The accounting objects are, in order of creation:

``press``      a printing press.  A press exists once it is named on a batch.
``batch press``
               the press a batch was printed by.  The assignment is recorded
               after the fact against an existing batch and is immutable.
``fee``        one actual processing fee, in integer cents, registered against
               one collected kit.  The presses of the kit's recalled batches
               carry it: one recalled face means that face's press carries the
               whole fee; two recalled faces split it, and the extra cent of an
               odd fee goes to the origin face's press.  When both faces are
               printed by the same press the shares simply add up to the whole.
``dunning``    one demand note issued to one press for one amount.  The amount
               is chosen by finance and may never exceed what is still open for
               that press.  The note freezes the receivable basis it was issued
               on; later recalls never rewrite an issued note.
``payment``    one incoming bank entry, recorded by a user with a bank serial
               number, applied to one note.  The service never collects money
               itself.
``refund``     one outgoing bank entry against one earlier payment, with its
               own bank serial.  Refunds reduce the press's net receipts but
               never reopen the note the payment was applied to.

Liability is *derived*, not stored: a fee always reads the current recall state
of its kit's batches, so the second face being recalled re-splits the fee at the
moment the recall happens, with no extra bookkeeping.  Every amount shown on a
press account is therefore recomputed from the same fee/payment/refund records
and always reconciles.

Everything runs under the same re-entrant lock as :class:`~tactile.fulfillment.Fulfillment`,
so a recall, a note issue, a payment, a closure and a refund are all serialized
into one total order: any observed state corresponds to some complete ordering
of the requests, and each confirmed mutation is snapshotted to disk.
"""

from __future__ import annotations

from datetime import datetime, timezone
from typing import Any

from .model import (
    ORIENTATIONS,
    NotFound,
    RecoveryConflict,
    ValidationError,
)

DUNNING_OPEN = "open"
DUNNING_CLOSED = "closed"


def _now() -> str:
    return datetime.now(timezone.utc).isoformat(timespec="seconds")


def _require_str(value: Any, path: str, *, nonempty: bool = True) -> str:
    if not isinstance(value, str) or (nonempty and not value.strip()):
        raise ValidationError(
            f"{path}: must be a non-empty string",
            details=[{"path": path, "message": "must be a non-empty string"}],
        )
    return value.strip()


def _require_amount(value: Any, path: str) -> int:
    """Money is always an integer number of cents; no floats, no negatives."""

    if isinstance(value, bool) or not isinstance(value, int):
        raise ValidationError(
            f"{path}: must be an integer amount in cents",
            details=[{"path": path, "message": "must be an integer amount in cents"}],
        )
    if value < 1:
        raise ValidationError(
            f"{path}: must be >= 1 cent",
            details=[{"path": path, "message": "must be >= 1 cent"}],
        )
    return value


def _require_dict(value: Any, path: str) -> dict[str, Any]:
    if not isinstance(value, dict):
        raise ValidationError(
            f"{path}: must be an object",
            details=[{"path": path, "message": "must be an object"}],
        )
    return value


def _reject_unknown(data: dict[str, Any], allowed: set[str], path: str) -> None:
    unknown = sorted(set(data) - allowed)
    if unknown:
        raise ValidationError(
            f"{path}: unknown field(s): {', '.join(unknown)}",
            details=[
                {
                    "path": path,
                    "message": f"unknown field(s): {', '.join(unknown)}",
                }
            ],
        )


def _conflict(reason: str, message: str, **details: Any) -> RecoveryConflict:
    return RecoveryConflict(
        message,
        details=[{"reason": reason, **details}],
    )


class Recovery:
    """Persistent press-liability, demand-note and bank-entry state.

    ``fulfillment`` is the live :class:`~tactile.fulfillment.Fulfillment`
    instance: its batches and kits are the source of truth for which batches
    exist, which presses they name and which kits have been collected.  The
    same lock is shared, so a recall and a fee operation can never interleave.
    """

    def __init__(
        self,
        fulfillment: Any,
        *,
        lock: Any = None,
        on_change: Any = None,
    ):
        import threading

        self._fulfillment = fulfillment
        self._lock = lock if lock is not None else threading.RLock()
        self.on_change = on_change
        # press_id -> {"press_id", "name", "created_at"}
        self.presses: dict[str, dict[str, Any]] = {}
        # fee_id -> fee record (see register_fee for the shape)
        self.fees: dict[str, dict[str, Any]] = {}
        # dunning_id -> note record (see issue_dunning)
        self.dunnings: dict[str, dict[str, Any]] = {}
        # payment_id -> payment record (see register_payment)
        self.payments: dict[str, dict[str, Any]] = {}
        # refund_id -> refund record (see register_refund)
        self.refunds: dict[str, dict[str, Any]] = {}
        # bank serial number -> {"kind": "payment"|"refund", "id": ...}
        self.bank_serials: dict[str, dict[str, str]] = {}
        self._fee_seq = 0
        self._dunning_seq = 0
        self._payment_seq = 0
        self._refund_seq = 0

    # -- persistence hooks ------------------------------------------------

    def _changed(self) -> None:
        if self.on_change is not None:
            self.on_change()

    def _sync_seqs(self) -> None:
        """Keep id counters ahead of restored data (defensive for old snapshots)."""

        self._fee_seq = max(
            self._fee_seq,
            max((self._seq_of(fee_id, "fee") for fee_id in self.fees), default=0),
        )
        self._dunning_seq = max(
            self._dunning_seq,
            max(
                (self._seq_of(dunning_id, "dun") for dunning_id in self.dunnings),
                default=0,
            ),
        )
        self._payment_seq = max(
            self._payment_seq,
            max((self._seq_of(pid, "pay") for pid in self.payments), default=0),
        )
        self._refund_seq = max(
            self._refund_seq,
            max((self._seq_of(rid, "ref") for rid in self.refunds), default=0),
        )

    @staticmethod
    def _seq_of(record_id: str, prefix: str) -> int:
        try:
            return int(record_id.rsplit("_", 1)[-1])
        except (IndexError, ValueError):
            return 0

    # -- small lookups ----------------------------------------------------

    def _batch(self, batch_id: str) -> dict[str, Any]:
        batch = self._fulfillment.batches.get(batch_id)
        if batch is None:
            raise NotFound(
                f"press batch {batch_id!r} not found",
                details=[{"reason": "unknown_batch", "batch_id": batch_id}],
            )
        return batch

    def _kit(self, kit_id: str) -> dict[str, Any]:
        kit = self._fulfillment.kits.get(kit_id)
        if kit is None:
            raise NotFound(
                f"kit {kit_id!r} not found",
                details=[{"reason": "unknown_kit", "kit_id": kit_id}],
            )
        return kit

    def _press(self, press_id: str) -> dict[str, Any]:
        press = self.presses.get(press_id)
        if press is None:
            raise NotFound(
                f"press {press_id!r} not found",
                details=[{"reason": "unknown_press", "press_id": press_id}],
            )
        return press

    def _fee(self, fee_id: str) -> dict[str, Any]:
        fee = self.fees.get(fee_id)
        if fee is None:
            raise NotFound(
                f"processing fee {fee_id!r} not found",
                details=[{"reason": "unknown_fee", "fee_id": fee_id}],
            )
        return fee

    def _dunning(self, dunning_id: str) -> dict[str, Any]:
        dunning = self.dunnings.get(dunning_id)
        if dunning is None:
            raise NotFound(
                f"dunning note {dunning_id!r} not found",
                details=[{"reason": "unknown_dunning", "dunning_id": dunning_id}],
            )
        return dunning

    def _payment(self, payment_id: str) -> dict[str, Any]:
        payment = self.payments.get(payment_id)
        if payment is None:
            raise NotFound(
                f"payment {payment_id!r} not found",
                details=[{"reason": "unknown_payment", "payment_id": payment_id}],
            )
        return payment

    def _refund(self, refund_id: str) -> dict[str, Any]:
        refund = self.refunds.get(refund_id)
        if refund is None:
            raise NotFound(
                f"refund {refund_id!r} not found",
                details=[{"reason": "unknown_refund", "refund_id": refund_id}],
            )
        return refund

    # -- press assignment -------------------------------------------------

    def assign_batch_press(self, batch_id: str, payload: Any) -> dict[str, Any]:
        """Record which press printed an existing batch.  Immutable afterwards.

        The press is created on first use.  Re-assigning the same batch to the
        same press is a stable no-op replay; assigning it to a different press
        is refused because liability must never silently move to another press.
        """

        data = _require_dict(payload, "press_assignment")
        _reject_unknown(
            data, {"press_id", "press_name"}, "press_assignment"
        )
        press_id = _require_str(data.get("press_id"), "press_assignment.press_id")
        press_name = data.get("press_name")
        if press_name is not None:
            press_name = _require_str(
                press_name, "press_assignment.press_name"
            )

        with self._lock:
            batch = self._batch(batch_id)
            existing = batch.get("press_id")
            if existing is not None:
                if existing != press_id:
                    raise _conflict(
                        "press_already_assigned",
                        (
                            f"batch {batch_id!r} is already assigned to press "
                            f"{existing!r}; the press of a batch cannot change"
                        ),
                        batch_id=batch_id,
                        press_id=existing,
                        requested_press_id=press_id,
                    )
                # Same press: idempotent no-op, the recorded name is kept.
                return self._batch_press_view(batch)

            if press_id not in self.presses:
                self.presses[press_id] = {
                    "press_id": press_id,
                    "name": press_name or press_id,
                    "created_at": _now(),
                }
            batch["press_id"] = press_id
            self._changed()
            return self._batch_press_view(batch)

    def _batch_press_view(self, batch: dict[str, Any]) -> dict[str, Any]:
        press_id = batch.get("press_id")
        return {
            "batch_id": batch["batch_id"],
            "issue": batch["issue"],
            "orientation": batch["orientation"],
            "recalled": batch["recalled"],
            "press_id": press_id,
            "press": None if press_id is None else dict(self.presses[press_id]),
        }

    def get_batch_press(self, batch_id: str) -> dict[str, Any]:
        with self._lock:
            return self._batch_press_view(self._batch(batch_id))

    # -- liability derivation --------------------------------------------

    def _fee_liability(self, fee: dict[str, Any]) -> dict[str, Any]:
        """Compute the current shares of one fee from the live recall state.

        Returns a dict with ``faces`` (per orientation, including faces that are
        not currently liable) and ``liability`` (per press, with all shares of
        one press combined).  Both lists always total exactly the fee amount.
        """

        kit = self._kit(fee["kit_id"])
        amount = fee["amount"]
        recalled_faces = [
            orientation
            for orientation in ORIENTATIONS
            if self._batch(kit["batches"][orientation])["recalled"]
        ]
        face_shares: dict[str, int] = {
            orientation: 0 for orientation in ORIENTATIONS
        }
        if len(recalled_faces) == 1:
            # One recalled face: its press carries the whole fee.
            face_shares[recalled_faces[0]] = amount
        else:
            # Both faces recalled: half each, odd extra cent goes to the
            # positive (origin) direction.
            half, extra = divmod(amount, 2)
            face_shares["origin"] = half + extra
            face_shares["destination"] = half

        faces = []
        liability_map: dict[str, int] = {}
        for orientation in ORIENTATIONS:
            batch_id = kit["batches"][orientation]
            batch = self._batch(batch_id)
            press_id = batch.get("press_id")
            share = face_shares[orientation]
            faces.append(
                {
                    "orientation": orientation,
                    "batch_id": batch_id,
                    "press_id": press_id,
                    "recalled": batch["recalled"],
                    "share": share,
                }
            )
            if share:
                liability_map[press_id] = liability_map.get(press_id, 0) + share

        liability = [
            {"press_id": press_id, "amount": share_amount}
            for press_id, share_amount in sorted(liability_map.items())
        ]
        return {"faces": faces, "liability": liability}

    def _fee_view(self, fee: dict[str, Any]) -> dict[str, Any]:
        derived = self._fee_liability(fee)
        return {
            "fee_id": fee["fee_id"],
            "kit_id": fee["kit_id"],
            "issue": fee["issue"],
            "amount": fee["amount"],
            "memo": fee.get("memo"),
            "registered_at": fee["registered_at"],
            "batches": dict(fee["batches"]),
            "faces": derived["faces"],
            "liability": derived["liability"],
        }

    # -- fee registration -------------------------------------------------

    def register_fee(self, payload: Any) -> dict[str, Any]:
        """Register one actual processing fee against a collected kit.

        The kit must already be returned, both face batches must name their
        press, and a kit can carry at most one processing fee.  The split is
        derived from the batches that are recalled at the moment of the call
        and follows the later recalls by itself.
        """

        data = _require_dict(payload, "fee")
        _reject_unknown(data, {"kit_id", "amount", "memo"}, "fee")
        kit_id = _require_str(data.get("kit_id"), "fee.kit_id")
        amount = _require_amount(data.get("amount"), "fee.amount")
        memo = data.get("memo")
        if memo is not None:
            memo = _require_str(memo, "fee.memo")

        with self._lock:
            kit = self._kit(kit_id)
            if kit["status"] != "returned":
                raise _conflict(
                    "kit_not_returned",
                    (
                        f"kit {kit_id!r} is {kit['status']!r}; a processing fee "
                        "can only be registered once the defective kit has been "
                        "collected back"
                    ),
                    kit_id=kit_id,
                    status=kit["status"],
                )
            existing = next(
                (fee for fee in self.fees.values() if fee["kit_id"] == kit_id),
                None,
            )
            if existing is not None:
                raise _conflict(
                    "fee_already_registered",
                    (
                        f"kit {kit_id!r} already carries processing fee "
                        f"{existing['fee_id']!r}; one kit has at most one fee"
                    ),
                    kit_id=kit_id,
                    fee_id=existing["fee_id"],
                )

            problems: list[dict[str, Any]] = []
            for orientation in ORIENTATIONS:
                batch_id = kit["batches"][orientation]
                batch = self._batch(batch_id)
                if batch.get("press_id") is None:
                    problems.append(
                        {
                            "reason": "press_not_assigned",
                            "path": f"fee.kit_id.{orientation}",
                            "batch_id": batch_id,
                            "orientation": orientation,
                            "message": (
                                "both faces' presses must be known before a fee "
                                "can be registered"
                            ),
                        }
                    )
            if problems:
                raise RecoveryConflict(
                    "fee registration rejected", details=problems
                )
            if not any(
                self._batch(kit["batches"][orientation])["recalled"]
                for orientation in ORIENTATIONS
            ):
                # A returned kit always carries a recalled batch, but keep the
                # rule explicit so a fee can never be orphaned from a press.
                raise _conflict(
                    "no_recalled_face",
                    f"kit {kit_id!r} has no recalled face to carry the fee",
                    kit_id=kit_id,
                )

            self._sync_seqs()
            self._fee_seq += 1
            fee = {
                "fee_id": f"fee_{self._fee_seq:04d}",
                "kit_id": kit_id,
                "issue": kit["issue"],
                "amount": amount,
                "memo": memo,
                "registered_at": _now(),
                "batches": dict(kit["batches"]),
            }
            self.fees[fee["fee_id"]] = fee
            self._changed()
            return self._fee_view(fee)

    def get_fee(self, fee_id: str) -> dict[str, Any]:
        with self._lock:
            return self._fee_view(self._fee(fee_id))

    def list_fees(
        self,
        *,
        press: str | None = None,
        kit: str | None = None,
        issue: str | None = None,
    ) -> dict[str, Any]:
        with self._lock:
            fees = []
            for fee in self.fees.values():
                if kit is not None and fee["kit_id"] != kit:
                    continue
                if issue is not None and fee["issue"] != issue:
                    continue
                if press is not None:
                    liable = {
                        entry["press_id"]
                        for entry in self._fee_liability(fee)["liability"]
                    }
                    if press not in liable:
                        continue
                fees.append(self._fee_view(fee))
            fees.sort(key=lambda entry: entry["fee_id"])
            return {"fees": fees}

    # -- press accounts ---------------------------------------------------

    def _press_receivable_items(self, press_id: str) -> list[dict[str, Any]]:
        items = []
        for fee in self.fees.values():
            derived = self._fee_liability(fee)
            for entry in derived["liability"]:
                if entry["press_id"] == press_id and entry["amount"]:
                    items.append(
                        {
                            "fee_id": fee["fee_id"],
                            "kit_id": fee["kit_id"],
                            "issue": fee["issue"],
                            "amount": entry["amount"],
                            "batches": dict(fee["batches"]),
                            "faces": derived["faces"],
                        }
                    )
        items.sort(key=lambda entry: entry["fee_id"])
        return items

    def _press_totals(self, press_id: str) -> dict[str, int]:
        receivable = sum(
            item["amount"] for item in self._press_receivable_items(press_id)
        )
        gross_payments = sum(
            payment["amount"]
            for payment in self.payments.values()
            if payment["press_id"] == press_id
        )
        refunds = sum(
            refund["amount"]
            for refund in self.refunds.values()
            if refund["press_id"] == press_id
        )
        net_received = gross_payments - refunds
        open_outstanding = sum(
            self._dunning_outstanding(dunning)
            for dunning in self.dunnings.values()
            if dunning["press_id"] == press_id
            and dunning["status"] == DUNNING_OPEN
        )
        issueable = max(0, receivable - net_received - open_outstanding)
        overpaid = max(0, net_received - receivable)
        return {
            "receivable": receivable,
            "gross_payments": gross_payments,
            "refunds": refunds,
            "net_received": net_received,
            "open_outstanding": open_outstanding,
            "issueable": issueable,
            "overpaid": overpaid,
        }

    def _dunning_outstanding(self, dunning: dict[str, Any]) -> int:
        received = sum(
            payment["amount"]
            for payment in self.payments.values()
            if payment["dunning_id"] == dunning["dunning_id"]
        )
        return dunning["amount"] - received

    def get_press(self, press_id: str) -> dict[str, Any]:
        with self._lock:
            press = self._press(press_id)
            totals = self._press_totals(press_id)
            return {
                "press_id": press["press_id"],
                "name": press["name"],
                "created_at": press["created_at"],
                **totals,
                "batches": sorted(
                    batch["batch_id"]
                    for batch in self._fulfillment.batches.values()
                    if batch.get("press_id") == press_id
                ),
                "receivable_items": self._press_receivable_items(press_id),
                "dunnings": [
                    self._dunning_view(self.dunnings[dunning_id])
                    for dunning_id in sorted(
                        dunning_id
                        for dunning_id, dunning in self.dunnings.items()
                        if dunning["press_id"] == press_id
                    )
                ],
                "payments": [
                    self._payment_view(self.payments[payment_id])
                    for payment_id in sorted(
                        payment_id
                        for payment_id, payment in self.payments.items()
                        if payment["press_id"] == press_id
                    )
                ],
            }

    def list_presses(self) -> dict[str, Any]:
        with self._lock:
            presses = []
            for press_id in sorted(self.presses):
                press = self.presses[press_id]
                totals = self._press_totals(press_id)
                presses.append(
                    {
                        "press_id": press["press_id"],
                        "name": press["name"],
                        "created_at": press["created_at"],
                        **totals,
                    }
                )
            return {"presses": presses}

    # -- dunning notes ----------------------------------------------------

    def _dunning_view(self, dunning: dict[str, Any]) -> dict[str, Any]:
        received = sum(
            payment["amount"]
            for payment in self.payments.values()
            if payment["dunning_id"] == dunning["dunning_id"]
        )
        payment_ids = sorted(
            payment_id
            for payment_id, payment in self.payments.items()
            if payment["dunning_id"] == dunning["dunning_id"]
        )
        return {
            "dunning_id": dunning["dunning_id"],
            "press_id": dunning["press_id"],
            "amount": dunning["amount"],
            "status": dunning["status"],
            "issued_at": dunning["issued_at"],
            "closed_at": dunning.get("closed_at"),
            "received": received,
            "outstanding": dunning["amount"] - received,
            "payment_ids": payment_ids,
            "basis": dunning["basis"],
        }

    def issue_dunning(self, payload: Any) -> dict[str, Any]:
        """Issue one demand note to one press.

        The note amount must be between 1 cent and the press's current
        issueable amount (receivable minus net receipts minus the outstanding
        balance of every still-open note).  The receivable basis is frozen onto
        the note, so later liability changes never rewrite it.
        """

        data = _require_dict(payload, "dunning")
        _reject_unknown(data, {"press_id", "amount", "memo"}, "dunning")
        press_id = _require_str(data.get("press_id"), "dunning.press_id")
        amount = _require_amount(data.get("amount"), "dunning.amount")
        memo = data.get("memo")
        if memo is not None:
            memo = _require_str(memo, "dunning.memo")

        with self._lock:
            self._press(press_id)
            totals = self._press_totals(press_id)
            if amount > totals["issueable"]:
                raise _conflict(
                    "amount_exceeds_issueable",
                    (
                        f"press {press_id!r} can be billed {totals['issueable']} "
                        f"cent(s) but {amount} were requested"
                    ),
                    press_id=press_id,
                    requested=amount,
                    issueable=totals["issueable"],
                    receivable=totals["receivable"],
                    net_received=totals["net_received"],
                    open_outstanding=totals["open_outstanding"],
                )

            self._sync_seqs()
            self._dunning_seq += 1
            dunning_id = f"dun_{self._dunning_seq:04d}"
            basis = {
                "frozen_at": _now(),
                "receivable": totals["receivable"],
                "net_received": totals["net_received"],
                "open_outstanding": totals["open_outstanding"],
                "issueable": totals["issueable"],
                "receivable_items": self._press_receivable_items(press_id),
            }
            dunning = {
                "dunning_id": dunning_id,
                "press_id": press_id,
                "amount": amount,
                "status": DUNNING_OPEN,
                "memo": memo,
                "issued_at": _now(),
                "closed_at": None,
                "basis": basis,
            }
            self.dunnings[dunning_id] = dunning
            self._changed()
            return self._dunning_view(dunning)

    def get_dunning(self, dunning_id: str) -> dict[str, Any]:
        with self._lock:
            return self._dunning_view(self._dunning(dunning_id))

    def list_dunnings(
        self, *, press: str | None = None, status: str | None = None
    ) -> dict[str, Any]:
        with self._lock:
            dunnings = [
                self._dunning_view(dunning)
                for dunning in self.dunnings.values()
                if (press is None or dunning["press_id"] == press)
                and (status is None or dunning["status"] == status)
            ]
            dunnings.sort(key=lambda entry: entry["dunning_id"])
            return {"dunnings": dunnings}

    def close_dunning(self, dunning_id: str, payload: Any = None) -> dict[str, Any]:
        """Close a note, giving up the part that has not arrived.

        Closing releases the note's outstanding balance back into the press's
        issueable capacity.  It never deletes the note, its payments or their
        refunds; they stay linked and queryable.
        """

        data = payload if isinstance(payload, dict) else {}
        _reject_unknown(data, {"reason"}, "closure")
        reason = data.get("reason")
        if reason is not None:
            reason = _require_str(reason, "closure.reason")

        with self._lock:
            dunning = self._dunning(dunning_id)
            if dunning["status"] == DUNNING_CLOSED:
                raise _conflict(
                    "dunning_already_closed",
                    f"dunning note {dunning_id!r} is already closed",
                    dunning_id=dunning_id,
                )
            dunning["status"] = DUNNING_CLOSED
            dunning["closed_at"] = _now()
            dunning["closure_reason"] = reason
            self._changed()
            return self._dunning_view(dunning)

    # -- payments and refunds ---------------------------------------------

    def _payment_view(self, payment: dict[str, Any]) -> dict[str, Any]:
        refund_ids = sorted(
            refund_id
            for refund_id, refund in self.refunds.items()
            if refund["payment_id"] == payment["payment_id"]
        )
        refunded = sum(
            self.refunds[refund_id]["amount"] for refund_id in refund_ids
        )
        return {
            "payment_id": payment["payment_id"],
            "bank_serial": payment["bank_serial"],
            "dunning_id": payment["dunning_id"],
            "press_id": payment["press_id"],
            "amount": payment["amount"],
            "memo": payment.get("memo"),
            "received_at": payment["received_at"],
            "refunded": refunded,
            "net_amount": payment["amount"] - refunded,
            "refund_ids": refund_ids,
        }

    def _refund_view(self, refund: dict[str, Any]) -> dict[str, Any]:
        return {
            "refund_id": refund["refund_id"],
            "bank_serial": refund["bank_serial"],
            "payment_id": refund["payment_id"],
            "dunning_id": refund["dunning_id"],
            "press_id": refund["press_id"],
            "amount": refund["amount"],
            "memo": refund.get("memo"),
            "refunded_at": refund["refunded_at"],
        }

    def register_payment(self, payload: Any) -> dict[str, Any]:
        """Record one incoming bank entry against one open demand note.

        The bank serial number is the natural idempotency key supplied by the
        user: re-sending the same serial with the same content returns the
        original registration, while different content conflicts.  A note's
        cumulative payments may never pass its issued amount, and a closed note
        accepts no new money.
        """

        data = _require_dict(payload, "payment")
        _reject_unknown(
            data,
            {"bank_serial", "dunning_id", "amount", "memo"},
            "payment",
        )
        bank_serial = _require_str(data.get("bank_serial"), "payment.bank_serial")
        dunning_id = _require_str(data.get("dunning_id"), "payment.dunning_id")
        amount = _require_amount(data.get("amount"), "payment.amount")
        memo = data.get("memo")
        if memo is not None:
            memo = _require_str(memo, "payment.memo")

        with self._lock:
            replay = self._bank_replay(
                bank_serial,
                kind="payment",
                content={
                    "dunning_id": dunning_id,
                    "amount": amount,
                    "memo": memo,
                },
            )
            if replay is not None:
                return self._payment_view(self.payments[replay["id"]])

            dunning = self._dunning(dunning_id)
            if dunning["status"] == DUNNING_CLOSED:
                raise _conflict(
                    "dunning_closed",
                    (
                        f"dunning note {dunning_id!r} is closed and accepts no "
                        "new payments"
                    ),
                    dunning_id=dunning_id,
                )
            outstanding = self._dunning_outstanding(dunning)
            if amount > outstanding:
                raise _conflict(
                    "payment_exceeds_outstanding",
                    (
                        f"note {dunning_id!r} has {outstanding} cent(s) "
                        f"outstanding but {amount} were paid"
                    ),
                    dunning_id=dunning_id,
                    requested=amount,
                    outstanding=outstanding,
                )

            self._sync_seqs()
            self._payment_seq += 1
            payment_id = f"pay_{self._payment_seq:04d}"
            payment = {
                "payment_id": payment_id,
                "bank_serial": bank_serial,
                "dunning_id": dunning_id,
                "press_id": dunning["press_id"],
                "amount": amount,
                "memo": memo,
                "received_at": _now(),
            }
            self.payments[payment_id] = payment
            self.bank_serials[bank_serial] = {
                "kind": "payment",
                "id": payment_id,
            }
            self._changed()
            return self._payment_view(payment)

    def get_payment(self, payment_id: str) -> dict[str, Any]:
        with self._lock:
            return self._payment_view(self._payment(payment_id))

    def find_payment_by_serial(self, bank_serial: str) -> dict[str, Any]:
        with self._lock:
            entry = self.bank_serials.get(bank_serial)
            if entry is None or entry["kind"] != "payment":
                raise NotFound(
                    f"no payment with bank serial {bank_serial!r}",
                    details=[
                        {"reason": "unknown_bank_serial", "bank_serial": bank_serial}
                    ],
                )
            return self._payment_view(self.payments[entry["id"]])

    def register_refund(self, payload: Any) -> dict[str, Any]:
        """Record one outgoing bank entry against an earlier payment.

        Refunds share the payment's bank-serial idempotency rules through their
        own serial.  The refunds of one payment may total at most the payment,
        and a refund reduces the press's net receipts without ever reopening or
        recreating the note the payment was applied to.
        """

        data = _require_dict(payload, "refund")
        _reject_unknown(
            data,
            {"bank_serial", "payment_id", "amount", "memo"},
            "refund",
        )
        bank_serial = _require_str(data.get("bank_serial"), "refund.bank_serial")
        payment_id = _require_str(data.get("payment_id"), "refund.payment_id")
        amount = _require_amount(data.get("amount"), "refund.amount")
        memo = data.get("memo")
        if memo is not None:
            memo = _require_str(memo, "refund.memo")

        with self._lock:
            replay = self._bank_replay(
                bank_serial,
                kind="refund",
                content={
                    "payment_id": payment_id,
                    "amount": amount,
                    "memo": memo,
                },
            )
            if replay is not None:
                return self._refund_view(self.refunds[replay["id"]])

            payment = self._payment(payment_id)
            already_refunded = sum(
                refund["amount"]
                for refund in self.refunds.values()
                if refund["payment_id"] == payment_id
            )
            available = payment["amount"] - already_refunded
            if amount > available:
                raise _conflict(
                    "refund_exceeds_payment",
                    (
                        f"payment {payment_id!r} has {available} cent(s) left "
                        f"unrefunded but {amount} were requested"
                    ),
                    payment_id=payment_id,
                    requested=amount,
                    refundable=available,
                )

            self._sync_seqs()
            self._refund_seq += 1
            refund_id = f"ref_{self._refund_seq:04d}"
            refund = {
                "refund_id": refund_id,
                "bank_serial": bank_serial,
                "payment_id": payment_id,
                "dunning_id": payment["dunning_id"],
                "press_id": payment["press_id"],
                "amount": amount,
                "memo": memo,
                "refunded_at": _now(),
            }
            self.refunds[refund_id] = refund
            self.bank_serials[bank_serial] = {"kind": "refund", "id": refund_id}
            self._changed()
            return self._refund_view(refund)

    def get_refund(self, refund_id: str) -> dict[str, Any]:
        with self._lock:
            return self._refund_view(self._refund(refund_id))

    def list_refunds(
        self, *, press: str | None = None, payment: str | None = None
    ) -> dict[str, Any]:
        with self._lock:
            refunds = [
                self._refund_view(refund)
                for refund in self.refunds.values()
                if (press is None or refund["press_id"] == press)
                and (payment is None or refund["payment_id"] == payment)
            ]
            refunds.sort(key=lambda entry: entry["refund_id"])
            return {"refunds": refunds}

    def _bank_replay(
        self,
        bank_serial: str,
        *,
        kind: str,
        content: dict[str, Any],
    ) -> dict[str, str] | None:
        """Apply the bank-serial idempotency rule.

        Returns the stored index entry when the exact same entry is re-sent,
        and raises :class:`RecoveryConflict` when the serial was already used
        for anything else (another kind, another target note/payment, another
        amount or memo).
        """

        from .model import canonical_json

        existing = self.bank_serials.get(bank_serial)
        if existing is None:
            return None
        if existing["kind"] != kind:
            raise _conflict(
                "bank_serial_conflict",
                (
                    f"bank serial {bank_serial!r} already identifies a "
                    f"{existing['kind']}, not a {kind}"
                ),
                bank_serial=bank_serial,
                existing_kind=existing["kind"],
                requested_kind=kind,
            )
        if kind == "payment":
            stored = self.payments[existing["id"]]
            stored_content = {
                "dunning_id": stored["dunning_id"],
                "amount": stored["amount"],
                "memo": stored.get("memo"),
            }
        else:
            stored = self.refunds[existing["id"]]
            stored_content = {
                "payment_id": stored["payment_id"],
                "amount": stored["amount"],
                "memo": stored.get("memo"),
            }
        if canonical_json(stored_content) != canonical_json(content):
            raise _conflict(
                "bank_serial_conflict",
                (
                    f"bank serial {bank_serial!r} was already registered with "
                    "different content"
                ),
                bank_serial=bank_serial,
                existing=stored_content,
                requested=content,
            )
        return existing
