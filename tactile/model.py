"""Structured route and conversion-table model for tactile transfer leaflets.

Nothing in this module interprets natural language.  Route content is a list of
token parts that point at phrases in a versioned phrase-to-braille-cell table,
at route markers (which are printed as decimal page numbers), or at the current
page number (reserved for the footer).
"""

from __future__ import annotations

import hashlib
import json
from dataclasses import dataclass
from typing import Any, Mapping

ORIENTATIONS = ("origin", "destination")
ORIENTATION_LABELS = {
    "origin": "start-facing",
    "destination": "end-facing",
}

# Standard braille digit cells.  A table may override them, but all ten
# decimal digits must always be defined.
DEFAULT_DIGITS = {
    "0": "⠚",
    "1": "⠁",
    "2": "⠃",
    "3": "⠉",
    "4": "⠙",
    "5": "⠑",
    "6": "⠋",
    "7": "⠛",
    "8": "⠓",
    "9": "⠊",
}

DEFAULT_SEPARATOR = "⠀"  # braille blank, one column wide
DEFAULT_MARKER_PREFIX = "⠼"  # numeric sign
DEFAULT_MARKER_SUFFIX = "⠄"  # number terminator


# ---------------------------------------------------------------------------
# Errors
# ---------------------------------------------------------------------------


class TactileError(Exception):
    """Base class for errors that map onto HTTP responses."""

    status = 400
    code = "error"

    def __init__(self, message: str, *, details: list[dict[str, Any]] | None = None):
        super().__init__(message)
        self.message = message
        self.details = details or []

    def to_dict(self) -> dict[str, Any]:
        return {
            "error": {
                "code": self.code,
                "message": self.message,
                "details": self.details,
            }
        }


class ValidationError(TactileError):
    status = 400
    code = "validation_error"


class NotFound(TactileError):
    status = 404
    code = "not_found"


class Conflict(TactileError):
    status = 409
    code = "conflict"


class LayoutError(TactileError):
    status = 422
    code = "layout_invalid"


class LayoutFailure(TactileError):
    status = 422
    code = "layout_invalid"


class StaleReview(Conflict):
    code = "stale_review"


class ContentMismatch(Conflict):
    code = "content_mismatch"


class FulfillmentConflict(Conflict):
    """A physical-kit operation conflicts with the recorded inventory state."""

    code = "fulfillment_conflict"


class RecoveryConflict(Conflict):
    """A press cost-recovery operation conflicts with the recorded accounts."""

    code = "recovery_conflict"


class IdempotencyConflict(Conflict):
    """The same idempotency key was reused with different request content."""

    code = "idempotency_conflict"


# ---------------------------------------------------------------------------
# Small helpers
# ---------------------------------------------------------------------------


def canonical_json(value: Any) -> str:
    return json.dumps(value, ensure_ascii=False, sort_keys=True, separators=(",", ":"))


def digest_of(value: Any) -> str:
    return hashlib.sha256(canonical_json(value).encode("utf-8")).hexdigest()


def page_digest(
    orientation: str,
    page: int,
    lines: list[str],
    footer: list[str],
) -> str:
    """Digest of exactly what a reader touches on one face of the leaflet."""

    return digest_of(
        {
            "orientation": orientation,
            "page": page,
            "lines": lines,
            "footer": footer,
        }
    )


def _fail(path: str, message: str) -> None:
    raise ValidationError(
        f"{path}: {message}",
        details=[{"path": path, "message": message}],
    )


def _require_dict(value: Any, path: str) -> dict[str, Any]:
    if not isinstance(value, dict):
        _fail(path, "must be an object")
    return value


def _require_list(value: Any, path: str) -> list[Any]:
    if not isinstance(value, list):
        _fail(path, "must be an array")
    return value


def _require_str(value: Any, path: str, *, nonempty: bool = True) -> str:
    if not isinstance(value, str) or (nonempty and not value):
        _fail(path, "must be a non-empty string")
    return value


def _require_int(value: Any, path: str, *, minimum: int | None = None) -> int:
    if isinstance(value, bool) or not isinstance(value, int):
        _fail(path, "must be an integer")
    if minimum is not None and value < minimum:
        _fail(path, f"must be >= {minimum}")
    return value


def _require_bool(value: Any, path: str) -> bool:
    if not isinstance(value, bool):
        _fail(path, "must be a boolean")
    return value


def _reject_unknown(data: Mapping[str, Any], allowed: set[str], path: str) -> None:
    unknown = sorted(set(data) - allowed)
    if unknown:
        _fail(path, f"unknown field(s): {', '.join(unknown)}")


def _check_cells(value: Any, path: str, separator: str | None = None) -> str:
    text = _require_str(value, path)
    for char in text:
        if char.isspace():
            _fail(path, "must not contain whitespace; use separate phrase tokens")
        if separator is not None and char == separator:
            _fail(path, "must not contain the separator cell")
        if ord(char) < 0x20 or ord(char) == 0x7F:
            _fail(path, "must not contain control characters")
    return text


# ---------------------------------------------------------------------------
# Geometry
# ---------------------------------------------------------------------------


@dataclass(frozen=True)
class Geometry:
    line_width: int
    page_lines: int
    footer_lines: int = 1

    @property
    def content_lines(self) -> int:
        return self.page_lines - self.footer_lines

    @classmethod
    def from_dict(cls, raw: Any, path: str = "geometry") -> "Geometry":
        data = _require_dict(raw, path)
        _reject_unknown(
            data,
            {"line_width", "page_lines", "footer_lines"},
            path,
        )
        line_width = _require_int(data.get("line_width"), f"{path}.line_width", minimum=1)
        page_lines = _require_int(data.get("page_lines"), f"{path}.page_lines", minimum=1)
        footer_lines = data.get("footer_lines", 1)
        footer_lines = _require_int(footer_lines, f"{path}.footer_lines", minimum=0)
        if footer_lines >= page_lines:
            _fail(path, "footer_lines must leave at least one content line per page")
        return cls(line_width=line_width, page_lines=page_lines, footer_lines=footer_lines)

    def to_dict(self) -> dict[str, int]:
        return {
            "line_width": self.line_width,
            "page_lines": self.page_lines,
            "footer_lines": self.footer_lines,
        }


# ---------------------------------------------------------------------------
# Conversion table
# ---------------------------------------------------------------------------


@dataclass(frozen=True)
class Table:
    version: str
    separator: str
    clusters: tuple[str, ...]
    no_break_before: frozenset[str]
    no_break_after: frozenset[str]
    phrases: Mapping[str, str]
    digits: Mapping[str, str]
    marker_prefix: str
    marker_suffix: str
    raw: Mapping[str, Any]

    @classmethod
    def from_dict(cls, raw: Any) -> "Table":
        data = _require_dict(raw, "table")
        _reject_unknown(
            data,
            {
                "version",
                "separator",
                "clusters",
                "no_break_before",
                "no_break_after",
                "phrases",
                "digits",
                "marker_prefix",
                "marker_suffix",
            },
            "table",
        )
        version = _require_str(data.get("version"), "table.version")
        separator = data.get("separator", DEFAULT_SEPARATOR)
        separator = _require_str(separator, "table.separator")
        if len(separator) != 1:
            _fail("table.separator", "must be exactly one cell")

        clusters_raw = _require_list(data.get("clusters", []), "table.clusters")
        clusters: list[str] = []
        for index, item in enumerate(clusters_raw):
            path = f"table.clusters[{index}]"
            cluster = _check_cells(item, path, separator)
            if len(cluster) < 2:
                _fail(path, "a cluster must contain at least two cells")
            if cluster in clusters:
                _fail(path, "duplicate cluster")
            clusters.append(cluster)
        clusters.sort(key=len, reverse=True)

        def cell_set(key: str) -> frozenset[str]:
            values = _require_list(data.get(key, []), f"table.{key}")
            result: set[str] = set()
            for index, item in enumerate(values):
                path = f"table.{key}[{index}]"
                cell = _require_str(item, path)
                if len(cell) != 1:
                    _fail(path, "must be exactly one cell")
                if cell == separator or cell.isspace():
                    _fail(path, "must not be the separator or whitespace")
                result.add(cell)
            return frozenset(result)

        no_break_before = cell_set("no_break_before")
        no_break_after = cell_set("no_break_after")

        phrases_raw = _require_dict(data.get("phrases"), "table.phrases")
        if not phrases_raw:
            _fail("table.phrases", "must define at least one phrase")
        phrases: dict[str, str] = {}
        for name, value in phrases_raw.items():
            key = _require_str(name, "table.phrases key")
            phrases[key] = _check_cells(value, f"table.phrases[{key!r}]", separator)

        digits_raw = data.get("digits", DEFAULT_DIGITS)
        digits_data = _require_dict(digits_raw, "table.digits")
        digits: dict[str, str] = {}
        for digit in "0123456789":
            if digit not in digits_data:
                _fail("table.digits", f"missing decimal digit {digit!r}")
            digits[digit] = _check_cells(
                digits_data[digit], f"table.digits[{digit!r}]", separator
            )
        for key in digits_data:
            if key not in "0123456789":
                _fail("table.digits", f"unexpected key {key!r}")

        marker_prefix = data.get("marker_prefix", DEFAULT_MARKER_PREFIX)
        marker_prefix = _check_cells(marker_prefix, "table.marker_prefix", separator) if marker_prefix else ""
        marker_suffix = data.get("marker_suffix", DEFAULT_MARKER_SUFFIX)
        marker_suffix = _check_cells(marker_suffix, "table.marker_suffix", separator) if marker_suffix else ""

        return cls(
            version=version,
            separator=separator,
            clusters=tuple(clusters),
            no_break_before=no_break_before,
            no_break_after=no_break_after,
            phrases=phrases,
            digits=digits,
            marker_prefix=marker_prefix,
            marker_suffix=marker_suffix,
            raw=raw,
        )

    def to_dict(self) -> dict[str, Any]:
        return dict(self.raw)


# ---------------------------------------------------------------------------
# Route tokens, items, directions
# ---------------------------------------------------------------------------


@dataclass(frozen=True)
class TokenPart:
    kind: str  # "phrase" | "marker" | "page"
    value: str | None = None
    glue_before: bool = False
    glue_after: bool = False


@dataclass(frozen=True)
class ForkOption:
    label: tuple[TokenPart, ...]
    target: str


@dataclass(frozen=True)
class Item:
    item_id: str
    kind: str  # "instruction" | "fork"
    tokens: tuple[TokenPart, ...] = ()
    heading: tuple[TokenPart, ...] = ()
    options: tuple[ForkOption, ...] = ()


@dataclass(frozen=True)
class Direction:
    orientation: str
    items: tuple[Item, ...]


@dataclass(frozen=True)
class Route:
    route_id: str
    geometry: Geometry
    table_version: str
    directions: Mapping[str, Direction]
    footer: tuple[TokenPart, ...]
    raw: Mapping[str, Any]

    @classmethod
    def from_dict(cls, raw: Any) -> "Route":
        data = _require_dict(raw, "route")
        _reject_unknown(
            data,
            {"route_id", "geometry", "table_version", "directions", "footer"},
            "route",
        )
        route_id = _require_str(data.get("route_id"), "route.route_id")
        geometry = Geometry.from_dict(data.get("geometry"), "route.geometry")
        table_version = _require_str(
            data.get("table_version"), "route.table_version"
        )
        footer_raw = data.get("footer", [{"page": True}])
        footer = _parse_tokens(footer_raw, "route.footer", allow_page=True)

        directions_raw = _require_dict(data.get("directions"), "route.directions")
        directions: dict[str, Direction] = {}
        for orientation in ORIENTATIONS:
            if orientation not in directions_raw:
                _fail(
                    "route.directions",
                    f"missing required direction {orientation!r}",
                )
        for orientation, direction_raw in directions_raw.items():
            if orientation not in ORIENTATIONS:
                _fail(
                    "route.directions",
                    f"unknown direction {orientation!r}",
                )
            directions[orientation] = _parse_direction(
                orientation, direction_raw, f"route.directions.{orientation}"
            )

        for orientation, direction in directions.items():
            if not direction.items:
                _fail(
                    f"route.directions.{orientation}.items",
                    "a direction must contain at least one item",
                )

        route = cls(
            route_id=route_id,
            geometry=geometry,
            table_version=table_version,
            directions=directions,
            footer=footer,
            raw=raw,
        )
        route._check_markers()
        return route

    # Each direction is an independent document: its own reading order, its
    # own markers and its own page numbers.  The logical identity of a marker is
    # its item id, which is shared by both directions, but a marker may only be
    # referenced inside the direction where that item appears.  A marker whose
    # page exists only in the other direction would send a reader to a page that
    # holds unrelated content, so cross-direction references are rejected.
    def _check_markers(self) -> None:
        for orientation, direction in self.directions.items():
            ids = [item.item_id for item in direction.items]
            known = set(ids)
            if len(ids) != len(known):
                raise ValidationError(
                    f"route.directions.{orientation}: duplicate item id",
                    details=[
                        {
                            "path": f"route.directions.{orientation}",
                            "message": "item ids must be unique within a direction",
                        }
                    ],
                )
            for item in direction.items:
                paths = [("tokens", item.tokens), ("heading", item.heading)]
                paths.extend(
                    (f"options[{index}].label", option.label)
                    for index, option in enumerate(item.options)
                )
                for field, parts in paths:
                    for part in parts:
                        if part.kind == "marker" and part.value not in known:
                            raise ValidationError(
                                "route references an unknown marker",
                                details=[
                                    {
                                        "path": f"route.directions.{orientation}.{item.item_id}.{field}",
                                        "message": (
                                            f"marker {part.value!r} has no item with that id "
                                            f"in direction {orientation!r}"
                                        ),
                                    }
                                ],
                            )
                for option in item.options:
                    if option.target not in known:
                        raise ValidationError(
                            "fork target is not a route marker",
                            details=[
                                {
                                    "path": f"route.directions.{orientation}.{item.item_id}.options",
                                    "message": (
                                        f"target {option.target!r} has no item with that id "
                                        f"in direction {orientation!r}"
                                    ),
                                }
                            ],
                        )

    def to_dict(self) -> dict[str, Any]:
        return dict(self.raw)


def _parse_tokens(
    raw: Any, path: str, *, allow_page: bool
) -> tuple[TokenPart, ...]:
    items = _require_list(raw, path)
    if not items:
        if allow_page:
            return ()
        _fail(path, "must contain at least one token")
    parts: list[TokenPart] = []
    for index, item in enumerate(items):
        item_path = f"{path}[{index}]"
        data = _require_dict(item, item_path)
        _reject_unknown(
            data,
            {"phrase", "marker", "page", "glue_before", "glue_after"},
            item_path,
        )
        kinds = [key for key in ("phrase", "marker", "page") if key in data]
        if len(kinds) != 1:
            _fail(item_path, "exactly one of phrase, marker or page is required")
        kind = kinds[0]
        if kind == "page":
            if not allow_page:
                _fail(item_path, "page tokens are only allowed in the footer")
            if data["page"] is not True:
                _fail(item_path, "page must be true")
            value = None
        else:
            value = _require_str(data[kind], f"{item_path}.{kind}")
        parts.append(
            TokenPart(
                kind=kind,
                value=value,
                glue_before=_require_bool(
                    data.get("glue_before", False), f"{item_path}.glue_before"
                ),
                glue_after=_require_bool(
                    data.get("glue_after", False), f"{item_path}.glue_after"
                ),
            )
        )
    return tuple(parts)


def _parse_direction(
    orientation: str, raw: Any, path: str
) -> Direction:
    data = _require_dict(raw, path)
    _reject_unknown(data, {"items"}, path)
    items_raw = _require_list(data.get("items"), f"{path}.items")
    items: list[Item] = []
    seen: set[str] = set()
    for index, item_raw in enumerate(items_raw):
        item = _parse_item(item_raw, f"{path}.items[{index}]")
        if item.item_id in seen:
            _fail(f"{path}.items[{index}].id", "duplicate item id")
        seen.add(item.item_id)
        items.append(item)
    return Direction(orientation=orientation, items=tuple(items))


def _parse_item(raw: Any, path: str) -> Item:
    data = _require_dict(raw, path)
    item_id = _require_str(data.get("id"), f"{path}.id")
    kind = data.get("kind")
    if kind == "instruction":
        _reject_unknown(data, {"id", "kind", "tokens"}, path)
        tokens = _parse_tokens(data.get("tokens"), f"{path}.tokens", allow_page=False)
        return Item(item_id=item_id, kind="instruction", tokens=tokens)
    if kind == "fork":
        _reject_unknown(data, {"id", "kind", "heading", "options"}, path)
        heading = (
            _parse_tokens(data["heading"], f"{path}.heading", allow_page=False)
            if "heading" in data
            else ()
        )
        options_raw = _require_list(data.get("options"), f"{path}.options")
        if not options_raw:
            _fail(f"{path}.options", "a fork needs at least one option")
        options: list[ForkOption] = []
        for index, option_raw in enumerate(options_raw):
            option_path = f"{path}.options[{index}]"
            option_data = _require_dict(option_raw, option_path)
            _reject_unknown(option_data, {"label", "target"}, option_path)
            label = _parse_tokens(
                option_data.get("label"), f"{option_path}.label", allow_page=False
            )
            target = _require_str(
                option_data.get("target"), f"{option_path}.target"
            )
            options.append(ForkOption(label=label, target=target))
        return Item(
            item_id=item_id, kind="fork", heading=heading, options=tuple(options)
        )
    _fail(f"{path}.kind", "must be 'instruction' or 'fork'")
    raise AssertionError("unreachable")
