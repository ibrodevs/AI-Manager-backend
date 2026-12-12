import uuid
from unittest.mock import patch

from django.contrib.auth import get_user_model
from django.test import TestCase
from rest_framework.test import APIClient

from .. import models as m
from ..auth import issue_session
from .models_widget import WidgetVisitor
from .widget import FETCH_LIMITS, seed_widget

SITE = "https://synthetic-widget.example.invalid"
OTHER_SITE = "https://neighbor-widget.example.invalid"


class PublicWidgetTests(TestCase):
    def setUp(self):
        self.c = m.Company.objects.create(name="Synthetic desk", status="active")
        self.b = m.Company.objects.create(name="Separate synthetic desk", status="active")
        self.cfg = seed_widget(self.c, uuid.uuid4(), [SITE])
        self.other = seed_widget(self.b, uuid.uuid4(), [OTHER_SITE])
        self.client = APIClient()

    def url(self, ending="", config=None):
        return f"/api/v1/communications/widget/public/{(config or self.cfg).public_id}/" + ending

    def post(self, key, payload, *, token=None, origin=SITE, config=None):
        headers = {"HTTP_ORIGIN": origin}
        if token:
            headers["HTTP_AUTHORIZATION"] = "Widget " + token
        return self.client.post(self.url(key, config), payload, format="json", **headers)

    def start(self, salt, **kwargs):
        return self.post("session/", {"name": "Synthetic visitor", "consent": True, "nonce": salt * 32}, **kwargs)

    def test_exact_origin_disabled_and_bucket(self):
        ok = self.client.get(self.url(), HTTP_ORIGIN=SITE)
        self.assertEqual(ok.status_code, 200)
        self.assertEqual(ok.headers["X-Widget-Origin"], SITE)
        self.assertFalse(ok.data["available"])
        self.assertEqual(self.client.get(self.url(), HTTP_ORIGIN=OTHER_SITE).status_code, 404)
        self.assertEqual(self.client.get(self.url()).status_code, 404)
        self.cfg.enabled = False
        self.cfg.save(update_fields=["enabled"])
        self.assertEqual(self.client.get(self.url(), HTTP_ORIGIN=SITE).status_code, 404)
        self.cfg.enabled = True
        self.cfg.save(update_fields=["enabled"])
        with patch.dict(FETCH_LIMITS, metadata=0):
            self.assertEqual(self.client.get(self.url(), HTTP_ORIGIN=SITE).status_code, 429)

    def test_explicit_consent_and_retry_preserve_one_thread(self):
        refused = self.post("session/", {"consent": False, "nonce": "s"*32})
        self.assertEqual(refused.status_code, 400)
        self.assertFalse(WidgetVisitor.objects.filter(company=self.c).exists())
        first, retry = self.start("a"), self.start("a")
        self.assertEqual(first.status_code, 201, first.data)
        self.assertEqual(first.data, retry.data)
        self.assertEqual(WidgetVisitor.objects.filter(company=self.c).count(), 1)
        visitor = WidgetVisitor.objects.get(company=self.c)
        self.assertIsNotNone(visitor.consented_at)
        self.assertNotEqual(visitor.capability_hash, first.data["token"])

    def test_messages_restore_and_deduplicate_in_a_single_guest_conversation(self):
        session = self.start("m")
        self.assertEqual(session.status_code, 201, session.data)
        token = session.data["token"]
        data = {"clientEventId": str(uuid.uuid4()), "body":"Synthetic help request"}
        self.assertEqual(self.post("messages/", data, token=token).status_code, 201)
        self.assertEqual(self.post("messages/", data, token=token).status_code, 200)
        read = self.client.get(self.url("history/"), HTTP_ORIGIN=SITE, HTTP_AUTHORIZATION="Widget "+token)
        self.assertEqual(read.status_code, 200, read.data)
        self.assertEqual([x["body"] for x in read.data["messages"]], ["Synthetic help request"])
        other = self.start("n")
        view = self.client.get(self.url("history/"), HTTP_ORIGIN=SITE, HTTP_AUTHORIZATION="Widget "+other.data["token"])
        self.assertEqual(view.data["messages"], [])
        self.assertEqual(self.post("finish/", {}, token=token).status_code, 204)
        stale = self.client.get(self.url("history/"), HTTP_ORIGIN=SITE, HTTP_AUTHORIZATION="Widget "+token)
        self.assertEqual(stale.status_code, 401)
        self.assertEqual(m.Message.objects.filter(company=self.c).count(), 1)
        self.assertFalse(m.Message.objects.filter(company=self.b).exists())

    def test_operator_availability_and_owner_only_installation_settings(self):
        actor = get_user_model().objects.create_user(username="registrar-widget@example.invalid")
        m.Membership.objects.create(company=self.c, user=actor, role="admin")
        client = APIClient()
        client.credentials(HTTP_AUTHORIZATION="Bearer "+issue_session(actor), HTTP_X_COMPANY_ID=str(self.c.pk))
        base = "/api/v1/communications/widget/"
        self.assertEqual(client.patch(base+"settings/", {"enabled": False}, format="json").status_code, 403)
        online = client.post(base+"availability/", {"active": True}, format="json")
        self.assertEqual(online.status_code, 200, online.data)
        self.assertTrue(self.client.get(self.url(), HTTP_ORIGIN=SITE).data["available"])

    def test_owner_configures_theme_logo_and_revokes_removed_origin(self):
        from io import BytesIO
        from PIL import Image

        owner = get_user_model().objects.create_user(username="owner-widget@example.invalid")
        m.Membership.objects.create(company=self.c, user=owner, role="owner")
        client = APIClient()
        client.credentials(HTTP_AUTHORIZATION="Bearer "+issue_session(owner, True), HTTP_X_COMPANY_ID=str(self.c.pk))
        logo = BytesIO()
        Image.new("RGBA", (1, 1), color=(0, 10, 70, 255)).save(logo, "PNG")
        m.CompanyLogo.objects.create(company=self.c, content=logo.getvalue())
        path = "/api/v1/communications/widget/settings/"
        payload = {"name": "Synthetic chat", "greeting": "Synthetic greeting", "primaryColor":"#335577",
                   "showLogo": True, "privacyUrl":"https://synthetic-widget.example.invalid/privacy",
                   "fallbackText":"Leave a message if nobody is online"}
        saved = client.patch(path, payload, format="json")
        self.assertEqual(saved.status_code, 200, saved.data)
        self.assertEqual(saved.data["id"], str(self.cfg.public_id))
        public = self.client.get(self.url(), HTTP_ORIGIN=SITE)
        self.assertEqual(public.status_code, 200, public.data)
        self.assertEqual(public.data["name"], "Synthetic chat")
        self.assertEqual(public.data["greeting"], "Synthetic greeting")
        self.assertEqual(public.data["primaryColor"], "#335577")
        self.assertTrue(public.data["hasLogo"])
        self.assertEqual(self.client.get(self.url("logo/"), HTTP_ORIGIN=SITE).content, logo.getvalue())
        response = self.start("v")
        self.assertEqual(response.status_code, 201, response.data)
        changed = client.patch(path, {"origins":[OTHER_SITE]}, format="json")
        self.assertEqual(changed.status_code, 200, changed.data)
        self.assertTrue(WidgetVisitor.objects.filter(company=self.c, revoked_at__isnull=False).exists())
        self.assertEqual(self.client.get(self.url(), HTTP_ORIGIN=SITE).status_code, 404)
