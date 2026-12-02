"""Physical kit inventory, station orders, handover and recalls.

The layout side of the service decides *what* an issued leaflet says.  This
module tracks the physical copies that carry those faces:

``batch``    a print run for one orientation of one issued issue.  It has a
             fixed quantity of usable sheets.
``kit``      one physical set: a unique kit number plus one ``origin`` sheet and
             one ``destination`` sheet.  The two sheets may come from different
             batches, but they must carry the same issue number.
``order``    a station's request for a number of kits of an issue.  Kits are
             reserved, never promised: a reservation can be revoked by a recall.
``delivery`` one complete handover.  Partial handovers are not supported, so a
             delivery must name the entire current reservation of the order.
             Naming a stale reservation fails instead of silently handing over
             a different physical kit.
``return``   the obligation created when a kit is recalled after it was
             delivered.  A kit can have at most one obligation, and a collected
             kit can never be issued again.

Everything is guarded by one re-entrant lock shared with the release store, so
a recall and a delivery are ordered consistently: whichever takes the lock
first wins, and the loser sees the other's effect.

State is held in plain dictionaries so the whole object can be snapshotted to
JSON by :mod:`tactile.service` and restored after a restart.
"""

from __future__ import annotations

import re
from datetime import datetime, timezone
from typing import Any, Callable

from .model import (
    FulfillmentConflict,
    NotFound,
    ORIENTATIONS,
    ValidationError,
)

# Kit lifecycle.  A kit is in exactly one of these states.
KIT_IN_STOCK = "in_stock"
KIT_RESERVED = "reserved"
KIT_QUARANTINED = "quarantined"
KIT_DELIVERED = "delivered"
KIT_PENDING_RETURN = "pending_return"
KIT_RETURNED = "returned"

KIT_STATES = (
    KIT_IN_STOCK,
    KIT_RESERVED,
    KIT_QUARANTINED,
    KIT_DELIVERED,
    KIT_PENDING_RETURN,
    KIT_RETURNED,
)

ORDER_OPEN = "open"
ORDER_DELIVERED = "delivered"

RETURN_PENDING = "pending"
RETURN_COLLECTED = "collected"


def _now() -> str:
    return datetime.now(timezone.utc).isoformat(timespec="seconds")


def _require_str(value: Any, path: str, *, nonempty: bool = True) -> str:
    if not isinstance(value, str) or (nonempty and not value.strip()):
        raise ValidationError(
            f"{path}: must be a non-empty string",
            details=[{"path": path, "message": "must be a non-empty string"}],
        )
    return value.strip()


def _require_int(value: Any, path: str, *, minimum: int = 1) -> int:
    if isinstance(value, bool) or not isinstance(value, int):
        raise ValidationError(
            f"{path}: must be an integer",
            details=[{"path": path, "message": "must be an integer"}],
        )
    if value < minimum:
        raise ValidationError(
            f"{path}: must be >= {minimum}",
            details=[{"path": path, "message": f"must be >= {minimum}"}],
        )
    return value


def _require_dict(value: Any, path: str) -> dict[str, Any]:
    if not isinstance(value, dict):
        raise ValidationError(
            f"{path}: must be an object",
            details=[{"path": path, "message": "must be an object"}],
        )
    return value


def _require_list(value: Any, path: str) -> list[Any]:
    if not isinstance(value, list):
        raise ValidationError(
            f"{path}: must be an array",
            details=[{"path": path, "message": "must be an array"}],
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


def _conflict(reason: str, message: str, **details: Any) -> FulfillmentConflict:
    return FulfillmentConflict(
        message,
        details=[{"reason": reason, **details}],
    )


_NATURAL = re.compile(r"(\d+)")


def kit_sort_key(kit_id: str) -> tuple[Any, ...]:
    """Natural ordering for kit numbers: ``K-2`` sorts before ``K-10``.

    Digit runs compare numerically, everything else compares as text, so plain
    zero-padded numbers and mixed labels both order sensibly and deterministically.
    """

    return tuple(
        (0, int(part)) if part.isdigit() else (1, part)
        for part in _NATURAL.split(kit_id)
    )


class Fulfillment:
    """Persistent inventory, order and recall state.

    ``issue_lookup`` is an optional callable that raises :class:`NotFound` when
    a string is not the number of an issued leaflet.  The HTTP service wires it
    to the release store so a batch can only be registered against a genuinely
    issued issue.  ``on_change`` is called after every successful mutation so the
    owner can snapshot the state.
    """

    def __init__(
        self,
        *,
        issue_lookup: Callable[[str], Any] | None = None,
        lock: Any = None,
        on_change: Callable[[], None] | None = None,
    ):
        import threading

        self._lock = lock if lock is not None else threading.RLock()
        self._issue_lookup = issue_lookup
        self.on_change = on_change
        self.batches: dict[str, dict[str, Any]] = {}
        self.kits: dict[str, dict[str, Any]] = {}
        self.orders: dict[str, dict[str, Any]] = {}
        self.deliveries: dict[str, dict[str, Any]] = {}
        self.returns: dict[str, dict[str, Any]] = {}
        self._order_seq = 0
        self._delivery_seq = 0
        self._return_seq = 0

    # -- persistence hooks ------------------------------------------------

    def _changed(self) -> None:
        if self.on_change is not None:
            self.on_change()

    def _sync_seqs(self) -> None:
        """Keep id counters ahead of restored data (defensive for old snapshots)."""

        self._order_seq = max(
            self._order_seq,
            max((order["sequence"] for order in self.orders.values()), default=0),
        )
        self._delivery_seq = max(
            self._delivery_seq,
            max(
                (
                    int(delivery["delivery_id"].rsplit("_", 1)[-1])
                    for delivery in self.deliveries.values()
                ),
                default=0,
            ),
        )
        self._return_seq = max(
            self._return_seq,
            max(
                (
                    int(obligation["obligation_id"].rsplit("_", 1)[-1])
                    for obligation in self.returns.values()
                ),
                default=0,
            ),
        )

    # -- small lookups ----------------------------------------------------

    def _batch(self, batch_id: str) -> dict[str, Any]:
        batch = self.batches.get(batch_id)
        if batch is None:
            raise NotFound(
                f"press batch {batch_id!r} not found",
                details=[{"reason": "unknown_batch", "batch_id": batch_id}],
            )
        return batch

    def _kit(self, kit_id: str) -> dict[str, Any]:
        kit = self.kits.get(kit_id)
        if kit is None:
            raise NotFound(
                f"kit {kit_id!r} not found",
                details=[{"reason": "unknown_kit", "kit_id": kit_id}],
            )
        return kit

    def _order(self, order_id: str) -> dict[str, Any]:
        order = self.orders.get(order_id)
        if order is None:
            raise NotFound(
                f"order {order_id!r} not found",
                details=[{"reason": "unknown_order", "order_id": order_id}],
            )
        return order

    def _assert_issued_issue(self, issue: str, path: str) -> None:
        if self._issue_lookup is None:
            return
        try:
            self._issue_lookup(issue)
        except NotFound as exc:
            raise NotFound(
                f"issue {issue!r} has not been issued",
                details=[
                    {
                        "reason": "unknown_issue",
                        "path": path,
                        "issue": issue,
                        "message": (
                            "a press batch may only be registered for an issue "
                            "that has already been published"
                        ),
                    }
                ],
            ) from exc

    # -- views ------------------------------------------------------------

    def _batch_view(self, batch: dict[str, Any]) -> dict[str, Any]:
        return {
            "batch_id": batch["batch_id"],
            "issue": batch["issue"],
            "orientation": batch["orientation"],
            "quantity": batch["quantity"],
            "consumed": batch["consumed"],
            "remaining": batch["quantity"] - batch["consumed"],
            "recalled": batch["recalled"],
            "recalled_at": batch.get("recalled_at"),
            "recall_reason": batch.get("recall_reason"),
            "created_at": batch["created_at"],
            "kit_ids": sorted(
                (
                    kit["kit_id"]
                    for kit in self.kits.values()
                    if batch["batch_id"] in kit["batches"].values()
                ),
                key=kit_sort_key,
            ),
        }

    def _return_view(self, obligation: dict[str, Any]) -> dict[str, Any]:
        return {
            "obligation_id": obligation["obligation_id"],
            "kit_id": obligation["kit_id"],
            "order_id": obligation["order_id"],
            "station": obligation["station"],
            "issue": obligation["issue"],
            "batch_ids": list(obligation["batch_ids"]),
            "status": obligation["status"],
            "created_at": obligation["created_at"],
            "collected_at": obligation.get("collected_at"),
            "collected_by": obligation.get("collected_by"),
        }

    def _kit_view(self, kit: dict[str, Any]) -> dict[str, Any]:
        return {
            "kit_id": kit["kit_id"],
            "issue": kit["issue"],
            "station": kit["station"],
            "batches": dict(kit["batches"]),
            "status": kit["status"],
            "in_station": kit["status"]
            in (KIT_IN_STOCK, KIT_RESERVED, KIT_QUARANTINED),
            "order_id": (
                kit.get("order_id")
                if kit["status"] in (KIT_RESERVED, KIT_DELIVERED, KIT_PENDING_RETURN)
                else None
            ),
            "last_order_id": kit.get("order_id"),
            "reserved_at": kit.get("reserved_at"),
            "registered_at": kit["registered_at"],
            "delivered_at": kit.get("delivered_at"),
            "delivery_id": kit.get("delivery_id"),
            "recalled_batches": list(kit.get("recalled_batches", [])),
            "return": (
                None
                if kit.get("return_id") is None
                else self._return_view(self.returns[kit["return_id"]])
            ),
            "history": list(kit.get("history", [])),
        }

    def _order_view(self, order: dict[str, Any]) -> dict[str, Any]:
        reservations = sorted(order["reservations"], key=kit_sort_key)
        active = [
            kit_id
            for kit_id in reservations
            if kit_id in self.kits
            and self.kits[kit_id]["status"] == KIT_RESERVED
            and self.kits[kit_id].get("order_id") == order["order_id"]
        ]
        shortfall = order["quantity"] - len(active)
        returns = [
            self._return_view(obligation)
            for obligation in self.returns.values()
            if obligation["order_id"] == order["order_id"]
        ]
        return {
            "order_id": order["order_id"],
            "station": order["station"],
            "issue": order["issue"],
            "quantity": order["quantity"],
            "sequence": order["sequence"],
            "status": order["status"],
            "created_at": order["created_at"],
            "reservations": sorted(active, key=kit_sort_key),
            "reserved_count": len(active),
            "shortfall": shortfall,
            "fully_reserved": shortfall == 0 and order["status"] == ORDER_OPEN,
            "delivered_at": order.get("delivered_at"),
            "delivery_id": order.get("delivery_id"),
            "delivered_kit_ids": list(order.get("delivered_kit_ids", [])),
            "returns": returns,
            "kits": [
                self._kit_view(self.kits[kit_id])
                for kit_id in sorted(
                    set(order.get("delivered_kit_ids", []))
                    | {obligation["kit_id"] for obligation in returns},
                    key=kit_sort_key,
                )
                if kit_id in self.kits
            ],
        }

    def _delivery_view(self, delivery: dict[str, Any]) -> dict[str, Any]:
        return {
            "delivery_id": delivery["delivery_id"],
            "order_id": delivery["order_id"],
            "station": delivery["station"],
            "issue": delivery["issue"],
            "kit_ids": list(delivery["kit_ids"]),
            "at": delivery["at"],
        }

    def _stock_view(self, station: str, issue: str | None) -> dict[str, Any]:
        kits = [
            self._kit_view(kit)
            for kit in self.kits.values()
            if kit["station"] == station and (issue is None or kit["issue"] == issue)
        ]
        kits.sort(key=lambda entry: kit_sort_key(entry["kit_id"]))
        return {
            "station": station,
            "issue": issue,
            "kits": kits,
            "counts": {
                state: sum(1 for kit in kits if kit["status"] == state)
                for state in KIT_STATES
            },
        }

    # -- batch registration / recall -------------------------------------

    def register_batch(self, payload: Any) -> dict[str, Any]:
        data = _require_dict(payload, "batch")
        _reject_unknown(data, {"batch_id", "issue", "orientation", "quantity"}, "batch")
        batch_id = _require_str(data.get("batch_id"), "batch.batch_id")
        issue = _require_str(data.get("issue"), "batch.issue")
        orientation = data.get("orientation")
        if orientation not in ORIENTATIONS:
            raise ValidationError(
                "batch.orientation must be 'origin' or 'destination'",
                details=[
                    {
                        "path": "batch.orientation",
                        "message": "must be 'origin' or 'destination'",
                    }
                ],
            )
        quantity = _require_int(data.get("quantity"), "batch.quantity", minimum=1)
        self._assert_issued_issue(issue, "batch.issue")

        with self._lock:
            if batch_id in self.batches:
                raise _conflict(
                    "duplicate_batch",
                    f"press batch {batch_id!r} is already registered",
                    batch_id=batch_id,
                )
            batch = {
                "batch_id": batch_id,
                "issue": issue,
                "orientation": orientation,
                "quantity": quantity,
                "consumed": 0,
                "recalled": False,
                "recalled_at": None,
                "recall_reason": None,
                "created_at": _now(),
            }
            self.batches[batch_id] = batch
            self._changed()
            return self._batch_view(batch)

    def get_batch(self, batch_id: str) -> dict[str, Any]:
        with self._lock:
            return self._batch_view(self._batch(batch_id))

    def kits_for_batch(self, batch_id: str) -> dict[str, Any]:
        """Every kit that carries a sheet from this batch, in any state.

        Delivered and already-collected kits are included so a recall can be
        traced from either face's batch to the same kit, station and order.
        """

        with self._lock:
            batch = self._batch(batch_id)
            kits = [
                self._kit_view(kit)
                for kit in self.kits.values()
                if batch_id in kit["batches"].values()
            ]
            kits.sort(key=lambda entry: kit_sort_key(entry["kit_id"]))
            return {
                "batch": self._batch_view(batch),
                "kits": kits,
                "counts": {
                    state: sum(1 for kit in kits if kit["status"] == state)
                    for state in KIT_STATES
                },
            }

    def recall_batch(self, batch_id: str, *, reason: str | None = None) -> dict[str, Any]:
        """Recall a whole print batch.  The recall is permanent.

        Every kit carrying a sheet from the batch is quarantined if still in a
        station, or made a return obligation if it was already delivered.
        Reservations are revoked and the affected station/issue orders are
        immediately refilled from the remaining valid stock.
        """

        with self._lock:
            batch = self._batch(batch_id)
            newly_recalled = not batch["recalled"]
            if newly_recalled:
                batch["recalled"] = True
                batch["recalled_at"] = _now()
                batch["recall_reason"] = reason

            quarantined: list[dict[str, Any]] = []
            revoked: list[dict[str, Any]] = []
            obligations: list[dict[str, Any]] = []
            affected_orders: set[str] = set()
            affected_station_issues: set[tuple[str, str]] = set()

            for kit in self.kits.values():
                if batch_id not in kit["batches"].values():
                    continue
                if batch_id not in kit.setdefault("recalled_batches", []):
                    kit["recalled_batches"].append(batch_id)
                order_id = kit.get("order_id")
                if order_id is not None:
                    affected_orders.add(order_id)

                if kit["status"] in (KIT_IN_STOCK, KIT_RESERVED):
                    if kit["status"] == KIT_RESERVED:
                        order = self.orders.get(order_id or "")
                        if order is not None and kit["kit_id"] in order["reservations"]:
                            order["reservations"] = [
                                held
                                for held in order["reservations"]
                                if held != kit["kit_id"]
                            ]
                            revoked.append(
                                {
                                    "order_id": order["order_id"],
                                    "kit_id": kit["kit_id"],
                                    "reason": "batch_recalled",
                                }
                            )
                            affected_station_issues.add(
                                (order["station"], order["issue"])
                            )
                    kit["history"].append(
                        {
                            "action": "quarantined",
                            "at": _now(),
                            "batch_id": batch_id,
                        }
                    )
                    kit["status"] = KIT_QUARANTINED
                    kit["reserved_at"] = None
                    # ``order_id`` is kept so a quarantined kit can still be
                    # traced back to the order it had been reserved for.
                    quarantined.append(self._kit_view(kit))
                    continue

                if kit["status"] == KIT_QUARANTINED:
                    # Already isolated by an earlier recall; do not report it as
                    # newly quarantined, and never turn it back into stock.
                    continue

                if kit["status"] in (KIT_DELIVERED, KIT_PENDING_RETURN, KIT_RETURNED):
                    affected_station_issues.add((kit["station"], kit["issue"]))
                    if kit.get("return_id") is not None:
                        obligation = self.returns[kit["return_id"]]
                        if batch_id not in obligation["batch_ids"]:
                            obligation["batch_ids"].append(batch_id)
                        # A collected obligation stays collected: one kit has at
                        # most one return obligation and a second recall never
                        # reopens it.
                        obligations.append(self._return_view(obligation))
                        continue
                    obligation = self._open_return_obligation(kit, batch_id, order_id)
                    obligations.append(self._return_view(obligation))

            refilled: list[dict[str, Any]] = []
            for order_id in sorted(affected_orders):
                order = self.orders.get(order_id)
                if order is not None:
                    affected_station_issues.add((order["station"], order["issue"]))

            # Refill every affected station/issue after all revocations are in,
            # so quota released by one order is available to the next.
            for station, issue in sorted(affected_station_issues):
                refilled.extend(self._refill(station, issue))
            affected = [
                self._order_view(self.orders[order_id])
                for order_id in sorted(affected_orders)
                if order_id in self.orders
            ]

            self._changed()
            return {
                "batch": self._batch_view(batch),
                "newly_recalled": newly_recalled,
                "newly_quarantined": quarantined,
                "revoked_reservations": revoked,
                "return_obligations": obligations,
                "affected_orders": affected,
                "refilled": refilled,
            }

    def _open_return_obligation(
        self,
        kit: dict[str, Any],
        batch_id: str,
        order_id: str | None,
    ) -> dict[str, Any]:
        self._sync_seqs()
        self._return_seq += 1
        obligation_id = f"ret_{self._return_seq:04d}"
        obligation = {
            "obligation_id": obligation_id,
            "kit_id": kit["kit_id"],
            "order_id": order_id,
            "station": kit["station"],
            "issue": kit["issue"],
            "batch_ids": [batch_id],
            "status": RETURN_PENDING,
            "created_at": _now(),
            "collected_at": None,
            "collected_by": None,
        }
        self.returns[obligation_id] = obligation
        kit["return_id"] = obligation_id
        kit["status"] = KIT_PENDING_RETURN
        kit["history"].append(
            {
                "action": "return_obligation",
                "at": _now(),
                "batch_id": batch_id,
                "obligation_id": obligation_id,
            }
        )
        return obligation

    # -- kit registration -------------------------------------------------

    def register_kits(self, payload: Any) -> dict[str, Any]:
        """Register physical kits at one station, all or nothing.

        Any recalled batch, direction/issue mismatch, duplicate kit number or
        shortage in a batch rejects the entire batch of registrations.
        """

        data = _require_dict(payload, "registration")
        _reject_unknown(data, {"station", "issue", "kits"}, "registration")
        station = _require_str(data.get("station"), "registration.station")
        issue = _require_str(data.get("issue"), "registration.issue")
        kits_raw = _require_list(data.get("kits"), "registration.kits")
        if not kits_raw:
            raise ValidationError(
                "registration.kits must contain at least one kit",
                details=[
                    {"path": "registration.kits", "message": "must not be empty"}
                ],
            )

        with self._lock:
            staged: list[dict[str, Any]] = []
            seen: set[str] = set()
            problems: list[dict[str, Any]] = []
            per_batch: dict[str, int] = {}

            for index, item in enumerate(kits_raw):
                path = f"registration.kits[{index}]"
                kit_data = _require_dict(item, path)
                _reject_unknown(
                    kit_data,
                    {
                        "kit_id",
                        "batches",
                        "origin_batch",
                        "destination_batch",
                    },
                    path,
                )
                kit_id = _require_str(kit_data.get("kit_id"), f"{path}.kit_id")
                if kit_id in seen:
                    problems.append(
                        {
                            "reason": "duplicate_kit",
                            "path": f"{path}.kit_id",
                            "kit_id": kit_id,
                            "message": "kit number appears twice in this registration",
                        }
                    )
                    continue
                seen.add(kit_id)
                if kit_id in self.kits:
                    problems.append(
                        {
                            "reason": "duplicate_kit",
                            "path": f"{path}.kit_id",
                            "kit_id": kit_id,
                            "message": "this kit number is already registered",
                        }
                    )
                    continue

                if "batches" in kit_data:
                    batches_data = _require_dict(kit_data["batches"], f"{path}.batches")
                    _reject_unknown(batches_data, set(ORIENTATIONS), f"{path}.batches")
                    batch_ids = {
                        orientation: batches_data.get(orientation)
                        for orientation in ORIENTATIONS
                    }
                else:
                    batch_ids = {
                        "origin": kit_data.get("origin_batch"),
                        "destination": kit_data.get("destination_batch"),
                    }
                batch_map: dict[str, dict[str, Any]] = {}
                for orientation in ORIENTATIONS:
                    batch_id = batch_ids.get(orientation)
                    if not isinstance(batch_id, str) or not batch_id:
                        problems.append(
                            {
                                "reason": "missing_batch",
                                "path": f"{path}.batches.{orientation}",
                                "message": f"a {orientation} batch is required",
                            }
                        )
                        continue
                    batch = self.batches.get(batch_id)
                    if batch is None:
                        problems.append(
                            {
                                "reason": "unknown_batch",
                                "path": f"{path}.batches.{orientation}",
                                "batch_id": batch_id,
                                "message": "no such press batch",
                            }
                        )
                        continue
                    if batch["orientation"] != orientation:
                        problems.append(
                            {
                                "reason": "orientation_mismatch",
                                "path": f"{path}.batches.{orientation}",
                                "batch_id": batch_id,
                                "message": (
                                    f"batch {batch_id!r} prints the "
                                    f"{batch['orientation']} face, not {orientation}"
                                ),
                            }
                        )
                        continue
                    if batch["issue"] != issue:
                        problems.append(
                            {
                                "reason": "issue_mismatch",
                                "path": f"{path}.batches.{orientation}",
                                "batch_id": batch_id,
                                "batch_issue": batch["issue"],
                                "message": (
                                    "a kit must be made from two faces of the "
                                    "same issue"
                                ),
                            }
                        )
                        continue
                    if batch["recalled"]:
                        problems.append(
                            {
                                "reason": "batch_recalled",
                                "path": f"{path}.batches.{orientation}",
                                "batch_id": batch_id,
                                "message": "this batch has been recalled",
                            }
                        )
                        continue
                    batch_map[orientation] = batch

                if len(batch_map) == len(ORIENTATIONS):
                    staged.append(
                        {
                            "kit_id": kit_id,
                            "batches": {
                                orientation: batch_map[orientation]["batch_id"]
                                for orientation in ORIENTATIONS
                            },
                        }
                    )
                    for batch_id in staged[-1]["batches"].values():
                        per_batch[batch_id] = per_batch.get(batch_id, 0) + 1

            for batch_id, wanted in sorted(per_batch.items()):
                batch = self.batches[batch_id]
                available = batch["quantity"] - batch["consumed"]
                if wanted > available:
                    problems.append(
                        {
                            "reason": "insufficient_quantity",
                            "path": "registration.kits",
                            "batch_id": batch_id,
                            "requested": wanted,
                            "available": available,
                            "message": (
                                f"batch {batch_id!r} has {available} usable "
                                f"sheet(s) left but {wanted} were requested"
                            ),
                        }
                    )

            if problems:
                raise FulfillmentConflict(
                    "kit registration rejected",
                    details=problems,
                )

            registered_at = _now()
            for entry in staged:
                kit = {
                    "kit_id": entry["kit_id"],
                    "issue": issue,
                    "station": station,
                    "batches": dict(entry["batches"]),
                    "status": KIT_IN_STOCK,
                    "order_id": None,
                    "reserved_at": None,
                    "registered_at": registered_at,
                    "delivered_at": None,
                    "delivery_id": None,
                    "recalled_batches": [],
                    "return_id": None,
                    "history": [
                        {
                            "action": "registered",
                            "at": registered_at,
                            "station": station,
                        }
                    ],
                }
                self.kits[entry["kit_id"]] = kit
                for batch_id in entry["batches"].values():
                    self.batches[batch_id]["consumed"] += 1

            refilled = self._refill(station, issue)
            self._changed()
            return {
                "station": station,
                "issue": issue,
                "registered": [
                    self._kit_view(self.kits[entry["kit_id"]]) for entry in staged
                ],
                "refilled": refilled,
                "stock": self._stock_view(station, issue),
            }

    def get_kit(self, kit_id: str) -> dict[str, Any]:
        with self._lock:
            return self._kit_view(self._kit(kit_id))

    def get_stock(self, station: str, issue: str | None = None) -> dict[str, Any]:
        with self._lock:
            return self._stock_view(station, issue)

    # -- orders -----------------------------------------------------------

    def create_order(self, payload: Any) -> dict[str, Any]:
        data = _require_dict(payload, "order")
        _reject_unknown(data, {"station", "issue", "quantity"}, "order")
        station = _require_str(data.get("station"), "order.station")
        issue = _require_str(data.get("issue"), "order.issue")
        quantity = _require_int(data.get("quantity"), "order.quantity", minimum=1)

        with self._lock:
            self._sync_seqs()
            self._order_seq += 1
            order = {
                "order_id": f"ord_{self._order_seq:04d}",
                "station": station,
                "issue": issue,
                "quantity": quantity,
                "sequence": self._order_seq,
                "status": ORDER_OPEN,
                "created_at": _now(),
                "reservations": [],
                "delivered_at": None,
                "delivery_id": None,
                "delivered_kit_ids": [],
            }
            self.orders[order["order_id"]] = order
            # Fill earlier orders for this station/issue first, then this one.
            refilled = self._refill(station, issue)
            self._changed()
            return {
                "order": self._order_view(order),
                "refilled": refilled,
            }

    def get_order(self, order_id: str) -> dict[str, Any]:
        with self._lock:
            return self._order_view(self._order(order_id))

    def list_orders(
        self, *, station: str | None = None, issue: str | None = None
    ) -> dict[str, Any]:
        with self._lock:
            orders = [
                self._order_view(order)
                for order in self.orders.values()
                if (station is None or order["station"] == station)
                and (issue is None or order["issue"] == issue)
            ]
            orders.sort(key=lambda entry: (entry["station"], entry["sequence"]))
            return {"orders": orders}

    def _refill(self, station: str, issue: str) -> list[dict[str, Any]]:
        """Top up open orders for one station/issue in creation order.

        Existing valid reservations are kept and only the shortage is filled.
        Candidate kits are chosen in kit-number order.  Returns a compact record
        of what changed, suitable for the API response.
        """

        candidates = [
            kit["kit_id"]
            for kit in self.kits.values()
            if kit["status"] == KIT_IN_STOCK
            and kit["station"] == station
            and kit["issue"] == issue
        ]
        candidates.sort(key=kit_sort_key)
        open_orders = sorted(
            (
                order
                for order in self.orders.values()
                if order["status"] == ORDER_OPEN
                and order["station"] == station
                and order["issue"] == issue
            ),
            key=lambda order: order["sequence"],
        )

        changes: list[dict[str, Any]] = []
        for order in open_orders:
            held = [
                kit_id
                for kit_id in order["reservations"]
                if kit_id in self.kits
                and self.kits[kit_id]["status"] == KIT_RESERVED
                and self.kits[kit_id].get("order_id") == order["order_id"]
            ]
            held.sort(key=kit_sort_key)
            if held != sorted(order["reservations"], key=kit_sort_key):
                order["reservations"] = held
            deficit = order["quantity"] - len(held)
            if deficit <= 0:
                continue
            added = candidates[:deficit]
            del candidates[: len(added)]
            if not added:
                continue
            order["reservations"] = sorted(held + added, key=kit_sort_key)
            now = _now()
            for kit_id in added:
                kit = self.kits[kit_id]
                kit["status"] = KIT_RESERVED
                kit["order_id"] = order["order_id"]
                kit["reserved_at"] = now
                kit["history"].append(
                    {
                        "action": "reserved",
                        "at": now,
                        "order_id": order["order_id"],
                    }
                )
            changes.append(
                {
                    "order_id": order["order_id"],
                    "added": sorted(added, key=kit_sort_key),
                    "reservations": list(order["reservations"]),
                    "shortfall": order["quantity"] - len(order["reservations"]),
                }
            )
        return changes

    # -- delivery ---------------------------------------------------------

    def deliver(self, order_id: str, kit_ids: Any) -> dict[str, Any]:
        """Hand over the complete current reservation of an order, once."""

        ids = _require_list(kit_ids, "delivery.kit_ids")
        if not ids:
            raise ValidationError(
                "delivery.kit_ids must name the whole reservation",
                details=[{"path": "delivery.kit_ids", "message": "must not be empty"}],
            )
        cleaned: list[str] = []
        for index, value in enumerate(ids):
            cleaned.append(_require_str(value, f"delivery.kit_ids[{index}]"))
        if len(set(cleaned)) != len(cleaned):
            raise ValidationError(
                "delivery.kit_ids contains duplicates",
                details=[
                    {
                        "path": "delivery.kit_ids",
                        "message": "each kit may be handed over only once",
                    }
                ],
            )

        with self._lock:
            order = self._order(order_id)
            if order["status"] == ORDER_DELIVERED:
                raise _conflict(
                    "already_delivered",
                    f"order {order_id!r} has already been handed over",
                    order_id=order_id,
                    delivered_kit_ids=list(order.get("delivered_kit_ids", [])),
                )

            expected = sorted(
                [
                    kit_id
                    for kit_id in order["reservations"]
                    if kit_id in self.kits
                    and self.kits[kit_id]["status"] == KIT_RESERVED
                    and self.kits[kit_id].get("order_id") == order_id
                ],
                key=kit_sort_key,
            )
            if len(expected) < order["quantity"]:
                # A handover is all-or-nothing.  A request naming fewer kits is
                # rejected here as a short order; a request naming the right
                # count but the wrong numbers is a stale reservation below.
                raise _conflict(
                    "not_fully_reserved",
                    (
                        f"order {order_id!r} has {len(expected)} of "
                        f"{order['quantity']} kit(s); handover must be complete"
                    ),
                    order_id=order_id,
                    reservations=expected,
                    shortfall=order["quantity"] - len(expected),
                )
            supplied = set(cleaned)
            if supplied != set(expected):
                raise _conflict(
                    "delivery_does_not_match_reservation",
                    (
                        "the submitted kit numbers are not the order's current "
                        "reservation; the reservation may have been refilled "
                        "after a recall"
                    ),
                    order_id=order_id,
                    expected=expected,
                    supplied=sorted(cleaned, key=kit_sort_key),
                )

            # A kit can only leave the station while it is still reserved.  A
            # recall that won the race would have quarantined it already, and
            # the check above would fail; this is the defence in depth.
            for kit_id in expected:
                kit = self.kits[kit_id]
                if kit["status"] != KIT_RESERVED:
                    raise _conflict(
                        "kit_not_available",
                        f"kit {kit_id!r} is no longer reserved for this order",
                        kit_id=kit_id,
                        order_id=order_id,
                        status=kit["status"],
                    )

            self._sync_seqs()
            self._delivery_seq += 1
            delivery_id = f"dlv_{self._delivery_seq:04d}"
            at = _now()
            for kit_id in expected:
                kit = self.kits[kit_id]
                kit["status"] = KIT_DELIVERED
                kit["delivered_at"] = at
                kit["delivery_id"] = delivery_id
                kit["reserved_at"] = None
                kit["history"].append(
                    {"action": "delivered", "at": at, "delivery_id": delivery_id}
                )
            order["status"] = ORDER_DELIVERED
            order["delivered_at"] = at
            order["delivery_id"] = delivery_id
            order["delivered_kit_ids"] = expected
            order["reservations"] = []
            delivery = {
                "delivery_id": delivery_id,
                "order_id": order_id,
                "station": order["station"],
                "issue": order["issue"],
                "kit_ids": expected,
                "at": at,
            }
            self.deliveries[delivery_id] = delivery
            self._changed()
            return {
                "delivery": self._delivery_view(delivery),
                "order": self._order_view(order),
                "kits": [self._kit_view(self.kits[kit_id]) for kit_id in expected],
            }

    # -- returns ----------------------------------------------------------

    def collect_returns(
        self, kit_ids: Any, *, collected_by: str | None = None
    ) -> dict[str, Any]:
        ids = _require_list(kit_ids, "collection.kit_ids")
        if not ids:
            raise ValidationError(
                "collection.kit_ids must not be empty",
                details=[{"path": "collection.kit_ids", "message": "must not be empty"}],
            )
        cleaned = [
            _require_str(value, f"collection.kit_ids[{index}]")
            for index, value in enumerate(ids)
        ]
        if len(set(cleaned)) != len(cleaned):
            raise ValidationError(
                "collection.kit_ids contains duplicates",
                details=[
                    {
                        "path": "collection.kit_ids",
                        "message": "each kit may be collected only once per request",
                    }
                ],
            )

        with self._lock:
            problems: list[dict[str, Any]] = []
            for kit_id in cleaned:
                kit = self.kits.get(kit_id)
                if kit is None:
                    problems.append(
                        {
                            "reason": "unknown_kit",
                            "kit_id": kit_id,
                            "message": "no such kit",
                        }
                    )
                    continue
                if kit.get("return_id") is None:
                    problems.append(
                        {
                            "reason": "no_return_obligation",
                            "kit_id": kit_id,
                            "status": kit["status"],
                            "message": "this kit is not awaiting return",
                        }
                    )
                    continue
                obligation = self.returns[kit["return_id"]]
                if obligation["status"] != RETURN_PENDING:
                    problems.append(
                        {
                            "reason": "already_collected",
                            "kit_id": kit_id,
                            "obligation_id": obligation["obligation_id"],
                            "message": "this kit was already collected",
                        }
                    )
            if problems:
                raise FulfillmentConflict(
                    "return collection rejected",
                    details=problems,
                )

            at = _now()
            collected: list[dict[str, Any]] = []
            for kit_id in cleaned:
                kit = self.kits[kit_id]
                obligation = self.returns[kit["return_id"]]
                obligation["status"] = RETURN_COLLECTED
                obligation["collected_at"] = at
                obligation["collected_by"] = collected_by
                kit["status"] = KIT_RETURNED
                kit["history"].append(
                    {
                        "action": "returned",
                        "at": at,
                        "obligation_id": obligation["obligation_id"],
                    }
                )
                collected.append(self._return_view(obligation))
            self._changed()
            return {"collected": collected}

    def list_returns(
        self,
        *,
        batch: str | None = None,
        status: str | None = None,
        station: str | None = None,
        issue: str | None = None,
    ) -> dict[str, Any]:
        with self._lock:
            obligations = [
                self._return_view(obligation)
                for obligation in self.returns.values()
                if (batch is None or batch in obligation["batch_ids"])
                and (status is None or obligation["status"] == status)
                and (station is None or obligation["station"] == station)
                and (issue is None or obligation["issue"] == issue)
            ]
            obligations.sort(key=lambda entry: entry["obligation_id"])
            return {"returns": obligations}
