"""Wheelchair shuttle booking for one operating day.

This module adds the accessible shuttle capability to the tactile leaflet
service.  A dispatcher registers the whole timetable of one operating day at
once; every platform stop binds its boarding guidance to an **issued** foldout
(issue number + reading orientation + sign marker).  The page the passenger
must turn to is resolved through the existing foldout layout engine, never
hand written.

Time is integer minutes after midnight and business never crosses midnight.

Capacity is accounted **per adjacent stop pair** of every trip: a booking of
``n`` wheelchair spaces occupies ``n`` slots on each pair its segment covers.
Companions stay on the same trip for the whole ride; after a group alights the
later pairs of the same trip are free for other bookings.

An itinerary is a chain of at most :data:`MAX_TRIPS` segments on distinct
trips.  Consecutive segments are linked at the same station with at least
:data:`TRANSFER_MINUTES` between the previous arrival and the next departure.
Feasible itineraries are ordered by ``(arrival minute, trip count,
lexicographic per-segment (trip number, boarding stop seq, alighting stop
seq))`` and the best one is reserved atomically for the whole group.

When an unboarded segment becomes unavailable (a platform suspension whose
half-open ``[start, end)`` interval contains the segment's boarding departure
or alighting arrival, or the departure minute is passed without boarding),
all *unboarded* segments of that booking are released while boarded segments
and their pair seats are kept.  The booking is re-planned from the original
origin (nothing boarded) or from the originally scheduled alighting stop of
the last boarded leg.  A single FIFO refill pass over booking order then
completes every deficient booking; a booking that cannot get a complete chain
stays on the waitlist and never holds partial seats.

Every mutating operation takes the same re-entrant lock as the leaflet stores
and appends one monotonic event, so dispatcher changes, staff boarding
confirmations and passenger bookings commit into one total order that survives
a restart when the service is given a state file.
"""

from __future__ import annotations

import re
import threading
from datetime import date, datetime, timezone
from typing import Any, Callable

from .model import Conflict, NotFound, TactileError, ValidationError

TRANSFER_MINUTES = 5
MAX_TRIPS = 3
DAY_MINUTE_MAX = 1439  # 23:59
END_OF_DAY_MINUTE = 1440  # 24:00 boundary, exclusive upper bound for intervals

ORIENTATIONS = ("origin", "destination")

#: Suspension/change trigger labels recorded on segments and events.
REASON_SUSPENSION = "suspension"
REASON_MISSED = "missed"
REASON_CANCELLED = "cancelled"
REASON_REPLACED = "replaced"

STATUS_WAITLIST = "waitlist"
STATUS_BOOKED = "booked"
STATUS_IN_PROGRESS = "in_progress"
STATUS_COMPLETED = "completed"
STATUS_CANCELLED = "cancelled"

SEG_HELD = "held"
SEG_BOARDED = "boarded"
SEG_RELEASED = "released"


# ---------------------------------------------------------------------------
# Errors
# ---------------------------------------------------------------------------


class ShuttleConflict(Conflict):
    """A shuttle operation conflicts with the recorded day state."""

    code = "shuttle_conflict"


class TimetableAlreadyEnabled(ShuttleConflict):
    code = "timetable_already_enabled"


class ClockRewind(ShuttleConflict):
    code = "clock_rewind"


class SuspensionAlreadyRevoked(ShuttleConflict):
    code = "suspension_already_revoked"


class BookingCancelled(ShuttleConflict):
    code = "booking_cancelled"


class BookingAlreadyCancelled(ShuttleConflict):
    code = "booking_already_cancelled"


class BookingCompleted(ShuttleConflict):
    code = "booking_completed"


class CancelNotAllowed(ShuttleConflict):
    code = "cancel_not_allowed"


class StaleVersion(ShuttleConflict):
    """A boarding confirmation names a reservation version that is gone."""

    code = "stale_version"


class SegmentNotNext(ShuttleConflict):
    code = "segment_not_next"


class SegmentNotBoardable(ShuttleConflict):
    code = "segment_not_boardable"


class SegmentMissed(ShuttleConflict):
    code = "segment_missed"


class GuideBindingError(ValidationError):
    """A platform guidance binding does not resolve to an issued foldout page."""

    code = "guide_unresolved"
    status = 422


class BookingNotFound(NotFound):
    code = "booking_not_found"


class SuspensionNotFound(NotFound):
    code = "suspension_not_found"


class OperatingDayNotFound(NotFound):
    code = "operating_day_not_found"


# ---------------------------------------------------------------------------
# Small helpers
# ---------------------------------------------------------------------------


def hhmm(minute: int | None) -> str | None:
    if minute is None:
        return None
    return f"{minute // 60:02d}:{minute % 60:02d}"


def _now_iso() -> str:
    return datetime.now(timezone.utc).isoformat(timespec="seconds")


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


def _require_str(value: Any, path: str, *, nonempty: bool = True) -> str:
    if not isinstance(value, str) or (nonempty and not value.strip()):
        raise ValidationError(
            f"{path}: must be a non-empty string",
            details=[{"path": path, "message": "must be a non-empty string"}],
        )
    return value.strip() if isinstance(value, str) else value


def _require_int(value: Any, path: str, *, minimum: int | None = None,
                 maximum: int | None = None) -> int:
    if isinstance(value, bool) or not isinstance(value, int):
        raise ValidationError(
            f"{path}: must be an integer",
            details=[{"path": path, "message": "must be an integer"}],
        )
    if minimum is not None and value < minimum:
        raise ValidationError(
            f"{path}: must be >= {minimum}",
            details=[{"path": path, "message": f"must be >= {minimum}"}],
        )
    if maximum is not None and value > maximum:
        raise ValidationError(
            f"{path}: must be <= {maximum}",
            details=[{"path": path, "message": f"must be <= {maximum}"}],
        )
    return value


def _validate_day(value: Any) -> str:
    text = _require_str(value, "day")
    if not re.fullmatch(r"\d{4}-\d{2}-\d{2}", text):
        raise ValidationError(
            "day: must be YYYY-MM-DD",
            details=[{"path": "day", "message": "must be YYYY-MM-DD"}],
        )
    try:
        date.fromisoformat(text)
    except ValueError as exc:
        raise ValidationError(
            f"day: invalid calendar date {text!r}",
            details=[{"path": "day", "message": str(exc)}],
        ) from exc
    return text


def _itinerary_sort_key(chain: list[dict[str, Any]]) -> tuple[Any, ...]:
    """The mandated tie-break key.

    Earliest alighting arrival wins, then fewest legs, then the segments in
    order compared by ``(trip number, boarding stop seq, alighting stop seq)``
    using ordinary lexicographic comparison for the trip number (its identifier
    as registered).
    """

    return (
        chain[-1]["alight_minute"],
        len(chain),
        tuple(
            (edge["trip_no"], edge["board_stop_seq"], edge["alight_stop_seq"])
            for edge in chain
        ),
    )


# ---------------------------------------------------------------------------
# The shuttle store / engine
# ---------------------------------------------------------------------------


class Shuttle:
    """Day-scoped timetable, suspensions, bookings and the reservation engine.

    The object is plain JSON state plus methods.  All mutating methods run
    under ``lock`` (a re-entrant lock shared with the leaflet service when
    embedded), and call ``on_change`` after a committed mutation so the host
    service can atomically snapshot its state file.
    """

    def __init__(
        self,
        *,
        lock: threading.RLock | None = None,
        on_change: Callable[[], None] | None = None,
        resolve_guide: Callable[[str, str, str], dict[str, Any]] | None = None,
    ) -> None:
        self._lock = lock or threading.RLock()
        self._on_change = on_change
        self._resolve_guide = resolve_guide or self._stub_resolve_guide
        self.days: dict[str, dict[str, Any]] = {}
        self.events: list[dict[str, Any]] = []
        self.booking_seq = 0
        self.segment_seq = 0
        self.suspension_seq = 0
        self.event_seq = 0

    @staticmethod
    def _stub_resolve_guide(issue: str, orientation: str, sign: str) -> dict[str, Any]:
        # Used only by standalone engine tests that do not run the foldout
        # store.  The HTTP service always wires the real issued-issue decoder.
        return {"issue": issue, "orientation": orientation, "sign": sign,
                "page": 1, "page_count": 1}

    # -- persistence ------------------------------------------------------

    def to_state(self) -> dict[str, Any]:
        return {
            "version": 1,
            "days": self.days,
            "events": self.events,
            "booking_seq": self.booking_seq,
            "segment_seq": self.segment_seq,
            "suspension_seq": self.suspension_seq,
            "event_seq": self.event_seq,
        }

    def load_state(self, data: dict[str, Any] | None) -> None:
        if not data:
            return
        self.days = data.get("days", {}) or {}
        self.events = data.get("events", []) or []
        self.booking_seq = int(data.get("booking_seq", 0))
        self.segment_seq = int(data.get("segment_seq", 0))
        self.suspension_seq = int(data.get("suspension_seq", 0))
        self.event_seq = int(data.get("event_seq", 0))

    def _changed(self) -> None:
        if self._on_change is not None:
            self._on_change()

    def _event(
        self,
        kind: str,
        *,
        day: str | None = None,
        booking_id: str | None = None,
        **detail: Any,
    ) -> dict[str, Any]:
        self.event_seq += 1
        event = {
            "seq": self.event_seq,
            "kind": kind,
            "day": day,
            "booking_id": booking_id,
            "at_clock": self._current_clock(day),
            "at": _now_iso(),
            **detail,
        }
        self.events.append(event)
        return event

    def _current_clock(self, day: str | None) -> int | None:
        if day is None:
            return None
        current = self.days.get(day)
        return current["clock_minute"] if current else None

    # -- lookups ----------------------------------------------------------

    def _day(self, day: str) -> dict[str, Any]:
        record = self.days.get(day)
        if record is None or not record.get("enabled"):
            raise OperatingDayNotFound(
                f"operating day {day!r} has no enabled timetable",
                details=[
                    {
                        "reason": "operating_day_not_found",
                        "day": day,
                        "message": "register and enable the whole timetable first",
                    }
                ],
            )
        return record

    def _find_booking(self, booking_id: str) -> tuple[str, dict[str, Any], dict[str, Any]]:
        for day, record in self.days.items():
            booking = record.get("bookings", {}).get(booking_id)
            if booking is not None:
                return day, record, booking
        raise BookingNotFound(
            f"booking {booking_id!r} not found",
            details=[{"reason": "booking_not_found", "booking_id": booking_id}],
        )

    def list_events(self, day: str | None = None) -> dict[str, Any]:
        with self._lock:
            events = self.events
            if day is not None:
                events = [event for event in events if event.get("day") == day]
            return {"events": list(events)}

    # -- timetable registration ------------------------------------------

    def register_timetable(self, day_raw: Any, payload: Any) -> dict[str, Any]:
        with self._lock:
            day = _validate_day(day_raw)
            payload = _require_dict(payload, "body")
            if day in self.days and self.days[day].get("enabled"):
                raise TimetableAlreadyEnabled(
                    f"timetable for {day} is already enabled and fixed",
                    details=[
                        {
                            "reason": "timetable_already_enabled",
                            "day": day,
                            "message": "an enabled day timetable cannot be replaced",
                        }
                    ],
                )

            trips_raw = _require_list(payload.get("trips"), "trips")
            if not trips_raw:
                raise ValidationError(
                    "trips: at least one trip is required",
                    details=[{"path": "trips", "message": "must contain at least one trip"}],
                )

            normalized_trips: list[dict[str, Any]] = []
            platform_index: dict[str, dict[str, Any]] = {}
            trip_numbers: set[str] = set()
            guide_cache: dict[tuple[str, str, str], dict[str, Any]] = {}

            for ti, trip_raw in enumerate(trips_raw):
                tpath = f"trips[{ti}]"
                trip_data = _require_dict(trip_raw, tpath)
                trip_no = _require_str(trip_data.get("trip_no"), f"{tpath}.trip_no")
                if trip_no in trip_numbers:
                    raise ValidationError(
                        f"{tpath}.trip_no: duplicate trip number {trip_no!r}",
                        details=[
                            {"path": f"{tpath}.trip_no", "message": "trip numbers must be unique within the day"}
                        ],
                    )
                trip_numbers.add(trip_no)
                capacity = _require_int(
                    trip_data.get("wheelchair_capacity"),
                    f"{tpath}.wheelchair_capacity",
                    minimum=1,
                )
                stops_raw = _require_list(trip_data.get("stops"), f"{tpath}.stops")
                if len(stops_raw) < 2:
                    raise ValidationError(
                        f"{tpath}.stops: a trip needs at least two ordered stops",
                        details=[{"path": f"{tpath}.stops", "message": "at least two stops required"}],
                    )

                stops: list[dict[str, Any]] = []
                previous_depart: int | None = None
                for si, stop_raw in enumerate(stops_raw):
                    spath = f"{tpath}.stops[{si}]"
                    stop_data = _require_dict(stop_raw, spath)
                    station = _require_str(stop_data.get("station"), f"{spath}.station")
                    platform = _require_str(stop_data.get("platform"), f"{spath}.platform")

                    arrive, depart = self._stop_times(stop_data, spath)
                    if arrive > depart:
                        raise ValidationError(
                            f"{spath}: arrival must not be later than departure",
                            details=[
                                {"path": spath, "message": f"arrive {arrive} > depart {depart}"}
                            ],
                        )
                    if previous_depart is not None and previous_depart > arrive:
                        raise ValidationError(
                            f"{spath}: stop times must be non-decreasing along the trip",
                            details=[
                                {
                                    "path": spath,
                                    "message": (
                                        f"previous departure {previous_depart} is later than "
                                        f"this arrival {arrive}"
                                    ),
                                }
                            ],
                        )
                    previous_depart = depart

                    guide = self._parse_guide(
                        stop_data.get("guide"), f"{spath}.guide", guide_cache
                    )

                    existing_platform = platform_index.get(platform)
                    platform_record = {
                        "platform": platform,
                        "station": station,
                        "guide": guide,
                    }
                    if existing_platform is not None:
                        if existing_platform["station"] != station:
                            raise ValidationError(
                                f"{spath}.platform: platform {platform!r} is bound to "
                                f"station {existing_platform['station']!r} elsewhere",
                                details=[
                                    {
                                        "path": f"{spath}.platform",
                                        "reason": "platform_station_conflict",
                                        "platform": platform,
                                    }
                                ],
                            )
                        if existing_platform["guide"] != guide:
                            raise ValidationError(
                                f"{spath}.guide: platform {platform!r} has one fixed "
                                "foldout guidance binding",
                                details=[
                                    {
                                        "path": f"{spath}.guide",
                                        "reason": "platform_guide_conflict",
                                        "platform": platform,
                                    }
                                ],
                            )
                    else:
                        platform_index[platform] = platform_record

                    stops.append(
                        {
                            "seq": si,
                            "station": station,
                            "platform": platform,
                            "arrive_minute": arrive,
                            "depart_minute": depart,
                            "guide": guide,
                        }
                    )

                normalized_trips.append(
                    {
                        "trip_no": trip_no,
                        "wheelchair_capacity": capacity,
                        "stops": stops,
                    }
                )

            record = {
                "day": day,
                "enabled": True,
                "clock_minute": 0,
                "timetable": {"trips": normalized_trips},
                "platforms": platform_index,
                "suspensions": [],
                "bookings": {},
                "booking_order": [],
                "registered_at": _now_iso(),
            }
            self.days[day] = record
            self._event(
                "timetable.enabled",
                day=day,
                trip_count=len(normalized_trips),
                platform_count=len(platform_index),
            )
            self._changed()
            return self.day_view(day)

    @staticmethod
    def _stop_times(stop_data: dict[str, Any], path: str) -> tuple[int, int]:
        """Return ``(arrive, depart)`` for one stop.

        ``minute`` is a shorthand setting both.  With explicit fields a
        missing side defaults to the other: a terminal stop only needs its
        arrival and an origin stop only its departure.
        """

        raw_short = stop_data.get("minute")
        raw_arrive = stop_data.get("arrive_minute")
        raw_depart = stop_data.get("depart_minute")
        if raw_short is not None and (raw_arrive is not None or raw_depart is not None):
            raise ValidationError(
                f"{path}: use either 'minute' or the explicit "
                "'arrive_minute'/'depart_minute' fields, not both",
                details=[{"path": path, "message": "mixing time forms is not allowed"}],
            )
        if raw_short is None and raw_arrive is None and raw_depart is None:
            raise ValidationError(
                f"{path}: a stop needs 'minute' or 'arrive_minute'/'depart_minute'",
                details=[{"path": path, "message": "missing stop time"}],
            )
        if raw_short is not None:
            minute = _require_int(
                raw_short, f"{path}.minute",
                minimum=0, maximum=DAY_MINUTE_MAX,
            )
            return minute, minute
        arrive = (
            _require_int(
                raw_arrive, f"{path}.arrive_minute",
                minimum=0, maximum=DAY_MINUTE_MAX,
            )
            if raw_arrive is not None else None
        )
        depart = (
            _require_int(
                raw_depart, f"{path}.depart_minute",
                minimum=0, maximum=DAY_MINUTE_MAX,
            )
            if raw_depart is not None else None
        )
        if arrive is None:
            arrive = depart  # type: ignore[assignment]
        if depart is None:
            depart = arrive  # type: ignore[assignment]
        return arrive, depart  # type: ignore[return-value]

    def _parse_guide(
        self,
        raw: Any,
        path: str,
        cache: dict[tuple[str, str, str], dict[str, Any]],
    ) -> dict[str, Any]:
        data = _require_dict(raw, path)
        issue = _require_str(data.get("issue"), f"{path}.issue")
        orientation = _require_str(data.get("orientation"), f"{path}.orientation")
        if orientation not in ORIENTATIONS:
            raise ValidationError(
                f"{path}.orientation: must be one of {ORIENTATIONS}",
                details=[
                    {"path": f"{path}.orientation", "message": "must be 'origin' or 'destination'"}
                ],
            )
        sign = _require_str(data.get("sign"), f"{path}.sign")
        key = (issue, orientation, sign)
        if key not in cache:
            try:
                resolved = self._resolve_guide(issue, orientation, sign)
            except TactileError as exc:
                raise GuideBindingError(
                    f"{path}: guidance sign {sign!r} does not resolve in issue "
                    f"{issue!r} ({orientation})",
                    details=[
                        {
                            "path": path,
                            "reason": "guide_unresolved",
                            "issue": issue,
                            "orientation": orientation,
                            "sign": sign,
                            "cause_code": exc.code,
                            "message": exc.message,
                        }
                    ],
                ) from exc
            page = resolved.get("page")
            if isinstance(page, bool) or not isinstance(page, int) or page < 1:
                raise GuideBindingError(
                    f"{path}: resolver returned no valid page for sign {sign!r}",
                    details=[
                        {"path": path, "reason": "guide_unresolved", "sign": sign}
                    ],
                )
            cache[key] = {
                "issue": issue,
                "orientation": orientation,
                "sign": sign,
                "page": page,
                "page_count": resolved.get("page_count"),
            }
        return dict(cache[key])

    # -- day / timetable queries ------------------------------------------

    def get_timetable(self, day_raw: Any) -> dict[str, Any]:
        with self._lock:
            day = _validate_day(day_raw)
            record = self._day(day)
            return {"day": day, "timetable": record["timetable"]}

    def day_view(self, day_raw: Any) -> dict[str, Any]:
        with self._lock:
            day = _validate_day(day_raw)
            record = self._day(day)
            return self._day_view(record)

    def _day_view(self, record: dict[str, Any]) -> dict[str, Any]:
        clock = record["clock_minute"]
        trips = record["timetable"]["trips"]
        return {
            "day": record["day"],
            "enabled": True,
            "clock_minute": clock,
            "clock_text": hhmm(clock),
            "timetable": {"trip_count": len(trips), "trips": trips},
            "platforms": sorted(record["platforms"].values(), key=lambda p: p["platform"]),
            "suspensions": list(record["suspensions"]),
            "booking_count": len(record["booking_order"]),
            "booking_order": list(record["booking_order"]),
            "bookings": [
                self._booking_view(record, record["bookings"][bid], brief=True)
                for bid in record["booking_order"]
            ],
        }

    def list_bookings(self, day_raw: Any) -> dict[str, Any]:
        with self._lock:
            day = _validate_day(day_raw)
            record = self._day(day)
            return {
                "day": day,
                "clock_minute": record["clock_minute"],
                "bookings": [
                    self._booking_view(record, record["bookings"][bid])
                    for bid in record["booking_order"]
                ],
            }

    def get_booking(self, booking_id: str) -> dict[str, Any]:
        with self._lock:
            _day, record, booking = self._find_booking(booking_id)
            return self._booking_view(record, booking)

    def list_suspensions(self, day_raw: Any) -> dict[str, Any]:
        with self._lock:
            day = _validate_day(day_raw)
            record = self._day(day)
            return {"day": day, "suspensions": list(record["suspensions"])}

    # -- operating clock --------------------------------------------------

    def advance_clock(self, day_raw: Any, payload: Any) -> dict[str, Any]:
        with self._lock:
            day = _validate_day(day_raw)
            payload = _require_dict(payload, "body")
            record = self._day(day)
            current = record["clock_minute"]

            has_absolute = "minute" in payload
            has_delta = "advance" in payload
            if has_absolute == has_delta:
                raise ValidationError(
                    "provide exactly one of 'minute' (absolute) or 'advance' (delta)",
                    details=[
                        {
                            "path": "minute",
                            "message": "use {'minute': M} or {'advance': N}",
                        }
                    ],
                )
            if has_absolute:
                target = _require_int(
                    payload["minute"], "minute", minimum=0, maximum=END_OF_DAY_MINUTE
                )
                if target < current:
                    raise ClockRewind(
                        f"clock cannot move backwards: {current} -> {target}",
                        details=[
                            {
                                "reason": "clock_rewind",
                                "current_minute": current,
                                "requested_minute": target,
                            }
                        ],
                    )
            else:
                delta = _require_int(payload["advance"], "advance", minimum=1)
                target = current + delta
                if target > END_OF_DAY_MINUTE:
                    raise ValidationError(
                        "advance would pass midnight (business does not cross midnight)",
                        details=[
                            {
                                "path": "advance",
                                "message": f"clock would reach {target} > {END_OF_DAY_MINUTE}",
                                "current_minute": current,
                            }
                        ],
                    )

            record["clock_minute"] = target
            missed = self._process_misses(record)
            reallocated = self._refill(record, trigger="clock")
            self._event(
                "clock.advanced",
                day=day,
                clock=target,
                from_clock=current,
                missed_bookings=missed,
                reallocated=[item["booking_id"] for item in reallocated],
            )
            self._changed()
            return {
                "day": self._day_view(record),
                "clock_minute": target,
                "clock_text": hhmm(target),
                "changes": {
                    "missed_bookings": missed,
                    "reallocated": reallocated,
                },
            }

    # -- suspensions ------------------------------------------------------

    def register_suspension(self, day_raw: Any, payload: Any) -> dict[str, Any]:
        with self._lock:
            day = _validate_day(day_raw)
            payload = _require_dict(payload, "body")
            record = self._day(day)
            platform = _require_str(payload.get("platform"), "platform")
            if platform not in record["platforms"]:
                raise ValidationError(
                    f"platform {platform!r} is not part of the enabled timetable",
                    details=[
                        {
                            "path": "platform",
                            "reason": "unknown_platform",
                            "platform": platform,
                            "known_platforms": sorted(record["platforms"]),
                        }
                    ],
                )
            start = _require_int(
                payload.get("start_minute"), "start_minute",
                minimum=0, maximum=END_OF_DAY_MINUTE,
            )
            end = _require_int(
                payload.get("end_minute"), "end_minute",
                minimum=0, maximum=END_OF_DAY_MINUTE,
            )
            if start >= end:
                raise ValidationError(
                    "suspension interval must satisfy start_minute < end_minute "
                    "(left-closed, right-open)",
                    details=[
                        {"path": "end_minute", "message": "interval must be non-empty"}
                    ],
                )
            reason = payload.get("reason")
            if reason is not None and not isinstance(reason, str):
                raise ValidationError(
                    "reason must be a string",
                    details=[{"path": "reason", "message": "must be a string"}],
                )

            self.suspension_seq += 1
            suspension = {
                "id": f"SP-{self.suspension_seq:04d}",
                "day": day,
                "platform": platform,
                "start_minute": start,
                "end_minute": end,
                "start_text": hhmm(start),
                "end_text": hhmm(end),
                "reason": (reason or "").strip(),
                "revoked": False,
                "created_clock": record["clock_minute"],
                "created_at": _now_iso(),
                "revoked_clock": None,
                "revoke_reason": None,
            }
            record["suspensions"].append(suspension)

            affected: list[str] = []
            active = [item for item in record["suspensions"] if not item["revoked"]]
            for bid in record["booking_order"]:
                booking = record["bookings"][bid]
                if booking["cancelled"]:
                    continue
                bad = [
                    seg
                    for seg in booking["segments"]
                    if seg["state"] == SEG_HELD and self._segment_suspended(active, seg)
                ]
                if bad:
                    self._release_unboarded(booking, reason=REASON_SUSPENSION)
                    affected.append(bid)

            reallocated = self._refill(record, trigger="suspension")
            self._event(
                "suspension.registered",
                day=day,
                suspension_id=suspension["id"],
                platform=platform,
                interval=[start, end],
                affected_bookings=affected,
                reallocated=[item["booking_id"] for item in reallocated],
            )
            self._changed()
            return {
                "suspension": suspension,
                "day": self._day_view(record),
                "changes": {
                    "affected_bookings": affected,
                    "reallocated": reallocated,
                },
            }

    def revoke_suspension(
        self, day_raw: Any, suspension_id: str, payload: Any = None
    ) -> dict[str, Any]:
        with self._lock:
            day = _validate_day(day_raw)
            if payload is None:
                payload = {}
            payload = _require_dict(payload, "body")
            record = self._day(day)
            suspension = next(
                (item for item in record["suspensions"] if item["id"] == suspension_id),
                None,
            )
            if suspension is None:
                raise SuspensionNotFound(
                    f"suspension {suspension_id!r} not found for day {day!r}",
                    details=[
                        {"reason": "suspension_not_found", "suspension_id": suspension_id}
                    ],
                )
            if suspension["revoked"]:
                raise SuspensionAlreadyRevoked(
                    f"suspension {suspension_id} is already revoked",
                    details=[
                        {
                            "reason": "suspension_already_revoked",
                            "suspension_id": suspension_id,
                        }
                    ],
                )
            reason = payload.get("reason")
            suspension["revoked"] = True
            suspension["revoked_clock"] = record["clock_minute"]
            suspension["revoke_reason"] = reason.strip() if isinstance(reason, str) else None

            # Revocation only removes this record's own constraint; the FIFO
            # refill may now complete waitlisted/reconfigured bookings.
            reallocated = self._refill(record, trigger="suspension_revoked")
            self._event(
                "suspension.revoked",
                day=day,
                suspension_id=suspension_id,
                reallocated=[item["booking_id"] for item in reallocated],
            )
            self._changed()
            return {
                "suspension": suspension,
                "day": self._day_view(record),
                "changes": {"reallocated": reallocated},
            }

    @staticmethod
    def _segment_suspended(
        suspensions: list[dict[str, Any]], segment: dict[str, Any]
    ) -> bool:
        """A held segment is blocked when an active half-open interval covers
        its boarding departure at the boarding platform or its alighting
        arrival at the alighting platform."""

        for suspension in suspensions:
            if suspension["platform"] == segment["board_platform"] and (
                suspension["start_minute"]
                <= segment["board_minute"]
                < suspension["end_minute"]
            ):
                return True
            if suspension["platform"] == segment["alight_platform"] and (
                suspension["start_minute"]
                <= segment["alight_minute"]
                < suspension["end_minute"]
            ):
                return True
        return False

    # -- bookings ---------------------------------------------------------

    def create_booking(self, day_raw: Any, payload: Any) -> dict[str, Any]:
        with self._lock:
            day = _validate_day(day_raw)
            payload = _require_dict(payload, "body")
            record = self._day(day)

            origin = _require_str(payload.get("origin_station"), "origin_station")
            destination = _require_str(
                payload.get("destination_station"), "destination_station"
            )
            if origin == destination:
                raise ValidationError(
                    "origin_station and destination_station must differ",
                    details=[
                        {
                            "path": "destination_station",
                            "reason": "same_station",
                            "message": "origin and destination are the same station",
                        }
                    ],
                )
            known_stations = {platform["station"] for platform in record["platforms"].values()}
            unknown = [name for name in (origin, destination) if name not in known_stations]
            if unknown:
                raise ValidationError(
                    f"station(s) not served by the timetable: {', '.join(unknown)}",
                    details=[
                        {
                            "path": "origin_station" if origin in unknown else "destination_station",
                            "reason": "unknown_station",
                            "unknown": unknown,
                            "known_stations": sorted(known_stations),
                        }
                    ],
                )
            earliest = _require_int(
                payload.get("earliest_minute"), "earliest_minute",
                minimum=0, maximum=DAY_MINUTE_MAX,
            )
            wheelchairs = _require_int(
                payload.get("wheelchairs"), "wheelchairs", minimum=1
            )
            actor = payload.get("actor")
            if actor is not None and not isinstance(actor, str):
                raise ValidationError(
                    "actor must be a string",
                    details=[{"path": "actor", "message": "must be a string"}],
                )

            self.booking_seq += 1
            booking_id = f"BK-{self.booking_seq:04d}"
            booking = {
                "booking_id": booking_id,
                "day": day,
                "created_order": len(record["booking_order"]) + 1,
                "origin_station": origin,
                "destination_station": destination,
                "earliest_minute": earliest,
                "wheelchairs": wheelchairs,
                "version": 1,
                "cancelled": False,
                "cancel_reason": None,
                "cancelled_clock": None,
                "actor": (actor or "").strip() or None,
                "segments": [],
                "last_waitlist": None,
                "created_clock": record["clock_minute"],
                "created_at": _now_iso(),
            }
            record["bookings"][booking_id] = booking
            record["booking_order"].append(booking_id)

            # The mandated FIFO sweep covers every deficient booking in
            # original booking order, including this new one at the tail.
            reallocated = self._refill(record, trigger="booking_created")
            self._event(
                "booking.created",
                day=day,
                booking_id=booking_id,
                origin=origin,
                destination=destination,
                wheelchairs=wheelchairs,
                earliest_minute=earliest,
                allocated=any(item["booking_id"] == booking_id for item in reallocated),
            )
            self._changed()
            return self._booking_view(record, booking)

    def confirm_boarding(self, booking_id: str, payload: Any) -> dict[str, Any]:
        with self._lock:
            payload = _require_dict(payload, "body")
            day, record, booking = self._find_booking(booking_id)

            if booking["cancelled"]:
                raise BookingCancelled(
                    f"booking {booking_id} is cancelled",
                    details=[
                        {"reason": "booking_cancelled", "booking_id": booking_id}
                    ],
                )

            version = _require_int(payload.get("version"), "version", minimum=1)
            segment_id = payload.get("segment_id") or payload.get("next_segment_id")
            segment_id = _require_str(segment_id, "segment_id")

            segment = next(
                (item for item in booking["segments"] if item["segment_id"] == segment_id),
                None,
            )
            if segment is None:
                raise NotFound(
                    f"segment {segment_id!r} does not belong to booking {booking_id}",
                    details=[
                        {
                            "reason": "segment_not_found",
                            "booking_id": booking_id,
                            "segment_id": segment_id,
                        }
                    ],
                )

            active = [
                item for item in booking["segments"]
                if item["state"] in (SEG_HELD, SEG_BOARDED)
            ]
            next_segment = next(
                (item for item in active if item["state"] == SEG_HELD), None
            )

            # Version is checked before segment state: a confirmation carrying
            # a pre-reconfiguration version must never board anything.
            if version != booking["version"]:
                raise StaleVersion(
                    "booking version is stale; the itinerary was reconfigured",
                    details=[
                        {
                            "reason": "stale_version",
                            "booking_id": booking_id,
                            "submitted_version": version,
                            "current_version": booking["version"],
                            "current_segment_id": (
                                next_segment["segment_id"] if next_segment else None
                            ),
                        }
                    ],
                )

            if segment["state"] == SEG_RELEASED:
                raise SegmentNotBoardable(
                    f"segment {segment_id} was released during reconfiguration",
                    details=[
                        {
                            "reason": "segment_released",
                            "segment_id": segment_id,
                            "released_reason": segment.get("released_reason"),
                            "current_segment_id": (
                                next_segment["segment_id"] if next_segment else None
                            ),
                        }
                    ],
                )
            if segment["state"] == SEG_BOARDED:
                raise SegmentNotBoardable(
                    f"segment {segment_id} is already boarded",
                    details=[
                        {"reason": "already_boarded", "segment_id": segment_id}
                    ],
                )
            if next_segment is None or segment["segment_id"] != next_segment["segment_id"]:
                raise SegmentNotNext(
                    f"segment {segment_id} is not the current next leg",
                    details=[
                        {
                            "reason": "segment_not_next",
                            "requested_segment_id": segment_id,
                            "current_segment_id": (
                                next_segment["segment_id"] if next_segment else None
                            ),
                        }
                    ],
                )

            clock = record["clock_minute"]
            if clock > segment["board_minute"]:
                # The clock-advance sweep normally reconfigures such a leg;
                # this is a defensive total-order guard.
                raise SegmentMissed(
                    f"departure minute {segment['board_minute']} has passed "
                    f"(current {clock}) without boarding",
                    details=[
                        {
                            "reason": "segment_missed",
                            "segment_id": segment_id,
                            "board_minute": segment["board_minute"],
                            "clock_minute": clock,
                        }
                    ],
                )

            actor = payload.get("actor")
            segment["state"] = SEG_BOARDED
            segment["boarded_at_minute"] = clock
            segment["boarded_by"] = actor if isinstance(actor, str) else None
            self._event(
                "boarding.confirmed",
                day=day,
                booking_id=booking_id,
                segment_id=segment_id,
                version=booking["version"],
                trip_no=segment["trip_no"],
                clock=clock,
                actor=actor if isinstance(actor, str) else None,
            )
            self._changed()
            return self._booking_view(record, booking)

    def cancel_booking(self, booking_id: str, payload: Any = None) -> dict[str, Any]:
        with self._lock:
            payload = _require_dict(payload or {}, "body")
            day, record, booking = self._find_booking(booking_id)
            clock = record["clock_minute"]

            if booking["cancelled"]:
                raise BookingAlreadyCancelled(
                    f"booking {booking_id} is already cancelled",
                    details=[
                        {"reason": "booking_already_cancelled", "booking_id": booking_id}
                    ],
                )

            active = [
                item for item in booking["segments"]
                if item["state"] in (SEG_HELD, SEG_BOARDED)
            ]
            boarded = [item for item in active if item["state"] == SEG_BOARDED]
            held = [item for item in active if item["state"] == SEG_HELD]
            last_leg = active[-1] if active else None

            # A group that has boarded and reached the final destination is
            # complete, not cancellable.
            if (
                last_leg is not None
                and last_leg["alight_station"] == booking["destination_station"]
                and last_leg["state"] == SEG_BOARDED
                and clock >= last_leg["alight_minute"]
            ):
                raise BookingCompleted(
                    f"booking {booking_id} is completed at the destination",
                    details=[
                        {"reason": "booking_completed", "booking_id": booking_id}
                    ],
                )

            if boarded:
                last_boarded = boarded[-1]
                if clock < last_boarded["alight_minute"]:
                    raise CancelNotAllowed(
                        "the group is still on a boarded leg; cancellation is allowed "
                        "before boarding or after reaching the previous leg's "
                        "scheduled alighting minute",
                        details=[
                            {
                                "reason": "cancel_not_allowed",
                                "booking_id": booking_id,
                                "last_boarded_segment_id": last_boarded["segment_id"],
                                "last_alight_minute": last_boarded["alight_minute"],
                                "clock_minute": clock,
                            }
                        ],
                    )

            reason = payload.get("reason")
            booking["cancelled"] = True
            booking["cancel_reason"] = reason.strip() if isinstance(reason, str) else None
            booking["cancelled_clock"] = clock
            for segment in held:
                segment["state"] = SEG_RELEASED
                segment["released_reason"] = REASON_CANCELLED

            # Released seats may let earlier waitlisted bookings complete.
            reallocated = self._refill(record, trigger="booking_cancelled")
            self._event(
                "booking.cancelled",
                day=day,
                booking_id=booking_id,
                released_segment_ids=[s["segment_id"] for s in held],
                reallocated=[item["booking_id"] for item in reallocated],
            )
            self._changed()
            return self._booking_view(record, booking)

    # -- recovery / refill engine -----------------------------------------

    def _process_misses(self, record: dict[str, Any]) -> list[str]:
        """Release the whole unboarded chain of every booking whose current
        clock has passed an unboarded leg's boarding minute."""

        affected: list[str] = []
        clock = record["clock_minute"]
        for bid in record["booking_order"]:
            booking = record["bookings"][bid]
            if booking["cancelled"]:
                continue
            missed = [
                segment
                for segment in booking["segments"]
                if segment["state"] == SEG_HELD and segment["board_minute"] < clock
            ]
            if missed:
                self._release_unboarded(booking, reason=REASON_MISSED)
                affected.append(bid)
        return affected

    @staticmethod
    def _release_unboarded(booking: dict[str, Any], *, reason: str) -> None:
        for segment in booking["segments"]:
            if segment["state"] == SEG_HELD:
                segment["state"] = SEG_RELEASED
                segment["released_reason"] = reason

    @staticmethod
    def _chain_complete(booking: dict[str, Any]) -> bool:
        """True when the booking currently holds one coherent active chain
        ending at its destination (a complete valid reservation that must be
        preserved)."""

        active = [
            segment for segment in booking["segments"]
            if segment["state"] in (SEG_HELD, SEG_BOARDED)
        ]
        if not active:
            return False
        return active[-1]["alight_station"] == booking["destination_station"]

    def _refill(self, record: dict[str, Any], *, trigger: str) -> list[dict[str, Any]]:
        """FIFO completion pass over original booking order.

        Each deficient booking is planned independently against the current
        pair occupancy; a plan is committed only when its entire chain fits
        (all legs, all pairs, suspensions and transfer rules).  A booking with
        no complete chain stays waitlisted and owns no new partial seats.
        """

        commits: list[dict[str, Any]] = []
        for bid in list(record["booking_order"]):
            booking = record["bookings"].get(bid)
            if booking is None or booking["cancelled"]:
                continue
            if self._chain_complete(booking):
                # Complete valid reservations keep their original itinerary.
                continue
            chain = self._plan_chain(record, booking)
            if chain is None:
                booking["last_waitlist"] = {
                    "at_clock": record["clock_minute"],
                    "trigger": trigger,
                    "reason": "no_feasible_itinerary",
                }
                continue
            commit = self._commit_plan(record, booking, chain, trigger=trigger)
            commits.append(commit)
        return commits

    def _occupancy(self, record: dict[str, Any]) -> dict[tuple[str, int], int]:
        """Wheelchair spaces occupied on every ``(trip_no, adjacent pair)``.

        Both held and boarded segments count; released segments do not.  A
        segment covering stops ``i..j`` occupies pairs ``i .. j-1``.
        """

        occupancy: dict[tuple[str, int], int] = {}
        for booking in record["bookings"].values():
            if booking.get("cancelled"):
                # A cancelled reservation releases every seat it still holds;
                # its kept boarded legs are history on already-passed pairs.
                continue
            for segment in booking["segments"]:
                if segment["state"] not in (SEG_HELD, SEG_BOARDED):
                    continue
                for pair in range(segment["board_stop_seq"], segment["alight_stop_seq"]):
                    key = (segment["trip_no"], pair)
                    occupancy[key] = occupancy.get(key, 0) + segment["wheelchairs"]
        return occupancy

    def _build_edges(
        self,
        record: dict[str, Any],
        *,
        wheelchairs: int,
        occupancy: dict[tuple[str, int], int],
        suspensions: list[dict[str, Any]],
        forbidden_trips: set[str],
    ) -> list[dict[str, Any]]:
        edges: list[dict[str, Any]] = []
        for trip in record["timetable"]["trips"]:
            trip_no = trip["trip_no"]
            if trip_no in forbidden_trips:
                continue
            capacity = trip["wheelchair_capacity"]
            stops = trip["stops"]
            for i in range(len(stops)):
                board = stops[i]
                for j in range(i + 1, len(stops)):
                    alight = stops[j]
                    edge = {
                        "trip_no": trip_no,
                        "capacity": capacity,
                        "board_stop_seq": i,
                        "alight_stop_seq": j,
                        "board_station": board["station"],
                        "board_platform": board["platform"],
                        "board_minute": board["depart_minute"],
                        "alight_station": alight["station"],
                        "alight_platform": alight["platform"],
                        "alight_minute": alight["arrive_minute"],
                        "board_guide": board["guide"],
                        "alight_guide": alight["guide"],
                    }
                    # Segment-wise capacity on every adjacent pair covered.
                    if any(
                        occupancy.get((trip_no, pair), 0) + wheelchairs > capacity
                        for pair in range(i, j)
                    ):
                        continue
                    if self._segment_suspended(suspensions, edge):
                        continue
                    edges.append(edge)
        return edges

    def _plan_chain(
        self, record: dict[str, Any], booking: dict[str, Any]
    ) -> list[dict[str, Any]] | None:
        active = [
            segment for segment in booking["segments"]
            if segment["state"] in (SEG_HELD, SEG_BOARDED)
        ]
        boarded = [segment for segment in active if segment["state"] == SEG_BOARDED]
        clock = record["clock_minute"]

        if boarded:
            # Continue from the originally scheduled alighting stop of the
            # last boarded leg; its alighting connection is preserved.
            anchor = boarded[-1]
            start_station = anchor["alight_station"]
            lower_bound = max(clock, anchor["alight_minute"] + TRANSFER_MINUTES)
            forbidden_trips = {segment["trip_no"] for segment in boarded}
            max_new_legs = MAX_TRIPS - len(boarded)
        else:
            start_station = booking["origin_station"]
            lower_bound = max(clock, booking["earliest_minute"])
            forbidden_trips = set()
            max_new_legs = MAX_TRIPS

        if max_new_legs <= 0:
            return None

        occupancy = self._occupancy(record)
        suspensions = [item for item in record["suspensions"] if not item["revoked"]]
        edges = self._build_edges(
            record,
            wheelchairs=booking["wheelchairs"],
            occupancy=occupancy,
            suspensions=suspensions,
            forbidden_trips=forbidden_trips,
        )
        edges_from: dict[str, list[dict[str, Any]]] = {}
        for edge in edges:
            edges_from.setdefault(edge["board_station"], []).append(edge)

        candidates: list[list[dict[str, Any]]] = []

        def walk(
            chain: list[dict[str, Any]],
            station: str,
            earliest_depart: int,
        ) -> None:
            for edge in edges_from.get(station, ()):
                if edge["board_minute"] < earliest_depart:
                    continue
                if any(previous["trip_no"] == edge["trip_no"] for previous in chain):
                    # One 趟车 is counted once; a chain never reuses a trip.
                    continue
                next_chain = chain + [edge]
                if edge["alight_station"] == booking["destination_station"]:
                    candidates.append(next_chain)
                if len(next_chain) < max_new_legs:
                    walk(
                        next_chain,
                        edge["alight_station"],
                        edge["alight_minute"] + TRANSFER_MINUTES,
                    )

        walk([], start_station, lower_bound)
        if not candidates:
            return None
        return min(candidates, key=_itinerary_sort_key)

    def _commit_plan(
        self,
        record: dict[str, Any],
        booking: dict[str, Any],
        chain: list[dict[str, Any]],
        *,
        trigger: str,
    ) -> dict[str, Any]:
        first_configuration = len(booking["segments"]) == 0
        new_ids: list[str] = []
        for index, edge in enumerate(chain, start=1):
            self.segment_seq += 1
            segment_id = f"SG-{self.segment_seq:05d}"
            new_ids.append(segment_id)
            booking["segments"].append(
                {
                    "segment_id": segment_id,
                    "leg": index,
                    "trip_no": edge["trip_no"],
                    "board_stop_seq": edge["board_stop_seq"],
                    "alight_stop_seq": edge["alight_stop_seq"],
                    "board_station": edge["board_station"],
                    "board_platform": edge["board_platform"],
                    "board_minute": edge["board_minute"],
                    "alight_station": edge["alight_station"],
                    "alight_platform": edge["alight_platform"],
                    "alight_minute": edge["alight_minute"],
                    "board_guide": edge["board_guide"],
                    "alight_guide": edge["alight_guide"],
                    "wheelchairs": booking["wheelchairs"],
                    "state": SEG_HELD,
                    "boarded_at_minute": None,
                    "boarded_by": None,
                    "released_reason": None,
                    "committed_version": booking["version"],
                    "commit_trigger": trigger,
                }
            )

        if not first_configuration:
            # A reconfiguration issues a new reservation version; confirmations
            # carrying the old version are refused.
            booking["version"] += 1
        booking["last_waitlist"] = None

        kind = "booking.allocated" if first_configuration else "booking.replanned"
        self._event(
            kind,
            day=record["day"],
            booking_id=booking["booking_id"],
            version=booking["version"],
            segment_ids=new_ids,
            trip_numbers=[edge["trip_no"] for edge in chain],
            arrival_minute=chain[-1]["alight_minute"],
            trigger=trigger,
        )
        return {
            "booking_id": booking["booking_id"],
            "version": booking["version"],
            "segment_ids": new_ids,
            "trip_count": len(chain),
            "departure_minute": chain[0]["board_minute"],
            "arrival_minute": chain[-1]["alight_minute"],
        }

    # -- view serialization ----------------------------------------------

    def _booking_status(
        self, record: dict[str, Any], booking: dict[str, Any], active: list[dict[str, Any]]
    ) -> str:
        if booking["cancelled"]:
            return STATUS_CANCELLED
        clock = record["clock_minute"]
        if active and active[-1]["alight_station"] == booking["destination_station"]:
            last = active[-1]
            if last["state"] == SEG_BOARDED and clock >= last["alight_minute"]:
                return STATUS_COMPLETED
        if any(segment["state"] == SEG_BOARDED for segment in active):
            return STATUS_IN_PROGRESS
        if active:
            return STATUS_BOOKED
        return STATUS_WAITLIST

    def _segment_view(
        self,
        record: dict[str, Any],
        segment: dict[str, Any],
        chain_seq: int | None,
    ) -> dict[str, Any]:
        clock = record["clock_minute"]
        arrived = (
            segment["state"] == SEG_BOARDED and clock >= segment["alight_minute"]
        )
        return {
            "segment_id": segment["segment_id"],
            "seq": chain_seq,
            "trip_no": segment["trip_no"],
            "wheelchairs": segment["wheelchairs"],
            "state": segment["state"],
            "arrived": arrived,
            "board_stop_seq": segment["board_stop_seq"],
            "alight_stop_seq": segment["alight_stop_seq"],
            "boarding": {
                "station": segment["board_station"],
                "platform": segment["board_platform"],
                "minute": segment["board_minute"],
                "time_text": hhmm(segment["board_minute"]),
                "guide": segment["board_guide"],
            },
            "alighting": {
                "station": segment["alight_station"],
                "platform": segment["alight_platform"],
                "minute": segment["alight_minute"],
                "time_text": hhmm(segment["alight_minute"]),
                "guide": segment["alight_guide"],
            },
            # Flat aliases kept for callers that want the two guide bindings
            # directly on the segment.
            "board_guide": segment["board_guide"],
            "alight_guide": segment["alight_guide"],
            "boarded_at_minute": segment.get("boarded_at_minute"),
            "boarded_by": segment.get("boarded_by"),
            "released_reason": segment.get("released_reason"),
            "committed_version": segment.get("committed_version"),
        }

    def _booking_view(
        self, record: dict[str, Any], booking: dict[str, Any], *, brief: bool = False
    ) -> dict[str, Any]:
        clock = record["clock_minute"]
        active = [
            segment for segment in booking["segments"]
            if segment["state"] in (SEG_HELD, SEG_BOARDED)
        ]
        status = self._booking_status(record, booking, active)
        next_segment = next(
            (segment for segment in active if segment["state"] == SEG_HELD), None
        )

        active_views = [
            self._segment_view(record, segment, index + 1)
            for index, segment in enumerate(active)
        ]
        boarded_views = [view for view, segment in zip(active_views, active)
                          if segment["state"] == SEG_BOARDED]
        reserved_views = [view for view, segment in zip(active_views, active)
                          if segment["state"] == SEG_HELD]

        result: dict[str, Any] = {
            "booking_id": booking["booking_id"],
            "day": booking["day"],
            "status": status,
            "version": booking["version"],
            "created_order": booking["created_order"],
            "origin_station": booking["origin_station"],
            "destination_station": booking["destination_station"],
            "earliest_minute": booking["earliest_minute"],
            "earliest_text": hhmm(booking["earliest_minute"]),
            "wheelchairs": booking["wheelchairs"],
            "clock_minute": clock,
            "clock_text": hhmm(clock),
            "cancelled": booking["cancelled"],
            "cancel_reason": booking.get("cancel_reason"),
            "cancelled_clock": booking.get("cancelled_clock"),
            "actor": booking.get("actor"),
            "current_segment_id": (
                next_segment["segment_id"] if next_segment else None
            ),
            "current_next_segment": (
                self._segment_view(record, next_segment,
                                   active.index(next_segment) + 1)
                if next_segment is not None else None
            ),
            "boarded_segments": boarded_views,
            "reserved_segments": reserved_views,
            "segments": active_views if brief else [
                self._segment_view(
                    record, segment,
                    active.index(segment) + 1 if segment in active else None,
                )
                for segment in booking["segments"]
            ],
            "waitlist": status == STATUS_WAITLIST,
            "last_waitlist": booking.get("last_waitlist"),
        }

        if active:
            result["itinerary"] = {
                "trip_count": len(active),
                "trip_numbers": [segment["trip_no"] for segment in active],
                "departure_minute": active[0]["board_minute"],
                "departure_text": hhmm(active[0]["board_minute"]),
                "arrival_minute": active[-1]["alight_minute"],
                "arrival_text": hhmm(active[-1]["alight_minute"]),
            }
        else:
            result["itinerary"] = None
        return result
