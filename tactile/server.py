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
"""

from __future__ import annotations

import json
import sys
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from urllib.parse import parse_qs, urlparse

from .model import TactileError
from .preview import preview as preview_artifact, preview_release
from .samples import SAMPLE_TABLES
from .store import Store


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
}


class Handler(BaseHTTPRequestHandler):
    server_version = "TactileLeaflet/1.0"
    store: Store  # injected by make_server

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
                return self._send(
                    200,
                    self.store.read_issue(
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
                payload = self._read_json()
                if not isinstance(payload, dict):
                    raise TactileError("request body must be an object")
                result = self.store.create(
                    payload.get("route"),
                    payload.get("table"),
                )
                return self._send(201, result)
            if len(parts) >= 3 and parts[0] == "api" and parts[1] == "artifacts":
                artifact_id = parts[2]
                if method == "GET" and len(parts) == 3:
                    return self._send(200, self.store.get_artifact(artifact_id))
                if method == "POST" and parts[3:] == ["supersede"]:
                    payload = self._read_json()
                    if not isinstance(payload, dict):
                        raise TactileError("request body must be an object")
                    reason = payload.get("reason", "withdrawn")
                    if not isinstance(reason, str) or not reason.strip():
                        raise TactileError("reason must be a non-empty string")
                    return self._send(
                        200,
                        self.store.supersede(artifact_id, reason=reason.strip()),
                    )
                if method == "POST" and parts[3:] == ["revise"]:
                    payload = self._read_json()
                    if not isinstance(payload, dict):
                        raise TactileError("request body must be an object")
                    return self._send(
                        201,
                        self.store.revise(
                            artifact_id,
                            table_raw=payload.get("table"),
                            route_raw=payload.get("route"),
                        ),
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
                    payload = self._read_json()
                    if not isinstance(payload, dict):
                        raise TactileError("request body must be an object")
                    return self._send(
                        200,
                        self.store.review(
                            release_id,
                            payload.get("reviewer"),
                            payload.get("faces"),
                        ),
                    )
                if method == "POST" and parts[3:] == ["publish"]:
                    return self._send(200, self.store.publish(release_id))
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

    def __init__(self, address, handler, store: Store, verbose: bool = False):
        super().__init__(address, handler)
        self.store = store
        self.verbose = verbose


def make_server(
    host: str = "127.0.0.1", port: int = 8000, *, store: Store | None = None
) -> Server:
    store = store or Store()
    handler = type("BoundHandler", (Handler,), {"store": store})
    return Server((host, port), handler, store)


def main(argv: list[str] | None = None) -> int:
    argv = list(sys.argv[1:] if argv is None else argv)
    host = "127.0.0.1"
    port = 8000
    verbose = False
    index = 0
    while index < len(argv):
        arg = argv[index]
        if arg in {"--host", "-H"}:
            host = argv[index + 1]
            index += 2
        elif arg in {"--port", "-p"}:
            port = int(argv[index + 1])
            index += 2
        elif arg in {"--verbose", "-v"}:
            verbose = True
            index += 1
        elif arg in {"--help", "-h"}:
            print("usage: python -m tactile [--host H] [--port P] [--verbose]")
            return 0
        else:
            print(f"unknown argument: {arg}", file=sys.stderr)
            return 2
    server = make_server(host, port)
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
