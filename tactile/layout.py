"""Deterministic fixed-page tactile layout.

Rules implemented here:

* A line holds at most ``line_width`` braille cells; a page has exactly
  ``page_lines`` lines, of which the last ``footer_lines`` are reserved for the
  footer.  Footer placeholders are real lines and are part of what the reader
  touches.
* A separator cell is printed between tokens that share a line; it is dropped
  when a line break happens at a token boundary.
* Phrases may break between cells, but never inside a declared unbreakable
  ``clusters`` entry, never after a ``no_break_after`` cell, and never before a
  ``no_break_before`` cell.  A token boundary is also non-breaking when the last
  cell before it is ``no_break_after`` or the first cell after it is
  ``no_break_before``.
* Marker and page-number tokens are atomic: their digits are never split.
  Tokens joined by ``glue_before`` / ``glue_after`` cannot be separated by a
  line break.
* An instruction is split across lines but never across pages.  A fork (its
  heading and all of its options) is a single block on one page and every
  option occupies exactly one line.
* Marker tokens render the *actual* page number of their target in this
  orientation.  Page numbers are decimal digits encoded through the table.  A
  longer page number is wider, so layout is iterated until page numbering is
  stable; a cycle is reported as a layout failure rather than emitting a
  leaflet that would send a reader to the wrong page.
* Lines are filled greedily in reading order (longest fitting prefix, latest
  legal break).  Greedy word wrapping minimises the number of lines for an
  ordered sequence of atoms, and greedy page packing then minimises the number
  of pages.  Among valid layouts it therefore gives the fewest total pages and
  fills earlier pages and lines first, exactly as required.
"""

from __future__ import annotations

from dataclasses import dataclass, field
from typing import Any

from .model import (
    Item,
    LayoutFailure,
    ORIENTATION_LABELS,
    Route,
    Table,
    TokenPart,
    page_digest,
)

MAX_ITERATIONS = 500
MASK_OPEN = ""
MASK_CLOSE = ""
PAGE_MASK = ""


# ---------------------------------------------------------------------------
# Number and cell helpers
# ---------------------------------------------------------------------------


def encode_number(number: int, table: Table) -> str:
    """Decimal page number, digits encoded through the table."""

    if number < 0:
        raise ValueError("page numbers are not negative")
    return "".join(table.digits[digit] for digit in str(number))


def number_cells(number: int, table: Table) -> str:
    return table.marker_prefix + encode_number(number, table) + table.marker_suffix


def allowed_breaks(cells: str, table: Table) -> list[bool]:
    """``allowed[i]`` is True when a line break is legal before ``cells[i]``."""

    count = len(cells)
    allowed = [True] * (count + 1)
    if count:
        allowed[0] = False
        allowed[count] = False
    for cluster in table.clusters:
        start = 0
        while True:
            position = cells.find(cluster, start)
            if position < 0:
                break
            for boundary in range(position + 1, position + len(cluster)):
                allowed[boundary] = False
            start = position + 1
    for boundary in range(1, count):
        if cells[boundary - 1] in table.no_break_after:
            allowed[boundary] = False
        if cells[boundary] in table.no_break_before:
            allowed[boundary] = False
    return allowed


def _split_chunks(cells: str, table: Table) -> list[str]:
    """Split a phrase into the largest runs that may not be broken internally."""

    if not cells:
        return [""]
    allowed = allowed_breaks(cells, table)
    chunks: list[str] = []
    start = 0
    for boundary in range(1, len(cells)):
        if allowed[boundary]:
            chunks.append(cells[start:boundary])
            start = boundary
    chunks.append(cells[start:])
    return chunks


# ---------------------------------------------------------------------------
# Chunk sequence for one item
# ---------------------------------------------------------------------------


@dataclass(frozen=True)
class Chunk:
    """One token's cells plus what the boundaries around it allow.

    ``phrase`` chunks may be split between legal cell boundaries when the whole
    phrase does not fit on a line.  Markers and page placeholders never split.
    """

    cells: str
    separator_before: bool = False
    break_before: bool = False
    phrase: bool = False


@dataclass
class RenderedItem:
    item_id: str
    kind: str
    lines: list[str]
    text: str
    markers: dict[str, int] = field(default_factory=dict)


def _token_cells(
    part: TokenPart,
    table: Table,
    target_pages: dict[str, int],
    current_page: int,
    item_id: str,
    where: str,
) -> str:
    if part.kind == "phrase":
        if part.value not in table.phrases:
            raise LayoutFailure(
                "a phrase used by the route is not defined in the conversion table",
                details=[
                    {
                        "reason": "missing_phrase",
                        "item": item_id,
                        "field": where,
                        "phrase": part.value,
                        "table_version": table.version,
                        "message": (
                            f"phrase {part.value!r} is not defined in table version "
                            f"{table.version!r}"
                        ),
                    }
                ],
            )
        return table.phrases[part.value]
    if part.kind == "marker":
        target = target_pages.get(part.value)
        if target is None:
            raise LayoutFailure(
                "a marker could not be resolved",
                details=[
                    {
                        "reason": "unresolved_marker",
                        "item": item_id,
                        "field": where,
                        "marker": part.value,
                        "message": f"marker {part.value!r} has no target page",
                    }
                ],
            )
        return number_cells(target, table)
    if part.kind == "page":
        return number_cells(current_page, table)
    raise AssertionError(f"unknown token kind {part.kind!r}")


def _text_of(parts: tuple[TokenPart, ...], table: Table) -> str:
    """Reader-visible token text with page numbers masked out."""

    out: list[str] = []
    previous: TokenPart | None = None
    for part in parts:
        if previous is not None and not (previous.glue_after or part.glue_before):
            out.append(table.separator)
        if part.kind == "phrase":
            out.append(table.phrases[part.value])
        elif part.kind == "marker":
            out.append(f"{MASK_OPEN}{part.value}{MASK_CLOSE}")
        elif part.kind == "page":
            out.append(PAGE_MASK)
        previous = part
    return "".join(out)


def _chunks(
    parts: tuple[TokenPart, ...],
    table: Table,
    target_pages: dict[str, int],
    current_page: int,
    item_id: str,
    where: str,
    markers: dict[str, int] | None,
) -> list[Chunk]:
    chunks: list[Chunk] = []
    previous: TokenPart | None = None
    previous_cells = ""
    for part in parts:
        if markers is not None and part.kind == "marker":
            markers[part.value] = target_pages[part.value]
        cells = _token_cells(part, table, target_pages, current_page, item_id, where)
        if not chunks:
            chunks.append(
                Chunk(cells, phrase=part.kind == "phrase")
            )
        else:
            # A break at a token boundary drops the separator cell.  It is
            # forbidden when glue asks for it, and also when the last cell of
            # the previous token may not end a line or the first cell of this
            # token may not start one.
            glued = previous is not None and (previous.glue_after or part.glue_before)
            if previous_cells and previous_cells[-1] in table.no_break_after:
                glued = True
            if cells and cells[0] in table.no_break_before:
                glued = True
            chunks.append(
                Chunk(
                    cells,
                    separator_before=not glued,
                    break_before=not glued,
                    phrase=part.kind == "phrase",
                )
            )
        previous = part
        previous_cells = cells
    return chunks


def _unbreakable(
    item_id: str, where: str, cells: str, width: int, table: Table
) -> LayoutFailure:
    return LayoutFailure(
        "a run of cells that may not be broken is wider than the line",
        details=[
            {
                "reason": "unbreakable_span",
                "item": item_id,
                "field": where,
                "cells": len(cells),
                "line_width": width,
                "clusters": list(table.clusters),
                "message": (
                    f"item {item_id!r} ({where}) contains a run of {len(cells)} "
                    f"cells that may not be broken and does not fit the "
                    f"{width}-cell line"
                ),
            }
        ],
    )


def atoms(chunks: list[Chunk], table: Table) -> list[tuple[str, bool]]:
    """Explode chunks into the smallest units a line break may separate.

    Returns ``(text, separator_before)`` pairs.  A phrase becomes one atom per
    run of cells that may not be broken internally.  Inside a phrase there is no
    separator between runs and each run may start a line.  Between tokens a
    separator is printed unless the tokens are glued; a glued (or no-break)
    boundary merges the next chunk's first run into the previous atom, so the
    pair becomes one unbreakable unit.
    """

    atoms: list[tuple[str, bool]] = []
    for chunk in chunks:
        pieces = _split_chunks(chunk.cells, table) if chunk.phrase else [chunk.cells]
        separator_before = chunk.separator_before and bool(atoms)
        if not atoms or chunk.break_before:
            atoms.append((pieces[0], separator_before))
        else:
            text, previous_separator = atoms[-1]
            joiner = table.separator if separator_before else ""
            atoms[-1] = (text + joiner + pieces[0], previous_separator)
        for piece in pieces[1:]:
            atoms.append((piece, False))
    return atoms


def _wrap(
    chunks: list[Chunk],
    table: Table,
    width: int,
    item_id: str,
    where: str,
) -> list[str]:
    """Break an ordered atom sequence into the fewest lines, earliest first.

    This is the classic minimum-line-break dynamic program over the atoms, so
    it is optimal rather than merely greedy, and ties are resolved by preferring
    the longest first line (lines are filled in reading order).  An atom wider
    than the line is a hard failure that names the item and field.
    """

    units = atoms(chunks, table)
    if not units:
        return []

    count = len(units)
    # best[i] = (line count, first line length of that best solution) for
    # units[i:].  We minimise line count, then maximise the fill of the earliest
    # line, which packs earlier lines first.
    best: list[tuple[int, int] | None] = [None] * (count + 1)
    choice: list[int] = [0] * count
    best[count] = (0, 0)

    for start in range(count - 1, -1, -1):
        line_length = 0
        cursor = start
        candidate: tuple[int, int, int] | None = None
        while cursor < count:
            text, separator_before = units[cursor]
            if cursor == start:
                added = len(text)
                if added > width:
                    raise _unbreakable(item_id, where, text, width, table)
            else:
                added = len(text) + (len(table.separator) if separator_before else 0)
            if line_length + added > width:
                break
            line_length += added
            tail = best[cursor + 1]
            if tail is not None:
                key = (tail[0] + 1, line_length)
                if candidate is None or key[0] < candidate[0] or (
                    key[0] == candidate[0] and key[1] > candidate[1]
                ):
                    candidate = (key[0], key[1], cursor + 1)
            cursor += 1
        if candidate is None:
            raise _unbreakable(item_id, where, units[start][0], width, table)
        best[start] = (candidate[0], candidate[1])
        choice[start] = candidate[2]

    lines: list[str] = []
    cursor = 0
    while cursor < count:
        stop = choice[cursor]
        pieces: list[str] = []
        for index in range(cursor, stop):
            text, separator_before = units[index]
            if index > cursor and separator_before:
                pieces.append(table.separator)
            pieces.append(text)
        lines.append("".join(pieces))
        cursor = stop
    return lines


# ---------------------------------------------------------------------------
# Item rendering
# ---------------------------------------------------------------------------


def _render_item(
    item: Item,
    table: Table,
    width: int,
    target_pages: dict[str, int],
) -> RenderedItem:
    markers: dict[str, int] = {}
    if item.kind == "instruction":
        chunks = _chunks(
            item.tokens,
            table,
            target_pages,
            current_page=1,
            item_id=item.item_id,
            where="tokens",
            markers=markers,
        )
        lines = _wrap(chunks, table, width, item.item_id, "tokens")
        return RenderedItem(
            item.item_id, item.kind, lines, _text_of(item.tokens, table), markers
        )

    heading_lines: list[str] = []
    if item.heading:
        heading_chunks = _chunks(
            item.heading,
            table,
            target_pages,
            current_page=1,
            item_id=item.item_id,
            where="heading",
            markers=markers,
        )
        heading_lines = _wrap(heading_chunks, table, width, item.item_id, "heading")
    option_lines: list[str] = []
    option_texts: list[str] = []
    for index, option in enumerate(item.options):
        option_chunks = _chunks(
            option.label,
            table,
            target_pages,
            current_page=1,
            item_id=item.item_id,
            where=f"options[{index}]",
            markers=markers,
        )
        option_wrapped = _wrap(
            option_chunks, table, width, item.item_id, f"options[{index}]"
        )
        if len(option_wrapped) != 1:
            raise LayoutFailure(
                "a fork option does not fit on a single line",
                details=[
                    {
                        "reason": "fork_option_wraps",
                        "item": item.item_id,
                        "field": f"options[{index}]",
                        "lines": len(option_wrapped),
                        "line_width": width,
                        "message": (
                            f"option {index} of fork {item.item_id!r} needs "
                            f"{len(option_wrapped)} lines; each option must stay "
                            f"on one line"
                        ),
                    }
                ],
            )
        option_lines.append(option_wrapped[0])
        option_texts.append(_text_of(option.label, table))
    lines = heading_lines + option_lines
    text = _text_of(item.heading, table) + "\n" + "\n".join(option_texts)
    return RenderedItem(item.item_id, item.kind, lines, text, markers)


# ---------------------------------------------------------------------------
# Page placement
# ---------------------------------------------------------------------------


def _place(
    rendered: list[RenderedItem],
    content_lines: int,
) -> tuple[list[dict[str, Any]], dict[str, int]]:
    pages: list[dict[str, Any]] = [{"lines": [], "items": []}]
    item_pages: dict[str, int] = {}
    for item in rendered:
        needed = len(item.lines)
        if needed == 0:
            raise LayoutFailure(
                "an item renders no lines",
                details=[
                    {
                        "reason": "empty_item",
                        "item": item.item_id,
                        "message": f"item {item.item_id!r} renders no lines",
                    }
                ],
            )
        if needed > content_lines:
            raise LayoutFailure(
                "an instruction or fork block is taller than a page",
                details=[
                    {
                        "reason": "item_too_tall",
                        "item": item.item_id,
                        "lines": needed,
                        "content_lines": content_lines,
                        "message": (
                            f"item {item.item_id!r} needs {needed} lines but a page "
                            f"only has {content_lines} content lines"
                        ),
                    }
                ],
            )
        current = pages[-1]
        if current["lines"] and len(current["lines"]) + needed > content_lines:
            pages.append({"lines": [], "items": []})
            current = pages[-1]
        current["lines"].extend(item.lines)
        current["items"].append(item.item_id)
        item_pages[item.item_id] = len(pages)
    return pages, item_pages


def _footer_lines(
    route: Route,
    table: Table,
    page_number: int,
    target_pages: dict[str, int],
) -> list[str]:
    if not route.footer:
        return []
    chunks = _chunks(
        route.footer,
        table,
        target_pages,
        current_page=page_number,
        item_id="<footer>",
        where="footer",
        markers=None,
    )
    return _wrap(chunks, table, route.geometry.line_width, "<footer>", "footer")


# ---------------------------------------------------------------------------
# Stable page numbering
# ---------------------------------------------------------------------------


def stable_layout(
    route: Route,
    table: Table,
    orientation: str,
) -> dict[str, Any]:
    direction = route.directions[orientation]
    geometry = route.geometry
    item_ids = [item.item_id for item in direction.items]

    # Start from the narrowest possible numbering (every target on page 1).
    # Wider guesses only ever add cells, so a stable layout found from here is
    # not beaten on page count by one found from a wider starting guess.
    guess: dict[str, int] = {item_id: 1 for item_id in item_ids}
    seen: dict[tuple[tuple[str, int], ...], int] = {}

    for iteration in range(MAX_ITERATIONS):
        signature = tuple((item_id, guess[item_id]) for item_id in item_ids)
        if signature in seen:
            raise LayoutFailure(
                "page numbering does not stabilise",
                details=[
                    {
                        "reason": "page_numbering_unstable",
                        "orientation": orientation,
                        "iterations": iteration,
                        "cycle_start": seen[signature],
                        "message": (
                            "page numbers printed on reference markers gain or "
                            "lose digits as the route is repaginated, and the "
                            "layout cycles between states; no leaflet can be "
                            "issued because its references would be wrong"
                        ),
                    }
                ],
            )
        seen[signature] = iteration

        rendered = [
            _render_item(item, table, geometry.line_width, guess)
            for item in direction.items
        ]
        raw_pages, item_pages = _place(rendered, geometry.content_lines)
        if item_pages == guess:
            return _finish(route, table, orientation, rendered, raw_pages, item_pages)
        guess = item_pages

    raise LayoutFailure(
        "page numbering did not converge",
        details=[
            {
                "reason": "page_numbering_unstable",
                "orientation": orientation,
                "iterations": MAX_ITERATIONS,
                "message": (
                    f"page numbering did not converge after {MAX_ITERATIONS} "
                    "iterations"
                ),
            }
        ],
    )


def _finish(
    route: Route,
    table: Table,
    orientation: str,
    rendered: list[RenderedItem],
    raw_pages: list[dict[str, Any]],
    item_pages: dict[str, int],
) -> dict[str, Any]:
    geometry = route.geometry
    by_id = {item.item_id: item for item in rendered}
    outputs: list[dict[str, Any]] = []

    for index, raw in enumerate(raw_pages, start=1):
        footer = _footer_lines(route, table, index, item_pages)
        if len(footer) > geometry.footer_lines:
            raise LayoutFailure(
                "the footer does not fit in its reserved lines",
                details=[
                    {
                        "reason": "footer_overflow",
                        "page": index,
                        "orientation": orientation,
                        "lines": len(footer),
                        "footer_lines": geometry.footer_lines,
                        "message": (
                            f"footer on page {index} needs {len(footer)} line(s) but "
                            f"{geometry.footer_lines} line(s) are reserved"
                        ),
                    }
                ],
            )
        padded_footer = footer + [""] * (geometry.footer_lines - len(footer))
        content = list(raw["lines"])
        padded_content = content + [""] * (geometry.content_lines - len(content))

        markers: dict[str, int] = {}
        texts: dict[str, str] = {}
        for item_id in raw["items"]:
            rendered_item = by_id[item_id]
            markers.update(rendered_item.markers)
            texts[item_id] = rendered_item.text

        outputs.append(
            {
                "page": index,
                "lines": padded_content,
                "footer": padded_footer,
                "digest": page_digest(orientation, index, padded_content, padded_footer),
                "items": list(raw["items"]),
                "markers": dict(sorted(markers.items())),
                "texts": dict(sorted(texts.items())),
                "content_lines_used": len(content),
            }
        )

    summary = {
        item.item_id: {
            "page": item_pages[item.item_id],
            "kind": item.kind,
            "text": item.text,
            "markers": dict(sorted(item.markers.items())),
            "lines": len(item.lines),
        }
        for item in rendered
    }
    referenced = sorted(
        {(marker, page) for item in rendered for marker, page in item.markers.items()}
    )

    return {
        "orientation": orientation,
        "label": ORIENTATION_LABELS[orientation],
        "page_count": len(outputs),
        "line_width": geometry.line_width,
        "page_lines": geometry.page_lines,
        "content_lines": geometry.content_lines,
        "footer_lines": geometry.footer_lines,
        "pages": outputs,
        "item_pages": dict(sorted(item_pages.items())),
        "items": summary,
        "markers": [{"marker": marker, "page": page} for marker, page in referenced],
    }


def layout_orientation(route: Route, table: Table, orientation: str) -> dict[str, Any]:
    if orientation not in route.directions:
        raise LayoutFailure(
            "unknown orientation",
            details=[
                {
                    "reason": "unknown_orientation",
                    "orientation": orientation,
                    "message": f"orientation {orientation!r} is not defined",
                }
            ],
        )
    return stable_layout(route, table, orientation)


def layout_all(route: Route, table: Table) -> dict[str, Any]:
    return {
        orientation: layout_orientation(route, table, orientation)
        for orientation in route.directions
    }
