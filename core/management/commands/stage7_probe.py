"""Private, PII-free operations probe. Not an HTTP endpoint."""
import hashlib
import hmac
import json
import re
from datetime import datetime
from pathlib import Path
from secrets import token_hex
from urllib.error import HTTPError
from urllib.parse import urlsplit
from urllib.request import HTTPRedirectHandler, ProxyHandler, build_opener

from django.conf import settings
from django.core.cache import cache
from django.core.management.base import BaseCommand, CommandError
from django.db import connection
from django.utils import timezone

from core.stage7_ops import stage7_queue_observation
from core.communications.models_delivery import CommunicationsWorkerHeartbeat
from core.isolation import runtime_database_issues


class NoRedirect(HTTPRedirectHandler):
    def redirect_request(self, req, fp, code, msg, headers, newurl):
        return None


def ready_probe(url):
    try:
        parts = urlsplit(url)
        if (parts.scheme != "http" or parts.hostname not in {"127.0.0.1", "::1", "api"}
                or parts.path != "/ready/" or parts.username or parts.password or parts.query or parts.fragment):
            raise ValueError
        with build_opener(ProxyHandler({}), NoRedirect()).open(url, timeout=3) as response:
            return "ready" if response.status == 200 and json.loads(response.read(4096)).get("status") == "ready" else "degraded"
    except HTTPError as exc:
        return "degraded" if exc.code == 503 else "unavailable"
    except Exception:
        return "unavailable"


def restore_summary(file, now, max_age_hours, *, verify_archive=False):
    if not file:
        return {"state": "missing"} if verify_archive else {"state": "not_requested"}
    try:
        receipt = Path(file)
        if receipt.stat().st_size > 4096 or receipt.stat().st_mode & 0o077:
            return {"state": "invalid"}
        result = json.loads(receipt.read_bytes())
        if (result.get("verifiedRestore") is not True
                or not re.fullmatch(r"stage7-synthetic-[0-9TZ-]+[0-9a-f]+\.dump", result.get("archive", ""))
                or not re.fullmatch(r"[0-9a-f]{64}", result.get("sha256", ""))):
            return {"state": "invalid"}
        archive = receipt.parent / result["archive"]
        if not archive.is_file() or not archive.stat().st_size or archive.stat().st_mode & 0o077:
            return {"state": "invalid"}
        age = int((now - datetime.fromisoformat(result["checkedAt"])).total_seconds())
        if age < -60:
            return {"state": "invalid"}
        summary = {"state": "stale" if age > max_age_hours * 3600 else "current",
                   "ageSeconds": max(0, age)}
        if verify_archive:
            with archive.open("rb") as stream:
                calculated = hashlib.file_digest(stream, "sha256").hexdigest()
            if not hmac.compare_digest(calculated, result["sha256"]):
                return {"state": "checksum_mismatch", "ageSeconds": max(0, age)}
            summary["checksum"] = "verified"
        return summary
    except FileNotFoundError:
        return {"state": "missing"}
    except (ValueError, TypeError, KeyError, AttributeError, OSError):
        return {"state": "invalid"}


def heartbeat_summary(now, max_age):
    hb = CommunicationsWorkerHeartbeat.objects.filter(name="communications").values(
        "checked_at", "failed_count", "processed_count").first()
    if not hb:
        return {"state": "missing", "ageSeconds": None, "failedLastTick": None, "processedLastTick": None}
    age = int(max(0, (now - hb["checked_at"]).total_seconds()))
    return {"state": "stale" if age > max_age else "degraded" if hb["failed_count"] else "healthy",
            "ageSeconds": age, "failedLastTick": hb["failed_count"], "processedLastTick": hb["processed_count"]}


class Command(BaseCommand):
    help = "Private Stage 7 JSON monitoring: heartbeat, overdue/dropped queues and local readiness. Exit 1 on alert."

    def add_arguments(self, parser):
        parser.add_argument("--heartbeat-only", action="store_true")
        parser.add_argument("--ready-url", default="")
        parser.add_argument("--max-heartbeat-age", type=int, default=45)
        parser.add_argument("--max-due-age", type=int, default=60)
        parser.add_argument("--restore-receipt", default="")
        parser.add_argument("--verify-restore-archive", action="store_true",
                            help="Stream and verify the receipt's archive SHA-256; use with --restore-receipt in a separate daily check.")
        parser.add_argument("--max-restore-age-hours", type=int, default=192)

    def handle(self, **options):
        if not 10 <= options["max_heartbeat_age"] <= 180 or not 10 <= options["max_due_age"] <= 600:
            raise CommandError("Heartbeat max must be 10..180s and due max 10..600s.")
        if not 1 <= options["max_restore_age_hours"] <= 744:
            raise CommandError("Maximum restore age must be 1..744 hours.")
        if options["verify_restore_archive"] and (not options["restore_receipt"] or options["heartbeat_only"]):
            raise CommandError("--verify-restore-archive needs --restore-receipt and cannot be used with --heartbeat-only.")
        now = timezone.now()
        result = {"checkedAt": now.isoformat(), "alerts": []}
        try:
            if runtime_database_issues(connection):
                raise ValueError
            with connection.cursor() as cursor:
                cursor.execute("SELECT current_user")
                if cursor.fetchone()[0] != "allmanager_worker":
                    raise ValueError
            result["database"] = "restricted_worker"
            result["heartbeat"] = heartbeat_summary(now, options["max_heartbeat_age"])
            if result["heartbeat"]["state"] != "healthy":
                result["alerts"].append("worker_" + result["heartbeat"]["state"])
            if not options["heartbeat_only"]:
                result["queue"] = stage7_queue_observation(now)
                q = result["queue"]
                if max(q["oldestDueSeconds"], q["oldestUnprocessedEventSeconds"]) > options["max_due_age"]:
                    result["alerts"].append("work_overdue")
                for field, alert in (("dead", "delivery_dead"), ("unknown", "delivery_indeterminate"),
                                     ("expiredLeases", "delivery_expired_lease"), ("legacyPending", "legacy_outbox_pending")):
                    if q[field]:
                        result["alerts"].append(alert)
        except Exception:
            result["database"] = "unavailable_or_unsafe"
            result["alerts"].append("database_unavailable_or_unsafe")
        if not options["heartbeat_only"]:
            key = "stage7:monitor:" + token_hex(12)
            try:
                cache.set(key, "ok", timeout=10)
                result["cache"] = "available" if cache.get(key) == "ok" else "unavailable"
                cache.delete(key)
            except Exception:
                result["cache"] = "unavailable"
            result["cacheBackend"] = settings.CACHES["default"]["BACKEND"].rsplit(".", 1)[-1]
            if result["cache"] != "available":
                result["alerts"].append("cache_unavailable")
            result["restore"] = restore_summary(
                options["restore_receipt"], now, options["max_restore_age_hours"],
                verify_archive=options["verify_restore_archive"],
            )
            if result["restore"]["state"] not in {"current", "not_requested"}:
                result["alerts"].append("backup_restore_" + result["restore"]["state"])
            result["readiness"] = ready_probe(options["ready_url"]) if options["ready_url"] else "not_requested"
            if result["readiness"] not in {"ready", "not_requested"}:
                result["alerts"].append("api_not_ready")
        self.stdout.write(json.dumps(result, ensure_ascii=False, sort_keys=True))
        if result["alerts"]:
            raise CommandError("Stage 7 dependency or queue alert; see aggregate JSON.")
