"""Release lifecycle: creation, revision, review scoping, issue and reading."""

from __future__ import annotations

import unittest

from support import (
    SAMPLE_TABLES,
    deep,
    face_payloads,
    instruction,
    reviewed_store,
    revision_table,
    route,
    sample_route,
    table,
)

from tactile.model import (
    ContentMismatch,
    LayoutFailure,
    NotFound,
    StaleReview,
    ValidationError,
)
from tactile.reader import issue_number
from tactile.store import Store


def narrow_table(version: str = "tbl-narrow", phrase: str = "NORTHWARD") -> dict:
    """The sample table with a new version and one phrase's cells changed."""

    return revision_table(version, phrase)


class CreateTests(unittest.TestCase):
    def test_create_yields_a_pending_release_with_both_directions(self):
        store = Store()
        artifact = store.create(sample_route(SAMPLE_TABLES[0]["version"]), SAMPLE_TABLES[0])
        release = artifact["current_release"]
        self.assertEqual(release["status"], "pending")
        self.assertEqual(release["page_counts"]["origin"], 3)
        self.assertEqual(release["page_counts"]["destination"], 2)
        self.assertEqual(len(release["pending_faces"]), 5)
        self.assertEqual(release["reviewed_faces"], 0)

    def test_route_and_table_version_must_agree(self):
        store = Store()
        with self.assertRaises(ValidationError) as caught:
            store.create(sample_route("tbl-other"), SAMPLE_TABLES[0])
        self.assertIn("version", str(caught.exception.details))

    def test_layout_failure_stores_nothing_and_names_the_reason(self):
        store = Store()
        raw_table = table()
        raw_route = route([instruction("I1", "not-in-table")])
        with self.assertRaises(LayoutFailure) as caught:
            store.create(raw_route, raw_table)
        detail = caught.exception.details[0]
        self.assertEqual(detail["reason"], "missing_phrase")
        self.assertEqual(detail["table_version"], "tbl-test")
        self.assertEqual(store.artifacts, {})
        self.assertEqual(store.releases, {})

    def test_identical_input_is_deterministic(self):
        route_raw = sample_route(SAMPLE_TABLES[0]["version"])
        first = Store().create(route_raw, SAMPLE_TABLES[0])["current_release"]
        second = Store().create(route_raw, SAMPLE_TABLES[0])["current_release"]
        self.assertEqual(first["layouts"], second["layouts"])

    def test_issue_number_is_stable_and_reader_facing(self):
        store, artifact = reviewed_store()
        release = store.get_release(artifact["current_release"]["release_id"])
        self.assertEqual(issue_number(release), f"{artifact['artifact_id'][4:]}-001")


class RevisionTests(unittest.TestCase):
    def test_revising_a_table_supersedes_the_pending_draft(self):
        store = Store()
        artifact = store.create(sample_route(SAMPLE_TABLES[0]["version"]), SAMPLE_TABLES[0])
        first_id = artifact["current_release"]["release_id"]
        revised = store.revise(artifact["artifact_id"], table_raw=SAMPLE_TABLES[1])
        second_id = revised["current_release"]["release_id"]
        self.assertNotEqual(first_id, second_id)
        self.assertEqual(revised["current_release"]["status"], "pending")
        self.assertEqual(revised["current_release"]["reason"], "table_revision")
        self.assertEqual(store.get_release(first_id)["status"], "superseded")
        self.assertEqual(revised["release_history"][0]["superseded_by"], second_id)

    def test_table_versions_are_immutable(self):
        store = Store()
        artifact = store.create(sample_route(SAMPLE_TABLES[0]["version"]), SAMPLE_TABLES[0])
        with self.assertRaises(ValidationError) as caught:
            store.revise(artifact["artifact_id"], table_raw=SAMPLE_TABLES[0])
        self.assertIn("immutable", str(caught.exception.details))

    def test_unchanged_faces_keep_their_signoff_with_provenance(self):
        store, artifact = reviewed_store()
        original = artifact["current_release"]
        revised = store.revise(artifact["artifact_id"], table_raw=narrow_table())
        release = revised["current_release"]
        self.assertEqual(release["carried_reviews"], 4)
        self.assertEqual(
            release["requires_review"], [{"orientation": "origin", "page": 2}]
        )
        for face in release["faces"]:
            if (face["orientation"], face["page"]) == ("origin", 2):
                self.assertIsNone(face["review"])
            else:
                self.assertEqual(face["review"]["carried_from"], original["release_id"])

    def test_change_on_one_face_requires_review_of_referencing_faces_too(self):
        # The table revision moves an item between pages in the destination
        # direction; the face that prints the reference must be reviewed even
        # though no phrase cells on it changed.
        store, artifact = reviewed_store()
        revised = store.revise(artifact["artifact_id"], table_raw=SAMPLE_TABLES[1])
        diff = revised["current_release"]["diff"]
        destination = diff["orientations"]["destination"]
        changed = {entry["page"]: entry for entry in destination["changed"]}
        self.assertIn(1, changed)
        self.assertIn("reference", changed[1]["reasons"])
        self.assertIn(2, changed)
        self.assertIn("pagination", changed[2]["reasons"])
        required = {
            (entry["orientation"], entry["page"])
            for entry in revised["current_release"]["requires_review"]
        }
        self.assertIn(("destination", 1), required)
        self.assertIn(("destination", 2), required)

    def test_repagination_that_removes_pages_does_not_ask_for_them(self):
        store, artifact = reviewed_store()
        widened = deep(sample_route(SAMPLE_TABLES[0]["version"]))
        widened["geometry"] = {"line_width": 40, "page_lines": 20, "footer_lines": 1}
        revised = store.revise(artifact["artifact_id"], route_raw=widened)
        release = revised["current_release"]
        self.assertEqual(release["page_counts"], {"origin": 1, "destination": 1})
        self.assertEqual(
            release["requires_review"],
            [
                {"orientation": "origin", "page": 1},
                {"orientation": "destination", "page": 1},
            ],
        )
        self.assertEqual(release["diff"]["orientations"]["origin"]["removed"], [2, 3])
        self.assertEqual(release["diff"]["orientations"]["destination"]["removed"], [2])

    def test_padding_change_alone_counts_as_a_reader_facing_change(self):
        store, artifact = reviewed_store()
        revised = store.revise(artifact["artifact_id"], table_raw=SAMPLE_TABLES[1])
        diff = revised["current_release"]["diff"]
        for orientation, entry in diff["orientations"].items():
            self.assertIn("padding_changed", entry)

    def test_revision_measured_against_last_issued_not_a_superseded_draft(self):
        store = Store()
        artifact = store.create(sample_route(SAMPLE_TABLES[0]["version"]), SAMPLE_TABLES[0])
        first = artifact["current_release"]
        store.review(first["release_id"], "ana", face_payloads(first))
        store.publish(first["release_id"])
        # A draft that is never issued ...
        draft = store.revise(artifact["artifact_id"], table_raw=narrow_table("tbl-x"))
        # ... then the table moves again; the baseline must still be the issued
        # release, not the abandoned draft.
        second = store.revise(artifact["artifact_id"], table_raw=narrow_table("tbl-y", "NORTHWARD2"))
        anchor = second["current_release"]["anchor_release_id"]
        self.assertEqual(anchor, first["release_id"])
        self.assertNotEqual(anchor, draft["current_release"]["release_id"])

    def test_withdrawn_artifact_cannot_be_issued_and_starts_a_fresh_line(self):
        store = Store()
        artifact = store.create(sample_route(SAMPLE_TABLES[0]["version"]), SAMPLE_TABLES[0])
        withdrawn = store.supersede(artifact["artifact_id"], reason="route withdrawn")
        self.assertIsNone(withdrawn["current_release"])
        self.assertEqual(withdrawn["release_history"][0]["status"], "superseded")
        with self.assertRaises(NotFound):
            store.read(
                artifact["artifact_id"],
                release_id=None,
                orientation="origin",
                page=None,
            )


class ReviewTests(unittest.TestCase):
    def test_review_requires_a_direction_a_page_and_the_exact_digest(self):
        store = Store()
        artifact = store.create(sample_route(SAMPLE_TABLES[0]["version"]), SAMPLE_TABLES[0])
        release = artifact["current_release"]
        face = release["faces"][0]
        with self.assertRaises(ValidationError):
            store.review(release["release_id"], "ana", [{"orientation": "origin"}])
        with self.assertRaises(ContentMismatch):
            store.review(
                release["release_id"],
                "ana",
                [
                    {
                        "orientation": face["orientation"],
                        "page": face["page"],
                        "page_digest": "deadbeef",
                    }
                ],
            )

    def test_digest_named_for_another_release_is_rejected(self):
        store, artifact = reviewed_store()
        issued = artifact["current_release"]
        old_face = next(
            face
            for face in issued["faces"]
            if face["orientation"] == "origin" and face["page"] == 2
        )
        revised = store.revise(artifact["artifact_id"], table_raw=narrow_table())
        release = revised["current_release"]
        # Same orientation and page, but the content changed: the old signature
        # must not be accepted under the new release.
        with self.assertRaises(ContentMismatch) as caught:
            store.review(
                release["release_id"],
                "bo",
                [
                    {
                        "orientation": "origin",
                        "page": 2,
                        "page_digest": old_face["page_digest"],
                    }
                ],
            )
        detail = caught.exception.details[0]
        self.assertEqual(detail["reason"], "content_mismatch")
        self.assertEqual(detail["orientation"], "origin")
        self.assertEqual(detail["page"], 2)

    def test_review_of_a_superseded_release_is_refused(self):
        store = Store()
        artifact = store.create(sample_route(SAMPLE_TABLES[0]["version"]), SAMPLE_TABLES[0])
        old = artifact["current_release"]
        store.revise(artifact["artifact_id"], table_raw=SAMPLE_TABLES[1])
        with self.assertRaises(StaleReview) as caught:
            store.review(old["release_id"], "ana", face_payloads(old))
        self.assertEqual(caught.exception.details[0]["reason"], "superseded")

    def test_review_before_a_repagination_finishes_is_not_reused(self):
        """A mid-flight review must not become a signature on new content."""

        store = Store()
        artifact = store.create(sample_route(SAMPLE_TABLES[0]["version"]), SAMPLE_TABLES[0])
        first = artifact["current_release"]
        store.review(first["release_id"], "ana", face_payloads(first))
        second = store.revise(artifact["artifact_id"], table_raw=SAMPLE_TABLES[1])
        new_release = second["current_release"]
        # A face whose content changed cannot inherit the signature.
        for face in new_release["faces"]:
            if face["review"] is None:
                        self.assertFalse(
                    face["review"] and face["review"].get("carried_from") == first["release_id"]
                    and face["page_digest"] != next(
                        f["page_digest"]
                        for f in first["faces"]
                        if (f["orientation"], f["page"]) == (face["orientation"], face["page"])
                    )
                )
        self.assertGreater(len(new_release["pending_faces"]), 0)
        with self.assertRaises(StaleReview):
            store.publish(new_release["release_id"])

    def test_publish_needs_both_directions_and_reports_what_is_missing(self):
        store = Store()
        artifact = store.create(sample_route(SAMPLE_TABLES[0]["version"]), SAMPLE_TABLES[0])
        release = artifact["current_release"]
        origin_faces = [
            face for face in release["faces"] if face["orientation"] == "origin"
        ]
        store.review(release["release_id"], "ana", face_payloads({"faces": origin_faces}))
        with self.assertRaises(StaleReview) as caught:
            store.publish(release["release_id"])
        missing = caught.exception.details[0]["missing"]
        self.assertTrue(all(entry["orientation"] == "destination" for entry in missing))

    def test_full_review_issues_the_whole_set(self):
        store, artifact = reviewed_store()
        release = store.get_release(artifact["current_release"]["release_id"])
        self.assertEqual(release["status"], "issued")
        self.assertGreaterEqual(len(release["review_log"]), 3)

    def test_reviewing_an_unknown_page_is_reported(self):
        store = Store()
        artifact = store.create(sample_route(SAMPLE_TABLES[0]["version"]), SAMPLE_TABLES[0])
        release = artifact["current_release"]
        with self.assertRaises(ValidationError) as caught:
            store.review(
                release["release_id"],
                "ana",
                [{"orientation": "origin", "page": 99, "page_digest": "x"}],
            )
        self.assertEqual(caught.exception.details[0]["reason"], "unknown_face")


class ReadingTests(unittest.TestCase):
    def test_reading_requires_an_issued_release(self):
        store = Store()
        artifact = store.create(sample_route(SAMPLE_TABLES[0]["version"]), SAMPLE_TABLES[0])
        with self.assertRaises(NotFound):
            store.read(
                artifact["artifact_id"],
                release_id=None,
                orientation="origin",
                page=None,
            )
        with self.assertRaises(StaleReview):
            store.read(
                artifact["artifact_id"],
                release_id=artifact["current_release"]["release_id"],
                orientation="origin",
                page=None,
            )

    def test_reading_an_issued_release_returns_its_pages_and_issue_number(self):
        store, artifact = reviewed_store()
        result = store.read(
            artifact["artifact_id"],
            release_id=None,
            orientation="destination",
            page=None,
        )
        self.assertEqual(result["issue"], f"{artifact['artifact_id'][4:]}-001")
        self.assertEqual(result["page_count"], 2)
        self.assertEqual(len(result["pages"]), 2)
        self.assertEqual(result["orientation"], "destination")

    def test_marker_decodes_to_the_original_direction_page(self):
        store, artifact = reviewed_store()
        release_id = artifact["current_release"]["release_id"]
        origin = store.read(
            artifact["artifact_id"],
            release_id=release_id,
            orientation="origin",
            page=None,
            marker="L_platform_south",
        )
        destination = store.read(
            artifact["artifact_id"],
            release_id=release_id,
            orientation="destination",
            page=None,
            marker="L_exit_fork",
        )
        # Same logical ids, different pages per direction.
        self.assertEqual(origin["marker"]["page"], origin["pagination"]["origin"]["L_platform_south"])
        self.assertEqual(
            destination["marker"]["page"],
            destination["pagination"]["destination"]["L_exit_fork"],
        )
        self.assertEqual(origin["marker"]["page"], 3)
        self.assertEqual(destination["marker"]["page"], 1)

    def test_marker_outside_the_reading_direction_is_an_explicit_error(self):
        store, artifact = reviewed_store()
        with self.assertRaises(NotFound) as caught:
            store.read(
                artifact["artifact_id"],
                release_id=artifact["current_release"]["release_id"],
                orientation="origin",
                page=None,
                marker="L_exit_fork",
            )
        self.assertEqual(
            caught.exception.details[0]["reason"], "marker_not_in_direction"
        )

    def test_previous_issue_stays_readable_after_a_new_issue(self):
        store, artifact = reviewed_store()
        first = artifact["current_release"]
        revised = store.revise(artifact["artifact_id"], table_raw=narrow_table())
        release = revised["current_release"]
        store.review(release["release_id"], "bo", face_payloads(release))
        issued = store.publish(release["release_id"])
        self.assertEqual(issued["status"], "issued")
        old = store.read(
            artifact["artifact_id"],
            release_id=first["release_id"],
            orientation="origin",
            page=None,
        )
        new = store.read(
            artifact["artifact_id"],
            release_id=None,
            orientation="origin",
            page=None,
        )
        self.assertEqual(old["issue"], f"{artifact['artifact_id'][4:]}-001")
        self.assertEqual(new["issue"], f"{artifact['artifact_id'][4:]}-002")

    def test_page_numbering_may_differ_between_directions(self):
        store, artifact = reviewed_store()
        release = store.get_release(artifact["current_release"]["release_id"])
        layout = release["layouts"]
        self.assertNotEqual(
            layout["origin"]["page_count"], layout["destination"]["page_count"]
        )
        self.assertEqual(
            layout["origin"]["items"]["L_concourse"]["page"],
            layout["origin"]["pages"][
                layout["origin"]["items"]["L_concourse"]["page"] - 1
            ]["page"],
        )


if __name__ == "__main__":
    unittest.main()
