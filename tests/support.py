"""Shared fixtures for the test suite (standard library unittest only)."""

from __future__ import annotations

import copy
import json
import sys
import threading
import unittest
import urllib.error
import urllib.request
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

from tactile.samples import DIGITS, SAMPLE_TABLES, sample_route  # noqa: E402
from tactile.server import make_server  # noqa: E402
from tactile.store import Store  # noqa: E402


def table(version: str = "tbl-test", **overrides) -> dict:
    """A small, readable table for focused tests.

    ``geometry``-style overrides are not table fields; tests that want a wider
    line pass ``separator``/``clusters`` here and geometry to ``route``.
    """

    base = {
        "version": version,
        "separator": "/",
        "clusters": [],
        "no_break_before": [],
        "no_break_after": [],
        "phrases": {
            "a": "AAAA",
            "bb": "BBBB",
            "ccc": "CCCC",
            "dddd": "DDDD",
            "page": "P",
            "cccc": "CCCC",
        },
        "digits": {str(d): str(d) for d in range(10)},
        "marker_prefix": "<",
        "marker_suffix": ">",
    }
    base.update(overrides)
    return base


def geometry(line_width: int = 20, page_lines: int = 5, footer_lines: int = 1) -> dict:
    return {
        "line_width": line_width,
        "page_lines": page_lines,
        "footer_lines": footer_lines,
    }


def route(items_origin, items_destination=None, **overrides) -> dict:
    if items_destination is None:
        items_destination = [
            {"id": "D1", "kind": "instruction", "tokens": [{"phrase": "a"}]}
        ]
    base = {
        "route_id": "test-route",
        "geometry": {"line_width": 20, "page_lines": 5, "footer_lines": 1},
        "table_version": "tbl-test",
        "footer": [{"phrase": "page"}, {"page": True}],
        "directions": {
            "origin": {"items": items_origin},
            "destination": {"items": items_destination},
        },
    }
    base.update(overrides)
    return base


def instruction(item_id: str, *phrases: str, markers: tuple[str, ...] = ()) -> dict:
    tokens = [{"phrase": phrase} for phrase in phrases]
    tokens.extend({"marker": marker} for marker in markers)
    return {"id": item_id, "kind": "instruction", "tokens": tokens}


def fork(item_id: str, heading, options) -> dict:
    return {
        "id": item_id,
        "kind": "fork",
        "heading": [{"phrase": phrase} for phrase in heading],
        "options": [
            {"label": [{"phrase": phrase} for phrase in label], "target": target}
            for label, target in options
        ],
    }


def face_payloads(detail: dict) -> list[dict]:
    return [
        {
            "orientation": face["orientation"],
            "page": face["page"],
            "page_digest": face["page_digest"],
        }
        for face in detail["faces"]
    ]


def revision_table(version: str, phrase: str = "NORTHWARD") -> dict:
    """The sample table with one phrase used only by the start-facing route."""

    revised = deep(SAMPLE_TABLES[0])
    revised["version"] = version
    revised["phrases"]["north"] = phrase
    return revised


def revised_route(version: str) -> dict:
    return sample_route(version)


def reviewed_store(route_raw=None, table_raw=None) -> tuple[Store, dict]:
    store = Store()
    route_raw = route_raw or sample_route(SAMPLE_TABLES[0]["version"])
    table_raw = table_raw or SAMPLE_TABLES[0]
    artifact = store.create(route_raw, table_raw)
    release = artifact["current_release"]
    store.review(release["release_id"], "reviewer", face_payloads(release))
    store.publish(release["release_id"])
    return store, store.get_artifact(artifact["artifact_id"])


class HttpCase(unittest.TestCase):
    """Start a real server on an ephemeral port for each test."""

    @classmethod
    def setUpClass(cls) -> None:
        cls.server = make_server("127.0.0.1", 0)
        cls.port = cls.server.server_address[1]
        cls.thread = threading.Thread(target=cls.server.serve_forever, daemon=True)
        cls.thread.start()
        cls.base = f"http://127.0.0.1:{cls.port}"

    @classmethod
    def tearDownClass(cls) -> None:
        cls.server.shutdown()
        cls.server.server_close()
        cls.thread.join(timeout=5)

    def call(self, method: str, path: str, body=None):
        data = None if body is None else json.dumps(body).encode("utf-8")
        request = urllib.request.Request(
            self.base + path,
            data=data,
            method=method,
            headers={"Content-Type": "application/json"},
        )
        try:
            with urllib.request.urlopen(request, timeout=10) as response:
                return response.status, json.loads(response.read().decode("utf-8"))
        except urllib.error.HTTPError as error:
            return error.code, json.loads(error.read().decode("utf-8"))


def deep(value):
    return copy.deepcopy(value)
