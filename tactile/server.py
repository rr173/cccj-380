"""Minimal HTTP server (standard library only).

Routes
------

``GET  /health``
``GET  /api/schema``                documentation of the request shapes
``GET  /api/tables``                built-in conversion table versions
``POST /api/artifacts``             create from {"route", "table"}
``GET  /api/artifacts/{id}``
``POST /api/artifacts/{id}/revise`` {"table"?, "route"?}
``POST /api/releases/{id}/review``  {"reviewer", "faces": [{orientation, page,
                                    page_digest}]}
``POST /api/releases/{id}/publish``
``GET  /api/releases/{id}``
``GET  /api/releases/{id}/preview?orientation=origin|destination``
``GET  /api/artifacts/{id}/read?release_id=&orientation=&page=``
``GET  /api/artifacts/{id}/preview?orientation=``
``POST /api/artifacts/{id}/supersede``  {"reason"}
``GET  /api/issues/{issue}?orientation=&marker=&page=``
``GET  /api/issues/{issue}``         issue + its press batches and physical stock

Physical kits and recalls
-------------------------
``POST /api/batches``               {"batch_id", "issue", "orientation", "quantity"}
``GET  /api/batches/{id}``
``GET  /api/batches/{id}/kits``      every kit carrying a sheet from this batch
``POST /api/batches/{id}/recall``   {"reason"?}; permanent, cascades to kits
``POST /api/kits``                  {"station", "issue", "kits": [...]} all-or-nothing
``GET  /api/kits/{kit_id}``
``GET  /api/stock?station=&issue=``
``POST /api/orders``                {"station", "issue", "quantity"}
``GET  /api/orders?station=&issue=`` / ``GET /api/orders/{id}``
``POST /api/orders/{id}/deliver``   {"kit_ids": [whole current reservation]}
``GET  /api/returns?batch=|status=|station=|issue=``
``POST /api/returns``               {"kit_ids": [...], "collected_by"?}

Press cost recovery
-------------------
``POST /api/batches/{id}/press``     {"press_id", "press_name"?}; immutable
``GET  /api/batches/{id}/press``
``GET  /api/presses`` / ``GET /api/presses/{id}``  account totals and basis
``POST /api/fees``                   {"kit_id", "amount" cents, "memo"?}
``GET  /api/fees?press=&kit=&issue=`` / ``GET /api/fees/{id}``
``POST /api/dunnings``               {"press_id", "amount", "memo"?}
``GET  /api/dunnings?press=&status=`` / ``GET /api/dunnings/{id}``
``POST /api/dunnings/{id}/close``    {"reason"?}; releases the outstanding part
``POST /api/payments``               {"bank_serial", "dunning_id", "amount", "memo"?}
``GET  /api/payments?bank_serial=`` / ``GET /api/payments/{id}``
``POST /api/refunds``                {"bank_serial", "payment_id", "amount", "memo"?}
``GET  /api/refunds?press=&payment=`` / ``GET /api/refunds/{id}``

Every write accepts an ``Idempotency-Key`` header, or an ``idempotency_key``
body field.  The same key with the same canonical body replays the original
response; the same key with a different body is ``409 idempotency_conflict``.
Payments and refunds additionally treat their bank serial number as a natural
idempotency key.  With ``--state FILE`` all of the above is snapshotted
atomically and restored on start-up.
"""

from __future__ import annotations

import json
import sys
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from urllib.parse import parse_qs, urlparse

from .model import TactileError
from .preview import preview as preview_artifact, preview_release
from .samples import SAMPLE_TABLES
from .service import Service


SCHEMA = {
    "description": (
        "Tactile transfer leaflet service. Route content is token-based and is "
        "translated only through a versioned phrase-to-cell table."
    ),
    "create": {
        "route": {
            "route_id": "string",
            "geometry": {"line_width": "int", "page_lines": "int", "footer_lines": "int"},
            "table_version": "string",
            "footer": [
                "token; default [{\"page\": true}] renders the footer page placeholder"
            ],
            "directions": {
                "origin": {"items": ["item"]},
                "destination": {"items": ["item"]},
            },
        },
        "item": {
            "instruction": {"id": "string", "kind": "instruction", "tokens": ["token"]},
            "fork": {
                "id": "string",
                "kind": "fork",
                "heading": ["token"],
                "options": [{"label": ["token"], "target": "marker id"}],
            },
        },
        "token": {
            "phrase": "phrase key in the table",
            "marker": "item id; rendered as that item's actual page number",
            "glue_before": "bool, never break before this token",
            "glue_after": "bool, never break after this token",
        },
        "table": {
            "version": "string",
            "separator": "single cell used between tokens (default braille blank)",
            "clusters": ["unbreakable cell sequences inside a phrase"],
            "no_break_before": ["cell that may not start a line"],
            "no_break_after": ["cell that may not end a line"],
            "phrases": {"key": "cell string"},
            "digits": {"0-9": "cell"},
            "marker_prefix": "cell(s) before a page number",
            "marker_suffix": "cell(s) after a page number",
        },
    },
    "reviews": (
        "A review names a direction, a page and the page_digest of that exact "
        "face in that exact release. Digests that do not match are rejected with "
        "409, so content from an unfinished repagination is never signed off."
    ),
    "reading": (
        "Reading requires an issued release id. Marker tokens are decoded to the "
        "page of their target item in the original orientation."
    ),
    "fulfillment": {
        "description": (
            "Physical kits: press batches, station stock, orders, handover and "
            "recalls. All write requests accept an Idempotency-Key header."
        ),
        "batch": {
            "batch_id": "string",
            "issue": "issue number of an issued leaflet",
            "orientation": "origin|destination",
            "quantity": "int >= 1",
        },
        "registration": {
            "station": "string",
            "issue": "issue number",
            "kits": [
                {
                    "kit_id": "unique kit number",
                    "batches": {"origin": "batch id", "destination": "batch id"},
                }
            ],
        },
        "kit_states": [
            "in_stock",
            "reserved",
            "quarantined",
            "delivered",
            "pending_return",
            "returned",
        ],
        "order": {
            "station": "string",
            "issue": "issue number",
            "quantity": "int >= 1",
        },
        "delivery": {
            "kit_ids": (
                "every kit number currently reserved to this order, exactly once; "
                "the handover is all-or-nothing and cannot be repeated"
            )
        },
        "collection": {
            "kit_ids": ["kit numbers with a pending return obligation"],
            "collected_by": "string?",
        },
        "recall": {"reason": "string?"},
        "idempotency": (
            "Idempotency-Key header or idempotency_key body field; identical "
            "replay returns the first response, different content is 409."
        ),
    },
    "recovery": {
        "description": (
            "Press cost recovery for recalled kits. Assign a press to each "
            "batch, register one processing fee per collected kit, issue "
            "demand notes against a press's open amount, then record bank "
            "payments and refunds. All amounts are integer cents."
        ),
        "press_assignment": {"press_id": "string", "press_name": "string?"},
        "fee": {"kit_id": "collected kit id", "amount": "int cents >= 1", "memo": "string?"},
        "dunning": {"press_id": "string", "amount": "int cents <= issueable", "memo": "string?"},
        "payment": {
            "bank_serial": "unique incoming bank entry number",
            "dunning_id": "open note to credit",
            "amount": "int cents <= the note's outstanding balance",
            "memo": "string?",
        },
        "refund": {
            "bank_serial": "unique outgoing bank entry number",
            "payment_id": "the payment being refunded",
            "amount": "int cents <= the payment's unrefunded balance",
            "memo": "string?",
        },
        "splitting": (
            "One recalled face: its press carries the whole fee. Both faces "
            "recalled: half each, the odd extra cent goes to the origin "
            "direction; when one press prints both faces the shares combine. "
            "The split is recomputed from live recall state, so recalling the "
            "second face re-splits existing fees without rewriting issued notes."
        ),
        "bank_idempotency": (
            "A bank serial is its own idempotency key: the same serial with the "
            "same content returns the original entry; the same serial with "
            "different content, or reused across payments and refunds, is 409."
        ),
    },
}


SHUTTLE_SCHEMA = {
    "description": (
        "Wheelchair shuttle booking inside the tactile leaflet service.  Time "
        "is integer minutes after midnight; one operating day does not cross "
        "midnight.  The timetable for a day is registered and enabled once "
        "as a whole and then fixed.  Every platform stop binds its boarding "
        "guidance to an issued foldout {issue, orientation, sign}; itinerary "
        "legs return the resolved actual foldout page."
    ),
    "rules": {
        "capacity": (
            "Wheelchair spaces are accounted separately on every adjacent "
            "stop pair of a trip.  A group of N occupies N spaces on each "
            "pair its leg covers; after alighting, later pairs of the same "
            "trip are free for other bookings.  The whole group always rides "
            "the same legs together."
        ),
        "transfer": "Same-station transfers need at least 5 minutes between alighting arrival and next boarding departure.",
        "max_trips": "A complete itinerary uses at most 3 legs on distinct trips.",
        "ordering": (
            "Feasible itineraries are ranked by earliest final arrival, then "
            "fewest legs, then lexicographic comparison of each leg's "
            "(trip_no, boarding stop seq, alighting stop seq) in leg order."
        ),
        "suspension": (
            "A suspension is a half-open [start_minute, end_minute) interval on "
            "one platform.  An unboarded leg is unavailable when its boarding "
            "departure minute is inside its boarding platform's interval or "
            "its alighting arrival minute is inside its alighting platform's "
            "interval.  Trains pass through; already boarded legs keep their "
            "original alighting connection.  Revoking a record lifts only that "
            "record."
        ),
        "recovery": (
            "When an itinerary fails, all unboarded legs are released and "
            "boarded legs with their pair seats are kept; re-planning starts "
            "from the original origin or from the last boarded leg's original "
            "alighting stop, respecting the current clock, the passenger's "
            "earliest minute and the 5-minute transfer.  A FIFO refill over "
            "original booking order completes deficient bookings atomically; "
            "a booking missing any leg stays waitlisted and holds no partial "
            "seats.  Complete valid reservations are left untouched."
        ),
        "boarding": (
            "Station staff confirm the whole group at the departure minute, "
            "naming the current next segment id and the booking version they "
            "saw.  A stale version (after reconfiguration) is 409 "
            "stale_version.  Advancing the clock past a held leg's departure "
            "without confirmation marks it missed and triggers recovery."
        ),
        "cancellation": (
            "A passenger with no boarded leg, or one who has reached the "
            "previous boarded leg's scheduled alighting minute, may cancel "
            "the unperformed remainder and release its seats.  A completed "
            "booking (boarded and arrived at the destination) is terminal."
        ),
        "durability": (
            "All writes share one lock and one monotonic event order; with "
            "--state FILE the whole shuttle state is snapshotted atomically "
            "and restored on restart."
        ),
    },
    "timetable_registration": {
        "method": "POST",
        "path": "/api/shuttle/days/{day}/timetable",
        "body": {
            "trips": [
                {
                    "trip_no": "W1 (unique within the day)",
                    "wheelchair_capacity": "int >= 1, spaces per adjacent pair",
                    "stops": [
                        {
                            "station": "station code/name",
                            "platform": "platform code, unique platform identity",
                            "minute": "shorthand: arrive == depart",
                            "arrive_minute": "or explicit arrival",
                            "depart_minute": "or explicit departure",
                            "guide": {
                                "issue": "issued foldout issue number",
                                "orientation": "origin|destination",
                                "sign": "marker/item id in that direction",
                            },
                        }
                    ],
                }
            ]
        },
        "notes": (
            "Stops are ordered; their array index is the 0-based stop sequence "
            "used by the tie-break.  Times must be non-decreasing.  Every "
            "guide binding must resolve to a real page of an issued foldout; "
            "the whole registration is all-or-nothing and a second "
            "registration for the day is 409 timetable_already_enabled."
        ),
    },
    "clock": {
        "method": "POST",
        "path": "/api/shuttle/days/{day}/clock",
        "body": {"minute": "absolute minute 0..1440 (monotonic)"},
        "alternative": {"advance": "positive delta minutes"},
    },
    "suspension": {
        "register": "POST /api/shuttle/days/{day}/suspensions",
        "register_body": {
            "platform": "platform code from the timetable",
            "start_minute": "int",
            "end_minute": "int, start < end; interval is [start, end)",
            "reason": "optional string",
        },
        "revoke": "POST /api/shuttle/days/{day}/suspensions/{suspension_id}/revoke",
        "list": "GET /api/shuttle/days/{day}/suspensions",
    },
    "booking": {
        "create": "POST /api/shuttle/days/{day}/bookings",
        "create_body": {
            "origin_station": "station served by the timetable",
            "destination_station": "different served station",
            "earliest_minute": "int 0..1439, earliest departable minute",
            "wheelchairs": "int >= 1, wheelchair spaces needed together",
            "actor": "optional passenger/staff label",
        },
        "query": "GET /api/shuttle/bookings/{booking_id}",
        "list_day": "GET /api/shuttle/days/{day}/bookings",
        "board": "POST /api/shuttle/bookings/{booking_id}/board",
        "board_body": {
            "segment_id": "the current next segment id from the booking view",
            "version": "booking version seen by staff",
            "actor": "optional staff label",
        },
        "cancel": "POST /api/shuttle/bookings/{booking_id}/cancel",
        "cancel_body": {"reason": "optional string"},
        "statuses": [
            "waitlist (no complete chain yet; boarded prefix may remain)",
            "booked (complete itinerary, nothing boarded)",
            "in_progress (at least one leg boarded)",
            "completed (boarded and reached final destination)",
            "cancelled",
        ],
    },
    "events": "GET /api/shuttle/events?day={day} -> monotonic total-order audit log",
    "idempotency": (
        "Every write accepts an Idempotency-Key header or idempotency_key body "
        "field with the same replay/conflict semantics as the leaflet API."
    ),
}


class Handler(BaseHTTPRequestHandler):
    server_version = "TactileLeaflet/1.0"
    service: Service  # injected by make_server

    @property
    def store(self):
        return self.service.store

    # -- physical inventory, orders, handover, recalls --------------------

    def _idempotency_key(self) -> str | None:
        header = self.headers.get("Idempotency-Key") or self.headers.get(
            "X-Idempotency-Key"
        )
        return header.strip() if header and header.strip() else None

    def _write(
        self, operation: str, handler, *, status: int = 200
    ) -> None:
        """Read the JSON body, run the write under the key, and respond.

        A key may be supplied as the ``Idempotency-Key`` header or as an
        ``idempotency_key`` body field.  Replays return the original status and
        body; content differences are rejected by :class:`Service`.
        """

        payload = self._read_json()
        if not isinstance(payload, dict):
            raise TactileError("request body must be an object")
        key = self._idempotency_key()
        if key is None:
            body_key = payload.get("idempotency_key")
            if body_key is not None:
                if not isinstance(body_key, str) or not body_key.strip():
                    raise TactileError("idempotency_key must be a non-empty string")
                key = body_key.strip()
        final_status, body = self.service.write(
            operation,
            key,
            payload,
            lambda data: (status, handler(data)),
        )
        return self._send(final_status, body)

    def _fulfillment_route(
        self, method: str, parts: list[str], query: dict[str, list[str]]
    ) -> bool:
        if not parts or parts[0] != "api":
            return False
        fulfillment = self.service.fulfillment

        if parts[1:] == ["batches"] and method == "POST":
            self._write("batch.register", lambda data: fulfillment.register_batch(data), status=201)
            return True
        if len(parts) == 3 and parts[1] == "batches" and method == "GET":
            self._send(200, fulfillment.get_batch(parts[2]))
            return True
        if (
            len(parts) == 4
            and parts[1] == "batches"
            and parts[3] == "kits"
            and method == "GET"
        ):
            self._send(200, fulfillment.kits_for_batch(parts[2]))
            return True
        if (
            len(parts) == 4
            and parts[1] == "batches"
            and parts[3] == "recall"
            and method == "POST"
        ):
            self._write(
                "batch.recall",
                lambda data: fulfillment.recall_batch(
                    parts[2], reason=data.get("reason")
                ),
            )
            return True

        if parts[1:] == ["kits"] and method == "POST":
            self._write(
                "kits.register", lambda data: fulfillment.register_kits(data), status=201
            )
            return True
        if len(parts) == 3 and parts[1] == "kits" and method == "GET":
            self._send(200, fulfillment.get_kit(parts[2]))
            return True
        if parts[1:] == ["stock"] and method == "GET":
            station = _one(query, "station")
            self._send(
                200,
                fulfillment.get_stock(
                    station, _one(query, "issue", required=False)
                ),
            )
            return True

        if parts[1:] == ["orders"] and method == "POST":
            self._write(
                "order.create", lambda data: fulfillment.create_order(data), status=201
            )
            return True
        if parts[1:] == ["orders"] and method == "GET":
            self._send(
                200,
                fulfillment.list_orders(
                    station=_one(query, "station", required=False),
                    issue=_one(query, "issue", required=False),
                ),
            )
            return True
        if len(parts) == 3 and parts[1] == "orders" and method == "GET":
            self._send(200, fulfillment.get_order(parts[2]))
            return True
        if (
            len(parts) == 4
            and parts[1] == "orders"
            and parts[3] == "deliver"
            and method == "POST"
        ):
            self._write(
                "order.deliver",
                lambda data: fulfillment.deliver(
                    parts[2], data.get("kit_ids")
                ),
            )
            return True

        if parts[1:] == ["returns"] and method == "POST":
            self._write("returns.collect", lambda data: fulfillment.collect_returns(
                data.get("kit_ids"), collected_by=data.get("collected_by")
            ))
            return True
        if parts[1:] == ["returns"] and method == "GET":
            self._send(
                200,
                fulfillment.list_returns(
                    batch=_one(query, "batch", required=False),
                    status=_one(query, "status", required=False),
                    station=_one(query, "station", required=False),
                    issue=_one(query, "issue", required=False),
                ),
            )
            return True

        if len(parts) == 3 and parts[1] == "issues" and method == "GET":
            page = _optional_int(query, "page")
            if "orientation" not in query and page is None and "marker" not in query:
                self._send(200, self.service.resolve_issue(parts[2]))
            else:
                self._send(
                    200,
                    self.service.read_issue(
                        parts[2],
                        orientation=_one(query, "orientation"),
                        page=page,
                        marker=_one(query, "marker", required=False),
                    ),
                )
            return True
        return False

    # -- press cost recovery ---------------------------------------------

    def _recovery_route(
        self, method: str, parts: list[str], query: dict[str, list[str]]
    ) -> bool:
        if len(parts) < 2 or parts[0] != "api":
            return False
        recovery = self.service.recovery

        # POST /api/batches/{id}/press  -> immutable press assignment
        if (
            len(parts) == 4
            and parts[1] == "batches"
            and parts[3] == "press"
            and method == "POST"
        ):
            self._write(
                "batch.press",
                lambda data: recovery.assign_batch_press(parts[2], data),
            )
            return True
        # GET /api/batches/{id}/press
        if (
            len(parts) == 4
            and parts[1] == "batches"
            and parts[3] == "press"
            and method == "GET"
        ):
            self._send(200, recovery.get_batch_press(parts[2]))
            return True

        # Press accounts.
        if parts[1:] == ["presses"] and method == "GET":
            self._send(200, recovery.list_presses())
            return True
        if len(parts) == 3 and parts[1] == "presses" and method == "GET":
            self._send(200, recovery.get_press(parts[2]))
            return True

        # Processing fees.
        if parts[1:] == ["fees"] and method == "POST":
            self._write("fee.register", lambda data: recovery.register_fee(data), status=201)
            return True
        if parts[1:] == ["fees"] and method == "GET":
            self._send(
                200,
                recovery.list_fees(
                    press=_one(query, "press", required=False),
                    kit=_one(query, "kit", required=False),
                    issue=_one(query, "issue", required=False),
                ),
            )
            return True
        if len(parts) == 3 and parts[1] == "fees" and method == "GET":
            self._send(200, recovery.get_fee(parts[2]))
            return True

        # Demand notes.
        if parts[1:] == ["dunnings"] and method == "POST":
            self._write(
                "dunning.issue", lambda data: recovery.issue_dunning(data), status=201
            )
            return True
        if parts[1:] == ["dunnings"] and method == "GET":
            self._send(
                200,
                recovery.list_dunnings(
                    press=_one(query, "press", required=False),
                    status=_one(query, "status", required=False),
                ),
            )
            return True
        if len(parts) == 3 and parts[1] == "dunnings" and method == "GET":
            self._send(200, recovery.get_dunning(parts[2]))
            return True
        if (
            len(parts) == 4
            and parts[1] == "dunnings"
            and parts[3] == "close"
            and method == "POST"
        ):
            self._write(
                "dunning.close", lambda data: recovery.close_dunning(parts[2], data)
            )
            return True

        # Bank payments.
        if parts[1:] == ["payments"] and method == "POST":
            self._write(
                "payment.register",
                lambda data: recovery.register_payment(data),
                status=201,
            )
            return True
        if parts[1:] == ["payments"] and method == "GET":
            serial = _one(query, "bank_serial", required=False)
            if serial is not None:
                self._send(200, recovery.find_payment_by_serial(serial))
            else:
                raise TactileError(
                    "a payment lookup needs a bank_serial query parameter",
                    details=[
                        {
                            "path": "bank_serial",
                            "message": "use /api/payments?bank_serial=...",
                        }
                    ],
                )
            return True
        if len(parts) == 3 and parts[1] == "payments" and method == "GET":
            self._send(200, recovery.get_payment(parts[2]))
            return True

        # Refunds.
        if parts[1:] == ["refunds"] and method == "POST":
            self._write(
                "refund.register",
                lambda data: recovery.register_refund(data),
                status=201,
            )
            return True
        if parts[1:] == ["refunds"] and method == "GET":
            self._send(
                200,
                recovery.list_refunds(
                    press=_one(query, "press", required=False),
                    payment=_one(query, "payment", required=False),
                ),
            )
            return True
        if len(parts) == 3 and parts[1] == "refunds" and method == "GET":
            self._send(200, recovery.get_refund(parts[2]))
            return True
        return False

    # -- wheelchair shuttle bookings -------------------------------------

    def _shuttle_route(
        self, method: str, parts: list[str], query: dict[str, list[str]]
    ) -> bool:
        if len(parts) < 2 or parts[0] != "api" or parts[1] != "shuttle":
            return False
        shuttle = self.service.shuttle
        tail = parts[2:]

        if tail == ["schema"] and method == "GET":
            self._send(200, SHUTTLE_SCHEMA)
            return True
        if tail == [] and method == "GET":
            self._send(
                200,
                {
                    "service": "wheelchair-shuttle",
                    "schema": "/api/shuttle/schema",
                    "endpoints": [
                        "POST /api/shuttle/days/{day}/timetable",
                        "GET  /api/shuttle/days/{day}/timetable",
                        "GET  /api/shuttle/days/{day}",
                        "POST /api/shuttle/days/{day}/clock",
                        "POST /api/shuttle/days/{day}/suspensions",
                        "GET  /api/shuttle/days/{day}/suspensions",
                        "POST /api/shuttle/days/{day}/suspensions/{sid}/revoke",
                        "POST /api/shuttle/days/{day}/bookings",
                        "GET  /api/shuttle/days/{day}/bookings",
                        "GET  /api/shuttle/bookings/{booking_id}",
                        "POST /api/shuttle/bookings/{booking_id}/board",
                        "POST /api/shuttle/bookings/{booking_id}/cancel",
                        "GET  /api/shuttle/events?day=",
                    ],
                },
            )
            return True
        if tail == ["events"] and method == "GET":
            self._send(200, shuttle.list_events(_one(query, "day", required=False)))
            return True

        # /api/shuttle/bookings/{id}[/board|/cancel]
        if len(tail) >= 2 and tail[0] == "bookings":
            booking_id = tail[1]
            if len(tail) == 2 and method == "GET":
                self._send(200, shuttle.get_booking(booking_id))
                return True
            if len(tail) == 3 and tail[2] == "board" and method == "POST":
                self._write(
                    "shuttle.booking.board",
                    lambda data: shuttle.confirm_boarding(booking_id, data),
                )
                return True
            if len(tail) == 3 and tail[2] == "cancel" and method == "POST":
                self._write(
                    "shuttle.booking.cancel",
                    lambda data: shuttle.cancel_booking(booking_id, data),
                )
                return True
            return False

        # /api/shuttle/days/{day}/...
        if len(tail) >= 2 and tail[0] == "days":
            day = tail[1]
            rest = tail[2:]
            if not rest and method == "GET":
                self._send(200, shuttle.day_view(day))
                return True
            if rest == ["timetable"]:
                if method == "POST":
                    self._write(
                        "shuttle.timetable.register",
                        lambda data: shuttle.register_timetable(day, data),
                        status=201,
                    )
                    return True
                if method == "GET":
                    self._send(200, shuttle.get_timetable(day))
                    return True
            if rest == ["clock"] and method == "POST":
                self._write(
                    "shuttle.clock.advance",
                    lambda data: shuttle.advance_clock(day, data),
                )
                return True
            if rest == ["suspensions"]:
                if method == "POST":
                    self._write(
                        "shuttle.suspension.register",
                        lambda data: shuttle.register_suspension(day, data),
                        status=201,
                    )
                    return True
                if method == "GET":
                    self._send(200, shuttle.list_suspensions(day))
                    return True
            if (
                len(rest) == 3
                and rest[0] == "suspensions"
                and rest[2] == "revoke"
                and method == "POST"
            ):
                suspension_id = rest[1]
                self._write(
                    "shuttle.suspension.revoke",
                    lambda data: shuttle.revoke_suspension(day, suspension_id, data),
                )
                return True
            if rest == ["bookings"]:
                if method == "POST":
                    self._write(
                        "shuttle.booking.create",
                        lambda data: shuttle.create_booking(day, data),
                        status=201,
                    )
                    return True
                if method == "GET":
                    self._send(200, shuttle.list_bookings(day))
                    return True
        return False

    # -- plumbing --------------------------------------------------------

    def log_message(self, fmt: str, *args) -> None:  # quieter tests
        if self.server.verbose:  # type: ignore[attr-defined]
            super().log_message(fmt, *args)

    def _send(self, status: int, payload: object) -> None:
        body = json.dumps(payload, ensure_ascii=False, indent=2).encode("utf-8")
        self.send_response(status)
        self.send_header("Content-Type", "application/json; charset=utf-8")
        self.send_header("Content-Length", str(len(body)))
        self.send_header("Cache-Control", "no-store")
        self.end_headers()
        self.wfile.write(body)

    def _send_html(self, status: int, html: str) -> None:
        body = html.encode("utf-8")
        self.send_response(status)
        self.send_header("Content-Type", "text/html; charset=utf-8")
        self.send_header("Content-Length", str(len(body)))
        self.end_headers()
        self.wfile.write(body)

    def _read_json(self) -> object:
        length = int(self.headers.get("Content-Length") or 0)
        if length == 0:
            return {}
        raw = self.rfile.read(length)
        try:
            return json.loads(raw.decode("utf-8"))
        except (UnicodeDecodeError, json.JSONDecodeError) as exc:
            raise TactileError(f"request body is not valid JSON: {exc}") from exc

    def _path(self) -> tuple[list[str], dict[str, list[str]]]:
        parsed = urlparse(self.path)
        parts = [part for part in parsed.path.split("/") if part]
        return parts, parse_qs(parsed.query)

    def _dispatch(self, method: str) -> None:
        try:
            parts, query = self._path()
            if method == "GET" and parts == ["health"]:
                return self._send(200, {"status": "ok"})
            if method == "GET" and parts[:2] == ["api", "issues"] and len(parts) == 3:
                if (
                    "orientation" not in query
                    and "marker" not in query
                    and "page" not in query
                ):
                    return self._send(200, self.service.resolve_issue(parts[2]))
                return self._send(
                    200,
                    self.service.read_issue(
                        parts[2],
                        orientation=_one(query, "orientation"),
                        page=_optional_int(query, "page"),
                        marker=_one(query, "marker", required=False),
                    ),
                )
            if method == "GET" and parts == ["api", "schema"]:
                return self._send(200, SCHEMA)
            if method == "GET" and parts == ["api", "tables"]:
                return self._send(
                    200,
                    {
                        "tables": [
                            {"version": table["version"], "table": table}
                            for table in SAMPLE_TABLES
                        ]
                    },
                )
            if method == "GET" and parts == ["api", "issues"]:
                raise TactileError(
                    "an issue lookup needs an issue number",
                    details=[
                        {
                            "path": "issue",
                            "message": "use /api/issues/{issue}?orientation=...",
                        }
                    ],
                )
            if method == "POST" and parts == ["api", "artifacts"]:
                return self._write(
                    "artifacts.create",
                    lambda data: self.store.create(
                        data.get("route"), data.get("table")
                    ),
                    status=201,
                )
            if len(parts) >= 3 and parts[0] == "api" and parts[1] == "artifacts":
                artifact_id = parts[2]
                if method == "GET" and len(parts) == 3:
                    return self._send(200, self.store.get_artifact(artifact_id))
                if method == "POST" and parts[3:] == ["supersede"]:
                    def supersede(data):
                        reason = data.get("reason", "withdrawn")
                        if not isinstance(reason, str) or not reason.strip():
                            raise TactileError("reason must be a non-empty string")
                        return self.store.supersede(
                            artifact_id, reason=reason.strip()
                        )

                    return self._write("artifact.supersede", supersede)
                if method == "POST" and parts[3:] == ["revise"]:
                    return self._write(
                        "artifact.revise",
                        lambda data: self.store.revise(
                            artifact_id,
                            table_raw=data.get("table"),
                            route_raw=data.get("route"),
                        ),
                        status=201,
                    )
                if method == "GET" and parts[3:] == ["preview"]:
                    orientation = _one(query, "orientation")
                    return self._send(
                        200,
                        preview_artifact(
                            self.store,
                            artifact_id,
                            orientation=orientation,
                            page=_optional_int(query, "page"),
                        ),
                    )
                if method == "GET" and parts[3:] == ["read"]:
                    orientation = _one(query, "orientation")
                    page = _optional_int(query, "page")
                    return self._send(
                        200,
                        self.store.read(
                            artifact_id,
                            release_id=_one(query, "release_id", required=False),
                            orientation=orientation,
                            page=page,
                            marker=_one(query, "marker", required=False),
                        ),
                    )
            if len(parts) >= 3 and parts[0] == "api" and parts[1] == "releases":
                release_id = parts[2]
                if method == "GET" and len(parts) == 3:
                    return self._send(200, self.store.get_release(release_id))
                if method == "POST" and parts[3:] == ["review"]:
                    return self._write(
                        "release.review",
                        lambda data: self.store.review(
                            release_id,
                            data.get("reviewer"),
                            data.get("faces"),
                        ),
                    )
                if method == "POST" and parts[3:] == ["publish"]:
                    return self._write(
                        "release.publish",
                        lambda data: self.store.publish(release_id),
                    )
                if method == "GET" and parts[3:] == ["preview"]:
                    orientation = _one(query, "orientation")
                    return self._send(
                        200,
                        preview_release(
                            self.store,
                            release_id,
                            orientation=orientation,
                            page=_optional_int(query, "page"),
                        ),
                    )
            if self._fulfillment_route(method, parts, query):
                return None
            if self._recovery_route(method, parts, query):
                return None
            if self._shuttle_route(method, parts, query):
                return None
            if method == "GET" and parts == ["ui"]:
                return self._send_html(200, UI_HTML)
            if method == "GET" and not parts:
                return self._send_html(200, UI_HTML)
            raise TactileError(
                f"no route for {method} {self.path}",
                details=[{"reason": "unknown_route"}],
            )
        except TactileError as exc:
            self._send(exc.status, exc.to_dict())
        except Exception as exc:  # pragma: no cover - defensive
            self._send(
                500,
                {
                    "error": {
                        "code": "internal_error",
                        "message": str(exc),
                        "details": [],
                    }
                },
            )

    def do_GET(self) -> None:  # noqa: N802
        self._dispatch("GET")

    def do_POST(self) -> None:  # noqa: N802
        self._dispatch("POST")


def _one(query: dict[str, list[str]], key: str, *, required: bool = True) -> str | None:
    values = query.get(key)
    if not values:
        if required:
            raise TactileError(
                f"missing query parameter {key!r}",
                details=[{"path": key, "message": "required"}],
            )
        return None
    return values[-1]


def _optional_int(query: dict[str, list[str]], key: str) -> int | None:
    value = _one(query, key, required=False)
    if value is None:
        return None
    try:
        return int(value)
    except ValueError as exc:
        raise TactileError(
            f"query parameter {key!r} must be an integer",
            details=[{"path": key, "message": "must be an integer"}],
        ) from exc


UI_HTML = """
<!doctype html>
<html lang="en"><head><meta charset="utf-8"><title>Tactile leaflet service</title>
<style>
body{font-family:system-ui,sans-serif;margin:2rem;max-width:70rem}
pre{background:#f4f4f4;padding:1rem;overflow:auto;border-radius:6px}
.pending{color:#a15c00}.issued{color:#0a7a2f}.superseded{color:#888}
</style></head><body>
<h1>Tactile transfer leaflet service</h1>
<p>JSON API. Try <a href="/api/schema">/api/schema</a>,
<a href="/api/tables">/api/tables</a>.</p>
<p>Typical flow: <code>POST /api/artifacts</code> &rarr;
<code>GET /api/artifacts/{id}/preview?orientation=origin</code> &rarr;
<code>POST /api/releases/{id}/review</code> for every face &rarr;
<code>POST /api/releases/{id}/publish</code> &rarr;
<code>GET /api/artifacts/{id}/read?orientation=origin</code>.</p>
</body></html>
"""


class Server(ThreadingHTTPServer):
    daemon_threads = True
    allow_reuse_address = True

    def __init__(self, address, handler, service: Service, verbose: bool = False):
        super().__init__(address, handler)
        self.service = service
        self.store = service.store
        self.verbose = verbose


def make_server(
    host: str = "127.0.0.1",
    port: int = 8000,
    *,
    service: Service | None = None,
    state_path: str | None = None,
) -> Server:
    service = service or Service(state_path=state_path)
    handler = type("BoundHandler", (Handler,), {"service": service})
    return Server((host, port), handler, service, verbose=False)


def main(argv: list[str] | None = None) -> int:
    argv = list(sys.argv[1:] if argv is None else argv)
    host = "127.0.0.1"
    port = 8000
    verbose = False
    state_path = None
    index = 0
    while index < len(argv):
        arg = argv[index]
        if arg in {"--host", "-H"}:
            host = argv[index + 1]
            index += 2
        elif arg in {"--port", "-p"}:
            port = int(argv[index + 1])
            index += 2
        elif arg in {"--state", "-s"}:
            state_path = argv[index + 1]
            index += 2
        elif arg in {"--verbose", "-v"}:
            verbose = True
            index += 1
        elif arg in {"--help", "-h"}:
            print(
                "usage: python -m tactile [--host H] [--port P] "
                "[--state FILE] [--verbose]"
            )
            return 0
        else:
            print(f"unknown argument: {arg}", file=sys.stderr)
            return 2
    server = make_server(host, port, state_path=state_path)
    server.verbose = verbose
    print(f"listening on http://{host}:{server.server_address[1]}", flush=True)
    try:
        server.serve_forever()
    except KeyboardInterrupt:
        pass
    finally:
        server.server_close()
    return 0


if __name__ == "__main__":  # pragma: no cover
    raise SystemExit(main())
