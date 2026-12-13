"""CRM regressions scoped to synthetic, authorised role fixtures."""
from datetime import timedelta

from django.contrib.auth import get_user_model
from django.core.files.uploadedfile import SimpleUploadedFile
from django.test import TestCase
from django.utils import timezone
from rest_framework.test import APIClient

from . import models as m
from .auth import issue_session
from .business_crm_models import CRMContactProfile, CRMContactNote, CRMStatusConfig
from .middleware import set_tenant
from .gateway6.event_models import GatewayEvent

P = "/api/v1/business/crm/"


class BusinessCRMTests(TestCase):
    def actor(self, label, company, role):
        user = get_user_model().objects.create_user(username=label, first_name=label)
        m.Membership.objects.create(company=company, user=user, role=role)
        client = APIClient()
        client.credentials(HTTP_AUTHORIZATION="Bearer "+issue_session(user, role=="owner"),
                           HTTP_X_COMPANY_ID=str(company.pk))
        return user, client

    def setUp(self):
        self.company = m.Company.objects.create(name="Synthetic CRM")
        self.other = m.Company.objects.create(name="Another synthetic company")
        self.owner, self.owner_api = self.actor("owner", self.company, "owner")
        self.staff, self.staff_api = self.actor("staff", self.company, "staff")
        self.admin, self.admin_api = self.actor("admin", self.company, "admin")
        self.colleague, self.colleague_api = self.actor("colleague", self.company, "staff")
        self.accountant, self.accountant_api = self.actor("accountant", self.company, "accountant")
        self.other_actor, self.other_api = self.actor("other", self.other, "owner")

    def post(self, client, path, data):
        return client.post(P+path, data, format="json")

    def patch(self, client, path, data):
        return client.patch(P+path, data, format="json")

    def contact(self, client, name, suffix=1):
        response = self.post(client, "contacts/", {"name": name, "email": "same@example.invalid",
            "phone": f"+996555340{suffix:03}", "source": "referral", "tags": ["trial"]})
        self.assertEqual(response.status_code, 201, response.data)
        return response.data

    def lead(self, client, title, contact):
        response = self.post(client, "leads/", {"title": title, "contactId": contact["id"], "priority": "urgent", "tags": ["trial"]})
        self.assertEqual(response.status_code, 201, response.data)
        return response.data

    def test_staff_contact_lead_assignment_kanban_history_and_analytics(self):
        contact = self.contact(self.staff_api, "Fixture Client")
        self.assertEqual(contact["assigneeId"], str(self.staff.pk))
        lead = self.lead(self.staff_api, "Request for synthetic booking", contact)
        self.assertEqual(lead["assigneeId"], str(self.staff.pk))
        path = f"leads/{lead['id']}/"
        for value in ["in_progress", "awaiting_reply", "scheduled", "completed", "closed"]:
            result = self.patch(self.staff_api, path, {"status": value, "assigneeId": str(self.staff.pk)})
            self.assertEqual(result.status_code, 200, result.data)
            self.assertEqual(result.data["status"], value)
        fresh = self.staff_api.get(P+path)
        self.assertEqual(fresh.data["status"], "closed")
        self.assertEqual(fresh.data["history"][0]["after"]["status"], "closed")
        self.assertEqual(self.staff_api.get(P+"leads/", {"status": "closed"}).data["count"], 1)
        insight = self.admin_api.get("/api/v1/read/getAnalytics/")
        self.assertEqual(next(x["value"] for x in insight.data["funnel"] if x["key"] == "won"), 1)
        self.assertEqual(self.staff_api.get(P+"contacts/", {"tag": "trial", "source": "referral", "search": "340001"}).data["count"], 1)
        self.assertEqual(self.accountant_api.get(P+"contacts/").status_code, 403)
        self.assertEqual(self.other_api.get(P+"contacts/").data["count"], 0)
        self.assertEqual(self.colleague_api.get(P+"leads/").data["count"], 0)

    def test_legacy_comment_and_owner_delete_have_distinct_safe_audit_entries(self):
        created = self.owner_api.post("/api/v1/leads/", {"title": "Synthetic private title", "type": "other"}, format="json")
        self.assertEqual(created.status_code, 201, created.data)
        uid = created.data["id"]
        note = "Synthetic private note"
        response = self.owner_api.post("/api/v1/commands/commentLead/", {"args": [uid, note]}, format="json")
        self.assertEqual(response.status_code, 200)
        event = m.LeadEvent.objects.get(company=self.company, lead_id=uid, action="comment")
        self.assertEqual(event.comment, note)
        self.assertEqual(self.owner_api.delete(f"/api/v1/leads/{uid}/").status_code, 204)
        records = list(m.Audit.objects.filter(company=self.company, entity=uid).order_by("created_at"))
        self.assertEqual([item.action for item in records], ["lead.create", "lead.comment", "lead.delete"])
        self.assertEqual(records[1].after, {"eventId": str(event.pk)})
        self.assertEqual(records[0].after["status"], records[2].before["status"])
        self.assertTrue(all(item.actor_name == f"user:{self.owner.pk}" and item.ip for item in records))
        self.assertNotIn("Synthetic private", str([(item.before, item.after) for item in records]))

    def test_legacy_update_reports_only_real_changes_without_copying_customer_content(self):
        contact = self.contact(self.owner_api, "Synthetic private contact")
        created = self.owner_api.post("/api/v1/leads/", {
            "contactId": contact["id"], "title": "Synthetic private request", "type": "other",
            "payload": {"comment": "Synthetic private payload"},
        }, format="json")
        self.assertEqual(created.status_code, 201, created.data)
        uid = created.data["id"]
        values = {"status": "lost", "lostReason": "Synthetic private reason", "priority": "urgent"}
        for _ in range(2):
            response = self.owner_api.patch(f"/api/v1/leads/{uid}/", values, format="json")
            self.assertEqual(response.status_code, 200, response.data)
        audit = m.Audit.objects.filter(company=self.company, action="lead.update", entity=uid)
        self.assertEqual(audit.count(), 1)
        change = audit.get()
        self.assertEqual((change.before["status"], change.after["status"]), ("new", "lost"))
        self.assertEqual((change.before["priority"], change.after["priority"]), ("normal", "urgent"))
        self.assertIn("lostReason", change.after["fields"])
        event = m.LeadEvent.objects.get(company=self.company, lead_id=uid, action="status")
        self.assertEqual((event.before, event.after), (change.before, change.after))
        self.assertNotIn("Synthetic private", str([change.before, change.after]))
        self.assertNotIn(contact["phone"], str([change.before, change.after]))
        self.assertEqual(GatewayEvent.objects.filter(company=self.company, object_id=uid, kind="lead.updated").count(), 1)

    def test_typed_edits_deduplicate_equal_values_but_not_distinct_workflow_stages(self):
        lead = self.lead(self.owner_api, "Initial", self.contact(self.owner_api, "Synthetic contact"))
        uid = lead["id"]
        changes = m.Audit.objects.filter(company=self.company, action="lead.crm_update", entity=uid)
        baseline = changes.count()
        for value in ("in_progress", "in_progress", "scheduled", "scheduled"):
            result = self.patch(self.owner_api, f"leads/{uid}/", {"status": value, "title": "Synthetic private title"})
            self.assertEqual(result.status_code, 200, result.data)
            self.assertEqual(result.data["status"], value)
        rows = list(changes.order_by("created_at"))[baseline:]
        self.assertEqual([row.after["status"] for row in rows], ["in_progress", "scheduled"])
        self.assertEqual(rows[0].after["fields"], ["status", "title"])
        self.assertEqual(rows[1].after["fields"], ["status"])
        self.assertNotIn("Synthetic private", str([(row.before, row.after) for row in rows]))

    def test_admin_assigns_staff_scope_and_role_revokes_access(self):
        contact = self.contact(self.admin_api, "Assigned contact")
        lead = self.lead(self.admin_api, "Assigned request", contact)
        path = f"leads/{lead['id']}/"
        self.assertEqual(self.colleague_api.get(P+path).status_code, 404)
        self.assertEqual(self.patch(self.admin_api, path, {"assigneeId": str(self.colleague.pk)}).status_code, 200)
        self.assertEqual(self.colleague_api.get(P+path).status_code, 200)
        self.assertFalse(self.colleague_api.get(P+f"contacts/{contact['id']}/").data["canEdit"])
        self.assertEqual(self.patch(self.colleague_api, path, {"status": "waiting"}).status_code, 400)
        self.assertEqual(self.patch(self.colleague_api, path, {"assigneeId": str(self.staff.pk)}).status_code, 403)
        self.assertEqual(self.patch(self.colleague_api, path, {"title": "Not permitted"}).status_code, 403)
        self.assertEqual(self.patch(self.admin_api, path, {"assigneeId": str(self.staff.pk), "status": "cancelled"}).status_code, 200)
        self.assertEqual(self.colleague_api.get(P+path).status_code, 404)

    def test_real_contact_history_and_private_attachment(self):
        contact = self.contact(self.staff_api, "Patient fixture")
        lead = self.lead(self.staff_api, "Private request", contact)
        set_tenant(self.company.pk)
        call = m.Call.objects.create(company=self.company, contact_id=contact["id"], assignee=self.staff)
        conv = m.Conversation.objects.create(company=self.company, contact_id=contact["id"], assignee=self.staff)
        msg = m.Message.objects.create(company=self.company, conversation=conv, direction="in", author="client", body="Hello fixture")
        r = m.Resource.objects.create(company=self.company, name="Desk")
        start = timezone.now()+timedelta(days=10)
        appointment = m.Appointment.objects.create(company=self.company, contact_id=contact["id"], resource=r,
            lead_id=lead["id"], starts_at=start, ends_at=start+timedelta(minutes=30))
        self.assertEqual(self.post(self.staff_api, f"contacts/{contact['id']}/comments/", {"text":"Contact note"}).status_code, 201)
        history = self.staff_api.get(P+f"contacts/{contact['id']}/").data
        self.assertIn(str(call.pk), {x["id"] for x in history["history"]})
        self.assertIn(str(msg.pk), {x["id"] for x in history["history"]})
        self.assertIn(str(appointment.pk), {x["id"] for x in history["history"]})
        self.assertEqual(history["notes"][0]["text"], "Contact note")
        history_url = P+f"contacts/{contact['id']}/history/"
        every = self.staff_api.get(history_url, {"kind":"messages","limit":1})
        self.assertEqual(every.data["count"], 1)
        self.assertEqual(every.data["results"][0]["label"], "Hello fixture")
        self.assertEqual(self.other_api.get(history_url, {"kind":"messages"}).status_code,404)
        self.assertEqual(self.post(self.staff_api, f"leads/{lead['id']}/comments/", {"text":"Lead note"}).status_code, 201)
        upload = self.staff_api.post(P+f"leads/{lead['id']}/files/", {"file":SimpleUploadedFile("record.txt", b"Fixture text", content_type="text/plain")}, format="multipart")
        self.assertEqual(upload.status_code, 201, upload.data)
        file_url = P+f"leads/{lead['id']}/files/{upload.data['id']}/"
        response = self.staff_api.get(file_url)
        self.assertEqual(response.content, b"Fixture text")
        self.assertIn("attachment", response["Content-Disposition"])
        self.assertEqual(response["Cache-Control"], "private, no-store")
        self.assertEqual(self.colleague_api.get(file_url).status_code, 404)
        self.assertEqual(self.other_api.get(file_url).status_code, 404)

    def test_merge_preview_preserves_notes_and_linked_records_and_requires_owner(self):
        a = self.contact(self.admin_api, "Primary patient")
        b = self.contact(self.admin_api, "Duplicate patient", 2)
        lead = self.lead(self.admin_api, "Existing request", b)
        self.assertEqual(self.post(self.admin_api, f"contacts/{b['id']}/comments/", {"text":"Preserved note"}).status_code, 201)
        set_tenant(self.company.pk)
        call = m.Call.objects.create(company=self.company, contact_id=b["id"])
        conv = m.Conversation.objects.create(company=self.company, contact_id=b["id"])
        resource = m.Resource.objects.create(company=self.company, name="Fixture desk")
        start = timezone.now()+timedelta(days=4)
        apt = m.Appointment.objects.create(company=self.company, resource=resource, contact_id=b["id"],
            starts_at=start, ends_at=start+timedelta(minutes=30))
        args = {"primaryId":a["id"], "duplicateId":b["id"]}
        self.assertEqual(self.post(self.admin_api, "contacts/merge-preview/", args).status_code, 403)
        discovered = self.owner_api.get(P+"contacts/duplicates/", {"search": "same@example.invalid"})
        self.assertEqual(discovered.data["count"], 2)
        preview = self.post(self.owner_api, "contacts/merge-preview/", args)
        self.assertEqual(preview.status_code, 200, preview.data)
        self.assertEqual(preview.data["moves"], {"leads":1,"calls":1,"conversations":1,"appointments":1,"notes":1})
        self.assertEqual(self.post(self.owner_api, "contacts/merge/", {"confirmation":preview.data["confirmation"]}).status_code, 200)
        self.assertEqual(self.owner_api.get(P+f"contacts/{b['id']}/").status_code, 404)
        set_tenant(self.company.pk)
        self.assertEqual(str(m.Lead.objects.get(pk=lead["id"]).contact_id), a["id"])
        self.assertEqual(str(m.Call.objects.get(pk=call.pk).contact_id), a["id"])
        self.assertEqual(str(m.Conversation.objects.get(pk=conv.pk).contact_id), a["id"])
        self.assertEqual(str(m.Appointment.objects.get(pk=apt.pk).contact_id), a["id"])
        self.assertEqual(str(CRMContactNote.objects.get(text="Preserved note").contact_id), a["id"])
        alias = CRMContactProfile.objects.get(contact_id=b["id"])
        self.assertEqual(str(alias.merged_into_id), a["id"])
        self.assertIsNotNone(alias.archived_at)

    def test_confirmed_gateway_phone_links_channels_to_canonical_contact(self):
        import hashlib, hmac, json, time
        from django.test import override_settings
        reserved_gateway_secret = "synthetic-gateway-adapter"
        a = self.contact(self.admin_api, "Primary linked person")
        b = self.contact(self.admin_api, "Absorbed linked person", 2)
        preview = self.post(self.owner_api,"contacts/merge-preview/",{"primaryId":a["id"],"duplicateId":b["id"]})
        self.assertEqual(self.post(self.owner_api,"contacts/merge/",{"confirmation":preview.data["confirmation"]}).status_code,200)
        def synthetic_channel(name, verified):
            data = {"companyId":str(self.company.pk),"kind":"chat.inbound","channel":name,
                    "eventId":"fixture-"+name+str(verified),"externalId":"fixture-"+name+str(verified),
                    "body":"Fixture message"}
            if verified:
                data["verifiedPhone"]=b["phone"]
            wire=json.dumps(data).encode(); stamp=str(int(time.time()))
            sig=hmac.new(reserved_gateway_secret.encode(),stamp.encode()+b"."+wire,hashlib.sha256).hexdigest()
            return APIClient().post("/api/v1/provider-events/",wire,content_type="application/json",
                                    HTTP_X_WEBHOOK_TIMESTAMP=stamp,HTTP_X_WEBHOOK_SIGNATURE=sig)
        with override_settings(WEBHOOK_SECRET=reserved_gateway_secret):
            widget = synthetic_channel("widget",True)
            telegram = synthetic_channel("telegram",True)
            unverified = synthetic_channel("telegram",False)
        self.assertEqual([widget.status_code,telegram.status_code,unverified.status_code],[201,201,201])
        set_tenant(self.company.pk)
        for item in (widget,telegram):
            self.assertEqual(str(m.Conversation.objects.get(pk=item.data["conversationId"]).contact_id),a["id"])
        self.assertIsNone(m.Conversation.objects.get(pk=unverified.data["conversationId"]).contact_id)
        card=self.owner_api.get(P+f"contacts/{a['id']}/")
        self.assertEqual(set(card.data["channels"]),{"widget","telegram"})
        self.assertEqual(len([x for x in card.data["history"] if x["kind"]=="messages"]),2)

    def test_import_preview_and_export_are_bounded_and_audited(self):
        data = {"csv": "name,phone,email,source,tags\nDemo,+996555340050,a@example.invalid,import,trial\nOnly Email,,b@example.invalid,import,\n"}
        preview = self.post(self.admin_api,"contacts/import-preview/",data)
        self.assertEqual(preview.status_code,200,preview.data)
        self.assertEqual(preview.data["valid"],2)
        data["confirmation"]=preview.data["confirmation"]
        self.assertEqual(self.post(self.admin_api,"contacts/import/",data).status_code,201)
        self.assertEqual(self.post(self.admin_api,"contacts/import/",data).status_code,409)
        self.assertEqual(self.admin_api.get(P+"contacts/export/").status_code,403)
        result=self.owner_api.get(P+"contacts/export/",{"source":"import"})
        self.assertEqual(result.status_code,200,result.data)
        self.assertIn("Only Email",result.data["csv"])
        self.assertIn("'+996555340050",result.data["csv"])
        self.assertNotIn("Only Email",self.other_api.get(P+"contacts/export/").data["csv"])

    def test_lead_with_inline_contact_and_due_date_can_be_edited_and_exported(self):
        response=self.post(self.admin_api,"leads/",{"title":"Initial", "newContact":{"name":"New client","email":"new@example.invalid"},
            "type":"other", "priority":"normal","tags":["old"]})
        self.assertEqual(response.status_code,201,response.data)
        lead=response.data
        self.assertIsNotNone(lead["contactId"])
        due=timezone.now()+timedelta(days=1)
        updated=self.patch(self.admin_api,f"leads/{lead['id']}/",{"title":"Renamed","priority":"urgent","tags":["current"],"dueAt":due.isoformat()})
        self.assertEqual(updated.status_code,200,updated.data)
        self.assertEqual(updated.data["tags"],["current"])
        self.assertEqual(updated.data["dueAt"],due)
        self.assertEqual(self.owner_api.get(P+"leads/",{"search":"Renamed","priority":"urgent"}).data["count"],1)
        self.assertEqual(self.admin_api.get(P+"leads/export/").status_code,403)
        self.assertIn("Renamed",self.owner_api.get(P+"leads/export/",{"priority":"urgent"}).data["csv"])

    def test_archive_and_tenant_specific_status_label(self):
        contact=self.contact(self.admin_api,"Inactive synthetic contact")
        path=P+f"contacts/{contact['id']}/"
        self.assertEqual(self.admin_api.delete(path).status_code,403)
        self.assertEqual(self.owner_api.delete(path).status_code,204)
        self.assertEqual(self.owner_api.get(path).status_code,404)
        self.assertEqual(self.owner_api.get(P+"contacts/",{"archived":"1"}).data["count"],1)
        self.assertEqual(self.admin_api.get(P+"contacts/",{"archived":"1"}).status_code,403)
        self.assertEqual(self.post(self.owner_api,f"contacts/{contact['id']}/restore/",{}).status_code,200)
        self.assertEqual(self.owner_api.get(path).status_code,200)
        set_tenant(self.company.pk)
        self.assertTrue(m.Contact.objects.filter(pk=contact["id"]).exists())
        self.assertEqual(self.patch(self.owner_api,"statuses/",{"labels":{"scheduled":"В расписании"}}).status_code,200)
        self.assertEqual(self.staff_api.get(P+"statuses/").data["labels"]["scheduled"],"В расписании")
        self.assertEqual(self.other_api.get(P+"statuses/").data["labels"]["scheduled"],"Запланирована")

    def test_owner_configures_tenant_workflow_and_all_manual_status_paths_enforce_it(self):
        set_tenant(self.company.pk)
        cfg = CRMStatusConfig.objects.create(company=self.company, labels={"new":"Входящая"})
        default = self.staff_api.get(P+"statuses/").data
        self.assertEqual(default["labels"]["new"],"Входящая")
        self.assertIn("closed",default["transitions"]["new"])
        edges = {
            "new":["in_progress"],
            "in_progress":["awaiting_reply","scheduled","cancelled"],
            "awaiting_reply":["in_progress","cancelled"],
            "scheduled":["completed"],
            "completed":["closed"],
            "cancelled":[],
            "closed":[],
        }
        self.assertEqual(self.patch(self.admin_api,"statuses/",{"transitions":edges}).status_code,403)
        bad = {**edges, "scheduled":[]}
        self.assertEqual(self.patch(self.owner_api,"statuses/",{"transitions":bad}).status_code,400)
        saved = self.patch(self.owner_api,"statuses/",{"transitions":edges})
        self.assertEqual(saved.status_code,200,saved.data)
        self.assertEqual(saved.data["labels"]["new"],"Входящая")
        self.assertEqual(saved.data["transitions"],edges)
        set_tenant(self.company.pk)
        cfg.refresh_from_db()
        self.assertEqual(cfg.labels["version"],1)
        audit = m.Audit.objects.get(company=self.company, action="lead.status_config")
        self.assertIn("closed",audit.before["transitions"]["new"])
        self.assertEqual(audit.after["transitions"]["new"],["in_progress"])
        self.assertIn("closed",self.other_api.get(P+"statuses/").data["transitions"]["new"])

        contact = self.contact(self.staff_api,"Workflow fixture")
        lead = self.lead(self.staff_api,"Workflow transition",contact)
        path = f"leads/{lead['id']}/"
        self.assertEqual(self.patch(self.staff_api,path,{"status":"closed"}).status_code,409)
        self.assertEqual(self.staff_api.post("/api/v1/commands/updateLead/",
            {"args":[lead["id"],{"status":"won"}]},format="json").status_code,409)
        self.assertEqual(self.staff_api.get(P+path).data["status"],"new")
        ok = self.staff_api.post("/api/v1/commands/updateLead/",
            {"args":[lead["id"],{"status":"in_progress"}]},format="json")
        self.assertEqual(ok.status_code,200,ok.data)
        self.assertEqual(self.patch(self.staff_api,path,{"status":"scheduled"}).status_code,200)
        self.assertEqual(self.patch(self.staff_api,path,{"status":"completed"}).status_code,200)
        self.assertEqual(self.staff_api.post("/api/v1/commands/updateLead/",
            {"args":[lead["id"],{"status":"won"}]},format="json").status_code,200)
        self.assertEqual(self.staff_api.get(P+path).data["status"],"closed")
        change = m.Audit.objects.filter(company=self.company, action="lead.update", entity=lead["id"]).latest("created_at")
        self.assertEqual((change.before["workflowStage"], change.after["workflowStage"]), ("completed", "closed"))
        self.assertEqual(self.patch(self.staff_api,path,{"status":"new"}).status_code,409)
        self.assertEqual(self.patch(self.owner_api,"statuses/",{"labels":{"scheduled":"В календаре"}}).data["transitions"],edges)

    def test_workflow_rejects_reachable_nonterminal_dead_end(self):
        from rest_framework.exceptions import ValidationError
        from .business_crm import all_transitions, validate_transitions

        with self.assertRaisesMessage(ValidationError, "Из каждого статуса должен существовать путь"):
            graph=all_transitions()
            graph["awaiting_reply"]=[]
            validate_transitions(graph)
