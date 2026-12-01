"""Built-in demonstration data.

Phrase values here are ASCII placeholder cells, one character per braille cell,
so that tests can read themselves.  They are not a real braille translation.
What matters is that the route only refers to phrase keys, that the table is
versioned, and that page numbers are computed from the layout rather than
written by hand.
"""

from __future__ import annotations

import copy

DIGITS = {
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

# Placeholder phrases.  Keys are semantic; cells are not a real translation.
PHRASES = {
    "you_are_here": "YOUAREHERE",
    "walk_straight": "WALKSTRAIGHT",
    "then": "THEN",
    "turn_left": "TURNLEFT",
    "turn_right": "TURNRIGHT",
    "take_lift": "TAKELIFT",
    "take_stairs": "TAKESTAIRS",
    "take_escalator": "TAKEESCALATOR",
    "buy_ticket": "BUYTICKET",
    "check_ticket": "CHECKTICKET",
    "choose": "CHOOSE",
    "to_platform": "TOPLATFORM",
    "to_exit": "TOEXIT",
    "to_street": "TOSTREET",
    "to_bus": "TOBUSSTOP",
    "to_taxi": "TOTAXIRANK",
    "continue_to": "CONTINUETO",
    "see_sign": "SEESIGN",
    "arrive": "YOUWILLARRIVE",
    "steps": "STEPS",
    "barrier": "BARRIER",
    "ticket_hall": "TICKETHALL",
    "concourse": "CONCOURSE",
    "platform": "PLATFORM",
    "exit": "EXIT",
    "street": "STREET",
    "bus_stop": "BUSSTOP",
    "taxi_rank": "TAXIRANK",
    "north": "NORTH",
    "south": "SOUTH",
    "east": "EAST",
    "west": "WEST",
    "side": "SIDE",
    "page_word": "PAGE",
    "step_free": "STEPFREE",
}

REVISION_PHRASES = dict(PHRASES)
# A slightly longer wording in the revised table; this changes cells on the face
# that uses it and can push later items onto another page.
REVISION_PHRASES["take_escalator"] = "TAKETHEESCALATORDOWN"
REVISION_PHRASES["continue_to"] = "CONTINUEALONGTHECORRIDORTO"


def _table(version: str, phrases: dict[str, str]) -> dict:
    return {
        "version": version,
        "separator": "⠀",
        "clusters": ["⠿⠿", "⠯⠯"],
        "no_break_before": ["⠂", "⠆"],
        "no_break_after": ["⠄", "⠤"],
        "phrases": phrases,
        "digits": DIGITS,
        "marker_prefix": "⠼",
        "marker_suffix": "⠄",
    }


SAMPLE_TABLES = [
    _table("tbl-2026.11", PHRASES),
    _table("tbl-2026.12", REVISION_PHRASES),
]

SAMPLE_TABLE = SAMPLE_TABLES[0]


def _t(text: str) -> dict:
    return {"phrase": text}


def _m(marker: str) -> dict:
    return {"marker": marker}


def _seq(*parts: dict) -> list[dict]:
    return list(parts)


def _instr(item_id: str, *parts: dict) -> dict:
    return {"id": item_id, "kind": "instruction", "tokens": _seq(*parts)}


def _fork(item_id: str, heading: list[dict], options: list[tuple[list[dict], str]]) -> dict:
    return {
        "id": item_id,
        "kind": "fork",
        "heading": heading,
        "options": [
            {"label": label, "target": target} for label, target in options
        ],
    }


def sample_route(table_version: str = "tbl-2026.11") -> dict:
    origin_items = [
        _instr("L_entrance", _t("you_are_here"), _t("walk_straight")),
        _instr("L_ticket_hall", _t("continue_to"), _t("ticket_hall")),
        _instr("L_ticket_machine", _t("buy_ticket"), _t("then"), _t("see_sign"), _m("L_barrier")),
        _fork(
            "L_barrier",
            _seq(_t("choose"), _t("barrier")),
            [
                (_seq(_t("step_free"), _t("side")), "L_lift_lobby"),
                (_seq(_t("steps"), _t("side")), "L_stairs"),
            ],
        ),
        _instr("L_lift_lobby", _t("take_lift"), _t("to_platform")),
        _instr("L_stairs", _t("take_stairs"), _t("to_platform")),
        _instr("L_concourse", _t("walk_straight"), _t("north"), _t("see_sign"), _m("L_platform_gate")),
        _fork(
            "L_platform_gate",
            _seq(_t("choose"), _t("platform")),
            [
                (_seq(_t("north"), _t("side"), _m("L_platform_north")), "L_platform_north"),
                (_seq(_t("south"), _t("side"), _m("L_platform_south")), "L_platform_south"),
            ],
        ),
        _instr("L_platform_north", _t("continue_to"), _t("platform"), _t("north")),
        _instr("L_platform_south", _t("continue_to"), _t("platform"), _t("south")),
        _instr("L_arrive", _t("arrive"), _t("platform")),
    ]

    destination_items = [
        _instr("L_platform", _t("you_are_here"), _t("walk_straight"), _t("south")),
        _instr("L_concourse_exit", _t("continue_to"), _t("concourse"), _t("see_sign"), _m("L_exit_fork")),
        _instr("L_barrier", _t("check_ticket"), _t("then"), _t("walk_straight")),
        _fork(
            "L_exit_fork",
            _seq(_t("choose"), _t("exit")),
            [
                (_seq(_t("street"), _t("side"), _m("L_street")), "L_street"),
                (_seq(_t("bus_stop"), _t("side"), _m("L_bus_stop")), "L_bus_stop"),
                (_seq(_t("taxi_rank"), _t("side"), _m("L_taxi_rank")), "L_taxi_rank"),
            ],
        ),
        _instr("L_street", _t("take_stairs"), _t("to_street"), _t("east")),
        _instr("L_bus_stop", _t("turn_left"), _t("to_bus")),
        _instr("L_taxi_rank", _t("turn_right"), _t("to_taxi")),
        _instr("L_arrive_end", _t("arrive"), _t("exit")),
    ]

    return {
        "route_id": "central-interchange-accessible",
        "geometry": {"line_width": 20, "page_lines": 11, "footer_lines": 1},
        "table_version": table_version,
        "footer": [{"phrase": "page_word"}, {"page": True}],
        "directions": {
            "origin": {"items": origin_items},
            "destination": {"items": destination_items},
        },
    }





def demo_payload(table_index: int = 0) -> dict:
    table = SAMPLE_TABLES[table_index]
    return {"route": sample_route(table["version"]), "table": copy.deepcopy(table)}
