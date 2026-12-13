from datetime import timedelta
from io import StringIO
import json
from uuid import uuid4

from django.contrib.auth import get_user_model
from django.contrib.auth.models import Group
from django.core.management import call_command
from django.db import connection
from django.test import TestCase, override_settings
from django.utils import timezone
from rest_framework.test import APIClient

from core.auth import issue_session
from core.middleware import set_tenant
from core.models import Company, Membership, Questionnaire, Lead, Appointment, AccessSession
from core.platform5.access import _setting
from core.platform5.access_models import PlatformOperationAudit
from .models import DemoQuota, DemoSession, DemoTransfer
from .services import digest

BASE = "/api/v1/demonstration/"


@override_settings(DEBUG=True, DEMONSTRATION_ENABLED=True, DEMONSTRATION_HOURLY_LIMIT=60,
                   DEMONSTRATION_TTL_MINUTES=20, DEMONSTRATION_SYNTHETIC_ONLY=True)
class DemonstrationContractTests(TestCase):
    def setUp(self):
        self.browser = APIClient()
        self.reader = APIClient()
        self.admin_u = get_user_model().objects.create_user("admin-s7@example.invalid", is_staff=True, is_superuser=True)
        self.admin = self.signed(self.admin_u)
        self.support_u = get_user_model().objects.create_user("support-s7@example.invalid", is_staff=True)
        self.support_u.groups.add(Group.objects.get(name="allmanager.platform.support"))
        self.support = self.signed(self.support_u)
        self.own = self.company("Синтетическая компания А", "owner-a", "owner")
        self.other = self.company("Синтетическая компания Б", "owner-b", "owner")
        self.manager = self.company("Синтетический администратор", "manager", "admin")

    def company(self, name, user, role):
        u = get_user_model().objects.create_user(user + "@example.invalid")
        company_id = uuid4()
        set_tenant(company_id)
        company = Company.objects.create(pk=company_id, name=name)
        Membership.objects.create(company=company, user=u, role=role)
        return company, self.signed(u, company)

    def signed(self, user, company=None):
        client = APIClient()
        headers = {"HTTP_AUTHORIZATION": "Bearer " + issue_session(user, verified=True)}
        if company:
            headers["HTTP_X_COMPANY_ID"] = str(company.pk)
        client.credentials(**headers)
        return client

    def start(self, *, own=False, browser=None, **kwargs):
        browser = browser or self.browser
        data = {"mode": "your_business" if own else "template", "role": "general"}
        if own:
            data.update({"sourceUrl": "https://demo-business.example.invalid/", "sourceConfirmed": True})
        r = browser.post(BASE + "sessions/", data, format="json", **kwargs)
        self.assertEqual(r.status_code, 201, r.data)
        self.assertEqual(r["Cache-Control"], "private, no-store")
        return r.data

    def act(self, token, action, expected=200, **fields):
        body = {"action": action, "requestId": str(uuid4()), **fields}
        r = self.browser.post(BASE + "session/actions/", body, format="json", HTTP_X_DEMO_TOKEN=token)
        self.assertEqual(r.status_code, expected, r.data)
        return r.data

    def code_post(self, client, path, body):
        return client.post(BASE + path, body, format="json")

    def review(self, code, fields=None, version=1, decision="approved"):
        return self.code_post(self.admin, "admin/review/", {"code": code, "expectedVersion": version,
            "decision": decision, "reason": "OPS-20261213", **({"fields": fields} if fields else {})})

    def test_catalogue_role_switch_and_versioned_admin_updates(self):
        index = self.browser.get(BASE + "templates/")
        self.assertEqual({i["slug"] for i in index.data["templates"]},
                         {"autoservice", "clinic", "salon", "dental", "polyclinic", "general"})
        self.assertTrue(all(all(k in x for k in ("staff", "prices", "schedule", "faq", "slots", "assistantSettings"))
                            for x in index.data["templates"]))
        one = self.start()
        url = BASE + "admin/templates/general/"
        self.assertEqual(self.support.get(url).status_code, 403)
        self.assertEqual(self.admin.get(url).status_code, 200)
        template = self.admin.patch(url, {"expectedVersion": 1, "description": "Новый учебный вариант."}, format="json")
        self.assertEqual(template.status_code, 200, template.data)
        self.assertEqual(template.data["template"]["version"], 2)
        self.assertEqual(self.admin.patch(url, {"expectedVersion": 1, "schedule": "Учебный график"}, format="json").status_code, 409)
        # Full permitted localized catalogue content must fit the authenticated editor's body limit.
        faq = [{"question": f"Учебный вопрос {i}: " + "я" * 210, "answer": "ё" * 500} for i in range(12)]
        edit = self.admin.patch(url, {"expectedVersion": 2, "faq": faq}, format="json")
        self.assertEqual(edit.status_code, 200, edit.data)
        self.assertEqual(len(edit.data["template"]["faq"]), 12)
        self.assertEqual(self.browser.get(BASE + "session/", HTTP_X_DEMO_TOKEN=one["token"]).data["session"]["template"]["version"], 1)
        changed = self.act(one["token"], "switch_role", role="clinic")
        self.assertEqual((changed["session"]["role"], changed["session"]["history"][0]["action"]), ("clinic", "switch_role"))
        self.assertTrue(PlatformOperationAudit.objects.filter(action="demo.template.updated", target_id="general").exists())

    def test_isolated_booking_and_lead_then_consent_link_read_revoke(self):
        one, two = self.start(own=True), self.start(browser=self.reader)
        token = one["token"]
        self.assertEqual(self.browser.get(BASE + "session/").status_code, 404)
        self.assertEqual(self.browser.get(BASE + "session/result/", HTTP_X_DEMO_TOKEN=token).status_code, 404)
        self.act(token, "approve_result_link", 409, consent=True)
        action_key = str(uuid4())
        lead = self.act(token, "create_lead", requestId=action_key)
        same = self.act(token, "create_lead", requestId=action_key)
        self.assertTrue(same["replayed"])
        self.assertEqual(same["session"]["lead"], lead["session"]["lead"])
        self.act(token, "finish", 409, requestId=action_key)
        self.act(token, "create_booking", 400, slotId="not-in-template")
        booking = self.act(token, "create_booking", slotId="demo-morning")
        self.assertEqual(booking["session"]["booking"]["slotId"], "demo-morning")
        self.act(token, "create_booking", 409, slotId="demo-afternoon")
        self.act(token, "finish")
        self.act(token, "approve_result_link", 400, consent=False)
        request_id = str(uuid4())
        link = self.act(token, "approve_result_link", consent=True, requestId=request_id)["resultToken"]
        self.assertEqual(self.act(token, "approve_result_link", consent=True, requestId=request_id)["resultToken"], link)
        shared = self.reader.get(BASE + "session/result/shared/", HTTP_X_DEMO_RESULT_TOKEN=link)
        self.assertEqual(shared.status_code, 200, shared.data)
        self.assertEqual(shared.data["session"]["booking"], booking["session"]["booking"])
        self.assertIsNone(shared.data["session"]["sourceUrl"])
        self.assertNotIn("accessCode", shared.data["session"])
        self.assertNotIn(link, json.dumps(shared.data, default=str))
        self.assertIsNone(self.reader.get(BASE + "session/", HTTP_X_DEMO_TOKEN=two["token"]).data["session"]["booking"])
        set_tenant(self.own[0].pk)
        self.assertFalse(Lead.objects.filter(company=self.own[0]).exists())
        self.assertFalse(Appointment.objects.filter(company=self.own[0]).exists())
        self.act(token, "revoke_result_link")
        self.assertEqual(self.reader.get(BASE + "session/result/shared/", HTTP_X_DEMO_RESULT_TOKEN=link).status_code, 404)
        self.assertNotIn("resultToken", self.act(token, "approve_result_link", consent=True, requestId=request_id))
        self.act(token, "revoke")
        self.assertEqual(self.browser.get(BASE + "session/", HTTP_X_DEMO_TOKEN=token).status_code, 404)

    def test_ttl_and_cleaner_remove_only_expired_and_quota_is_durable(self):
        one = self.start()
        t = one["token"]
        existing = self.browser.post(BASE + "sessions/", {"role": "general", "mode": "template"},
                                     format="json", HTTP_X_DEMO_TOKEN=t)
        self.assertEqual(existing.status_code, 409, existing.data)
        self.assertEqual(DemoQuota.objects.get().created, 1)
        with override_settings(DEMONSTRATION_HOURLY_LIMIT=1):
            self.assertEqual(self.reader.post(BASE + "sessions/", {"role": "general", "mode": "template"}, format="json").status_code, 429)
        two = self.start()
        with _setting("app.demo_session", digest(t)):
            self.assertEqual(DemoSession.objects.filter(token_digest=digest(t)).update(expires_at=timezone.now()-timedelta(minutes=1)), 1)
        self.assertEqual(self.browser.get(BASE + "session/", HTTP_X_DEMO_TOKEN=t).status_code, 404)
        output = StringIO()
        call_command("cleanup_demonstration", stdout=output)
        self.assertIn("expired_demonstrations=1", output.getvalue())
        self.assertEqual(self.browser.get(BASE + "session/", HTTP_X_DEMO_TOKEN=two["token"]).status_code, 200)

    def test_code_approval_preview_and_non_overwriting_owner_transfer(self):
        company, owner = self.own
        other, alien = self.other
        set_tenant(company.pk)
        Questionnaire.objects.create(company=company, version=1, status="draft", fields={"company.name": "Не заменять"})
        one = self.start(own=True)
        code = one["session"]["accessCode"]
        lookup = {"code": code, "reason": "OPS-20261213"}
        self.assertEqual(self.code_post(self.support, "admin/review/lookup/", lookup).status_code, 403)
        found = self.code_post(self.admin, "admin/review/lookup/", lookup)
        self.assertEqual((found.status_code, found.data["sourceUrl"], found.data["version"]), (200, "https://demo-business.example.invalid", 1))
        self.assertEqual(self.code_post(owner, "transfer/preview/", {"code": code}).status_code, 404)
        approved = self.review(code, {"brandName": "Учебное имя", "businessDescription": "Учебное описание, проверенное человеком."})
        self.assertEqual(approved.status_code, 200, approved.data)
        self.assertEqual(self.review(code, {"brandName": "Вариант"}, version=1).status_code, 409)
        preview = self.code_post(owner, "transfer/preview/", {"code": code})
        self.assertEqual(preview.status_code, 200, preview.data)
        self.assertEqual(preview.data["skippedFields"], ["company.name"])
        self.assertEqual(preview.data["fields"], {"company.description": "Учебное описание, проверенное человеком."})
        set_tenant(company.pk)
        self.assertEqual(Questionnaire.objects.get(company=company).fields, {"company.name": "Не заменять"})
        body = {"code": code, "confirm": True, "expectedCompanyId": str(company.pk), "expectedVersion": 2,
                "expectedFields": preview.data["importedFields"]}
        self.assertEqual(self.code_post(alien, "transfer/", body).status_code, 409)
        self.assertEqual(self.code_post(self.manager[1], "transfer/preview/", {"code": code}).status_code, 403)
        done = self.code_post(owner, "transfer/", body)
        self.assertEqual(done.status_code, 200, done.data)
        self.assertEqual(done.data["importedFields"], ["company.description"])
        self.assertEqual(self.code_post(owner, "transfer/", body).data["status"], "already_transferred")
        set_tenant(company.pk)
        self.assertEqual(DemoTransfer.objects.filter(company=company).count(), 1)
        self.assertEqual(Questionnaire.objects.get(company=company).fields["company.name"], "Не заменять")
        set_tenant(other.pk)
        self.assertFalse(DemoTransfer.objects.filter(company=other).exists())
        self.assertEqual(self.code_post(alien, "transfer/preview/", {"code": code}).status_code, 404)

    def test_published_fallback_and_same_preview_before_transfer(self):
        company, owner = self.own
        set_tenant(company.pk)
        published = Questionnaire.objects.create(company=company, version=1, status="published",
                                                fields={"company.name": "Название из публикации"})
        code = self.start(own=True)["session"]["accessCode"]
        fields = {"brandName": "Учебное название", "businessDescription": "Учебное описание."}
        self.assertEqual(self.review(code, fields).status_code, 200)
        preview = self.code_post(owner, "transfer/preview/", {"code": code})
        self.assertEqual(preview.status_code, 200, preview.data)
        self.assertEqual(preview.data["skippedFields"], ["company.name"])
        self.assertEqual(preview.data["importedFields"], ["company.description"])
        set_tenant(company.pk)
        self.assertFalse(Questionnaire.objects.filter(company=company, status="draft").exists())
        # Another ordinary editor opens and fills this field after the preview.
        Questionnaire.objects.create(company=company, version=2, status="draft", fields={
            "company.name": published.fields["company.name"], "company.description": "Ручное изменение"
        })
        confirm = {"code": code, "confirm": True, "expectedCompanyId": str(company.pk),
                   "expectedVersion": preview.data["version"], "expectedFields": preview.data["importedFields"]}
        stale = self.code_post(owner, "transfer/", confirm)
        self.assertEqual(stale.status_code, 409, stale.data)
        self.assertEqual(stale.data["code"], "demo_transfer_preview_changed")
        ready = self.code_post(owner, "transfer/preview/", {"code": code}).data
        self.assertEqual(ready["importedFields"], [])
        self.assertEqual(self.code_post(owner, "transfer/", {**confirm, "expectedFields": []}).data["status"], "no_changes")
        set_tenant(company.pk)
        self.assertEqual(Questionnaire.objects.get(company=company, status="draft").fields["company.description"], "Ручное изменение")
        self.assertFalse(DemoTransfer.objects.filter(company=company).exists())

    def test_owner_mfa_age_and_strict_no_contact_and_feature_default(self):
        own, owner = self.own
        body = {"mode": "your_business", "role": "general", "sourceUrl": "https://example.com/path"}
        self.assertEqual(self.browser.post(BASE + "sessions/", body, format="json").status_code, 400)
        body["sourceConfirmed"] = True
        self.assertEqual(self.browser.post(BASE + "sessions/", body, format="json").status_code, 400)
        t = self.start()
        self.act(t["token"], "create_lead", 400, email="not-collected@example.invalid")
        own_session = self.start(own=True)
        code = own_session["session"]["accessCode"]
        self.assertEqual(self.review(code, {"brandName": "not-collected@example.invalid"}).status_code, 400)
        AccessSession.objects.filter(user__username="owner-a@example.invalid").update(mfa_verified_at=timezone.now()-timedelta(minutes=11))
        self.assertEqual(self.code_post(owner, "transfer/preview/", {"code": code}).status_code, 403)
        with override_settings(DEMONSTRATION_ENABLED=False):
            self.assertEqual(self.browser.get(BASE + "templates/").data, {"enabled": False, "templates": []})
            self.assertEqual(self.browser.get(BASE + "session/", HTTP_X_DEMO_TOKEN=t["token"]).status_code, 404)
