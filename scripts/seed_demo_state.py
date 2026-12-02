#!/usr/bin/env python3
"""Seed a durable state file with one issued tactile foldout and a clean
wheelchair shuttle timetable for 2026-12-02.

This is a convenience for manual API exploration (see SHUTTLE.md):

    python3 scripts/seed_demo_state.py --state /tmp/shuttle.json
    python3 -m tactile serve --state /tmp/shuttle.json --port 8000

The printed issue number is the one used by every platform guidance binding in
the seeded timetable.  The script only writes the state file; it never starts
the HTTP server.
"""

from __future__ import annotations

import argparse
import json
import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

from tactile.samples import SAMPLE_TABLES, sample_route  # noqa: E402
from tactile.service import Service  # noqa: E402


def face_payloads(release: dict) -> list[dict]:
    return [
        {"orientation": face["orientation"], "page": face["page"],
         "page_digest": face["page_digest"]}
        for face in release["faces"]
    ]


def main(argv=None) -> int:
    parser = argparse.ArgumentParser()
    parser.add_argument("--state", default="shuttle-demo-state.json")
    args = parser.parse_args(argv)

    state_path = Path(args.state)
    state_path.parent.mkdir(parents=True, exist_ok=True)
    service = Service(state_path=str(state_path))

    artifact = service.store.create(
        sample_route(SAMPLE_TABLES[0]["version"]), SAMPLE_TABLES[0]
    )
    release = artifact["current_release"]
    service.store.review(release["release_id"], "reviewer", face_payloads(release))
    service.store.publish(release["release_id"])
    from tactile.reader import issue_number

    issue = issue_number(service.store.releases[release["release_id"]])

    timetable = {"trips": [
        {"trip_no": "W1", "wheelchair_capacity": 2, "stops": [
            {"station": "中央站", "platform": "P-CEN-N",
             "arrive_minute": 480, "depart_minute": 482,
             "guide": {"issue": issue, "orientation": "origin",
                       "sign": "L_platform_north"}},
            {"station": "会展中心", "platform": "P-EXPO",
             "arrive_minute": 490, "depart_minute": 492,
             "guide": {"issue": issue, "orientation": "origin",
                       "sign": "L_concourse"}},
            {"station": "市民广场", "platform": "P-CIVIC",
             "arrive_minute": 500, "depart_minute": 502,
             "guide": {"issue": issue, "orientation": "origin",
                       "sign": "L_platform_gate"}},
            {"station": "机场", "platform": "P-AIR", "arrive_minute": 512,
             "guide": {"issue": issue, "orientation": "origin",
                       "sign": "L_arrive"}},
        ]},
        {"trip_no": "W2", "wheelchair_capacity": 1, "stops": [
            {"station": "中央站", "platform": "P-CEN-S",
             "arrive_minute": 485, "depart_minute": 487,
             "guide": {"issue": issue, "orientation": "origin",
                       "sign": "L_platform_south"}},
            {"station": "机场", "platform": "P-AIR", "arrive_minute": 518,
             "guide": {"issue": issue, "orientation": "origin",
                       "sign": "L_arrive"}},
        ]},
    ]}
    service.shuttle.register_timetable("2026-12-02", timetable)

    print(json.dumps({
        "state_file": str(state_path),
        "issue": issue,
        "day": "2026-12-02",
        "timetable": timetable,
        "next": "python3 -m tactile serve --state "
                f"{state_path} --port 8000",
    }, ensure_ascii=False, indent=2))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
