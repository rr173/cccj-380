"""Issue numbers and release reading.

A released leaflet is identified by ``(artifact, issue number, orientation)``.
Reader-facing decoding uses exactly those three values plus a logical marker id;
page numbers are never accepted across a change of orientation.
"""

from __future__ import annotations

from typing import Any

from .model import ORIENTATIONS, NotFound, StaleReview, ValidationError


def issue_number(release: dict[str, Any]) -> str:
    """Stable, human-readable issue id: artifact prefix plus release number."""

    return f"{release['artifact_id'].replace('art_', '')}-{release['number']:03d}"


def decode_marker(
    release: dict[str, Any],
    orientation: str,
    marker: str,
) -> dict[str, Any]:
    layout = release["layouts"][orientation]
    page = layout["item_pages"].get(marker)
    if page is None:
        raise NotFound(
            "this release has no such marker in the requested direction",
            details=[
                {
                    "reason": "marker_not_in_direction",
                    "orientation": orientation,
                    "marker": marker,
                    "issue": issue_number(release),
                    "message": (
                        f"marker {marker!r} is not part of the {orientation} "
                        f"direction of issue {issue_number(release)}"
                    ),
                }
            ],
        )
    face = layout["pages"][page - 1]
    return {
        "issue": issue_number(release),
        "release_id": release["release_id"],
        "orientation": orientation,
        "marker": marker,
        "page": page,
        "page_count": layout["page_count"],
        "items_on_page": face["items"],
        "markers_on_page": face["markers"],
        "page_digest": face["digest"],
    }


def read(
    artifact: dict[str, Any],
    releases: dict[str, dict[str, Any]],
    *,
    release_id: str | None,
    orientation: str,
    page: int | None,
    marker: str | None = None,
) -> dict[str, Any]:
    if orientation not in ORIENTATIONS:
        raise ValidationError(
            "unknown orientation",
            details=[
                {"path": "orientation", "message": "must be 'origin' or 'destination'"}
            ],
        )

    if release_id is None:
        issued = [
            releases[rid]
            for rid in artifact["release_ids"]
            if releases[rid]["status"] == "issued"
        ]
        if not issued:
            raise NotFound(
                "no issued release exists for this artifact",
                details=[
                    {
                        "reason": "not_issued",
                        "message": (
                            "only issued releases may be read; the current release "
                            "is still in review"
                        ),
                    }
                ],
            )
        release = issued[-1]
    else:
        release = releases.get(release_id)
        if release is None:
            raise NotFound(f"release {release_id!r} not found")
        if release["artifact_id"] != artifact["artifact_id"]:
            raise ValidationError(
                "release does not belong to this artifact",
                details=[{"path": "release_id", "reason": "wrong_artifact"}],
            )
        if release["status"] != "issued":
            raise StaleReview(
                "only issued releases may be read",
                details=[
                    {
                        "reason": "not_issued",
                        "release_id": release_id,
                        "status": release["status"],
                        "message": (
                            "this release is not issued; preview it instead of "
                            "distributing it"
                        ),
                    }
                ],
            )

    layout = release["layouts"][orientation]
    pages = layout["pages"]
    if page is not None and (page < 1 or page > len(pages)):
        raise ValidationError(
            "page out of range",
            details=[
                {
                    "path": "page",
                    "message": f"issue has {len(pages)} page(s) for {orientation}",
                }
            ],
        )

    decoded = None
    if marker is not None:
        decoded = decode_marker(release, orientation, marker)

    selected = pages if page is None else [pages[page - 1]]
    return {
        "issue": issue_number(release),
        "release_id": release["release_id"],
        "release_number": release["number"],
        "artifact_id": artifact["artifact_id"],
        "route_id": artifact["route"].route_id,
        "orientation": orientation,
        "orientation_label": layout["label"],
        "page_count": len(pages),
        "line_width": layout["line_width"],
        "page_lines": layout["page_lines"],
        "content_lines": layout["content_lines"],
        "footer_lines": layout["footer_lines"],
        "pages": selected,
        "marker": decoded,
        "pagination": {
            other: release["layouts"][other]["item_pages"] for other in ORIENTATIONS
        },
        "issued_at": release["issued_at"],
    }
