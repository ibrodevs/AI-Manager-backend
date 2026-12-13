"""Normal operational assertions; all evidence/fixtures are synthetic."""
import hashlib
import json
from datetime import datetime, timedelta, timezone
from pathlib import Path
from tempfile import TemporaryDirectory
from unittest.mock import patch

from django.test import SimpleTestCase, TestCase

from core.management.commands.stage7_probe import heartbeat_summary, ready_probe, restore_summary
from core.communications.models_delivery import CommunicationsWorkerHeartbeat


class Stage7ProbeTest(SimpleTestCase):
    def test_reports_verified_restore_age_and_never_accepts_missing_archive(self):
        today = datetime(2026, 12, 13, tzinfo=timezone.utc)
        with TemporaryDirectory() as scratch:
            archive = Path(scratch) / "stage7-synthetic-20261212T000000Z-abc123.dump"
            receipt = archive.with_suffix(".json")
            data = {"verifiedRestore": True, "archive": archive.name, "sha256": "a" * 64,
                    "checkedAt": (today - timedelta(days=1)).isoformat()}
            self.assertEqual(restore_summary("", today, 48)["state"], "not_requested")
            self.assertEqual(restore_summary(receipt, today, 48)["state"], "missing")
            receipt.write_text(json.dumps(data))
            receipt.chmod(0o600)
            self.assertEqual(restore_summary(receipt, today, 48)["state"], "invalid")
            archive.touch(mode=0o600)
            self.assertEqual(restore_summary(receipt, today, 48)["state"], "invalid")
            archive.write_bytes(b"synthetic archive witness")
            self.assertEqual(restore_summary(receipt, today, 48), {"state": "current", "ageSeconds": 86400})
            self.assertEqual(restore_summary(receipt, today, 12)["state"], "stale")
            data["verifiedRestore"] = False
            receipt.write_text(json.dumps(data))
            self.assertEqual(restore_summary(receipt, today, 48)["state"], "invalid")

    def test_deep_restore_probe_detects_changed_archive_without_outputting_checksum(self):
        today = datetime(2026, 12, 13, tzinfo=timezone.utc)
        with TemporaryDirectory() as scratch:
            archive = Path(scratch) / "stage7-synthetic-20261213T000000Z-abc123.dump"
            receipt = archive.with_suffix(".json")
            content = b"fixture before"
            archive.write_bytes(content)
            archive.chmod(0o600)
            data = {"verifiedRestore": True, "archive": archive.name,
                    "sha256": hashlib.sha256(content).hexdigest(), "checkedAt": today.isoformat()}
            receipt.write_text(json.dumps(data))
            receipt.chmod(0o600)
            self.assertEqual(restore_summary(receipt, today, 48, verify_archive=True),
                             {"state": "current", "ageSeconds": 0, "checksum": "verified"})
            archive.write_bytes(b"fixture altered"[:len(content)])
            self.assertEqual(archive.stat().st_size, len(content))
            self.assertEqual(restore_summary(receipt, today, 48), {"state": "current", "ageSeconds": 0})
            self.assertEqual(restore_summary(receipt, today, 48, verify_archive=True),
                             {"state": "checksum_mismatch", "ageSeconds": 0})

    @patch("core.management.commands.stage7_probe.build_opener")
    def test_normal_ready_response_is_read_via_local_probe(self, opener):
        response = opener.return_value.open.return_value.__enter__.return_value
        response.status = 200
        response.read.return_value = b'{"status":"ready"}'
        self.assertEqual(ready_probe("http://127.0.0.1:8007/ready/"), "ready")
        self.assertEqual(ready_probe("https://api.example.invalid/ready/"), "unavailable")
        self.assertEqual(opener.call_count, 1)


class Stage7PulseTest(TestCase):
    def test_stale_or_failed_worker_is_not_counted_healthy(self):
        now = datetime(2026, 12, 13, tzinfo=timezone.utc)
        self.assertEqual(heartbeat_summary(now, 45)["state"], "missing")
        heartbeat = CommunicationsWorkerHeartbeat.objects.create(
            name="communications", checked_at=now - timedelta(seconds=47),
            failed_count=0, processed_count=3,
        )
        self.assertEqual(heartbeat_summary(now, 45)["state"], "stale")
        heartbeat.checked_at = now - timedelta(seconds=5)
        heartbeat.failed_count = 1
        heartbeat.save()
        self.assertEqual(heartbeat_summary(now, 45)["state"], "degraded")
        heartbeat.failed_count = 0
        heartbeat.save()
        self.assertEqual(heartbeat_summary(now, 45)["state"], "healthy")
