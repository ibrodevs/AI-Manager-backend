from django.contrib.auth import get_user_model
from django.test import TestCase, override_settings
from rest_framework.test import APIClient

from ..auth import issue_session
from .access_models import PlatformOperationAudit
from .policy_drafts import PolicyDraft


PATH = "/api/v1/platform-management/policy-drafts/"


class PolicyDraftTests(TestCase):
    def setUp(self):
        users = get_user_model()
        self.owner = users.objects.create_user("policy-owner@example.invalid", is_staff=True, is_superuser=True)
        self.ordinary = users.objects.create_user("policy-other@example.invalid", is_staff=True)
        self.body = {
            "expectedVersion": 0, "reason": "Draft acceptance TEST-1",
            "publicText": "Synthetic public draft", "consentText": "Synthetic consent draft",
            "dataRetentionDays": None, "recordingRetentionDays": 40,
        }

    def client_for(self, user, mfa=True):
        client = APIClient()
        client.credentials(HTTP_AUTHORIZATION="Bearer " + issue_session(user, mfa))
        return client

    def test_only_mfa_platform_owner_can_read_or_write(self):
        for client in (APIClient(), self.client_for(self.ordinary), self.client_for(self.owner, False)):
            self.assertIn(client.get(PATH).status_code, (401, 403))
            self.assertIn(client.post(PATH, self.body, format="json").status_code, (401, 403))
        self.assertFalse(PolicyDraft.objects.exists())

    @override_settings(RECORDING_RETENTION_DAYS=30)
    def test_versioned_drafts_never_activate_and_duplicate_version_is_rejected(self):
        from django.conf import settings
        client = self.client_for(self.owner)
        self.assertEqual(client.get(PATH).data["version"], 0)
        first = client.post(PATH, self.body, format="json")
        self.assertEqual(first.status_code, 201, first.data)
        self.assertEqual(first.data["state"], "draft")
        self.assertEqual(client.post(PATH, self.body, format="json").status_code, 409)
        second = client.post(PATH, dict(self.body, expectedVersion=1, consentText="Second draft"), format="json")
        self.assertEqual(second.status_code, 201, second.data)
        self.assertEqual(client.get(PATH).data, second.data)
        self.assertEqual(PolicyDraft.objects.get(version=1).consent_text, self.body["consentText"])
        self.assertEqual(settings.RECORDING_RETENTION_DAYS, 30)
        self.assertEqual(client.delete(PATH).status_code, 405)
        events = PlatformOperationAudit.objects.filter(action="policy_drafts.version.create")
        self.assertEqual(events.count(), 2)
        self.assertEqual({event.metadata["version"] for event in events}, {1, 2})
        self.assertTrue(all(set(event.metadata) == {"version"} for event in events))

    def test_cannot_publish_or_set_an_invalid_duration(self):
        client = self.client_for(self.owner)
        self.assertEqual(client.post(PATH, dict(self.body, state="published"), format="json").status_code, 400)
        self.assertEqual(client.post(PATH, dict(self.body, dataRetentionDays=0), format="json").status_code, 400)
        self.assertFalse(PolicyDraft.objects.exists())
