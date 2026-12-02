"""Service composition, durable state and idempotent writes.

The HTTP layer talks to one :class:`Service`, which owns:

* the release :class:`~tactile.store.Store` (artifacts, reviews, issues),
* the physical :class:`~tactile.fulfillment.Fulfillment` inventory,
* the press :class:`~tactile.recovery.Recovery` accounts (fees, demand notes,
  bank payments and refunds),
* an idempotency log for write requests,
* one JSON state file that every mutation is snapshotted to.

All three stores share a single re-entrant lock, so a recall, a delivery, a
demand-note issue and a bank entry cannot interleave: the operation that takes
the lock first produces its result, and the later one observes it (and fails if
it is no longer valid).

Idempotency
-----------
A write carries an ``Idempotency-Key`` header (or an ``idempotency_key`` body
field).  The key is bound to the operation name and the exact canonical request
body.  Replaying the same key with the same content returns the recorded
response verbatim (and does not re-execute); reusing the key for different
content fails with ``409 idempotency_conflict``.  Only successful responses are
recorded, so a failed request can be corrected and retried under the same key.
"""

from __future__ import annotations

import json
import os
import threading
from pathlib import Path
from typing import Any

from .fulfillment import Fulfillment
from .model import IdempotencyConflict, Route, Table, canonical_json
from .reader import decode_marker
from .recovery import Recovery
from .shuttle import Shuttle
from .store import Store


class StateFile:
    """Atomic JSON snapshot of the whole service."""

    def __init__(self, path: str | os.PathLike[str] | None):
        self.path = None if path is None else Path(path)

    def load(self) -> dict[str, Any]:
        if self.path is None or not self.path.exists():
            return {}
        try:
            with self.path.open(encoding="utf-8") as handle:
                data = json.load(handle)
        except (OSError, json.JSONDecodeError) as exc:
            # Never silently start from an empty state when a state file exists:
            # that would quietly forget issued kits and open return obligations.
            raise RuntimeError(
                f"state file {str(self.path)!r} is unreadable: {exc}"
            ) from exc
        if not isinstance(data, dict):
            raise RuntimeError(f"state file {str(self.path)!r} is not an object")
        return data

    def save(self, data: dict[str, Any]) -> None:
        if self.path is None:
            return
        self.path.parent.mkdir(parents=True, exist_ok=True)
        temporary = self.path.with_suffix(self.path.suffix + ".tmp")
        with temporary.open("w", encoding="utf-8") as handle:
            json.dump(data, handle, ensure_ascii=False, default=_json_default)
            handle.flush()
            os.fsync(handle.fileno())
        os.replace(temporary, self.path)
        # Also flush the directory entry, so the rename itself is durable.
        try:
            directory = os.open(str(self.path.parent), os.O_RDONLY)
        except OSError:
            return
        try:
            os.fsync(directory)
        finally:
            os.close(directory)


def _json_default(value: Any) -> Any:
    # Route/Table are frozen dataclasses stored on artifacts; their raw input
    # is the canonical form, and that is enough to rebuild them on restore.
    if hasattr(value, "to_dict"):
        return value.to_dict()
    raise TypeError(f"Object of type {type(value).__name__} is not JSON serializable")


def _pair_keys(raw: Any) -> dict[tuple[str, int], Any]:
    """JSON object keys are strings; face reviews use ``(orientation, page)``."""

    result: dict[tuple[str, int], Any] = {}
    for key, value in raw.items():
        orientation, _, page = key.partition(":")
        result[(orientation, int(page))] = value
    return result


def _pair_entries(values: dict[tuple[str, int], Any]) -> dict[str, Any]:
    return {f"{orientation}:{page}": value for (orientation, page), value in values.items()}


class Service:
    def __init__(
        self,
        *,
        state_path: str | os.PathLike[str] | None = None,
        require_issued_issues: bool = True,
    ) -> None:
        self._lock = threading.RLock()
        self.state_file = StateFile(state_path)
        self.store = Store(lock=self._lock, on_change=self._persist)
        self.fulfillment = Fulfillment(
            issue_lookup=self.store.find_issue if require_issued_issues else None,
            lock=self._lock,
            on_change=self._persist,
        )
        self.recovery = Recovery(
            self.fulfillment,
            lock=self._lock,
            on_change=self._persist,
        )
        self.shuttle = Shuttle(
            lock=self._lock,
            on_change=self._persist,
            resolve_guide=self._resolve_platform_guide,
        )
        self._idempotency: dict[str, dict[str, Any]] = {}
        self._restore()

    def _resolve_platform_guide(
        self, issue: str, orientation: str, sign: str
    ) -> dict[str, Any]:
        """Resolve a platform guidance binding to the foldout's actual page.

        The binding names an issued issue number, one of its two reading
        orientations and a sign marker id.  Page numbers come from the layout
        engine through :func:`tactile.reader.decode_marker`; a missing issue
        or marker raises the same machine-readable errors as the read API.
        """

        release = self.store.find_issue(issue)
        decoded = decode_marker(release, orientation, sign)
        return {
            "page": decoded["page"],
            "page_count": decoded["page_count"],
            "marker": decoded["marker"],
            "items_on_page": decoded["items_on_page"],
        }

    # -- persistence -----------------------------------------------------

    def _snapshot(self) -> dict[str, Any]:
        return {
            "version": 3,
            "artifacts": self.store.artifacts,
            "releases": {
                release_id: {**release, "reviews": _pair_entries(release["reviews"])}
                for release_id, release in self.store.releases.items()
            },
            "fulfillment": {
                "batches": self.fulfillment.batches,
                "kits": self.fulfillment.kits,
                "orders": self.fulfillment.orders,
                "deliveries": self.fulfillment.deliveries,
                "returns": self.fulfillment.returns,
                "order_seq": self.fulfillment._order_seq,
                "delivery_seq": self.fulfillment._delivery_seq,
                "return_seq": self.fulfillment._return_seq,
            },
            "recovery": {
                "presses": self.recovery.presses,
                "fees": self.recovery.fees,
                "dunnings": self.recovery.dunnings,
                "payments": self.recovery.payments,
                "refunds": self.recovery.refunds,
                "bank_serials": self.recovery.bank_serials,
                "fee_seq": self.recovery._fee_seq,
                "dunning_seq": self.recovery._dunning_seq,
                "payment_seq": self.recovery._payment_seq,
                "refund_seq": self.recovery._refund_seq,
            },
            "shuttle": self.shuttle.to_state(),
            "idempotency": self._idempotency,
        }

    def _persist(self) -> None:
        with self._lock:
            self.state_file.save(self._snapshot())

    def _restore(self) -> None:
        data = self.state_file.load()
        if not data:
            return
        with self._lock:
            artifacts = data.get("artifacts", {})
            for artifact in artifacts.values():
                if not isinstance(artifact.get("route"), Route):
                    artifact["route"] = Route.from_dict(artifact["route_raw"])
                tables = artifact.get("tables", {})
                artifact["tables"] = {
                    version: (table if isinstance(table, Table) else Table.from_dict(table))
                    for version, table in tables.items()
                }
            self.store.artifacts = artifacts
            releases: dict[str, dict[str, Any]] = {}
            for release_id, release in data.get("releases", {}).items():
                release = dict(release)
                release["reviews"] = _pair_keys(release.get("reviews", {}))
                releases[release_id] = release
            self.store.releases = releases

            fulfillment = data.get("fulfillment", {})
            self.fulfillment.batches = fulfillment.get("batches", {})
            self.fulfillment.kits = fulfillment.get("kits", {})
            self.fulfillment.orders = fulfillment.get("orders", {})
            self.fulfillment.deliveries = fulfillment.get("deliveries", {})
            self.fulfillment.returns = fulfillment.get("returns", {})
            self.fulfillment._order_seq = fulfillment.get("order_seq", 0)
            self.fulfillment._delivery_seq = fulfillment.get("delivery_seq", 0)
            self.fulfillment._return_seq = fulfillment.get("return_seq", 0)

            recovery = data.get("recovery", {})
            self.recovery.presses = recovery.get("presses", {})
            self.recovery.fees = recovery.get("fees", {})
            self.recovery.dunnings = recovery.get("dunnings", {})
            self.recovery.payments = recovery.get("payments", {})
            self.recovery.refunds = recovery.get("refunds", {})
            self.recovery.bank_serials = recovery.get("bank_serials", {})
            self.recovery._fee_seq = recovery.get("fee_seq", 0)
            self.recovery._dunning_seq = recovery.get("dunning_seq", 0)
            self.recovery._payment_seq = recovery.get("payment_seq", 0)
            self.recovery._refund_seq = recovery.get("refund_seq", 0)
            self.recovery._sync_seqs()
            self._idempotency = data.get("idempotency", {})
            self.shuttle.load_state(data.get("shuttle", {}))

    # -- idempotency -----------------------------------------------------

    @staticmethod
    def _content(
        operation: str, key: str | None, payload: Any
    ) -> dict[str, Any] | None:
        if key is None:
            return None
        data = payload if isinstance(payload, dict) else {}
        if "idempotency_key" in data:
            data = {k: v for k, v in data.items() if k != "idempotency_key"}
        return {"key": key, "operation": operation, "body": canonical_json(data)}

    def _replay(
        self, operation: str, key: str | None, payload: Any
    ) -> dict[str, Any] | None:
        record = self._content(operation, key, payload)
        if record is None:
            return None
        stored = self._idempotency.get(key)
        if stored is None:
            return None
        if stored["body"] != record["body"] or stored["operation"] != operation:
            raise IdempotencyConflict(
                "idempotency key reused with different content",
                details=[
                    {
                        "reason": "idempotency_conflict",
                        "operation": operation,
                        "idempotency_key": key,
                        "message": (
                            "this key was already used for a different request; "
                            "use a new key for a new operation"
                        ),
                    }
                ],
            )
        return stored

    def _remember(
        self,
        operation: str,
        key: str | None,
        payload: Any,
        response: dict[str, Any],
        *,
        status: int,
    ) -> None:
        record = self._content(operation, key, payload)
        if record is None:
            return
        self._idempotency[key] = {
            "operation": operation,
            "key": key,
            "body": record["body"],
            "status": status,
            "response": response,
        }
        self._persist()

    def write(
        self, operation: str, key: str | None, payload: Any, handler
    ) -> tuple[int, dict[str, Any]]:
        """Run one idempotent write.  ``handler`` returns ``(status, body)``."""

        with self._lock:
            replayed = self._replay(operation, key, payload)
            if replayed is not None:
                return replayed["status"], replayed["response"]
            status, response = handler(payload if isinstance(payload, dict) else {})
            self._remember(operation, key, payload, response, status=status)
            return status, response

    # -- issue lookup ----------------------------------------------------

    def resolve_issue(self, issue: str) -> dict[str, Any]:
        """The issued release behind an issue number, plus its physical stock."""

        release = self.store.find_issue(issue)
        artifact = self.store.artifacts[release["artifact_id"]]
        return {
            "issue": issue,
            "release_id": release["release_id"],
            "release_number": release["number"],
            "artifact_id": artifact["artifact_id"],
            "route_id": artifact["route"].route_id,
            "status": release["status"],
            "issued_at": release["issued_at"],
            "page_counts": {
                orientation: len(release["layouts"][orientation]["pages"])
                for orientation in ("origin", "destination")
            },
            "batches": sorted(
                [
                    {
                        "batch_id": batch["batch_id"],
                        "orientation": batch["orientation"],
                        "quantity": batch["quantity"],
                        "consumed": batch["consumed"],
                        "remaining": batch["quantity"] - batch["consumed"],
                        "recalled": batch["recalled"],
                    }
                    for batch in self.fulfillment.batches.values()
                    if batch["issue"] == issue
                ],
                key=lambda entry: entry["batch_id"],
            ),
            "kits": sorted(
                [
                    {
                        "kit_id": kit["kit_id"],
                        "station": kit["station"],
                        "status": kit["status"],
                    }
                    for kit in self.fulfillment.kits.values()
                    if kit["issue"] == issue
                ],
                key=lambda entry: entry["kit_id"],
            ),
        }

    # -- read-only convenience ------------------------------------------

    def read_issue(self, issue: str, **kwargs: Any) -> dict[str, Any]:
        self.store.find_issue(issue)
        return self.store.read_issue(issue, **kwargs)

    def read(self, artifact_id: str, **kwargs: Any) -> dict[str, Any]:
        return self.store.read(artifact_id, **kwargs)
