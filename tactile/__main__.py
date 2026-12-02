"""Command line entry point.

    python -m tactile serve [--host H] [--port P] [--state FILE] [--verbose]
    python -m tactile demo [--table tb] [--json]
    python -m tactile layout ROUTE.json TABLE.json [--orientation O]
"""

from __future__ import annotations

import argparse
import json
import sys

from .layout import layout_all
from .model import Route, Table, TactileError
from .samples import SAMPLE_TABLES, demo_payload
from .server import make_server


def _load(path: str) -> object:
    with open(path, encoding="utf-8") as handle:
        return json.load(handle)


def _print_layout(layout: dict) -> None:
    print(
        f"== {layout['orientation']} ({layout['label']}): "
        f"{layout['page_count']} page(s), "
        f"{layout['line_width']}x{layout['page_lines']} cells"
    )
    for page in layout["pages"]:
        print(f"-- page {page['page']}  items: {', '.join(page['items'])}")
        for line in page["lines"]:
            print(f"   |{line}")
        for line in page["footer"]:
            print(f"   footer |{line}")


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(prog="python -m tactile")
    sub = parser.add_subparsers(dest="command")

    serve = sub.add_parser("serve", help="run the HTTP service")
    serve.add_argument("--host", default="127.0.0.1")
    serve.add_argument("--port", type=int, default=8000)
    serve.add_argument("--state", default=None, help="JSON state file (durable when set)")
    serve.add_argument("--verbose", action="store_true")

    demo = sub.add_parser("demo", help="lay out the built-in sample")
    demo.add_argument("--table", dest="table_version", default=None)
    demo.add_argument("--json", action="store_true")

    layout_cmd = sub.add_parser("layout", help="lay out a route file")
    layout_cmd.add_argument("route")
    layout_cmd.add_argument("table")
    layout_cmd.add_argument("--orientation", default=None)
    layout_cmd.add_argument("--json", action="store_true")

    args = parser.parse_args(argv)
    if args.command in (None, "serve"):
        options = args if args.command == "serve" else argparse.Namespace(
            host="127.0.0.1", port=8000, state=None, verbose=False
        )
        server = make_server(options.host, options.port, state_path=options.state)
        server.verbose = options.verbose
        print(f"listening on http://{options.host}:{server.server_address[1]}", flush=True)
        try:
            server.serve_forever()
        except KeyboardInterrupt:
            pass
        finally:
            server.server_close()
        return 0

    if args.command == "demo":
        payload = demo_payload()
        if args.table_version:
            matches = [
                table for table in SAMPLE_TABLES if table["version"] == args.table_version
            ]
            if not matches:
                print(f"unknown table version {args.table_version!r}", file=sys.stderr)
                return 2
            payload = demo_payload(SAMPLE_TABLES.index(matches[0]))
        try:
            layouts = layout_all(
                Route.from_dict(payload["route"]),
                Table.from_dict(payload["table"]),
            )
        except TactileError as error:
            print(json.dumps(error.to_dict(), ensure_ascii=False, indent=2))
            return 1
        if args.json:
            print(json.dumps(layouts, ensure_ascii=False, indent=2))
        else:
            for orientation in layouts:
                _print_layout(layouts[orientation])
        return 0

    if args.command == "layout":
        try:
            route = Route.from_dict(_load(args.route))
            table = Table.from_dict(_load(args.table))
            layouts = layout_all(route, table)
        except (OSError, json.JSONDecodeError, TactileError) as error:
            if isinstance(error, TactileError):
                print(json.dumps(error.to_dict(), ensure_ascii=False, indent=2))
            else:
                print(str(error), file=sys.stderr)
            return 1
        if args.orientation:
            if args.orientation not in layouts:
                print(f"unknown orientation {args.orientation!r}", file=sys.stderr)
                return 2
            layouts = {args.orientation: layouts[args.orientation]}
        if args.json:
            print(json.dumps(layouts, ensure_ascii=False, indent=2))
        else:
            for orientation in layouts:
                _print_layout(layouts[orientation])
        return 0

    parser.print_help()
    return 2


if __name__ == "__main__":  # pragma: no cover
    raise SystemExit(main())
