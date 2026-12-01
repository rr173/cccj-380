"""HTTP surface: preview, review, issue and read over JSON."""

from __future__ import annotations

import unittest

from support import (
    HttpCase,
    SAMPLE_TABLES,
    deep,
    face_payloads,
    revision_table,
    sample_route,
)


class ApiTests(HttpCase):
    def create(self):
        status, payload = self.call(
            "POST",
            "/api/artifacts",
            {"route": sample_route(SAMPLE_TABLES[0]["version"]), "table": SAMPLE_TABLES[0]},
        )
        self.assertEqual(status, 201)
        return payload

    def test_health_and_schema(self):
        status, body = self.call("GET", "/health")
        self.assertEqual((status, body), (200, {"status": "ok"}))
        status, schema = self.call("GET", "/api/schema")
        self.assertEqual(status, 200)
        self.assertIn("route", schema["create"])
        status, tables = self.call("GET", "/api/tables")
        self.assertEqual(status, 200)
        self.assertEqual(len(tables["tables"]), 2)

    def test_create_then_preview_both_directions(self):
        artifact = self.create()
        for orientation, expected in (("origin", 3), ("destination", 2)):
            status, preview = self.call(
                "GET",
                f"/api/artifacts/{artifact['artifact_id']}/preview?orientation={orientation}",
            )
            self.assertEqual(status, 200)
            self.assertEqual(preview["status"], "pending")
            self.assertFalse(preview["readable"])
            self.assertEqual(preview["page_count"], expected)
            self.assertEqual(len(preview["pages"]), expected)
            for page in preview["pages"]:
                self.assertIn("digest", page)
                self.assertIn("footer", page)

    def test_preview_of_a_single_page(self):
        artifact = self.create()
        status, preview = self.call(
            "GET",
            f"/api/artifacts/{artifact['artifact_id']}/preview?orientation=origin&page=2",
        )
        self.assertEqual(status, 200)
        self.assertEqual([page["page"] for page in preview["pages"]], [2])

    def test_review_uses_digests_from_the_preview(self):
        artifact = self.create()
        release = artifact["current_release"]
        status, reviewed = self.call(
            "POST",
            f"/api/releases/{release['release_id']}/review",
            {"reviewer": "ana", "faces": face_payloads(release)},
        )
        self.assertEqual(status, 200, reviewed)
        self.assertEqual(reviewed["reviewed_faces"], reviewed["total_faces"])
        self.assertEqual(reviewed["pending_faces"], [])

    def test_stale_digest_returns_409_with_explanation(self):
        artifact = self.create()
        release = artifact["current_release"]
        status, body = self.call(
            "POST",
            f"/api/releases/{release['release_id']}/review",
            {
                "reviewer": "ana",
                "faces": [
                    {"orientation": "origin", "page": 1, "page_digest": "stale"}
                ],
            },
        )
        self.assertEqual(status, 409)
        self.assertEqual(body["error"]["code"], "content_mismatch")
        self.assertEqual(body["error"]["details"][0]["reason"], "content_mismatch")

    def test_issue_requires_every_face(self):
        artifact = self.create()
        release = artifact["current_release"]
        status, body = self.call("POST", f"/api/releases/{release['release_id']}/publish")
        self.assertEqual(status, 409)
        self.assertEqual(body["error"]["details"][0]["reason"], "unreviewed_faces")

    def test_full_flow_issue_and_read(self):
        artifact = self.create()
        release = artifact["current_release"]
        self.call(
            "POST",
            f"/api/releases/{release['release_id']}/review",
            {"reviewer": "ana", "faces": face_payloads(release)},
        )
        status, issued = self.call(
            "POST", f"/api/releases/{release['release_id']}/publish"
        )
        self.assertEqual(status, 200)
        self.assertEqual(issued["status"], "issued")

        status, read = self.call(
            "GET",
            f"/api/artifacts/{artifact['artifact_id']}/read?orientation=origin&marker=L_platform_south",
        )
        self.assertEqual(status, 200)
        self.assertEqual(read["issue"], f"{artifact['artifact_id'][4:]}-001")
        self.assertEqual(read["marker"]["page"], 3)
        self.assertEqual(read["marker"]["orientation"], "origin")

    def test_reader_can_decode_a_held_issue_by_issue_and_direction(self):
        artifact = self.create()
        release = artifact["current_release"]
        self.call(
            "POST",
            f"/api/releases/{release['release_id']}/review",
            {"reviewer": "ana", "faces": face_payloads(release)},
        )
        self.call("POST", f"/api/releases/{release['release_id']}/publish")
        issue = f"{artifact['artifact_id'][4:]}-001"
        status, body = self.call(
            "GET", f"/api/issues/{issue}?orientation=destination&marker=L_exit_fork"
        )
        self.assertEqual(status, 200, body)
        self.assertEqual(body["issue"], issue)
        self.assertEqual(body["marker"]["page"], 1)
        status, conflict = self.call(
            "GET", f"/api/issues/{issue}?orientation=origin&marker=L_exit_fork"
        )
        self.assertEqual(status, 404)
        self.assertEqual(
            conflict["error"]["details"][0]["reason"], "marker_not_in_direction"
        )

    def test_withdraw_a_draft_then_preview_explains_why(self):
        artifact = self.create()
        status, body = self.call(
            "POST",
            f"/api/artifacts/{artifact['artifact_id']}/supersede",
            {"reason": "route closed for works"},
        )
        self.assertEqual(status, 200, body)
        self.assertIsNone(body["current_release"])
        self.assertEqual(body["withdrawn"]["reason"], "route closed for works")
        status, body = self.call(
            "GET",
            f"/api/artifacts/{artifact['artifact_id']}/preview?orientation=origin",
        )
        self.assertEqual(status, 404)
        self.assertEqual(body["error"]["details"][0]["reason"], "no_current_draft")

    def test_issued_release_cannot_be_withdrawn(self):
        artifact = self.create()
        release = artifact["current_release"]
        self.call(
            "POST",
            f"/api/releases/{release['release_id']}/review",
            {"reviewer": "ana", "faces": face_payloads(release)},
        )
        self.call("POST", f"/api/releases/{release['release_id']}/publish")
        status, body = self.call(
            "POST",
            f"/api/artifacts/{artifact['artifact_id']}/supersede",
            {"reason": "too late"},
        )
        self.assertEqual(status, 409)
        self.assertEqual(body["error"]["details"][0]["reason"], "already_issued")

    def test_unknown_issue_is_reported(self):
        status, body = self.call("GET", "/api/issues/nope-001?orientation=origin")
        self.assertEqual(status, 404)
        self.assertEqual(body["error"]["details"][0]["reason"], "unknown_issue")

    def test_read_before_issue_is_404(self):
        artifact = self.create()
        status, body = self.call(
            "GET", f"/api/artifacts/{artifact['artifact_id']}/read?orientation=origin"
        )
        self.assertEqual(status, 404)
        self.assertEqual(body["error"]["details"][0]["reason"], "not_issued")

    def test_revise_creates_a_new_draft_measured_against_the_issue(self):
        artifact = self.create()
        release = artifact["current_release"]
        self.call(
            "POST",
            f"/api/releases/{release['release_id']}/review",
            {"reviewer": "ana", "faces": face_payloads(release)},
        )
        self.call("POST", f"/api/releases/{release['release_id']}/publish")
        revised = revision_table("tbl-http-2")
        status, body = self.call(
            "POST",
            f"/api/artifacts/{artifact['artifact_id']}/revise",
            {"table": revised},
        )
        self.assertEqual(status, 201, body)
        current = body["current_release"]
        self.assertEqual(current["status"], "pending")
        self.assertEqual(current["anchor_release_id"], release["release_id"])
        self.assertEqual(
            current["requires_review"], [{"orientation": "origin", "page": 2}]
        )

    def test_layout_failure_is_a_422_with_a_reason_not_a_draft(self):
        broken = deep(SAMPLE_TABLES[0])
        broken["version"] = "tbl-broken"
        del broken["phrases"]["north"]
        status, body = self.call(
            "POST",
            "/api/artifacts",
            {"route": sample_route("tbl-broken"), "table": broken},
        )
        self.assertEqual(status, 422)
        self.assertEqual(body["error"]["code"], "layout_invalid")
        self.assertEqual(body["error"]["details"][0]["reason"], "missing_phrase")

    def test_superseded_release_cannot_be_reviewed(self):
        artifact = self.create()
        first = artifact["current_release"]
        revised = revision_table("tbl-http-3")
        self.call(
            "POST",
            f"/api/artifacts/{artifact['artifact_id']}/revise",
            {"table": revised},
        )
        status, body = self.call(
            "POST",
            f"/api/releases/{first['release_id']}/review",
            {"reviewer": "ana", "faces": face_payloads(first)},
        )
        self.assertEqual(status, 409)
        self.assertEqual(body["error"]["details"][0]["reason"], "superseded")

    def test_unknown_routes_and_artifacts(self):
        self.assertEqual(self.call("GET", "/api/artifacts/nope")[0], 404)
        self.assertEqual(self.call("GET", "/api/releases/nope")[0], 404)
        status, body = self.call("GET", "/api/nothing")
        self.assertEqual(status, 400)
        self.assertEqual(body["error"]["details"][0]["reason"], "unknown_route")

    def test_malformed_json_is_rejected(self):
        import urllib.request

        request = urllib.request.Request(
            self.base + "/api/artifacts",
            data=b"{not json",
            method="POST",
            headers={"Content-Type": "application/json"},
        )
        import urllib.error

        with self.assertRaises(urllib.error.HTTPError) as caught:
            urllib.request.urlopen(request, timeout=10)
        self.assertEqual(caught.exception.code, 400)


if __name__ == "__main__":
    unittest.main()
