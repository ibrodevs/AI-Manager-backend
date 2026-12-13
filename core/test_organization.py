from datetime import timedelta
from io import BytesIO
from unittest.mock import patch

from django.contrib.auth import get_user_model
from django.core.files.uploadedfile import SimpleUploadedFile
from django.test import TestCase
from django.utils import timezone
from PIL import Image
from rest_framework.test import APIClient

from . import models as m
from .auth import cipher, issue_session
from .middleware import set_tenant
import pyotp

BASE = "/api/v1/org/"


class OrganizationTests(TestCase):
    def person(self, label, *, verified=True, mfa=False):
        address = f"{label}@fixture.invalid"
        user = get_user_model().objects.create_user(
            username=address, email=address, first_name=label, password="Organic-fixture-45!"
        )
        if verified:
            from .identity_models import AccountProfile, VerifiedContact
            AccountProfile.objects.get_or_create(user=user, defaults={
                "terms_version": "stage2-v1", "terms_accepted_at": timezone.now(),
            })
            VerifiedContact.objects.get_or_create(user=user, channel="email", value=user.email)
        if mfa:
            m.MFADevice.objects.create(user=user, confirmed=True,
                encrypted_secret=cipher().encrypt(pyotp.random_base32().encode()).decode())
        return user

    def client_for(self, user, company=None, *, mfa=False, old=False):
        token = issue_session(user, mfa)
        if mfa:
            from .auth import digest
            m.AccessSession.objects.filter(token_hash=digest(token)).update(
                mfa_verified_at=timezone.now() - timedelta(minutes=20 if old else 0),
            )
        headers = {"HTTP_AUTHORIZATION": "Bearer " + token}
        if company:
            headers["HTTP_X_COMPANY_ID"] = str(company.pk if hasattr(company, "pk") else company)
        client = APIClient()
        client.credentials(**headers)
        return client

    def setUp(self):
        self.owner = self.person("owner", mfa=True)
        self.member = self.person("member", mfa=True)
        self.other = self.person("other", mfa=True)
        self.alpha = m.Company.objects.create(name="Alpha")
        self.beta = m.Company.objects.create(name="Beta")
        self.alpha_member = m.Membership.objects.create(company=self.alpha, user=self.member, role="staff")
        m.Membership.objects.create(company=self.alpha, user=self.owner, role="owner")
        m.Membership.objects.create(company=self.beta, user=self.other, role="owner")
        self.owner_api = self.client_for(self.owner, self.alpha, mfa=True)
        self.staff_api = self.client_for(self.member, self.alpha, mfa=True)

    def test_owner_with_recent_totp_creates_company_and_branch_and_reloads(self):
        client = self.client_for(self.owner, mfa=True)
        result = client.post(BASE + "companies/", {
            "name": "Synthetic office", "sphere": "clinic", "timezone": "Asia/Bishkek",
            "country": "kg", "contactPhone": "+996555100100",
            "hours": {"mon": [{"start": "10:00", "end": "17:00"}]},
        }, format="json")
        self.assertEqual(result.status_code, 201, result.data)
        created = result.data["id"]
        self.assertEqual(result.data["country"], "KG")
        self.assertEqual(result.data["role"], "owner")
        self.assertEqual(result.data["organization"]["name"], "Synthetic office")
        tenant = self.client_for(self.owner, created, mfa=True)
        result = tenant.post(BASE + "branches/", {"name": "New branch", "address": "Synthetic road"}, format="json")
        self.assertEqual(result.status_code, 201, result.data)
        fresh = self.client_for(self.owner, created, mfa=True)
        self.assertEqual(fresh.get(BASE + "branches/" + result.data["id"] + "/").data["address"], "Synthetic road")
        self.assertEqual(fresh.get(BASE + "company/").data["contactPhone"], "+996555100100")
        self.assertEqual(client.get(BASE + "companies/", {"search": "Synthetic"}).data["count"], 1)

    def test_no_company_without_verified_contact_and_fresh_totp(self):
        no_mfa = self.person("no-mfa")
        token = self.client_for(no_mfa)
        self.assertEqual(token.post(BASE + "companies/", {"name": "No MFA"}, format="json").status_code, 403)
        stale = self.client_for(self.owner, self.alpha, mfa=True, old=True)
        self.assertEqual(stale.post(BASE + "companies/", {"name": "Stale"}, format="json").status_code, 403)
        provisional = self.person("unconfirmed", verified=False, mfa=True)
        signed_in = self.client_for(provisional, mfa=True)
        self.assertEqual(signed_in.post(BASE + "companies/", {"name": "Unconfirmed"}, format="json").status_code, 403)

    def test_company_archive_retains_data_and_restore_reenables_scope(self):
        branch = m.Branch.objects.create(company=self.alpha, name="Preserved")
        self.assertEqual(self.owner_api.post(BASE + "company/archive/").status_code, 200)
        self.assertEqual(self.staff_api.get(BASE + "company/").status_code, 404)
        self.assertEqual(self.owner_api.get("/api/v1/read/getCompany/").status_code, 404)
        request = self.owner_api.post(BASE + "company/deletion-request/")
        self.assertEqual(request.status_code, 202, request.data)
        self.assertEqual(request.data["status"], "pending_retention_review")
        restored = self.owner_api.post(BASE + "company/restore/")
        self.assertIsNone(restored.data["deletionRequestedAt"])
        self.assertEqual(self.owner_api.get(BASE + f"branches/{branch.pk}/").status_code, 200)

    def test_branch_scope_archive_and_owner_only_member_changes(self):
        branch = m.Branch.objects.create(company=self.alpha, name="Alpha branch")
        m.Branch.objects.create(company=self.beta, name="Beta branch")
        response = self.owner_api.patch(BASE + f"branches/{branch.pk}/", {
            "memberIds": [str(self.alpha_member.pk)],
            "hours": {"mon": [{"start": "08:00", "end": "12:00"}]},
        }, format="json")
        self.assertEqual(response.status_code, 200, response.data)
        self.assertEqual(self.staff_api.get(BASE + "branches/").data["count"], 1)
        self.assertEqual(self.staff_api.get(BASE + "members/").status_code, 403)
        updated = self.owner_api.patch(BASE + f"members/{self.alpha_member.pk}/", {"displayName": "Тестовая должность"}, format="json")
        self.assertEqual(updated.data["name"], "Тестовая должность")
        self.member.refresh_from_db()
        self.assertEqual(self.member.first_name, "member")
        self.assertEqual(self.staff_api.patch(BASE + f"members/{self.alpha_member.pk}/", {"role": "admin"}, format="json").status_code, 403)
        other_client = self.client_for(self.other, self.beta, mfa=True)
        self.assertEqual(other_client.get(BASE + "branches/", {"search": "Alpha"}).data["count"], 0)
        self.assertEqual(self.owner_api.delete(BASE + f"branches/{branch.pk}/").status_code, 204)
        self.assertEqual(self.staff_api.get(BASE + "branches/").data["count"], 0)
        self.assertEqual(self.owner_api.get(BASE + "branches/", {"includeArchived": "1"}).data["count"], 1)
        self.assertEqual(self.owner_api.post(BASE + f"branches/{branch.pk}/restore/").status_code, 200)
        self.assertEqual(self.staff_api.get(BASE + "branches/").data["count"], 1)

    def test_branch_service_and_phone_are_linked_and_analytics_are_scoped(self):
        a_service = m.Service.objects.create(company=self.alpha, name="Local service", price_type="after_inspection")
        b_service = m.Service.objects.create(company=self.beta, name="Neighbor service", price_type="after_inspection")
        a_phone = m.PhoneNumber.objects.create(company=self.alpha, e164="+996555100201")
        branch = self.owner_api.post(BASE + "branches/", {
            "name": "Main branch", "email": "frontdesk@fixture.invalid", "serviceIds": [str(a_service.pk)],
            "phoneNumberIds": [str(a_phone.pk)], "phones": ["+996555100202"],
        }, format="json")
        self.assertEqual(branch.status_code, 201, branch.data)
        branch_id = branch.data["id"]
        self.assertEqual(branch.data["serviceIds"], [str(a_service.pk)])
        self.assertEqual(branch.data["phoneNumberIds"], [str(a_phone.pk)])
        self.assertNotIn(str(b_service.pk), [x["id"] for x in self.owner_api.get(BASE + "options/").data["services"]])
        set_tenant(self.alpha.pk)
        m.Lead.objects.create(company=self.alpha, number=1, title="Synthetic lead", branch_id=branch_id)
        m.Call.objects.create(company=self.alpha, number=a_phone)
        analytics = self.owner_api.get(BASE + f"branches/{branch_id}/analytics/")
        self.assertEqual(analytics.status_code, 200, analytics.data)
        self.assertEqual(analytics.data, {"calls": 1, "leads": 1, "appointments": 0})
        self.assertEqual(self.staff_api.get(BASE + f"branches/{branch_id}/analytics/").status_code, 403)
        company = self.owner_api.patch(BASE + "company/", {
            "settings": {"language": "ky", "notificationsEnabled": False}, "timezone": "Europe/Paris",
        }, format="json")
        self.assertEqual(company.data["timezone"], "Europe/Paris")
        self.assertFalse(company.data["settings"]["notificationsEnabled"])
        self.assertEqual(
            self.owner_api.patch(BASE + "company/", {"timezone": "Not/AZone"}, format="json").status_code,
            400,
        )

    def test_manual_invite_verified_accept_and_company_scoped_revocation(self):
        new = self.person("new-staff")
        m.Membership.objects.create(company=self.beta, user=new, role="accountant")
        sent = self.owner_api.post(BASE + "invitations/", {"email": new.email, "role": "staff"}, format="json")
        self.assertEqual(sent.status_code, 201, sent.data)
        self.assertEqual(sent.data["delivery"], "manual")
        listed = self.owner_api.get(BASE + "invitations/").data["results"][0]
        self.assertNotIn("inviteUrl", listed)
        new_client = self.client_for(new, self.alpha)
        token = sent.data["inviteUrl"].split("/invite/")[1]
        accepted = new_client.post(BASE + "invitations/accept/", {"token": token}, format="json")
        self.assertEqual(accepted.status_code, 200, accepted.data)
        member = accepted.data["member"]["id"]
        self.assertEqual(new_client.get(BASE + "company/").status_code, 200)
        self.assertEqual(new_client.get(BASE + "members/").status_code, 403)
        self.assertEqual(self.owner_api.delete(BASE + f"members/{member}/").status_code, 204)
        retained = self.owner_api.get(BASE + "members/", {"search": new.email}).data["results"]
        self.assertEqual(len(retained), 1)
        self.assertIsNotNone(retained[0]["removedAt"])
        self.assertEqual(new_client.get(BASE + "company/").status_code, 404)
        client_other_scope = self.client_for(new, self.beta)
        self.assertEqual(client_other_scope.get(BASE + "company/").data["role"], "accountant")

    def test_disabled_delivery_does_not_change_owner_and_confirmed_transfer_is_audited(self):
        data = {"memberId": str(self.alpha_member.pk)}
        first = self.owner_api.post(BASE + "ownership-transfer/", data, format="json")
        self.assertEqual(first.status_code, 503, first.data)
        # Check isolated fixture state in its own established tenant context.
        set_tenant(self.alpha.pk)
        self.assertFalse(m.OwnershipTransfer.objects.filter(company=self.alpha).exists())
        codes = []
        with patch("core.organization.ownership_email", side_effect=lambda _, code: codes.append(code)):
            accepted = self.owner_api.post(BASE + "ownership-transfer/", data, format="json")
        self.assertEqual(accepted.status_code, 202, accepted.data)
        self.assertEqual(accepted.data, {"pending": True})
        result = self.owner_api.post(BASE + "ownership-transfer/confirm/", {"token": codes[0]}, format="json")
        self.assertEqual(result.status_code, 200, result.data)
        set_tenant(self.alpha.pk)
        self.alpha_member.refresh_from_db()
        self.assertEqual(self.alpha_member.role, "owner")
        self.assertEqual(m.Audit.objects.filter(company=self.alpha, action="team.role_changed").count(), 2)
        self.assertEqual(self.owner_api.get(BASE + "audit/").status_code, 401)

    def test_email_invite_reports_provider_acceptance_only_after_adapter(self):
        from django.test import override_settings
        payload = {"email": "awaiting@example.invalid", "role": "staff", "delivery": "email"}
        error = self.owner_api.post(BASE + "invitations/", payload, format="json")
        self.assertEqual(error.status_code, 503)
        self.assertEqual(self.owner_api.get(BASE + "invitations/").data["count"], 0)
        with override_settings(PUBLIC_APP_ORIGIN="https://fixture.invalid"), patch("core.identity.send_contact_code") as adapter:
            result = self.owner_api.post(BASE + "invitations/", payload, format="json")
        self.assertEqual(result.status_code, 201, result.data)
        self.assertEqual(result.data["delivery"], "smtp_accepted")
        self.assertNotIn("inviteUrl", result.data)
        self.assertEqual(adapter.call_args.args[:2], ("email", payload["email"]))
        self.assertTrue(adapter.call_args.args[2].startswith("https://fixture.invalid/invite/"))
        self.assertEqual(adapter.call_args.kwargs["purpose"], "invitation")

    def test_billing_and_operational_modes_use_distinct_roles(self):
        admin = self.person("ops-admin")
        accountant = self.person("accountant")
        m.Membership.objects.create(company=self.alpha, user=admin, role="admin")
        m.Membership.objects.create(company=self.alpha, user=accountant, role="accountant")
        p = "/api/v1/read/"
        admin_client = self.client_for(admin, self.alpha)
        bill_client = self.client_for(accountant, self.alpha)
        for endpoint in ("getUsage", "getPlans", "getCurrentPlan", "getInvoices"):
            with self.subTest(endpoint=endpoint):
                self.assertEqual(admin_client.get(f"{p}{endpoint}/").status_code, 403)
                self.assertEqual(self.staff_api.get(f"{p}{endpoint}/").status_code, 403)
                self.assertEqual(bill_client.get(f"{p}{endpoint}/").status_code, 200)
        now = timezone.now()
        m.Subscription.objects.create(company=self.alpha, period_start=now - timedelta(days=1),
            period_end=now + timedelta(days=1), minutes_total=200, lines_total=2)
        overview = admin_client.get(p+"getOverview/")
        self.assertEqual(overview.status_code, 200, overview.data)
        self.assertEqual(overview.data["kpi"]["minutesTotal"], 0)
        self.assertEqual(overview.data["status"]["linesTotal"], 2)
        self.assertEqual(self.owner_api.get(p+"getOverview/").data["kpi"]["minutesTotal"], 200)
        response = admin_client.get(p+"getOperationalPlan/")
        self.assertEqual(response.status_code, 200)
        self.assertEqual(set(response.data), {"modes"})
        self.assertEqual(bill_client.get(p+"getOperationalPlan/").status_code, 403)

    def test_private_logo_is_reencoded_and_persists_for_owner(self):
        image = BytesIO()
        Image.new("RGB", (8, 8), "#ff0000").save(image, format="JPEG", comment=b"discard-me")
        payload = {"logo": SimpleUploadedFile("logo.jpg", image.getvalue(), content_type="image/jpeg")}
        response = self.owner_api.post(BASE + "company/logo/", payload, format="multipart")
        self.assertEqual(response.status_code, 200, response.data)
        result = self.owner_api.get(BASE + "company/logo/")
        self.assertEqual(result.headers["Content-Type"], "image/png")
        self.assertEqual(result.headers["Cache-Control"], "private, no-store")
        self.assertNotIn(b"discard-me", result.content)
        self.assertEqual(self.client_for(self.other, self.beta, mfa=True).get(BASE + "company/logo/").status_code, 404)

    def check_operator_departure(self, route):
        from .communications import inbox

        desk = "/api/v1/communications/inbox/"
        member_url = BASE + f"members/{self.alpha_member.pk}/"
        alpha = {"HTTP_X_COMPANY_ID": str(self.alpha.pk)}
        beta = {"HTTP_X_COMPANY_ID": str(self.beta.pk)}
        # Both selected companies use the same already-issued session.
        operator = self.client_for(self.member, mfa=True)
        m.Membership.objects.create(user=self.member, company=self.beta, role="staff")
        other = m.Conversation.objects.create(company=self.beta, state="operator", assignee=self.member)
        closed, _, _ = inbox.ingest(self.alpha.pk, "widget", "closed", "visit", "Synthetic message")
        active, _, _ = inbox.ingest(self.alpha.pk, "widget", "open", "hello", "Second message")
        lead = m.Lead.objects.create(company=self.alpha, number=1, title="Synthetic task", assignee=self.member)
        for conversation in (closed, active):
            response = self.owner_api.post(desk + f"{conversation.pk}/action/",
                {"action": "assign", "assigneeId": self.member.pk}, format="json")
            self.assertEqual(response.status_code, 200, response.data)
        archived_url = desk + f"{closed.pk}/"
        close = operator.post(archived_url + "action/", {"action": "close"}, format="json", **alpha)
        self.assertEqual(close.status_code, 200, close.data)
        previous = self.owner_api.get(archived_url).json()
        self.assertEqual(previous["state"], "closed")
        self.assertEqual(previous["history"][0]["kind"], "close")
        self.assertEqual(operator.get(desk, **beta).data["count"], 1)

        replacement = None
        if route == "disable":
            response = self.owner_api.patch(member_url, {"active": False}, format="json")
            self.assertEqual(response.status_code, 200, response.data)
        elif route == "remove":
            self.assertEqual(self.owner_api.delete(member_url).status_code, 204)
        else:
            replacement = self.other.pk
            m.Membership.objects.create(company=self.alpha, user=self.other, role="staff")
            response = self.owner_api.post("/api/v1/commands/disableMember/",
                {"args": [str(self.alpha_member.pk), str(replacement)]}, format="json")
            self.assertEqual(response.status_code, 200, response.data)

        self.assertEqual(operator.get(desk, **alpha).status_code, 404)
        self.assertEqual(operator.get(desk, **beta).data["results"][0]["id"], str(other.pk))
        archived = self.owner_api.get(desk, {"scope": "archive"}).data["results"]
        self.assertEqual([(r["id"], r["assigneeId"]) for r in archived], [(str(closed.pk), None)])
        after = self.owner_api.get(archived_url).json()
        self.assertEqual(after["state"], "closed")
        self.assertEqual(after["history"], previous["history"])
        self.assertEqual(after["messages"], previous["messages"])
        live = self.owner_api.get(desk, {"scope": "active"}).data["results"]
        self.assertEqual([(r["id"], r["assigneeId"]) for r in live],
                         [(str(active.pk), str(replacement) if replacement else None)])
        report = self.owner_api.get("/api/v1/platform-management/analytics/").data
        chats = next(s for s in report["sections"] if s["key"] == "chats")
        self.assertEqual(next(r["value"] for r in chats["rows"] if r["key"] == "closed"), 1)
        set_tenant(self.alpha.pk)
        lead.refresh_from_db()
        self.assertEqual(lead.assignee_id, replacement)
        self.alpha_member.refresh_from_db()
        self.assertIsNotNone(self.alpha_member.disabled_at)
        self.assertEqual(self.alpha_member.removed_at is not None, route == "remove")

    def test_disable_keeps_closed_inbox_history(self):
        self.check_operator_departure("disable")

    def test_remove_keeps_closed_inbox_history(self):
        self.check_operator_departure("remove")

    def test_legacy_disable_transfers_only_live_inbox_work(self):
        self.check_operator_departure("legacy")

    @patch("core.identity.send_contact_code")
    def test_manual_reinvitation_archive_restore_and_open_session_lifecycle(self, sender):
        invitations = BASE + "invitations/"
        member_url = BASE + f"members/{self.alpha_member.pk}/"
        previous = m.Conversation.objects.create(company=self.alpha, assignee=self.member, state="closed")
        self.assertEqual(self.owner_api.delete(member_url).status_code, 204)
        self.assertEqual(self.staff_api.get(BASE + "company/").status_code, 404)
        for action in ("archive", "archive", "restore", "restore"):
            self.assertEqual(self.owner_api.post(BASE + f"company/{action}/").status_code, 200)
        # Restoring the company must not restore a removed membership.
        self.assertEqual(self.staff_api.get(BASE + "company/").status_code, 404)

        def invite():
            result = self.owner_api.post(invitations, {"role": "staff", "email": self.member.email}, format="json")
            self.assertEqual(result.status_code, 201)
            self.assertEqual(result.data["delivery"], "manual")
            return result.data

        def accept(item):
            token = item["inviteUrl"].split("/invite/")[1]
            return self.staff_api.post(invitations + "accept/", {"token": token}, format="json")

        withdrawn = invite()
        self.assertEqual(self.owner_api.delete(invitations + withdrawn["id"] + "/").status_code, 204)
        self.assertEqual(accept(withdrawn).status_code, 404)
        expired = invite()
        set_tenant(self.alpha.pk)
        m.Invitation.objects.filter(company=self.alpha, pk=expired["id"]).update(
            expires_at=timezone.now() - timedelta(seconds=1))
        self.assertEqual(accept(expired).status_code, 404)
        older, current = invite(), invite()
        self.assertEqual(accept(older).status_code, 404)
        accepted = accept(current)
        self.assertEqual(accepted.status_code, 200)
        self.assertEqual(accepted.data["member"]["id"], str(self.alpha_member.pk))
        self.assertEqual(accept(current).status_code, 404)
        self.assertEqual(self.staff_api.get(BASE + "company/").data["role"], "staff")
        self.assertEqual(self.staff_api.get("/api/v1/communications/inbox/", {"scope": "archive"}).data["count"], 0)
        set_tenant(self.alpha.pk)
        previous.refresh_from_db()
        self.assertEqual((previous.state, previous.assignee_id), ("closed", None))
        audit = m.Audit.objects.filter(company=self.alpha)
        for action in ("company.archive", "company.restore", "team.access_removed", "team.accept_invite"):
            self.assertEqual(audit.filter(action=action).count(), 1, action)
        sender.assert_not_called()
