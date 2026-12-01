"""Preview of a pending release for the people who must review it.

Preview is explicitly not reading: it returns the same face contract as an
issued release but is marked ``status: pending`` so it cannot be mistaken for a
distributable leaflet.  Reviewers use it to read the ``page_digest`` values that
``review`` requires.
"""

from __future__ import annotations

from typing import Any

from .model import ORIENTATIONS, NotFound, ValidationError


def _check_orientation(orientation: str | None) -> str:
    if orientation not in ORIENTATIONS:
        raise ValidationError(
            "unknown orientation",
            details=[
                {"path": "orientation", "message": "must be 'origin' or 'destination'"}
            ],
        )
    return orientation


def _dump(
    release: dict[str, Any],
    orientation: str,
    page: int | None,
) -> dict[str, Any]:
    layout = release["layouts"][orientation]
    pages = layout["pages"]
    if page is not None and (page < 1 or page > len(pages)):
        raise ValidationError(
            "page out of range",
            details=[
                {
                    "path": "page",
                    "message": f"release has {len(pages)} page(s) for {orientation}",
                }
            ],
        )
    selected = pages if page is None else [pages[page - 1]]
    required = {(e["orientation"], e["page"]) for e in release["requires_review"]}
    signed = {
        key
        for key, signature in release["reviews"].items()
        if key in required
        and signature["page_digest"]
        == release["layouts"][key[0]]["pages"][key[1] - 1]["digest"]
    }
    return {
        "release_id": release["release_id"],
        "issue_preview": f"draft-{release['artifact_id'].replace('art_', '')}-{release['number']:03d}",
        "release_number": release["number"],
        "artifact_id": release["artifact_id"],
        "status": release["status"],
        "readable": release["status"] == "issued",
        "orientation": orientation,
        "orientation_label": layout["label"],
        "page_count": len(pages),
        "line_width": layout["line_width"],
        "page_lines": layout["page_lines"],
        "content_lines": layout["content_lines"],
        "footer_lines": layout["footer_lines"],
        "pages": selected,
        "pagination": {
            other: release["layouts"][other]["item_pages"] for other in ORIENTATIONS
        },
        "requires_review": list(release["requires_review"]),
        "signed": [
            {"orientation": orientation_, "page": page_}
            for orientation_, page_ in sorted(signed)
        ],
        "pending": [
            {"orientation": orientation_, "page": page_}
            for orientation_, page_ in sorted(required - signed)
        ],
    }


def preview(store, artifact_id: str, *, orientation: str, page: int | None) -> dict[str, Any]:
    orientation = _check_orientation(orientation)
    with store._lock:
        artifact = store._artifact(artifact_id)
        release = store._current_release(artifact)
        if release is None:
            raise NotFound(
                "this artifact has no current draft",
                details=[
                    {
                        "reason": "no_current_draft",
                        "artifact_id": artifact_id,
                        "withdrawn": artifact.get("withdrawn"),
                        "message": (
                            "the artifact was withdrawn; create a new revision "
                            "before previewing again"
                        ),
                    }
                ],
            )
        return _dump(release, orientation, page)


def preview_release(
    store, release_id: str, *, orientation: str, page: int | None
) -> dict[str, Any]:
    orientation = _check_orientation(orientation)
    with store._lock:
        release = store._release(release_id)
        return _dump(release, orientation, page)
