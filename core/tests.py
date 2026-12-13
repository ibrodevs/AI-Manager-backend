from datetime import timedelta
from unittest.mock import patch
from django.contrib.auth import get_user_model
from django.db import IntegrityError, connection, transaction
from django.test import TestCase, override_settings
from django.utils import timezone
from rest_framework.test import APIClient
from . import models as m
from .auth import issue_session
from .services import BLOCKS
import pyotp


class BusinessAPITests(TestCase):
    def setUp(self):
        U = get_user_model()
        self.owner = U.objects.create_user(
            username="owner@example.com",
            email="owner@example.com",
            password="Strong-pass-9238",
        )
        self.staff = U.objects.create_user(
            username="staff@example.com",
            email="staff@example.com",
            password="Strong-pass-9238",
        )
        self.accountant = U.objects.create_user(
            username="bill@example.com",
            email="bill@example.com",
            password="Strong-pass-9238",
        )
        self.a = m.Company.objects.create(name="A")
        self.b = m.Company.objects.create(name="B")
        self.member = m.Membership.objects.create(
            company=self.a, user=self.owner, role="owner"
        )
        m.Membership.objects.create(company=self.a, user=self.staff, role="staff")
        m.Membership.objects.create(
            company=self.a, user=self.accountant, role="accountant"
        )
        self.client = APIClient()
        self.login(self.owner)
        self.foreign = m.Contact.objects.create(
            company=self.b, phone="+996555000002", name="Secret"
        )
        self.resource = m.Resource.objects.create(company=self.a, name="Врач")
        self.other_resource = m.Resource.objects.create(
            company=self.b, name="Другой врач"
        )

    def login(self, user):
        self.client.credentials(
            HTTP_AUTHORIZATION="Bearer " + issue_session(user, True)
        )

    def cmd(self, name, *args):
        return self.client.post(
            "/api/v1/commands/" + name + "/", {"args": list(args)}, format="json"
        )

    def read(self, name, **params):
        return self.client.get("/api/v1/read/" + name + "/", params)

    def complete_kb(self):
        fields = {
            f["key"]: ["test"] if f["kind"] in ["list", "phones"] else "test"
            for b in BLOCKS
            for f in b["fields"]
        }
        fields.pop("promo.text",None)
        fields.pop("promo.dates",None)
        fields.update(
            {
                "company.name": "Тест",
                "company.sphere": "clinic",
                "style.greeting": "Здравствуйте, я AI-ассистент, звонок записывается.",
            }
        )
        q = m.Questionnaire.objects.create(company=self.a, version=1, fields=fields)
        m.Service.objects.create(
            company=self.a, name="Приём", price_type="exact", price_min=10000
        )
        for i in range(10):
            m.Faq.objects.create(
                company=self.a, question=f"Вопрос {i}", short_answer="Ответ"
            )
        return q

    @override_settings(SECURE_SSL_REDIRECT=False)
    def test_integration_catalog_never_trusts_legacy_status_and_enforces_roles(self):
        m.Integration.objects.create(company=self.a, key="telegram_notify", status="connected")
        m.Integration.objects.create(company=self.b, key="widget", status="connected")
        response = self.read("getIntegrations")
        self.assertEqual(response.status_code, 200)
        self.assertEqual(len(response.data), 12)
        self.assertTrue(all(item["status"] == "not_implemented" for item in response.data))
        self.assertNotIn("secret", str(response.data).lower())

        self.member.role = "admin"
        self.member.permissions = {}
        self.member.save()
        self.assertEqual(self.read("getIntegrations").status_code, 200)
        self.assertEqual(self.read("getIntegrationLogs", id="telegram_notify").status_code, 200)

        self.login(self.staff)
        self.assertEqual(self.read("getIntegrations").status_code, 403)
        self.assertEqual(self.read("getIntegrationLogs", id="telegram_notify").status_code, 403)
        self.login(self.accountant)
        self.assertEqual(self.read("getIntegrations").status_code, 403)

    def test_authentication_required_and_revocation(self):
        self.client.credentials()
        self.assertEqual(self.read("getCompany").status_code, 401)
        token = issue_session(self.owner, True)
        self.client.credentials(HTTP_AUTHORIZATION="Bearer " + token)
        self.assertEqual(self.client.delete("/api/v1/auth/session/").status_code, 204)
        self.assertEqual(self.read("getCompany").status_code, 401)

    def test_cross_tenant_reads_are_404(self):
        for endpoint in ["getContact"]:
            self.assertEqual(
                self.read(endpoint, id=str(self.foreign.pk)).status_code, 404
            )
        self.assertEqual(
            self.client.get(f"/api/v1/contacts/{self.foreign.pk}/").status_code, 404
        )
        self.assertNotIn("Secret", str(self.read("listContacts").data))

    def test_selecting_foreign_company_is_404(self):
        self.client.credentials(
            HTTP_AUTHORIZATION="Bearer " + issue_session(self.owner, True),
            HTTP_X_COMPANY_ID=str(self.b.pk),
        )
        self.assertEqual(self.read("getCompany").status_code, 404)

    def test_cross_tenant_fk_rejected(self):
        r = self.client.post(
            "/api/v1/resources/",
            {
                "name": "Invalid",
                "branchId": str(
                    m.Branch.objects.create(company=self.b, name="Secret").pk
                ),
            },
            format="json",
        )
        self.assertEqual(r.status_code, 400)

    def test_only_owner_can_add_calendar_resource(self):
        response = self.client.post(
            "/api/v1/resources/", {"name": "Кабинет 1", "kind": "room"}, format="json"
        )
        self.assertEqual(response.status_code, 201)
        resource_id = response.data["id"]
        self.assertTrue(
            any(r["id"] == resource_id for r in self.read("getCalendar").data["resources"])
        )
        admin = get_user_model().objects.create_user(
            username="admin@example.com", email="admin@example.com", password="Strong-pass-9238"
        )
        m.Membership.objects.create(company=self.a, user=admin, role="admin")
        for user in [admin, self.staff]:
            self.login(user)
            self.assertEqual(
                self.client.post(
                    "/api/v1/resources/", {"name": "Кабинет 2"}, format="json"
                ).status_code,
                403,
            )

    def test_staff_only_own_and_accountant_has_no_crm(self):
        lead = m.Lead.objects.create(
            company=self.a, number=1, type="other", title="Owned", assignee=self.owner
        )
        self.login(self.staff)
        self.assertEqual(self.read("listLeads").data, [])
        self.assertEqual(
            self.cmd("updateLead", str(lead.pk), {"status": "won"}).status_code, 404
        )
        self.login(self.accountant)
        self.assertEqual(self.read("listLeads").status_code, 403)
        self.assertEqual(self.cmd("updateAssistant", {"name": "hack"}).status_code, 403)

    def test_create_lead_deduplicates_contacts_and_logs(self):
        for i in range(2):
            r = self.cmd(
                "createLead",
                {
                    "title": "Запись к врачу",
                    "type": "booking",
                    "phone": "+996555123456",
                    "name": "Клиент",
                },
            )
            self.assertEqual(r.status_code, 200, r.data)
            self.assertEqual(r.data["number"], i + 1)
        self.assertEqual(m.Contact.objects.filter(company=self.a).count(), 1)
        self.assertEqual(m.Outbox.objects.filter(company=self.a).count(), 2)
        self.assertEqual(m.LeadEvent.objects.filter(company=self.a).count(), 2)
        self.assertEqual(self.read("getLead", id=r.data["id"]).status_code, 200)

    def test_manual_contact_creation_persists_and_preserves_staff_scope(self):
        admin = get_user_model().objects.create_user(username="contact-admin", email="contact-admin@example.com")
        m.Membership.objects.create(company=self.a, user=admin, role="admin")
        for idx, actor in enumerate((self.owner, admin)):
            with self.subTest(actor=actor.email):
                self.login(actor)
                payload = {"name": "Клиент", "phone": f"+99655500010{idx}",
                           "channels": ["phone", "telegram"]}
                if idx != 1:
                    payload["organization"] = "ООО Тест"
                response = self.cmd("createContact", payload)
                self.assertEqual(response.status_code, 200, response.data)
                contact_id = response.data["id"]
                record = m.Contact.objects.get(pk=contact_id)
                self.assertEqual(record.organization, payload.get("organization", ""))
                self.assertEqual(record.channels, payload["channels"])
                self.assertEqual(record.created_by, actor)
                self.assertEqual(record.company, self.a)
                self.assertIn(contact_id, [x["id"] for x in self.read("listContacts").data])
                self.assertEqual(self.read("getContact", id=contact_id).status_code, 200)
                self.assertEqual(self.cmd("updateContact", contact_id, {
                    "name": "Новое имя", "organization": "Новая компания", "channels": ["whatsapp"]
                }).status_code, 200)
                self.assertEqual(m.Contact.objects.get(pk=contact_id).channels, ["whatsapp"])
                self.assertEqual(self.read("getContact", id=contact_id).data["contact"]["organization"], "Новая компания")
        self.assertEqual(self.read("getContact", id=str(self.foreign.pk)).status_code, 404)
        self.login(self.staff)
        self.assertEqual(self.cmd("createContact", {"name": "Нет", "phone": "+996555000109"}).status_code, 403)
        self.assertEqual(self.read("getContact", id=str(m.Contact.objects.get(company=self.a, created_by=self.owner).pk)).status_code, 404)
        self.login(self.accountant)
        self.assertEqual(self.cmd("createContact", {"name": "No", "phone": "+996555000109"}).status_code, 403)

    def test_manual_contact_validation_and_duplicate_does_not_change_existing(self):
        valid = {"name": "Клиент", "phone": "+996555000110", "channels": ["phone"]}
        for patch in ({"name": " "}, {"phone": "123"}, {"channels": []},
                      {"channels": ["bad"]}, {"organization": "x" * 161}):
            self.assertEqual(self.cmd("createContact", {**valid, **patch}).status_code, 400)
        self.assertEqual(self.cmd("createContact", valid).status_code, 200)
        self.assertEqual(self.cmd("createContact", {**valid, "name": "Changed"}).status_code, 400)
        self.assertEqual(m.Contact.objects.get(company=self.a, phone=valid["phone"]).name, "Клиент")

    def test_resource_contacts_validate_create_and_update_without_spoofing_creator(self):
        valid = {"name": "Ресурс", "phone": "+996555000120", "channels": ["telegram"]}
        for patch in ({"name": ""}, {"phone": ""}, {"channels": []}, {"channels": ["invalid"]}):
            self.assertEqual(self.client.post("/api/v1/contacts/", {**valid, **patch}, format="json").status_code, 400)
        response = self.client.post("/api/v1/contacts/", {**valid, "createdBy": str(self.staff.pk)}, format="json")
        self.assertEqual(response.status_code, 201, response.data)
        contact = m.Contact.objects.get(pk=response.data["id"])
        self.assertEqual(contact.created_by, self.owner)
        self.assertEqual(self.client.patch(f"/api/v1/contacts/{contact.pk}/", {
            "organization": "  Новый клиент  ", "channels": ["phone", "phone", "telegram"]
        }, format="json").status_code, 200)
        contact.refresh_from_db()
        self.assertEqual(contact.organization, "Новый клиент")
        self.assertEqual(contact.channels, ["phone", "telegram"])
        self.assertEqual(self.client.patch(f"/api/v1/contacts/{contact.pk}/", {"phone": "123"}, format="json").status_code, 400)
        self.assertEqual(self.client.post("/api/v1/contacts/", {**valid, "phone": " +996 555 000 120 "}, format="json").status_code, 400)
        other = self.client.post("/api/v1/contacts/", {**valid, "phone": "+996555000121"}, format="json")
        self.assertEqual(other.status_code, 201, other.data)
        self.assertEqual(self.client.patch(f"/api/v1/contacts/{contact.pk}/", {
            "phone": "+996 555 000 121"
        }, format="json").status_code, 400)
        contact.refresh_from_db()
        self.assertEqual(contact.phone, valid["phone"])
        self.login(self.staff)
        self.assertEqual(self.client.get(f"/api/v1/contacts/{contact.pk}/").status_code, 404)
        self.assertEqual(self.client.patch(f"/api/v1/contacts/{contact.pk}/", {"name": "Нет"}, format="json").status_code, 403)
        self.assertEqual(self.client.get(f"/api/v1/contacts/{self.foreign.pk}/").status_code, 404)

    def test_ai_activation_reports_actual_blockers_and_checks_roles(self):
        self.a.status = "active"
        self.a.save()
        m.Moderation.objects.create(company=self.a, status="approved")
        m.Questionnaire.objects.create(company=self.a, status="published", version=1, completeness=70)
        sub = m.Subscription.objects.create(company=self.a, paid=False,
            period_end=timezone.now() + timedelta(days=30), lines_total=1)
        admin = get_user_model().objects.create_user(username="ai-admin", email="ai-admin@example.com")
        m.Membership.objects.create(company=self.a, user=admin, role="admin")
        for actor in (self.owner, admin):
            self.login(actor)
            response = self.cmd("setAiMode", "on")
            self.assertEqual(response.status_code, 400, response.data)
            self.assertIn("billing_inactive", response.data["reasons"])
            self.assertIn("no_phone", response.data["reasons"])
            self.assertIn("оплатить", response.data["detail"])
            self.a.refresh_from_db()
            self.assertEqual(self.a.ai_mode, "off")
        sub.paid = True
        sub.save()
        self.assertEqual(self.cmd("setAiMode", "on").status_code, 400)
        m.PhoneNumber.objects.create(company=self.a, e164="+996555000111", trunk_id="test-trunk")
        self.login(self.staff)
        self.assertEqual(self.cmd("setAiMode", "on").status_code, 403)
        for actor in (self.owner, admin):
            self.login(actor)
            self.assertEqual(self.cmd("setAiMode", "on").data, "on")
            self.a.refresh_from_db()
            self.assertEqual(self.a.ai_mode, "on")
            self.assertEqual(self.cmd("setAiMode", "off").data, "off")

    def test_phone_and_loss_validation(self):
        self.assertEqual(self.cmd("createContact", {"phone": "123"}).status_code, 400)
        lead = self.cmd(
            "createLead", {"title": "Заявка", "type": "other", "phone": "+996555123456"}
        ).data
        self.assertEqual(
            self.cmd("updateLead", lead["id"], {"status": "lost"}).status_code, 400
        )
        self.assertEqual(
            self.cmd(
                "updateLead", lead["id"], {"status": "lost", "lostReason": "Дорого"}
            ).status_code,
            200,
        )

    def test_staff_cannot_assign_to_another_user(self):
        lead = m.Lead.objects.create(company=self.a, number=1, type="other", title="Запись", assignee=self.staff)
        self.login(self.staff)
        self.assertEqual(self.cmd("createLead", {"title": "Новая", "type": "other"}).status_code, 403)
        self.assertEqual(
            self.cmd(
                "updateLead", str(lead.pk), {"assigneeId": str(self.owner.pk)}
            ).status_code,
            403,
        )

    @override_settings(SECURE_SSL_REDIRECT=False)
    def test_lead_edit_policy_across_commands_resources_and_tenants(self):
        U = get_user_model()
        admin = U.objects.create_user(username="crm-admin@example.com", email="crm-admin@example.com")
        other_staff = U.objects.create_user(username="crm-staff-2@example.com", email="crm-staff-2@example.com")
        outsider = U.objects.create_user(username="crm-foreign@example.com", email="crm-foreign@example.com")
        m.Membership.objects.create(company=self.a, user=admin, role="admin")
        m.Membership.objects.create(company=self.a, user=other_staff, role="staff")
        m.Membership.objects.create(company=self.b, user=outsider, role="owner")
        mine = m.Lead.objects.create(company=self.a, number=1, type="other", title="Моя", assignee=self.staff)
        theirs = m.Lead.objects.create(company=self.a, number=2, type="other", title="Другая", assignee=other_staff)
        foreign = m.Lead.objects.create(company=self.b, number=1, type="other", title="Чужая", assignee=outsider)

        self.login(self.staff)
        self.assertEqual([x["id"] for x in self.read("listLeads").data], [str(mine.pk)])
        self.assertEqual(self.read("getLead", id=str(theirs.pk)).status_code, 404)
        for patch in ({"title": "Подмена"}, {"status": "won", "title": "Подмена"},
                      {"status": "won", "priority": "urgent"}, {"status": "won", "tags": ["vip"]},
                      {"status": "won", "payload": {"comment": "Подмена"}},
                      {"status": "won", "assigneeId": str(self.staff.pk)},
                      {"status": "won", "contactId": str(self.foreign.pk)},
                      {"status": "won", "companyId": str(self.b.pk)},
                      {"lostReason": "Иное"}):
            with self.subTest(patch=patch):
                self.assertEqual(self.cmd("updateLead", str(mine.pk), patch).status_code, 403)
                self.assertEqual(self.client.patch(f"/api/v1/leads/{mine.pk}/", patch, format="json").status_code, 403)
                mine.refresh_from_db()
                self.assertEqual((mine.title, mine.status, mine.priority, mine.tags), ("Моя", "new", "normal", []))
        self.assertEqual(self.cmd("updateLead", str(theirs.pk), {"status": "won"}).status_code, 404)
        self.assertEqual(self.client.patch(f"/api/v1/leads/{theirs.pk}/", {"status": "won"}, format="json").status_code, 404)
        self.assertEqual(self.cmd("bulkUpdateLeads", [str(mine.pk), str(theirs.pk)], {"status": "won"}).status_code, 404)
        mine.refresh_from_db()
        self.assertEqual(mine.status, "new")  # atomic: first record was rolled back
        self.assertEqual(self.cmd("bulkUpdateLeads", [str(mine.pk)], {"status": "won", "title": "No"}).status_code, 403)
        self.assertEqual(self.cmd("bulkUpdateLeads", [str(mine.pk)], {"status": "won"}).status_code, 200)
        mine.refresh_from_db()
        self.assertEqual(mine.status, "won")
        self.assertEqual(self.client.patch(f"/api/v1/leads/{mine.pk}/", {"status": "lost", "lostReason": "Не подошло"}, format="json").status_code, 200)
        mine.refresh_from_db()
        self.assertEqual((mine.status, mine.lost_reason), ("lost", "Не подошло"))
        self.assertEqual(self.cmd("updateLead", str(mine.pk), {"status": "lost"}).status_code, 400)
        self.assertEqual(self.client.post("/api/v1/leads/", {"title": "No", "type": "other"}, format="json").status_code, 403)
        self.assertEqual(self.client.delete(f"/api/v1/leads/{mine.pk}/").status_code, 403)
        self.assertEqual(self.cmd("createContact", {"name": "No", "phone": "+996555123450"}).status_code, 403)
        self.assertEqual(self.client.post("/api/v1/contacts/", {"name": "No", "phone": "+996555123450"}, format="json").status_code, 403)
        self.assertEqual(self.cmd("updateCompany", {"name": "No"}).status_code, 403)
        self.login(other_staff)
        self.assertEqual(self.cmd("updateLead", str(mine.pk), {"status": "waiting"}).status_code, 404)
        self.assertEqual(self.cmd("updateLead", str(theirs.pk), {"status": "waiting"}).status_code, 200)
        self.login(self.accountant)
        self.assertEqual(self.cmd("bulkUpdateLeads", [str(mine.pk)], {"status": "won"}).status_code, 403)
        self.assertEqual(self.client.patch(f"/api/v1/leads/{mine.pk}/", {"status": "won"}, format="json").status_code, 403)
        self.login(admin)
        self.assertEqual(self.cmd("updateLead", str(theirs.pk), {"title": "Исправлена"}).status_code, 200)
        self.assertEqual(self.cmd("bulkUpdateLeads", [str(mine.pk), str(theirs.pk)], {"priority": "urgent"}).status_code, 200)
        self.assertEqual(self.cmd("updateCompany", {"name": "Новая компания"}).status_code, 200)
        self.assertEqual(self.cmd("updateCompany", {"status": "active"}).status_code, 403)
        self.assertEqual(self.cmd("setOverage", "pay").status_code, 403)
        self.login(self.owner)
        self.assertEqual(self.cmd("updateLead", str(mine.pk), {"title": "От владельца"}).status_code, 200)
        self.assertEqual(self.cmd("bulkUpdateLeads", [str(mine.pk), str(foreign.pk)], {"status": "waiting"}).status_code, 404)
        mine.refresh_from_db()
        foreign.refresh_from_db()
        self.assertEqual((mine.status, foreign.status), ("lost", "new"))
        self.login(outsider)
        self.assertEqual(self.cmd("updateLead", str(mine.pk), {"status": "won"}).status_code, 404)

    def test_price_after_inspection_has_no_numeric_price(self):
        r = self.cmd(
            "upsertServices",
            [{"name": "Осмотр", "priceType": "after_inspection", "priceMin": 100}],
        )
        self.assertEqual(r.status_code, 400)
        r = self.cmd(
            "upsertServices", [{"name": "Осмотр", "priceType": "after_inspection"}]
        )
        self.assertEqual(r.status_code, 200, r.data)
        self.assertIsNone(r.data[0]["priceMin"])

    def test_kb_publication_snapshot_is_immutable_and_rollback_versions(self):
        q = self.complete_kb()
        r = self.cmd("publishQuestionnaire")
        self.assertEqual(r.status_code, 200, r.data)
        self.assertEqual(r.data, 1)
        before = m.Questionnaire.objects.get(pk=q.pk).snapshot
        self.assertEqual(
            self.cmd("setField", "company.name", "Новое имя").status_code, 200
        )
        self.assertEqual(m.Questionnaire.objects.get(pk=q.pk).snapshot, before)
        self.assertEqual(self.cmd("publishQuestionnaire").data, 2)
        self.assertEqual(self.cmd("rollbackQuestionnaire", 1).data, 3)
        state = self.read("getQuestionnaire").data
        self.assertEqual(state["draft"]["version"], 4)
        self.assertEqual(state["fields"]["company.name"], "Тест")

    def test_languages_save_reload_publish_and_assistant_context(self):
        import json
        from .assistant import _company_context

        q = self.complete_kb()
        q.fields["style.languages"] = "ru, ky"
        q.save(update_fields=["fields"])
        self.assertEqual(self.cmd("setField", "style.languages", ["ru", "ky", "en"]).status_code, 200)
        self.assertEqual(self.read("getQuestionnaire").data["fields"]["style.languages"], ["ru", "ky", "en"])
        self.assertEqual(self.cmd("publishQuestionnaire").status_code, 200)
        published = m.Questionnaire.objects.get(pk=q.pk)
        self.assertEqual(published.snapshot["fields"]["style.languages"], ["ru", "ky", "en"])
        self.assertEqual(json.loads(_company_context(published.snapshot, "Fallback"))["languages"], ["ru", "ky", "en"])
        self.assertEqual(self.read("getQuestionnaire").data["fields"]["style.languages"], ["ru", "ky", "en"])

        self.assertEqual(self.cmd("setField", "style.languages", "ru, ky").status_code, 200)
        self.assertEqual(self.cmd("publishQuestionnaire").status_code, 200)
        published = m.Questionnaire.objects.get(company=self.a, status="published")
        self.assertEqual(published.snapshot["fields"]["style.languages"], ["ru", "ky"])
        self.assertEqual(json.loads(_company_context({"fields": {"style.languages": "ru, ky"}}, "Fallback"))["languages"], ["ru", "ky"])

    def test_incomplete_kb_cannot_publish_and_admin_cannot_publish(self):
        self.assertEqual(self.cmd("publishQuestionnaire").status_code, 400)
        self.member.role = "admin"
        self.member.save()
        self.assertEqual(self.cmd("publishQuestionnaire").status_code, 403)

    def test_ai_disclosure_and_activation_gate(self):
        self.assertEqual(
            self.cmd(
                "updateAssistant", {"greeting": "Я живой администратор"}
            ).status_code,
            400,
        )
        self.assertEqual(self.cmd("setAiMode", "on").status_code, 400)
        self.assertEqual(self.cmd("setAiMode", "off").status_code, 200)

    def test_sales_script_is_saved_only_for_owner_company(self):
        script = "Уточни запрос и предложи оставить заявку."
        response = self.cmd("updateAssistant", {"salesScript": "  " + script + "  "})
        self.assertEqual(response.status_code, 200, response.content)
        self.assertEqual(m.Assistant.objects.get(company=self.a).settings["salesScript"], script)
        self.assertFalse(m.Assistant.objects.filter(company=self.b).exists())
        self.assertEqual(self.cmd("updateAssistant", {"salesScript": "x" * 2001}).status_code, 400)
        self.login(self.staff)
        self.assertEqual(self.cmd("updateAssistant", {"salesScript": "Чужой текст"}).status_code, 403)
        self.assertEqual(m.Assistant.objects.get(company=self.a).settings["salesScript"], script)
        self.login(self.owner)
        self.assertEqual(self.cmd("updateAssistant", {"salesScript": ""}).status_code, 200)
        self.assertEqual(m.Assistant.objects.get(company=self.a).settings["salesScript"], "")

    def test_appointments_reject_overlap_and_foreign_resource(self):
        service = m.Service.objects.create(company=self.a, name="Осмотр", price_type="after_inspection")
        start = (timezone.now() + timedelta(days=2)).replace(
            hour=10, minute=0, second=0, microsecond=0
        )
        data = dict(
            resourceId=str(self.resource.pk),
            startsAt=start.isoformat(),
            durationMin=60,
            serviceId=str(service.pk),
            contactName="Клиент",
            contactPhone="+996555123456",
        )
        r = self.cmd("createAppointment", data)
        self.assertEqual(r.status_code, 200, r.data)
        self.assertEqual(self.cmd("createAppointment", data).status_code, 400)
        self.assertEqual(
            self.cmd(
                "createAppointment", {**data, "resourceId": str(self.other_resource.pk)}
            ).status_code,
            404,
        )
        self.assertEqual(
            self.cmd("setAppointmentStatus", r.data["id"], "cancelled").status_code, 200
        )
        self.assertFalse(any(a["id"] == r.data["id"] for a in self.read("getCalendar").data["appointments"]))
        self.assertEqual(self.cmd("createAppointment", data).status_code, 200)

    def test_appointment_request_edit_confirm_roles_and_tenant(self):
        service = m.Service.objects.create(company=self.a, name="Осмотр", price_type="after_inspection")
        start = (timezone.now() + timedelta(days=3)).replace(hour=10, minute=0, second=0, microsecond=0)
        data = {"resourceId": str(self.resource.pk), "serviceId": str(service.pk),
                "contactName": "Айжан", "contactPhone": "+996555123456",
                "startsAt": start.isoformat(), "durationMin": 60}
        for missing in ["serviceId", "contactName", "contactPhone", "startsAt"]:
            response = self.cmd("createAppointment", {k: v for k, v in data.items() if k != missing})
            self.assertIn(response.status_code, [400, 404], response.data)
        self.assertFalse(m.Appointment.objects.exists())
        self.assertFalse(m.Contact.objects.filter(company=self.a, phone=data["contactPhone"]).exists())

        created = self.cmd("createAppointment", data)
        self.assertEqual(created.status_code, 200, created.data)
        appt_id = created.data["id"]
        self.assertEqual(created.data["status"], "held")
        self.assertEqual(self.read("getCalendar").data["appointments"][0]["status"], "held")
        self.assertEqual(self.cmd("setAppointmentStatus", appt_id, "done").status_code, 400)
        foreign_service = m.Service.objects.create(company=self.b, name="Чужая услуга", price_type="after_inspection")
        self.assertEqual(self.cmd("updateAppointment", appt_id, {"serviceId": str(foreign_service.pk)}).status_code, 404)
        self.assertEqual(self.cmd("updateAppointment", appt_id, {"contactName": " ", "note": "Нельзя сохранить"}).status_code, 400)
        self.assertEqual(m.Appointment.objects.get(pk=appt_id).note, "")

        self.login(self.staff)
        self.assertEqual(self.cmd("updateAppointment", appt_id, {"note": "Чужая правка"}).status_code, 403)
        self.assertEqual(self.read("getCalendar").data["appointments"], [])
        self.assertEqual(self.cmd("setAppointmentStatus", appt_id, "booked").status_code, 403)
        self.assertEqual(self.cmd("createAppointment", data).status_code, 403)
        self.login(self.accountant)
        self.assertEqual(self.cmd("updateAppointment", appt_id, {"note": "Чужая правка"}).status_code, 403)
        self.assertEqual(self.read("getCalendar").status_code, 403)

        admin = get_user_model().objects.create_user(username="admin482@example.com", email="admin482@example.com", password="Strong-pass-9238")
        m.Membership.objects.create(company=self.a, user=admin, role="admin")
        self.login(admin)
        edited = self.cmd("updateAppointment", appt_id, {**data, "contactName": "Айжан Т.", "startsAt": (start + timedelta(hours=1)).isoformat()})
        self.assertEqual(edited.status_code, 200, edited.data)
        self.assertEqual(edited.data["status"], "held")
        self.assertEqual(edited.data["contactName"], "Айжан Т.")
        self.assertEqual(self.cmd("setAppointmentStatus", appt_id, "booked").status_code, 200)
        self.assertEqual(self.cmd("updateAppointment", appt_id, {"note": "Перенос"}).data["status"], "booked")
        self.assertEqual(self.cmd("setAppointmentStatus", appt_id, "booked").status_code, 400)

        foreign_owner = get_user_model().objects.create_user(username="foreign482@example.com", email="foreign482@example.com", password="Strong-pass-9238")
        m.Membership.objects.create(company=self.b, user=foreign_owner, role="owner")
        self.login(foreign_owner)
        self.assertEqual(self.cmd("updateAppointment", appt_id, {"note": "Взлом"}).status_code, 404)
        self.assertEqual(self.cmd("setAppointmentStatus", appt_id, "cancelled").status_code, 404)
        self.assertEqual(self.cmd("createAppointment", data).status_code, 404)
        self.login(self.owner)
        self.assertEqual(self.read("getCalendar").data["appointments"][0]["status"], "booked")
        self.assertEqual(m.Appointment.objects.get(pk=appt_id).note, "Перенос")

    def test_legacy_waitlist_commands_cannot_write_unmanaged_records(self):
        data = {"scope": "Историческая очередь", "contactName": "Синтетика", "contactPhone": "+996555000010"}
        self.assertEqual(self.cmd("addToWaitlist", data).status_code, 404)
        self.assertEqual(self.cmd("offerToNext", data["scope"]).status_code, 404)
        self.assertFalse(m.Waitlist.objects.filter(company=self.a).exists())

    def test_takeover_cancels_drafts_and_blocks_ai_turn(self):
        self.complete_kb()
        self.cmd("publishQuestionnaire")
        conv = m.Conversation.objects.create(
            company=self.a, channel="widget", external_id="takeover-test"
        )
        m.Message.objects.create(
            company=self.a,
            conversation=conv,
            author="ai",
            direction="out",
            status="draft",
            body="Черновик",
        )
        self.assertEqual(self.cmd("takeChat", str(conv.pk)).status_code, 200)
        self.assertFalse(conv.messages.filter(status="draft").exists())
        response = self.client.post(
            "/api/v1/assistant/turns/",
            {"conversationId": str(conv.pk), "message": "test"},
            format="json",
        )
        self.assertEqual(response.status_code, 400)
        self.assertFalse(conv.messages.filter(author="ai").exists())

    def test_chat_outside_meta_window_and_unconfigured_channel(self):
        conv = m.Conversation.objects.create(
            company=self.a,
            channel="whatsapp",
            window_expires_at=timezone.now() - timedelta(hours=1),
        )
        self.assertEqual(
            self.cmd(
                "sendMessage", str(conv.pk), {"body": "Ответ", "template": "fake"}
            ).status_code,
            400,
        )
        conv.window_expires_at = timezone.now() + timedelta(hours=1)
        conv.save()
        self.assertEqual(
            self.cmd("sendMessage", str(conv.pk), {"body": "Ответ"}).status_code, 400
        )
        self.assertEqual(conv.messages.count(), 0)

    def test_widget_message_saved_and_takes_over(self):
        conv = m.Conversation.objects.create(company=self.a)
        r = self.cmd("sendMessage", str(conv.pk), {"body": "Здравствуйте"})
        self.assertEqual(r.status_code, 200, r.data)
        self.assertEqual(r.data["status"], "saved_local")
        conv.refresh_from_db()
        self.assertEqual(conv.state, "operator")

    def test_minute_billing_rounding_and_usage(self):
        now = timezone.now()
        m.Subscription.objects.create(
            company=self.a,
            period_start=now - timedelta(days=1),
            period_end=now + timedelta(days=20),
            minutes_total=100,
        )
        m.Call.objects.create(
            company=self.a, caller="+996555123456", billed_seconds=15, ended_at=now
        )
        m.Call.objects.create(
            company=self.a, caller="+996555123456", billed_seconds=30, ended_at=now
        )
        self.assertEqual(self.read("getUsage").data["minutesUsed"], 0.75)

    def test_owner_mfa_enrolment_and_replay_rejection(self):
        self.client.credentials()
        now = timezone.now()
        stable_at = now.replace(second=5 if now.second < 30 else 35, microsecond=0)
        # The real verifier rejects codes from a different 30-second window.
        # Keep only the test clock fixed; the actual verification and replay
        # protections run unchanged over an RFC 6238 code for this window.
        with patch("django.utils.timezone.now", return_value=stable_at):
            r = self.client.post(
                "/api/v1/auth/login/",
                {"email": self.owner.email, "password": "Strong-pass-9238"},
                format="json",
            )
            self.assertEqual(r.status_code, 200)
            self.assertTrue(r.data["mfaRequired"])
            self.assertNotIn("token", r.data)
            payload = {
                "challengeId": r.data["challengeId"],
                "otp": pyotp.TOTP(r.data["setupSecret"]).at(stable_at),
            }
            r = self.client.post("/api/v1/auth/mfa/verify/", payload, format="json")
            self.assertEqual(r.status_code, 200, r.data)
            self.assertIn("token", r.data)
            r = self.client.post("/api/v1/auth/mfa/verify/", payload, format="json")
            self.assertEqual(r.status_code, 400)

    def test_disabling_members_revokes_tenant_access(self):
        member = m.Membership.objects.get(user=self.staff, company=self.a)
        token = issue_session(self.staff, True)
        self.assertEqual(
            self.cmd("disableMember", str(member.pk), None).status_code, 200
        )
        self.client.credentials(HTTP_AUTHORIZATION="Bearer " + token)
        self.assertEqual(self.read("getCompany").status_code, 404)

    def test_erasure_keeps_unrelated_delivery_and_realtime_in_same_company(self):
        target = m.Contact.objects.create(company=self.a, phone="+996555000145")
        neighbor = m.Contact.objects.create(company=self.a, phone="+996555000146")
        first = m.Conversation.objects.create(company=self.a, contact=target, last_message="remove me")
        second = m.Conversation.objects.create(company=self.a, contact=neighbor, last_message="keep me")
        events = {str(event.payload["conversation"]["id"]): event.pk for event in
                  m.RealtimeEvent.objects.filter(company=self.a, payload__type="conversation.updated")}
        own = m.Outbox.objects.create(company=self.a, kind="waitlist_offer",
                                      payload={"phone": target.phone}, idempotency_key="erase-related")
        keep = m.Outbox.objects.create(company=self.a, kind="waitlist_offer", status="retry",
                                       payload={"phone": neighbor.phone}, idempotency_key="erase-unrelated")
        done = m.Outbox.objects.create(company=self.a, kind="waitlist_offer", status="sent",
                                       payload={"phone": target.phone}, idempotency_key="erase-done")
        self.assertEqual(self.cmd("eraseContact", str(target.pk)).status_code, 200)
        own.refresh_from_db(); keep.refresh_from_db(); done.refresh_from_db()
        self.assertEqual((keep.status, keep.payload), ("retry", {"phone": neighbor.phone}))
        self.assertEqual((own.status, own.payload), ("cancelled", {}))
        self.assertEqual((done.status, done.payload), ("sent", {}))
        self.assertTrue(m.RealtimeEvent.objects.filter(pk=events[str(second.pk)]).exists())
        self.assertFalse(m.RealtimeEvent.objects.filter(pk=events[str(first.pk)]).exists())

    def test_erasing_contact_without_phone_does_not_match_blank_waitlist_entries(self):
        contact = m.Contact.objects.create(company=self.a, phone="")
        wait = m.Waitlist.objects.create(company=self.a, scope="other", position=1,
                                         contact_phone="", contact_name="Other patient")
        self.assertEqual(self.cmd("eraseContact", str(contact.pk)).status_code, 200)
        wait.refresh_from_db()
        self.assertEqual((wait.status, wait.contact_name), ("waiting", "Other patient"))

    def test_owner_rest_contact_erasure_uses_the_same_audited_cleanup(self):
        contact = m.Contact.objects.create(company=self.a, name="Synthetic erasure")
        call = m.Call.objects.create(company=self.a, contact=contact, summary="synthetic note")
        response = self.client.delete(f"/api/v1/contacts/{contact.pk}/")
        self.assertEqual(response.status_code, 204)
        call.refresh_from_db()
        self.assertEqual(call.summary, "")
        self.assertTrue(m.Audit.objects.filter(company=self.a, action="contact.erase").exists())

    def test_erase_contact_removes_transcript_and_messages(self):
        contact = m.Contact.objects.create(
            company=self.a, phone="+996555123456", name="Client"
        )
        call = m.Call.objects.create(
            company=self.a,
            contact=contact,
            caller=contact.phone,
            turns=[{"text": "PII"}],
            summary="PII",
        )
        conv = m.Conversation.objects.create(
            company=self.a, contact=contact, last_message="PII"
        )
        m.Message.objects.create(
            company=self.a,
            conversation=conv,
            direction="in",
            author="client",
            body="PII",
        )
        self.assertEqual(self.cmd("eraseContact", str(contact.pk)).status_code, 200)
        call.refresh_from_db()
        self.assertEqual(call.turns, [])
        self.assertEqual(call.summary, "")
        self.assertEqual(m.Message.objects.count(), 0)

    def test_analytics_and_overview_real_counts(self):
        self.cmd(
            "createLead", {"title": "Запись", "type": "other", "phone": "+996555123456"}
        )
        r = self.read("getOverview")
        self.assertEqual(r.status_code, 200, r.data)
        self.assertEqual(r.data["leadStats"]["total"], 1)
        self.assertEqual(self.read("getAnalytics").data["funnel"][2]["value"], 1)


from unittest import skipUnless


@skipUnless(
    connection.vendor == "postgresql", "PostgreSQL RLS and database constraints"
)
class PostgreSQLGuardTests(TestCase):
    @classmethod
    def setUpClass(cls):
        super().setUpClass()
        with connection.cursor() as c:
            c.execute(
                "DO $$ BEGIN IF NOT EXISTS (SELECT FROM pg_roles WHERE rolname='allmanager_rls_test') THEN CREATE ROLE allmanager_rls_test NOLOGIN NOSUPERUSER NOBYPASSRLS; END IF; END $$"
            )
            c.execute("GRANT USAGE ON SCHEMA public TO allmanager_rls_test")
            c.execute(
                "GRANT SELECT, INSERT, UPDATE, DELETE ON ALL TABLES IN SCHEMA public TO allmanager_rls_test"
            )
            c.execute(
                "GRANT USAGE ON ALL SEQUENCES IN SCHEMA public TO allmanager_rls_test"
            )

    def test_rls_denies_reads_and_writes_without_matching_context(self):
        a = m.Company.objects.create(name="Tenant A")
        b = m.Company.objects.create(name="Tenant B")
        m.Contact.objects.create(company=a, phone="+996555000001")
        m.Contact.objects.create(company=b, phone="+996555000002")
        with connection.cursor() as c:
            c.execute("SET LOCAL ROLE allmanager_rls_test")
            c.execute("SELECT set_config('app.company_id','',true)")
            c.execute("SELECT count(*) FROM core_contact")
            self.assertEqual(c.fetchone()[0], 0)
            c.execute("SELECT count(*) FROM core_company")
            self.assertEqual(c.fetchone()[0], 0)
            c.execute("SELECT set_config('app.company_id',%s,true)", [str(a.pk)])
            c.execute("SELECT phone FROM core_contact")
            self.assertEqual(c.fetchall(), [("+996555000001",)])
            with self.assertRaises(Exception), transaction.atomic():
                c.execute("UPDATE core_contact SET company_id=%s", [str(b.pk)])
            c.execute("RESET ROLE")

    def test_published_kb_and_audit_are_immutable_in_database(self):
        company = m.Company.objects.create(name="A")
        q = m.Questionnaire.objects.create(
            company=company, version=1, status="published", fields={"name": "before"}
        )
        log = m.Audit.objects.create(
            company=company, actor_name="owner", action="test", entity="1"
        )
        with self.assertRaises(Exception), transaction.atomic():
            m.Questionnaire.objects.filter(pk=q.pk).update(fields={"name": "after"})
        with self.assertRaises(Exception), transaction.atomic():
            m.Audit.objects.filter(pk=log.pk).update(action="fake")
        with self.assertRaises(Exception), transaction.atomic():
            m.Audit.objects.filter(pk=log.pk).delete()

    def test_http_api_operates_with_non_bypass_role(self):
        company = m.Company.objects.create(name="Protected company")
        user = get_user_model().objects.create_user(username="runtime@example.com")
        m.Membership.objects.create(company=company, user=user, role="owner")
        client = APIClient()
        client.credentials(HTTP_AUTHORIZATION="Bearer " + issue_session(user, True))
        with connection.cursor() as cursor:
            cursor.execute("SET LOCAL ROLE allmanager_rls_test")
            try:
                response = client.get("/api/v1/read/getCompany/")
                self.assertEqual(response.status_code, 200, response.data)
                self.assertEqual(response.data["id"], str(company.pk))
            finally:
                cursor.execute("RESET ROLE")

    def test_db_exclusion_guards_direct_overlapping_inserts(self):
        company = m.Company.objects.create(name="A")
        resource = m.Resource.objects.create(company=company, name="Room")
        start = timezone.now()
        m.Appointment.objects.create(
            company=company,
            resource=resource,
            starts_at=start,
            ends_at=start + timedelta(hours=1),
        )
        with self.assertRaises(IntegrityError), transaction.atomic():
            m.Appointment.objects.create(
                company=company,
                resource=resource,
                starts_at=start + timedelta(minutes=30),
                ends_at=start + timedelta(hours=2),
            )


class ProviderAndInviteTests(TestCase):
    setUp = BusinessAPITests.setUp
    login = BusinessAPITests.login
    cmd = BusinessAPITests.cmd
    read = BusinessAPITests.read

    def test_legacy_invitation_links_are_manual_and_require_authenticated_acceptance(self):
        r = self.cmd("inviteMember", {"contact": "new.staff@example.com", "role": "staff"})
        self.assertEqual(r.status_code, 200, r.data)
        self.assertEqual(r.data["delivery"], "manual")
        token = r.data["inviteUrl"].split("/invite/")[1]
        anonymous = APIClient()
        self.assertEqual(anonymous.post("/api/v1/auth/accept-invite/", {"token": token}, format="json").status_code, 410)
        self.assertEqual(anonymous.post("/api/v1/org/invitations/accept/", {"token": token}, format="json").status_code, 401)


    def test_provider_event_signature_idempotency_and_fifteen_second_rounding(self):
        import json, hmac, hashlib, time
        from django.test import override_settings

        data = {
            "companyId": str(self.a.pk),
            "eventId": "evt-1",
            "kind": "call.ended",
            "externalId": "call-1",
            "caller": "+996555123456",
            "durationS": 16,
        }
        raw = json.dumps(data).encode()
        ts = str(int(time.time()))
        sig = hmac.new(
            b"local-test-secret", ts.encode() + b"." + raw, hashlib.sha256
        ).hexdigest()
        with override_settings(WEBHOOK_SECRET="local-test-secret"):
            self.assertEqual(
                self.client.post(
                    "/api/v1/provider-events/", raw, content_type="application/json"
                ).status_code,
                403,
            )
            for expected in [201, 200]:
                r = self.client.post(
                    "/api/v1/provider-events/",
                    raw,
                    content_type="application/json",
                    HTTP_X_WEBHOOK_TIMESTAMP=ts,
                    HTTP_X_WEBHOOK_SIGNATURE=sig,
                )
                self.assertEqual(r.status_code, expected, r.data)
        self.assertEqual(m.Call.objects.filter(company=self.a).count(), 1)
        self.assertEqual(m.Call.objects.get(company=self.a).billed_seconds, 30)

    def test_events_do_not_leak_other_assignees_or_tenants(self):
        self.cmd(
            "createLead",
            {"title": "Секрет собственника", "type": "other", "phone": "+996555123456"},
        )
        self.login(self.staff)
        r = self.client.get("/api/v1/events/?after=0")
        self.assertEqual(r.status_code, 200, r.data)
        self.assertNotIn("Секрет собственника", str(r.data))

    def test_staff_event_feed_agrees_with_calendar_scope(self):
        lead = m.Lead.objects.create(company=self.a, number=1, title="Assigned", assignee=self.staff)
        at = timezone.now() + timedelta(days=2)
        visible = m.Appointment.objects.create(company=self.a, resource=self.resource, lead=lead,
                                              starts_at=at, ends_at=at + timedelta(minutes=30))
        m.Appointment.objects.create(company=self.a, resource=self.resource,
                                     starts_at=at + timedelta(hours=1), ends_at=at + timedelta(hours=2))
        self.login(self.staff)
        events = self.client.get("/api/v1/events/", {"after": 0}).data["events"]
        self.assertEqual([e["appointment"]["id"] for e in events if e["type"] == "appointment.changed"],
                         [str(visible.pk)])
        # Authorization is re-evaluated even for older snapshots.
        lead.assignee = self.owner
        lead.save(update_fields=["assignee"])
        events = self.client.get("/api/v1/events/", {"after": 0}).data["events"]
        self.assertFalse(any(e["type"] in {"lead.created", "appointment.changed"} for e in events))

    def test_unconfigured_outbox_never_claims_delivery(self):
        from .tasks import deliver_outbox

        job = m.Outbox.objects.create(
            company=self.a,
            kind="waitlist_offer",
            idempotency_key="test-no-provider",
            payload={"phone": "+996555123456"},
        )
        deliver_outbox()
        job.refresh_from_db()
        self.assertEqual(job.status, "unconfigured")


class StabilizationRegressionTests(TestCase):
    setUp = BusinessAPITests.setUp
    login = BusinessAPITests.login
    cmd = BusinessAPITests.cmd
    read = BusinessAPITests.read
    complete_kb = BusinessAPITests.complete_kb

    def test_call_public_schema_contains_only_manual_write_fields(self):
        from .serializers import CALL_MANUAL, CALL_INTERNAL, serializer_for
        fields = serializer_for(m.Call)().fields
        self.assertTrue(CALL_INTERNAL.isdisjoint(fields))
        self.assertEqual({name for name, field in fields.items() if not field.read_only}, CALL_MANUAL)
        call = m.Call.objects.create(company=self.a, caller="+996555000184")
        view = self.client.get(f"/api/v1/calls/{call.pk}/")
        self.assertEqual(view.status_code, 200)
        self.assertNotIn("sessionTokenHash", view.data)

    def test_accountant_cannot_rewrite_platform_invoice(self):
        now = timezone.now()
        invoice = m.Invoice.objects.create(
            company=self.a, number="INV-1", period_start=now,
            period_end=now + timedelta(days=30), amount_minor=10000,
        )
        self.login(self.accountant)
        response = self.client.patch(
            f"/api/v1/invoices/{invoice.pk}/", {"amountMinor": 1}, format="json"
        )
        self.assertEqual(response.status_code, 403, response.data)
        invoice.refresh_from_db()
        self.assertEqual(invoice.amount_minor, 10000)

    def test_staff_cannot_reassign_call_through_resource_api(self):
        call = m.Call.objects.create(company=self.a, assignee=self.staff, caller="+996555000001")
        self.login(self.staff)
        for patch in [{"assigneeId": str(self.owner.pk)},
                      {"assignee_id": str(self.owner.pk)},
                      {"assignee": str(self.owner.pk)},
                      {"assigneeId": str(self.staff.pk), "assignee": str(self.owner.pk)}]:
            with self.subTest(patch=patch):
                response = self.client.patch(f"/api/v1/calls/{call.pk}/", patch, format="json")
                self.assertEqual(response.status_code, 403, response.data)
        hidden = m.Contact.objects.create(company=self.a, phone="+996555000099", name="Owner only")
        for key in ("contactId", "contact_id", "contact"):
            response = self.client.patch(f"/api/v1/calls/{call.pk}/", {key: str(hidden.pk)}, format="json")
            self.assertEqual(response.status_code, 404, response.data)
        call.refresh_from_db()
        self.assertEqual(call.assignee_id, self.staff.pk)

    def test_rollback_restores_snapshot_without_undoing_operational_changes(self):
        q = self.complete_kb()
        branch = m.Branch.objects.create(company=self.a, name="Original branch")
        service = m.Service.objects.get(company=self.a)
        staff = m.Staff.objects.create(company=self.a, name="Original staff", branch=branch, service_ids=[str(service.pk)])
        service.staff_ids = [str(staff.pk)]
        service.branch_ids = [str(branch.pk)]
        service.save()
        self.assertEqual(self.cmd("publishQuestionnaire").status_code, 200)
        q.refresh_from_db()
        snapshot = q.snapshot
        service_id, staff_id, branch_id = service.pk, staff.pk, branch.pk
        service.delete()
        staff.delete()
        branch.delete()
        extra = m.Service.objects.create(company=self.a, name="Unpublished", price_type="exact", price_min=500)
        r = self.cmd("rollbackQuestionnaire", 1)
        self.assertEqual(r.status_code, 200, r.data)
        self.assertFalse(m.Service.objects.filter(pk=service_id).exists())
        self.assertFalse(m.Staff.objects.filter(pk=staff_id).exists())
        self.assertFalse(m.Branch.objects.filter(pk=branch_id).exists())
        self.assertTrue(m.Service.objects.filter(pk=extra.pk).exists())
        live=m.Questionnaire.objects.get(company=self.a,status="published").snapshot
        self.assertEqual(live["services"][0]["staffIds"], [str(staff_id)])
        self.assertEqual(live["services"][0]["branchIds"], [str(branch_id)])
        self.assertEqual(live["staff"][0]["serviceIds"], [str(service_id)])
        self.assertNotIn(str(extra.pk), {row["id"] for row in live["services"]})
        q.refresh_from_db()
        self.assertEqual(q.snapshot, snapshot)

    def test_unknown_routes_and_bad_command_args_do_not_claim_success(self):
        self.assertEqual(self.cmd("doesNotExist").status_code, 400)
        self.assertEqual(self.read("doesNotExist").status_code, 404)
        self.assertEqual(self.cmd("createLead").status_code, 400)

    def test_sessions_all_devices_and_inactive_user(self):
        tokens = [issue_session(self.owner, True) for _ in range(2)]
        self.assertEqual(self.client.delete("/api/v1/auth/sessions/").status_code, 204)
        for token in tokens:
            self.client.credentials(HTTP_AUTHORIZATION="Bearer " + token)
            self.assertEqual(self.read("getCompany").status_code, 401)
        self.login(self.owner)
        self.owner.is_active = False
        self.owner.save()
        self.assertEqual(self.read("getCompany").status_code, 401)

    def test_provider_signature_binds_tenant_payload_and_timestamp(self):
        import hashlib, hmac, json, time
        from django.test import override_settings
        data = {"companyId": str(self.a.pk), "eventId": "signed-event", "kind": "chat.inbound", "channel": "widget", "externalId": "chat-1", "body": "Hello"}
        raw = json.dumps(data).encode()
        stamp = str(int(time.time()))
        def send(body, timestamp, signature):
            return APIClient().post("/api/v1/provider-events/", body, content_type="application/json", HTTP_X_WEBHOOK_TIMESTAMP=timestamp, HTTP_X_WEBHOOK_SIGNATURE=signature)
        def sign(timestamp, body):
            return hmac.new(b"test-only", timestamp.encode() + b"." + body, hashlib.sha256).hexdigest()
        with override_settings(WEBHOOK_SECRET=""):
            self.assertEqual(send(raw, stamp, sign(stamp, raw)).status_code, 503)
        with override_settings(WEBHOOK_SECRET="test-only"):
            stale = str(int(time.time()) - 301)
            self.assertEqual(send(raw, stale, sign(stale, raw)).status_code, 403)
            foreign = json.dumps({**data, "companyId": str(self.b.pk)}).encode()
            self.assertEqual(send(foreign, stamp, sign(stamp, raw)).status_code, 403)
            self.assertEqual(send(raw, stamp, sign(stamp, raw)).status_code, 201)
            self.assertTrue(send(raw, stamp, sign(stamp, raw)).data["duplicate"])
        self.assertEqual(m.Message.objects.filter(company=self.a).count(), 1)
        self.assertFalse(m.Message.objects.filter(company=self.b).exists())

    def test_move_appointment_preserves_timezone_instant_and_cancel_frees_slot(self):
        service = m.Service.objects.create(company=self.a, name="Осмотр", price_type="after_inspection")
        start = (timezone.now() + timedelta(days=2)).replace(hour=10, minute=0, second=0, microsecond=0)
        data = {"resourceId": str(self.resource.pk), "serviceId": str(service.pk), "startsAt": start.isoformat(), "durationMin": 60, "contactName": "Клиент", "contactPhone": "+996555000001"}
        r = self.cmd("createAppointment", data)
        self.assertEqual(r.status_code, 200, r.data)
        moved = (start + timedelta(hours=2)).astimezone(__import__('zoneinfo').ZoneInfo("Asia/Bishkek"))
        r = self.cmd("moveAppointment", r.data["id"], {"startsAt": moved.isoformat()})
        self.assertEqual(r.status_code, 200, r.data)
        appointment = m.Appointment.objects.get(pk=r.data["id"])
        self.assertEqual(appointment.starts_at, start + timedelta(hours=2))
        self.assertEqual(self.cmd("setAppointmentStatus", str(appointment.pk), "cancelled").status_code, 200)
        self.assertEqual(self.cmd("createAppointment", {**data, "startsAt": moved.isoformat()}).status_code, 200)

    @override_settings(DEBUG=False)
    def test_production_disables_simulation_without_creating_records(self):
        before = m.Conversation.objects.count()
        result = self.cmd("simulateClientMessage", {"channel": "widget", "body": "synthetic"})
        self.assertEqual(result.status_code, 403)
        self.assertEqual(m.Conversation.objects.count(), before)

    @override_settings(DEBUG=True)
    def test_inbound_chat_takeover_creates_real_lead(self):
        r = self.cmd("simulateClientMessage", {"channel": "widget", "body": "Хочу записаться"})
        self.assertEqual(r.status_code, 200, r.data)
        conversation_id = r.data["id"]
        self.assertEqual(self.cmd("takeChat", conversation_id).status_code, 200)
        r = self.cmd("createLeadFromChat", conversation_id, "Запись из чата")
        self.assertEqual(r.status_code, 200, r.data)
        self.assertTrue(m.Lead.objects.filter(pk=r.data["id"], source="chat", source_id=conversation_id).exists())
        self.assertEqual(m.Message.objects.get(conversation_id=conversation_id).body, "Хочу записаться")

    def test_malformed_command_objects_are_validation_errors(self):
        for name, args in [("createLead", [None]), ("createContact", [42]),
                           ("updateCompany", ["invalid"]), ("upsertFaq", [[None]]),
                           ("updateLead", ["id", []])]:
            with self.subTest(name=name):
                response = self.cmd(name, *args)
                self.assertEqual(response.status_code, 400, response.data)

    def test_foreign_leads_calls_and_contacts_are_hidden_and_immutable(self):
        lead = m.Lead.objects.create(company=self.b, number=1, type="other", title="Foreign secret")
        call = m.Call.objects.create(company=self.b, caller="+996555000002", summary="Foreign call")
        for resource, obj in [("leads", lead), ("calls", call), ("contacts", self.foreign)]:
            with self.subTest(resource=resource):
                self.assertEqual(self.client.get(f"/api/v1/{resource}/{obj.pk}/").status_code, 404)
                self.assertEqual(self.client.patch(f"/api/v1/{resource}/{obj.pk}/", {"name": "Changed", "title": "Changed", "summary": "Changed"}, format="json").status_code, 404)
                response = self.client.get(f"/api/v1/{resource}/")
                self.assertEqual(response.status_code, 200)
                self.assertFalse(any(str(row["id"]) == str(obj.pk) for row in response.data["results"]))
        self.assertEqual(self.cmd("updateLead", str(lead.pk), {"status": "won"}).status_code, 404)
        lead.refresh_from_db()
        self.assertEqual(lead.status, "new")

    def test_platform_admin_requires_superuser_and_totp_without_replay(self):
        from django.test import Client
        from .auth import cipher
        admin = get_user_model().objects.create_superuser(
            username="platform@example.com", email="platform@example.com", password="Strong-pass-9238"
        )
        secret = pyotp.random_base32()
        m.MFADevice.objects.create(user=admin, confirmed=True, encrypted_secret=cipher().encrypt(secret.encode()).decode())
        client = Client()
        client.force_login(admin)
        self.assertEqual(client.get("/admin/").status_code, 302)
        client.logout()
        # Use a single synthetic verification instant. Password hashing on a loaded runner
        # must not accidentally move an ordinary valid credential into another TOTP interval.
        from unittest.mock import patch
        instant = timezone.now().replace(second=10, microsecond=0)
        payload = {"username": admin.username, "password": "Strong-pass-9238", "otp": pyotp.TOTP(secret).at(instant)}
        with patch("core.identity.timezone.now", return_value=instant):
            response = client.post("/admin/login/?next=/admin/", payload)
            self.assertEqual(response.status_code, 302)
            self.assertEqual(client.get("/admin/").status_code, 200)
            client.logout()
            self.assertEqual(client.post("/admin/login/?next=/admin/", payload).status_code, 200)
        self.assertFalse(client.session.get("admin_mfa", False))
        client.force_login(self.staff)
        self.assertEqual(client.get("/admin/").status_code, 302)
