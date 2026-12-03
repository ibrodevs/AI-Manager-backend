from django.db import IntegrityError, transaction
from django.test import TestCase

from . import models as m


class CallRecordingTests(TestCase):
    def setUp(self):
        self.company = m.Company.objects.create(name="Recording test")
        self.call = m.Call.objects.create(
            company=self.company,
            caller="+996555000001",
            external_id="recording-test-call",
        )

    def test_recording_stores_private_object_metadata(self):
        recording = m.CallRecording.objects.create(
            company=self.company,
            call=self.call,
            channel="mixed",
            object_key=f"{self.company.pk}/{self.call.pk}/recording.ogg",
            format="audio/ogg",
            duration_ms=12_000,
            size_bytes=42_000,
            checksum_sha256="a" * 64,
        )
        self.assertEqual(recording.status, "pending")
        self.assertFalse(hasattr(recording, "public_url"))
        self.assertEqual(list(self.call.recordings.all()), [recording])

    def test_one_recording_per_channel_and_call(self):
        data = {
            "company": self.company,
            "call": self.call,
            "channel": "caller",
            "object_key": f"{self.company.pk}/{self.call.pk}/caller-1.ogg",
        }
        m.CallRecording.objects.create(**data)
        data["object_key"] = f"{self.company.pk}/{self.call.pk}/caller-2.ogg"
        with self.assertRaises(IntegrityError), transaction.atomic():
            m.CallRecording.objects.create(**data)
