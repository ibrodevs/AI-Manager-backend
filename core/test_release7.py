from unittest.mock import patch

from django.test import TestCase


class ReleaseWitness(TestCase):
    def fetch(self, **changes):
        env = {"RENDER_GIT_COMMIT": "", "RELEASE_COMMIT_SHA": "", "REQUIRE_RELEASE_IDENTITY": ""}
        with patch.dict("os.environ", {**env, **changes}):
            return self.client.get("/ready/?format=json")

    def test_optional_unknown_is_not_substituted_by_the_api_version(self):
        r = self.fetch()
        self.assertEqual(r.status_code, 200)
        self.assertIsNone(r.json()["backendCommit"])

    def test_container_or_render_reports_only_an_agreed_full_git_sha(self):
        sha = "ab" * 20
        for sources in ({"RENDER_GIT_COMMIT": sha}, {"RELEASE_COMMIT_SHA": sha},
                        {"RELEASE_COMMIT_SHA": sha, "RENDER_GIT_COMMIT": sha.upper()}):
            with self.subTest(sources=list(sources)):
                r = self.fetch(REQUIRE_RELEASE_IDENTITY="1", **sources)
                self.assertEqual(r.status_code, 200)
                self.assertEqual(r.json()["backendCommit"], sha)

    def test_required_missing_invalid_or_conflicting_marker_is_degraded(self):
        for changes in ({}, {"RELEASE_COMMIT_SHA": "not-a-sha"}, {"RENDER_GIT_COMMIT": "1"*40, "RELEASE_COMMIT_SHA": "2"*40}):
            with self.subTest(config=list(changes)):
                r = self.fetch(REQUIRE_RELEASE_IDENTITY="1", **changes)
                self.assertEqual(r.status_code, 503)
                self.assertIsNone(r.json()["backendCommit"])
                self.assertNotContains(r, "not-a-sha", status_code=503)
