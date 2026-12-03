from io import StringIO
from unittest.mock import patch

from django.core.management import call_command
from django.core.management.base import CommandError
from django.test import TestCase, override_settings
from django.core.cache import cache


class PublicAPITests(TestCase):
    def test_liveness_does_not_depend_on_external_providers(self):
        response = self.client.get("/health/")
        self.assertEqual(response.status_code, 200)
        self.assertEqual(response.json(), {"status": "ok"})

    def test_readiness_checks_database_and_cache(self):
        cache.clear()
        response = self.client.get("/ready/")
        self.assertEqual(response.status_code, 200)
        self.assertEqual(response.json()["status"], "ready")
        self.assertEqual(response.json()["checks"], {"database": "ok", "cache": "ok"})

    def test_browser_can_preflight_authorization_and_company_header(self):
        response = self.client.options(
            "/api/v1/contacts/",
            HTTP_ORIGIN="https://any-client.example",
            HTTP_ACCESS_CONTROL_REQUEST_METHOD="POST",
            HTTP_ACCESS_CONTROL_REQUEST_HEADERS="authorization,content-type,x-company-id",
        )
        self.assertEqual(response.status_code, 200)
        self.assertEqual(response["Access-Control-Allow-Origin"], "*")
        self.assertIn("x-company-id", response["Access-Control-Allow-Headers"])
        self.assertNotIn("Access-Control-Allow-Credentials", response)

    def test_public_cors_does_not_make_company_data_public(self):
        response = self.client.get(
            "/api/v1/contacts/", HTTP_ORIGIN="https://any-client.example"
        )
        self.assertEqual(response.status_code, 401)
        self.assertEqual(response["Access-Control-Allow-Origin"], "*")

    def test_admin_is_outside_public_cors(self):
        response = self.client.get(
            "/admin/login/", HTTP_ORIGIN="https://any-client.example"
        )
        self.assertNotIn("Access-Control-Allow-Origin", response)

    @override_settings(CORS_ALLOW_ALL_ORIGINS=False, CORS_ALLOWED_ORIGINS=["https://all-manager.vercel.app"])
    def test_origin_allowlist_can_replace_public_cors(self):
        for origin, allowed in (("https://all-manager.vercel.app", True), ("https://other.example", False)):
            response = self.client.get("/api/v1/contacts/", HTTP_ORIGIN=origin)
            self.assertEqual("Access-Control-Allow-Origin" in response, allowed)

    @override_settings(SECURE_PROXY_SSL_HEADER=("HTTP_X_FORWARDED_PROTO", "https"), SECURE_SSL_REDIRECT=True)
    def test_https_behind_proxy_does_not_redirect_in_a_loop(self):
        response = self.client.get(
            "/api/v1/contacts/", HTTP_X_FORWARDED_PROTO="https"
        )
        self.assertEqual(response.status_code, 401)
        self.assertEqual(self.client.get("/api/v1/contacts/").status_code, 301)


class BackgroundRunnerTests(TestCase):
    @override_settings(DEBUG=True)
    def test_once_calls_both_jobs_without_using_a_broker(self):
        with patch("core.management.commands.run_background.expire_offers.run") as expire, patch("core.management.commands.run_background.deliver_outbox.run") as deliver:
            call_command("run_background", once=True, stdout=StringIO())
        expire.assert_called_once_with()
        deliver.assert_called_once_with()

    @override_settings(DEBUG=True)
    def test_once_reports_failed_job(self):
        with patch("core.management.commands.run_background.expire_offers.run", side_effect=RuntimeError("failed")):
            with self.assertRaises(RuntimeError):
                call_command("run_background", once=True, stdout=StringIO())

    def test_rejects_busy_loop(self):
        with self.assertRaises(CommandError):
            call_command("run_background", interval=0, stdout=StringIO())

    @override_settings(DEBUG=False, PYTHONANYWHERE_FREE=True)
    def test_free_profile_allows_manual_jobs_without_postgres_roles(self):
        from django.db import connection
        if connection.vendor != "sqlite":
            self.skipTest("Free hosting profile uses SQLite")
        with patch("core.management.commands.run_background.expire_offers.run") as expire, patch("core.management.commands.run_background.deliver_outbox.run") as deliver:
            call_command("run_background", once=True, stdout=StringIO())
        expire.assert_called_once_with()
        deliver.assert_called_once_with()
        with self.assertRaises(CommandError):
            call_command("run_background", stdout=StringIO())
