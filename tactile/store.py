"""In-memory artifact, review and release store.

Lifecycle
---------

``create``   route + conversion table -> a pending release (draft) with both
             orientations laid out.  If no compliant layout exists the call
             fails and nothing is stored.
``revise``   a new conversion table (or route) -> a new pending release.  The
             previous pending release is superseded.  Only faces whose reader-
             visible content changed require review again; identical faces keep
             their sign-offs with provenance.
``review``   a sign-off for a direction, page and exact face digest.  A digest
             that does not match the named release is rejected, so content from
             an unfinished repagination can never be accepted under an old
             signature.
``publish``  both orientations, every page reviewed -> the release is issued.
``supersede`` withdraw an artifact that was never issued.
``read``     an issued release, decoded using its release id, or by issue number
             plus the orientation the reader is holding.
"""

from __future__ import annotations

import copy
import threading
import uuid
from datetime import datetime, timezone
from typing import Any

from . import reader
from .layout import layout_all
from .model import (
    ContentMismatch,
    NotFound,
    ORIENTATIONS,
    Route,
    StaleReview,
    Table,
    ValidationError,
    digest_of,
)
from .reader import issue_number


def deep_copy(value: Any) -> Any:
    return copy.deepcopy(value)


def _now() -> str:
    return datetime.now(timezone.utc).isoformat(timespec="seconds")


def _release_summary(release: dict[str, Any]) -> dict[str, Any]:
    return {
        "release_id": release["release_id"],
        "artifact_id": release["artifact_id"],
        "number": release["number"],
        "status": release["status"],
        "created_at": release["created_at"],
        "reason": release["reason"],
        "table_version": release["table_version"],
        "anchor_release_id": release.get("anchor_release_id"),
        "page_counts": {
            orientation: len(release["layouts"][orientation]["pages"])
            for orientation in ORIENTATIONS
        },
        "reviewed_faces": len(release["reviews"]),
        "total_faces": sum(
            len(release["layouts"][orientation]["pages"])
            for orientation in ORIENTATIONS
        ),
        "superseded_by": release.get("superseded_by"),
        "issued_at": release.get("issued_at"),
    }


def face_digest_in(
    layouts: dict[str, Any], key: tuple[str, int]
) -> str | None:
    orientation, page = key
    pages = layouts.get(orientation, {}).get("pages", [])
    if page < 1 or page > len(pages):
        return None
    return pages[page - 1]["digest"]


def _face_digests(layouts: dict[str, Any]) -> dict[tuple[str, int], str]:
    return {
        (orientation, page["page"]): page["digest"]
        for orientation in ORIENTATIONS
        for page in layouts[orientation]["pages"]
    }


def _item_texts(layouts: dict[str, Any]) -> dict[tuple[str, str], str]:
    return {
        (orientation, item_id): item["text"]
        for orientation in ORIENTATIONS
        for item_id, item in layouts[orientation]["items"].items()
    }


def _marker_pages(layouts: dict[str, Any]) -> dict[tuple[str, str], int]:
    return {
        (orientation, marker["marker"]): marker["page"]
        for orientation in ORIENTATIONS
        for marker in layouts[orientation]["markers"]
    }


def diff_layouts(
    before: dict[str, Any] | None,
    after: dict[str, Any],
) -> dict[str, Any]:
    """Describe what a reader would touch differently between two releases.

    A face is affected when three things change, not just one:

    * the phrase cells printed on it (a translation change), or
    * a page number printed on it (a reference change), or
    * pagination itself: content moved on or off the face, or the face's footer
      page number changed, which also changes where a reader is standing.
    """

    before_faces = {} if before is None else _face_digests(before)
    before_texts = {} if before is None else _item_texts(before)
    before_markers = {} if before is None else _marker_pages(before)
    before_pages = {} if before is None else {
        orientation: dict(before[orientation]["item_pages"]) for orientation in ORIENTATIONS
    }
    after_faces = _face_digests(after)
    after_texts = _item_texts(after)
    after_markers = _marker_pages(after)

    changed_text = {
        key for key, text in after_texts.items() if before_texts.get(key) != text
    }
    changed_reference = {
        key
        for key, page in after_markers.items()
        if before_markers.get(key, page) != page
    }

    result: dict[str, Any] = {
        "affected_faces": {},
        "orientations": {},
        "translation_changed_items": [
            {
                "orientation": orientation,
                "item": item_id,
                "before": before_texts.get((orientation, item_id)),
                "after": after_texts[(orientation, item_id)],
            }
            for (orientation, item_id) in sorted(changed_text)
        ],
        "reference_changes": [
            {
                "orientation": orientation,
                "marker": marker,
                "before": before_markers.get((orientation, marker)),
                "after": after_markers[(orientation, marker)],
            }
            for orientation, marker in sorted(changed_reference)
        ],
        "pagination": {},
    }

    for orientation in ORIENTATIONS:
        layout_after = after[orientation]
        before_page_set = {
            page for (face_orientation, page) in before_faces if face_orientation == orientation
        }
        after_page_set = {
            page for (face_orientation, page) in after_faces if face_orientation == orientation
        }
        item_pages_before = before_pages.get(orientation, {})
        item_pages_after = layout_after["item_pages"]
        moved_items = sorted(
            item_id
            for item_id in item_pages_after
            if item_pages_before.get(item_id) != item_pages_after[item_id]
        )

        changed: list[dict[str, Any]] = []
        for page in sorted(before_page_set & after_page_set):
            if before_faces[(orientation, page)] == after_faces[(orientation, page)]:
                continue
            touching = sorted(
                item_id
                for item_id in item_pages_after
                if item_pages_after[item_id] == page
                or item_pages_before.get(item_id) == page
            )
            face = layout_after["pages"][page - 1]
            translation_items = [
                item_id
                for item_id in touching
                if (orientation, item_id) in changed_text
            ]
            references = [
                {
                    "marker": marker,
                    "from": before_markers.get((orientation, marker)),
                    "to": after_markers[(orientation, marker)],
                }
                for marker in face["markers"]
                if (orientation, marker) in changed_reference
            ]
            pagination_items = [
                item_id
                for item_id in touching
                if item_pages_before.get(item_id) != item_pages_after.get(item_id)
            ]
            reasons = []
            if translation_items:
                reasons.append("translation")
            if references:
                reasons.append("reference")
            if pagination_items or not reasons:
                reasons.append("pagination")
            changed.append(
                {
                    "page": page,
                    "reasons": reasons,
                    "translation_items": translation_items,
                    "references": references,
                    "moved_items": pagination_items,
                    "items": list(face["items"]),
                    "page_digest": face["digest"],
                    "previous_page_digest": before_faces[(orientation, page)],
                }
            )

        result["orientations"][orientation] = {
            "label": layout_after["label"],
            "changed": changed,
            "added": sorted(after_page_set - before_page_set),
            "removed": sorted(before_page_set - after_page_set),
            "moved_items": moved_items,
            "padding_changed": sorted(
                {
                    changed_page
                    for changed_page in (
                        entry["page"] for entry in changed
                    )
                    if before[orientation]["pages"][changed_page - 1]["content_lines_used"]
                    != layout_after["pages"][changed_page - 1]["content_lines_used"]
                }
            ),
        }
        result["pagination"][orientation] = {
            "before": len(before_page_set),
            "after": len(after_page_set),
        }
        affected = [entry["page"] for entry in changed]
        affected.extend(sorted(after_page_set - before_page_set))
        result["affected_faces"][orientation] = sorted(set(affected))
    return result


class Store:
    def __init__(self, *, lock=None, on_change=None) -> None:
        self._lock = lock if lock is not None else threading.RLock()
        self.artifacts: dict[str, dict[str, Any]] = {}
        self.releases: dict[str, dict[str, Any]] = {}
        self.on_change = on_change
        self._release_counter = 0

    def _changed(self) -> None:
        if self.on_change is not None:
            self.on_change()

    # -- helpers ---------------------------------------------------------

    def _artifact(self, artifact_id: str) -> dict[str, Any]:
        artifact = self.artifacts.get(artifact_id)
        if artifact is None:
            raise NotFound(f"artifact {artifact_id!r} not found")
        return artifact

    def _release(self, release_id: str) -> dict[str, Any]:
        release = self.releases.get(release_id)
        if release is None:
            raise NotFound(f"release {release_id!r} not found")
        return release

    def _latest_release(self, artifact: dict[str, Any]) -> dict[str, Any] | None:
        if not artifact["release_ids"]:
            return None
        return self.releases[artifact["release_ids"][-1]]

    def _current_release(self, artifact: dict[str, Any]) -> dict[str, Any] | None:
        release_id = artifact.get("current_release_id")
        return self.releases.get(release_id) if release_id else None

    def _baseline_release(
        self, artifact: dict[str, Any]
    ) -> dict[str, Any] | None:
        """The release a reader could actually be holding, if any.

        Reviews and the "what changed for the reader" diff are measured against
        the last *issued* release.  Before the first issue that is the current
        pending draft; after a withdrawal it is ``None``, because nothing was
        ever issued.
        """

        if artifact.get("withdrawn"):
            return None
        issued = [
            self.releases[rid]
            for rid in artifact["release_ids"]
            if self.releases[rid]["status"] == "issued"
        ]
        if issued:
            return issued[-1]
        return self._current_release(artifact)

    def _make_release(
        self,
        artifact: dict[str, Any],
        route: Route,
        table: Table,
        layouts: dict[str, Any],
        baseline: dict[str, Any] | None,
        reason: str,
    ) -> dict[str, Any]:
        number = len(artifact["release_ids"]) + 1
        release_id = f"rel_{uuid.uuid4().hex[:10]}"
        diff = diff_layouts(
            None if baseline is None else baseline["layouts"], layouts
        )
        digests = _face_digests(layouts)
        reviews: dict[tuple[str, int], dict[str, Any]] = {}
        carried = 0
        requires: list[tuple[str, int]] = []
        affected = {
            (orientation, page)
            for orientation, pages in diff["affected_faces"].items()
            for page in pages
        }
        if baseline is not None:
            for key, signature in baseline["reviews"].items():
                # A signature carries over only when the reader-visible face is
                # byte-identical to the one that was signed *and* the face did
                # not move in a way the diff considers reader-affecting.
                signed_digest = face_digest_in(baseline["layouts"], key)
                if (
                    signed_digest is not None
                    and signed_digest == signature["page_digest"]
                    and digests.get(key) == signature["page_digest"]
                    and key not in affected
                ):
                    reviews[key] = {
                        **signature,
                        "carried_from": signature["release_id"],
                    }
                    carried += 1
            for key in baseline["reviews"]:
                if key not in reviews:
                    requires.append(key)
        # Only faces that exist in this release can be reviewed; a page that
        # disappeared in the repagination is reported by the diff, not signed.
        requires = [key for key in requires if key in digests]
        requires.extend(
            key for key in sorted(digests) if key not in reviews and key not in requires
        )
        release = {
            "release_id": release_id,
            "artifact_id": artifact["artifact_id"],
            "number": number,
            "status": "pending",
            "created_at": _now(),
            "reason": reason,
            "anchor_release_id": None if baseline is None else baseline["release_id"],
            "separator": table.separator,
            "table_version": table.version,
            "table_digest": digest_of(table.to_dict()),
            "route_digest": digest_of(route.to_dict()),
            "layouts": layouts,
            "reviews": reviews,
            "review_log": [],
            "carried_reviews": carried,
            "diff": diff,
            "requires_review": [
                {"orientation": orientation, "page": page}
                for orientation, page in requires
            ],
            "superseded_by": None,
            "issued_at": None,
        }
        previous_pending = self._current_release(artifact)
        if previous_pending is not None and previous_pending["status"] == "pending":
            previous_pending["status"] = "superseded"
            previous_pending["superseded_by"] = release_id
            release["supersedes"] = previous_pending["release_id"]
        artifact["release_ids"].append(release_id)
        artifact["current_release_id"] = release_id
        artifact["table_version"] = table.version
        self.releases[release_id] = release
        return release

    # -- API -------------------------------------------------------------

    def create(
        self, route_raw: Any, table_raw: Any, *, reviewer_name: str | None = None
    ) -> dict[str, Any]:
        table = Table.from_dict(table_raw)
        route = Route.from_dict(route_raw)
        if route.table_version != table.version:
            raise ValidationError(
                "route and conversion table versions disagree",
                details=[
                    {
                        "path": "route.table_version",
                        "message": (
                            f"route is pinned to table version {route.table_version!r} "
                            f"but the supplied table is {table.version!r}"
                        ),
                    }
                ],
            )
        layouts = layout_all(route, table)
        with self._lock:
            artifact_id = f"art_{uuid.uuid4().hex[:10]}"
            artifact = {
                "artifact_id": artifact_id,
                "created_at": _now(),
                "route": route,
                "route_raw": route_raw,
                "tables": {table.version: table},
                "table_version": table.version,
                "release_ids": [],
                "current_release_id": None,
            }
            self.artifacts[artifact_id] = artifact
            release = self._make_release(
                artifact, route, table, layouts, None, "initial"
            )
            self._changed()
            return self._artifact_view(artifact, release)

    def revise(
        self,
        artifact_id: str,
        *,
        table_raw: Any | None = None,
        route_raw: Any | None = None,
    ) -> dict[str, Any]:
        with self._lock:
            artifact = self._artifact(artifact_id)
            baseline = self._baseline_release(artifact)
            if table_raw is None and route_raw is None:
                raise ValidationError("supply a table, a route, or both")

            table = artifact["tables"][artifact["table_version"]]
            if table_raw is not None:
                table = Table.from_dict(table_raw)
                if table.version in artifact["tables"]:
                    raise ValidationError(
                        "conversion table version already exists",
                        details=[
                            {
                                "path": "table.version",
                                "message": (
                                    f"version {table.version!r} already exists; "
                                    "table versions are immutable, use a new version"
                                ),
                            }
                        ],
                    )
            route = artifact["route"]
            route_raw_effective = artifact["route_raw"]
            if route_raw is not None:
                route = Route.from_dict(route_raw)
                route_raw_effective = route_raw
            elif table_raw is not None and route.table_version != table.version:
                # Supplying a new table without a new route re-pins the route to
                # that table's version; otherwise every table revision would
                # also need a hand-edited route file.
                route_raw_effective = deep_copy(route_raw_effective)
                route_raw_effective["table_version"] = table.version
                route = Route.from_dict(route_raw_effective)
            if route.table_version != table.version:
                raise ValidationError(
                    "route and conversion table versions disagree",
                    details=[
                        {
                            "path": "route.table_version",
                            "message": (
                                f"route is pinned to table version "
                                f"{route.table_version!r} but the supplied table is "
                                f"{table.version!r}; supply the matching route too"
                            ),
                        }
                    ],
                )

            layouts = layout_all(route, table)

            if table_raw is not None:
                artifact["tables"][table.version] = table
                artifact["table_version"] = table.version
            if route_raw_effective is not artifact["route_raw"]:
                artifact["route"] = route
                artifact["route_raw"] = route_raw_effective

            reason = "table_revision" if table_raw is not None else "route_revision"
            release = self._make_release(
                artifact, route, table, layouts, baseline, reason
            )
            self._changed()
            return self._artifact_view(artifact, release)

    def _artifact_view(
        self, artifact: dict[str, Any], release: dict[str, Any] | None
    ) -> dict[str, Any]:
        return {
            "artifact_id": artifact["artifact_id"],
            "created_at": artifact["created_at"],
            "route_id": artifact["route"].route_id,
            "route": artifact["route_raw"],
            "table_version": artifact["table_version"],
            "table_versions": sorted(artifact["tables"]),
            "withdrawn": artifact.get("withdrawn"),
            "current_release": None if release is None else self._release_detail(release),
            "release_history": [
                _release_summary(self.releases[rid]) for rid in artifact["release_ids"]
            ],
        }

    def get_artifact(self, artifact_id: str) -> dict[str, Any]:
        with self._lock:
            artifact = self._artifact(artifact_id)
            current_id = artifact.get("current_release_id")
            current = self.releases.get(current_id) if current_id else None
            return self._artifact_view(artifact, current)

    def _faces(self, release: dict[str, Any]) -> list[dict[str, Any]]:
        faces: list[dict[str, Any]] = []
        for orientation in ORIENTATIONS:
            for page in release["layouts"][orientation]["pages"]:
                number = page["page"]
                signature = release["reviews"].get((orientation, number))
                faces.append(
                    {
                        "orientation": orientation,
                        "label": release["layouts"][orientation]["label"],
                        "page": number,
                        "page_digest": page["digest"],
                        "items": page["items"],
                        "markers": page["markers"],
                        "review": signature,
                    }
                )
        return faces

    def _pending(self, release: dict[str, Any]) -> list[dict[str, Any]]:
        """Faces that must still be signed before issue.

        A face counts as signed when the current release holds a review for it
        who's digest matches the face that exists now.  Carried sign-offs count
        only for faces the reader-affecting diff did not touch.
        """

        pending: list[dict[str, Any]] = []
        for entry in release["requires_review"]:
            key = (entry["orientation"], entry["page"])
            signature = release["reviews"].get(key)
            page = release["layouts"][entry["orientation"]]["pages"][entry["page"] - 1]
            if signature is None or signature["page_digest"] != page["digest"]:
                pending.append(dict(entry))
        return pending

    def _release_detail(self, release: dict[str, Any]) -> dict[str, Any]:
        faces = self._faces(release)
        pending = self._pending(release)
        return {
            **_release_summary(release),
            "table_digest": release["table_digest"],
            "route_digest": release["route_digest"],
            "diff": release["diff"],
            "faces": faces,
            "requires_review": list(release["requires_review"]),
            "pending_faces": pending,
            "review_log": release["review_log"],
            "carried_reviews": release["carried_reviews"],
            "anchor_release_id": release.get("anchor_release_id"),
            "separator": release["separator"],
            "layouts": release["layouts"],
        }

    def get_release(self, release_id: str) -> dict[str, Any]:
        with self._lock:
            return self._release_detail(self._release(release_id))

    def review(
        self,
        release_id: str,
        reviewer: str,
        faces: list[dict[str, Any]],
    ) -> dict[str, Any]:
        with self._lock:
            release = self._release(release_id)
            if release["status"] == "superseded":
                raise StaleReview(
                    "this release has been superseded by a newer draft",
                    details=[
                        {
                            "reason": "superseded",
                            "release_id": release_id,
                            "superseded_by": release["superseded_by"],
                            "message": (
                                "the route or table changed while this release was "
                                "being reviewed; review the new draft instead"
                            ),
                        }
                    ],
                )
            if release["status"] == "issued":
                raise StaleReview(
                    "this release is already issued",
                    details=[{"reason": "issued", "release_id": release_id}],
                )
            if not faces:
                raise ValidationError("at least one face is required")
            if not isinstance(reviewer, str) or not reviewer.strip():
                raise ValidationError(
                    "reviewer is required",
                    details=[{"path": "reviewer", "message": "must be a non-empty string"}],
                )

            valid: dict[tuple[str, int], str] = {
                (orientation, page["page"]): page["digest"]
                for orientation in ORIENTATIONS
                for page in release["layouts"][orientation]["pages"]
            }

            staged: list[tuple[tuple[str, int], str]] = []
            problems: list[dict[str, Any]] = []
            seen: set[tuple[str, int]] = set()
            for index, face in enumerate(faces):
                path = f"faces[{index}]"
                if not isinstance(face, dict):
                    raise ValidationError(
                        f"{path} must be an object",
                        details=[{"path": path, "message": "must be an object"}],
                    )
                orientation = face.get("orientation")
                page = face.get("page")
                supplied = face.get("page_digest")
                if orientation not in ORIENTATIONS:
                    problems.append(
                        {
                            "path": f"{path}.orientation",
                            "message": "must be 'origin' or 'destination'",
                        }
                    )
                    continue
                if isinstance(page, bool) or not isinstance(page, int):
                    problems.append(
                        {"path": f"{path}.page", "message": "must be an integer"}
                    )
                    continue
                key = (orientation, page)
                if key in seen:
                    problems.append(
                        {"path": f"{path}.page", "message": "duplicate face in request"}
                    )
                    continue
                seen.add(key)
                actual = valid.get(key)
                if actual is None:
                    problems.append(
                        {
                            "reason": "unknown_face",
                            "path": f"{path}.page",
                            "message": (
                                f"{orientation} page {page} does not exist in "
                                f"release {release_id}"
                            ),
                        }
                    )
                    continue
                if not isinstance(supplied, str) or not supplied:
                    problems.append(
                        {
                            "path": f"{path}.page_digest",
                            "message": "page_digest is required",
                        }
                    )
                    continue
                if supplied != actual:
                    problems.append(
                        {
                            "reason": "content_mismatch",
                            "path": f"{path}.page_digest",
                            "message": (
                                "the digest does not match this face in the named "
                                "release; the content changed after it was read"
                            ),
                            "orientation": orientation,
                            "page": page,
                            "expected": actual,
                            "supplied": supplied,
                        }
                    )
                    continue
                staged.append((key, supplied))

            if problems:
                if any(problem.get("reason") == "content_mismatch" for problem in problems):
                    raise ContentMismatch(
                        "review does not match the current content",
                        details=problems,
                    )
                raise ValidationError("invalid review", details=problems)

            stamped = _now()
            for key, supplied in staged:
                orientation, page = key
                release["reviews"][key] = {
                    "release_id": release_id,
                    "orientation": orientation,
                    "page": page,
                    "page_digest": supplied,
                    "reviewer": reviewer.strip(),
                    "reviewed_at": stamped,
                }
                release["review_log"].append(
                    {
                        "action": "review",
                        "orientation": orientation,
                        "page": page,
                        "page_digest": supplied,
                        "reviewer": reviewer.strip(),
                        "at": stamped,
                    }
                )
            self._changed()
            return self._release_detail(release)

    def supersede(self, artifact_id: str, *, reason: str) -> dict[str, Any]:
        """Withdraw an artifact before it is issued.

        Readers never see a draft, so no issue number is burned and no reader
        decoding changes.  A later issue starts from issue 001.
        """

        with self._lock:
            artifact = self._artifact(artifact_id)
            for release_id in artifact["release_ids"]:
                release = self.releases[release_id]
                if release["status"] == "issued":
                    raise StaleReview(
                        "an issued release cannot be withdrawn this way",
                        details=[
                            {
                                "reason": "already_issued",
                                "release_id": release_id,
                                "issue": issue_number(release),
                                "message": (
                                    "issue a superseding revision instead so "
                                    "existing readers keep valid page numbers"
                                ),
                            }
                        ],
                    )
            for release_id in artifact["release_ids"]:
                release = self.releases[release_id]
                if release["status"] == "pending":
                    release["status"] = "superseded"
                    release["superseded_by"] = None
                    release["review_log"].append(
                        {"action": "withdrawn", "at": _now(), "reason": reason}
                    )
            artifact["withdrawn"] = {"at": _now(), "reason": reason}
            artifact["current_release_id"] = None
            self._changed()
            return self._artifact_view(artifact, None)

    def publish(self, release_id: str) -> dict[str, Any]:
        with self._lock:
            release = self._release(release_id)
            if release["status"] == "issued":
                return self._release_detail(release)
            if release["status"] == "superseded":
                raise StaleReview(
                    "cannot issue a superseded release",
                    details=[
                        {
                            "reason": "superseded",
                            "release_id": release_id,
                            "superseded_by": release["superseded_by"],
                        }
                    ],
                )
            pending = self._pending(release)
            if pending:
                raise StaleReview(
                    "both orientations must be fully reviewed before issue",
                    details=[
                        {
                            "reason": "unreviewed_faces",
                            "release_id": release_id,
                            "missing": pending,
                            "message": (
                                f"{len(pending)} face(s) still need review before "
                                "the leaflet set can be issued"
                            ),
                        }
                    ],
                )
            release["status"] = "issued"
            release["issued_at"] = _now()
            release["review_log"].append(
                {"action": "issued", "at": release["issued_at"]}
            )
            self._changed()
            return self._release_detail(release)

    def find_issue(self, issue: str) -> dict[str, Any]:
        """Look up an issued release by the issue number printed with it."""

        with self._lock:
            for release in self.releases.values():
                if release["status"] == "issued" and issue_number(release) == issue:
                    return release
            raise NotFound(
                f"issue {issue!r} was not issued",
                details=[
                    {
                        "reason": "unknown_issue",
                        "issue": issue,
                        "message": (
                            "no issued leaflet matches this issue number; a draft "
                            "issue is never distributed"
                        ),
                    }
                ],
            )

    def read_issue(
        self,
        issue: str,
        *,
        orientation: str,
        page: int | None,
        marker: str | None = None,
    ) -> dict[str, Any]:
        """Decode a face the reader already holds, using its issue and direction."""

        with self._lock:
            release = self.find_issue(issue)
            artifact = self.artifacts[release["artifact_id"]]
            result = reader.read(
                artifact,
                self.releases,
                release_id=release["release_id"],
                orientation=orientation,
                page=page,
                marker=marker,
            )
            result["issue"] = issue
            return result

    def read(
        self,
        artifact_id: str,
        *,
        release_id: str | None,
        orientation: str,
        page: int | None,
        marker: str | None = None,
    ) -> dict[str, Any]:
        with self._lock:
            artifact = self._artifact(artifact_id)
            return reader.read(
                artifact,
                self.releases,
                release_id=release_id,
                orientation=orientation,
                page=page,
                marker=marker,
            )
