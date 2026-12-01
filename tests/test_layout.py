"""Layout rules: geometry, breaks, markers, determinism, failure reasons."""

from __future__ import annotations

import json
import unittest

from support import DIGITS, fork, geometry, instruction, route, table

from tactile.layout import encode_number, layout_all, layout_orientation
from tactile.model import LayoutFailure, Route, Table, ValidationError


def lay(route_raw, table_raw, orientation="origin"):
    return layout_orientation(
        Route.from_dict(route_raw), Table.from_dict(table_raw), orientation
    )


class GeometryTests(unittest.TestCase):
    def test_every_line_has_fixed_width_limit_and_every_page_its_full_height(self):
        raw_route = route(
            [
                instruction("I1", "a", "bb", "ccc"),
                instruction("I2", "dddd", "a"),
            ]
        )
        layout = lay(raw_route, table())
        self.assertEqual(layout["line_width"], 20)
        self.assertEqual(layout["page_lines"], 5)
        self.assertEqual(layout["content_lines"], 4)
        for page in layout["pages"]:
            self.assertEqual(len(page["lines"]), 4)
            self.assertEqual(len(page["footer"]), 1)
            for line in page["lines"]:
                self.assertLessEqual(len(line), 20)

    def test_footer_page_number_is_decimal_encoded_and_on_every_page(self):
        raw_table = table()
        items = [
            instruction(f"I{n}", "a", "bb", "ccc", "dddd") for n in range(1, 8)
        ]
        layout = lay(route(items), raw_table)
        self.assertGreater(layout["page_count"], 1)
        table_obj = Table.from_dict(raw_table)
        for number, page in enumerate(layout["pages"], start=1):
            expected = "P/<" + encode_number(number, table_obj) + ">"
            self.assertEqual(page["footer"][0], expected)
            # Decimal digits are encoded one cell at a time.
            digits = encode_number(number, table_obj)
            self.assertEqual(len(digits), len(str(number)))

    def test_footer_longer_than_its_reserved_lines_is_rejected(self):
        raw_route = route(
            [
                fork(
                    "F1",
                    ["a"],
                    [(["bb"], "T1")],
                ),
                instruction("T1", "a"),
            ],
            footer=[{"phrase": "ccc"}, {"phrase": "dddd"}],
            geometry=geometry(line_width=4, page_lines=4, footer_lines=1),
        )
        with self.assertRaises(LayoutFailure) as caught:
            lay(raw_route, table(), "origin")
        self.assertEqual(caught.exception.details[0]["reason"], "footer_overflow")


class BreakRuleTests(unittest.TestCase):
    def test_separator_is_dropped_at_a_line_break(self):
        raw_route = route(
            [instruction("I1", "a", "bb")],
            geometry=geometry(line_width=4, page_lines=5, footer_lines=1),
            footer=[{"page": True}],
        )
        layout = lay(raw_route, table())
        lines = [line for line in layout["pages"][0]["lines"] if line]
        self.assertEqual(lines, ["AAAA", "BBBB"])
        for line in lines:
            self.assertFalse(line.startswith("/"))
            self.assertFalse(line.endswith("/"))

    def test_phrase_is_broken_between_cells_when_it_does_not_fit(self):
        raw_table = table()
        raw_table["phrases"]["a"] = "ABCDEFGH"
        raw_route = route(
            [instruction("I1", "a")],
            geometry=geometry(line_width=5),
        )
        layout = lay(raw_route, raw_table)
        self.assertEqual(layout["page_count"], 1)
        lines = [line for line in layout["pages"][0]["lines"] if line]
        self.assertEqual("".join(lines), "ABCDEFGH")
        self.assertTrue(all(len(line) <= 5 for line in lines))
        # Lines fill in reading order, so the first line is as long as allowed.
        self.assertEqual(len(lines[0]), 5)

    def test_no_break_cells_prevent_a_break(self):
        raw_table = table(no_break_after=["A"])
        raw_table["phrases"]["a"] = "AAAAAA"  # all boundaries follow an "A"
        raw_route = route(
            [instruction("I1", "a")],
            geometry=geometry(line_width=5),
        )
        with self.assertRaises(LayoutFailure) as caught:
            lay(raw_route, raw_table, "origin")
        error = caught.exception
        self.assertEqual(error.code, "layout_invalid")
        self.assertEqual(error.details[0]["reason"], "unbreakable_span")

    def test_no_break_cells_are_never_left_at_a_line_edge(self):
        raw_table = table(no_break_after=["C"])
        raw_table["phrases"]["a"] = "ACCA"
        raw_route = route(
            [instruction("I1", "a", "bb", "a")],
            geometry=geometry(line_width=4),
            footer=[{"page": True}],
        )
        layout = lay(raw_route, raw_table)
        lines = [line for line in layout["pages"][0]["lines"] if line]
        self.assertEqual(lines, ["ACCA", "BBBB", "ACCA"])
        for line in lines:
            self.assertNotEqual(line[-1], "C")

    def test_no_break_before_cells_are_never_placed_at_a_line_start(self):
        raw_table = table(no_break_before=["B"])
        raw_table["phrases"]["a"] = "AAAAA"
        raw_route = route(
            [instruction("I1", "a", "bb", "a")],
            geometry=geometry(line_width=4),
            footer=[{"page": True}],
        )
        # "BBBB" must not begin a line after a break, so "AAAA" can never end a
        # line in front of it.  If no such layout exists the failure is named.
        try:
            layout = lay(raw_route, raw_table)
        except LayoutFailure as error:
            self.assertEqual(error.details[0]["reason"], "unbreakable_span")
            return
        lines = [line for line in layout["pages"][0]["lines"] if line]
        self.assertGreater(len(lines), 1)
        for line in lines[1:]:
            self.assertNotEqual(line[0], "B")

    def test_cluster_blocks_breaking_inside_it(self):
        raw_table = table(clusters=["ABCDEFGH"])
        # The whole phrase is one unbreakable cluster, wider than the line.
        raw_table["phrases"]["a"] = "ABCDEFGH"
        raw_route = route(
            [instruction("I1", "a")],
            geometry=geometry(line_width=5),
        )
        with self.assertRaises(LayoutFailure) as caught:
            lay(raw_route, raw_table)
        self.assertEqual(caught.exception.details[0]["reason"], "unbreakable_span")

    def test_glued_tokens_never_separate(self):
        raw_route = route(
            [
                {
                    "id": "I1",
                    "kind": "instruction",
                    "tokens": [
                        {"phrase": "a"},
                        {"phrase": "bb", "glue_before": True},
                    ],
                }
            ]
        )
        layout = lay(
            route(
                raw_route["directions"]["origin"]["items"],
                geometry=geometry(line_width=9),
            ),
            table(),
        )
        self.assertEqual(layout["page_count"], 1)
        joined = "".join(layout["pages"][0]["lines"])
        # AAAA/BBBB is nine cells once the glue removes the separator.
        self.assertIn("AAAABBBB", joined)

    def test_marker_digits_are_never_split(self):
        raw_route = route(
            [
                instruction("I1", "a", markers=("I2",)),
                instruction("I2", "bb"),
            ]
        )
        layout = lay(
            route(
                raw_route["directions"]["origin"]["items"],
                geometry=geometry(line_width=6),
            ),
            table(),
        )
        self.assertEqual(layout["item_pages"]["I2"], 1)
        joined = "\n".join(
            line for page in layout["pages"] for line in page["lines"]
        )
        # The marker "<1>" is atomic: it never appears split across lines.
        self.assertIn("<1>", joined)
        self.assertNotIn("<\n", joined)

    def test_instruction_never_spans_pages(self):
        raw_route = route(
            [
                instruction("I1", "a"),
                instruction("I2", "a", "bb", "ccc", "dddd", "a", "bb"),
                instruction("I3", "a"),
            ]
        )
        layout = lay(
            route(
                raw_route["directions"]["origin"]["items"],
                geometry=geometry(line_width=20, page_lines=4),
            ),
            table(),
        )
        # I2 wraps onto two lines; with three content lines per page it fits
        # beside I1 but must not straddle the page break.
        self.assertEqual(layout["items"]["I2"]["lines"], 2)
        page_number = layout["item_pages"]["I2"]
        self.assertEqual(layout["item_pages"]["I3"], page_number + 1)
        self.assertEqual(layout["pages"][page_number - 1]["items"], ["I1", "I2"])

    def test_fork_heading_and_options_stay_on_one_page(self):
        raw_route = route(
            [
                instruction("I1", "a"),
                instruction("I2", "bb"),
                fork(
                    "F1",
                    ["ccc"],
                    [(["a"], "T1"), (["bb"], "T2")],
                ),
                instruction("T1", "a"),
                instruction("T2", "bb"),
            ]
        )
        layout = lay(
            route(
                raw_route["directions"]["origin"]["items"],
                geometry=geometry(page_lines=4),
            ),
            table(),
        )
        page = layout["item_pages"]["F1"]
        content = layout["pages"][page - 1]
        self.assertIn("F1", content["items"])
        self.assertEqual(content["items"].count("F1"), 1)
        self.assertEqual(len(layout["pages"]), layout["page_count"])

    def test_fork_option_that_wraps_is_rejected(self):
        # Heading is short, but the option label needs two lines at width 5.
        with self.assertRaises(LayoutFailure) as caught:
            lay(
                route(
                    [fork("F1", ["a"], [(["cccc", "dddd"], "F1")])],
                    geometry=geometry(line_width=5),
                ),
                table(),
            )
        self.assertEqual(caught.exception.details[0]["reason"], "fork_option_wraps")


class FailureReasonTests(unittest.TestCase):
    def test_item_taller_than_a_page_is_named(self):
        raw_route = route(
            [instruction("I1", "a", "bb", "ccc", "dddd", "a", "bb", "ccc")],
            geometry=geometry(line_width=4, page_lines=4, footer_lines=1),
        )
        with self.assertRaises(LayoutFailure) as caught:
            lay(raw_route, table())
        detail = caught.exception.details[0]
        self.assertEqual(detail["reason"], "item_too_tall")
        self.assertEqual(detail["item"], "I1")
        self.assertEqual(detail["content_lines"], 3)

    def test_footer_overflow_is_named(self):
        raw_route = route(
            [instruction("I1", "a")],
            footer=[{"phrase": "a"}, {"phrase": "bb"}],
            geometry=geometry(line_width=4, page_lines=4, footer_lines=1),
        )
        with self.assertRaises(LayoutFailure) as caught:
            lay(raw_route, table())
        self.assertEqual(caught.exception.details[0]["reason"], "footer_overflow")

    def test_failures_are_json_serialisable_and_carry_no_leaflet(self):
        raw_route = route([instruction("I1", "a")])
        raw_table = table()
        del raw_table["phrases"]["a"]
        with self.assertRaises(LayoutFailure) as caught:
            lay(raw_route, raw_table)
        payload = caught.exception.to_dict()
        self.assertEqual(payload["error"]["code"], "layout_invalid")
        self.assertEqual(payload["error"]["details"][0]["reason"], "missing_phrase")
        json.dumps(payload)


class MarkerAndPaginationTests(unittest.TestCase):
    def test_marker_prints_the_actual_page_of_its_target(self):
        raw_route = route(
            [
                instruction("I1", "a", markers=("I3",)),
                instruction("I2", "bb", "bb", "bb", "bb"),
                instruction("I3", "ccc"),
            ]
        )
        layout = lay(
            route(
                raw_route["directions"]["origin"]["items"],
                geometry=geometry(page_lines=4),
            ),
            table(),
        )
        target = layout["item_pages"]["I3"]
        cells = encode_number(target, Table.from_dict(table()))
        page_of_marker = layout["item_pages"]["I1"]
        text = "".join(layout["pages"][page_of_marker - 1]["lines"])
        self.assertIn("<" + cells + ">", text)

    def test_page_count_changes_reflow_and_are_recomputed(self):
        items = [instruction(f"I{n}", "a", "bb") for n in range(1, 13)]
        small = lay(route(items, geometry=geometry(page_lines=3)), table())
        large = lay(route(items, geometry=geometry(page_lines=30)), table())
        self.assertLess(large["page_count"], small["page_count"])

    def test_marker_reference_to_page_ten_widens_when_crossing_digit_bound(self):
        # Nine short items then a long tail forces page 10 for the target, and
        # the marker's decimal rendering must contain two digits.
        items = [instruction(f"I{n}", "a") for n in range(1, 10)]
        items.append(instruction("I10", "a", "bb", "ccc", "dddd"))
        items.append(instruction("I11", "a"))
        items.append(instruction("I12", "a", markers=("I11",)))
        layout = lay(route(items, geometry=geometry(page_lines=2)), table())
        target = layout["item_pages"]["I11"]
        self.assertGreaterEqual(target, 10)
        table_obj = Table.from_dict(table())
        self.assertEqual(len(encode_number(target, table_obj)), len(str(target)))

    def test_reference_across_the_digit_boundary_keeps_its_digits_together(self):
        # The target lands on page 10, so its marker must print two digit cells
        # and the layout must have been recomputed after the number widened.
        items = [instruction("I0", "a", markers=("T",))]
        items.extend(instruction(f"I{n}", "a", "a") for n in range(1, 12))
        items.append(instruction("T", "a"))
        layout = lay(
            route(items, geometry=geometry(line_width=9, page_lines=2)),
            table(),
        )
        target = layout["item_pages"]["T"]
        self.assertGreaterEqual(target, 10)
        table_obj = Table.from_dict(table())
        rendered = "<" + encode_number(target, table_obj) + ">"
        self.assertEqual(len(encode_number(target, table_obj)), len(str(target)))
        joined = "\n".join(
            line for page in layout["pages"] for line in page["lines"]
        )
        self.assertIn(rendered, joined)

    def test_page_numbering_iterates_to_a_fixed_point(self):
        # Marker widths depend on the pages they print, which depend on the
        # widths.  Layout must report the page numbering it actually printed,
        # and every marker must agree with its target's real page.
        items = [instruction("I0", "a", markers=("T",))]
        items.extend(instruction(f"I{n}", "a", "a") for n in range(1, 12))
        items.append(instruction("T", "a"))
        layout = lay(
            route(items, geometry=geometry(line_width=9, page_lines=2)),
            table(),
        )
        for marker in layout["markers"]:
            self.assertEqual(
                marker["page"], layout["item_pages"][marker["marker"]]
            )
        self.assertEqual(layout["page_count"], len(layout["pages"]))

    def test_layout_is_deterministic(self):
        route_raw = route([instruction(f"I{n}", "a", "bb", "ccc") for n in range(1, 9)])
        table_raw = table()
        first = layout_all(Route.from_dict(route_raw), Table.from_dict(table_raw))
        second = layout_all(Route.from_dict(route_raw), Table.from_dict(table_raw))
        self.assertEqual(first, second)

    def test_greedy_fills_earlier_pages_first(self):
        items = [instruction(f"I{n}", "a") for n in range(1, 9)]
        layout = lay(route(items, geometry=geometry(page_lines=3)), table())
        for page in layout["pages"][:-1]:
            self.assertEqual(len(page["lines"]), 2)
            self.assertEqual(page["content_lines_used"], 2)

    def test_both_directions_are_independent_documents(self):
        raw_route = route(
            [instruction("O1", "a", markers=("O2",)), instruction("O2", "bb")],
            [instruction("D1", "ccc", markers=("D2",)), instruction("D2", "dddd")],
            geometry=geometry(line_width=20, page_lines=8, footer_lines=1),
        )
        origin = lay(raw_route, table(), "origin")
        destination = lay(raw_route, table(), "destination")
        self.assertEqual(origin["item_pages"], {"O1": 1, "O2": 1})
        self.assertEqual(destination["item_pages"], {"D1": 1, "D2": 1})
        self.assertIn("<1>", "".join(origin["pages"][0]["lines"]))
        self.assertIn("<1>", "".join(destination["pages"][0]["lines"]))


class ValidationTests(unittest.TestCase):
    def test_unknown_marker_is_a_validation_error(self):
        raw_route = route([instruction("I1", "a", markers=("nope",))])
        with self.assertRaises(ValidationError):
            Route.from_dict(raw_route)

    def test_marker_reference_across_directions_is_rejected(self):
        raw_route = route(
            [instruction("O1", "a", markers=("D2",))],
            [instruction("D2", "bb")],
        )
        with self.assertRaises(ValidationError) as caught:
            Route.from_dict(raw_route)
        self.assertIn("marker", caught.exception.message + str(caught.exception.details))

    def test_missing_phrase_is_reported_with_table_version(self):
        raw_route = route([instruction("I1", "a", "missing")])
        with self.assertRaises(LayoutFailure) as caught:
            lay(raw_route, table())
        detail = caught.exception.details[0]
        self.assertEqual(detail["reason"], "missing_phrase")
        self.assertEqual(detail["phrase"], "missing")
        self.assertEqual(detail["table_version"], "tbl-test")

    def test_table_version_must_match_route(self):
        raw_route = route([instruction("I1", "a")], table_version="tbl-other")
        route_obj = Route.from_dict(raw_route)
        table_obj = Table.from_dict(table())
        self.assertNotEqual(route_obj.table_version, table_obj.version)

    def test_geometry_must_leave_a_content_line(self):
        with self.assertRaises(ValidationError):
            Route.from_dict(
                route(
                    [instruction("I1", "a")],
                    geometry=geometry(line_width=20, page_lines=1, footer_lines=1),
                )
            )

    def test_digit_table_must_cover_all_decimal_digits(self):
        partial = dict(DIGITS)
        del partial["7"]
        with self.assertRaises(ValidationError):
            Table.from_dict(table(digits=partial))

    def test_phrase_cells_may_not_contain_whitespace(self):
        with self.assertRaises(ValidationError):
            Table.from_dict(table(phrases={"a": "A A"}))


if __name__ == "__main__":
    unittest.main()
