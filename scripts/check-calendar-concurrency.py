"""Run local-only acceptance: 50 ordinary booking requests, one persisted slot.

Start the locally migrated PostgreSQL fixture API (Gunicorn, >=50 threads
across workers, local-only) with REQUIRE_RESTRICTED_RUNTIME_DB=1. Provide
the PostgreSQL fixture migrator DATABASE_URL and RUNTIME_DATABASE_URL for
that API (both pointing to the same synthetic local database) and
CALENDAR_RACE_API_URL=http://127.0.0.1:<port>. No remote URL is accepted.
"""
import json
import os
import sys
import uuid
from collections import Counter
from concurrent.futures import ThreadPoolExecutor
from datetime import datetime, time, timedelta
from pathlib import Path
from threading import Barrier
from urllib.error import HTTPError
from urllib.parse import urlsplit
from urllib.request import ProxyHandler, Request, build_opener


def local_url(value, *, db=False):
    parts = urlsplit(value)
    loopback = parts.hostname in {"127.0.0.1", "::1", "localhost"}
    tag = parts.path.lstrip("/")
    if not loopback or not parts.port or (db and not tag.startswith(("stage3", "test_", "allmanager_synthetic"))):
        raise SystemExit("Only a named, synthetic local database and loopback API are allowed.")
    if not db and (parts.scheme != "http" or parts.path not in ("", "/") or parts.username):
        raise SystemExit("Expected a clean local API origin.")
    return parts


def http(origin, path, payload=None, headers=None):
    options = {"Content-Type": "application/json", **(headers or {})}
    req = Request(origin + path, data=json.dumps(payload).encode() if payload is not None else None, headers=options)
    opener = build_opener(ProxyHandler({}))
    try:
        with opener.open(req, timeout=45) as result:
            return result.status, json.load(result)
    except HTTPError as error:
        try:
            return error.code, json.load(error)
        except (ValueError, TypeError):
            return error.code, {}


def main():
    if os.environ.get("CALENDAR_RACE_SYNTHETIC") != "1":
        raise SystemExit("Set CALENDAR_RACE_SYNTHETIC=1 only for the isolated fixture.")
    setup = local_url(os.environ["DATABASE_URL"], db=True)
    target = local_url(os.environ["RUNTIME_DATABASE_URL"], db=True)
    if (setup.hostname, setup.port, setup.path) != (target.hostname, target.port, target.path):
        raise SystemExit("Migration and runtime URLs must target the same synthetic database.")
    origin = os.environ["CALENDAR_RACE_API_URL"].rstrip("/")
    local_url(origin)
    status, ready = http(origin, "/ready/")
    assert status == 200 and ready["checks"].get("tenantDatabase") == "ok", ready

    import psycopg
    with psycopg.connect(os.environ["RUNTIME_DATABASE_URL"]) as conn:
        runtime = conn.execute(
            """SELECT current_user, session_user, r.rolsuper, r.rolbypassrls,
                      pg_has_role(c.relowner, 'MEMBER'), row_security_active(c.oid)
                 FROM pg_roles r, pg_class c
                WHERE r.rolname = current_user AND c.oid = 'core_appointment'::regclass"""
        ).fetchone()
    assert runtime and runtime[0] == runtime[1] and runtime[2:] == (False, False, False, True), runtime

    sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
    os.environ.setdefault("DJANGO_SETTINGS_MODULE", "config.settings")
    import django
    django.setup()
    from django.contrib.auth import get_user_model
    from django.db import connection, transaction
    from django.utils import timezone
    from zoneinfo import ZoneInfo
    from core import models as m
    from core.middleware import set_tenant

    ident = uuid.uuid4().hex
    password = uuid.uuid4().hex + "Calendar7!"
    email = f"calendar-{ident}@synthetic.example.test"
    zone = ZoneInfo("Asia/Bishkek")
    day = timezone.localdate(timezone=zone) + timedelta(days=3)
    start = datetime.combine(day, time(10), zone)
    scope = uuid.uuid4()
    hours = {name: [{"start": "10:00", "end": "10:45"}] for name in ("mon", "tue", "wed", "thu", "fri", "sat", "sun")}
    with transaction.atomic():
        set_tenant(scope)
        company = m.Company.objects.create(id=scope, name=f"Synthetic slot {ident[:8]}", timezone=str(zone))
        user = get_user_model().objects.create_user(username=email, email=email, password=password)
        m.Membership.objects.create(company=company, user=user, role="admin")
        branch = m.Branch.objects.create(company=company, name="Synthetic branch", hours=hours)
        resource = m.Resource.objects.create(company=company, name="Synthetic specialist", branch=branch)
        service = m.Service.objects.create(company=company, name="Synthetic consultation", duration_min=45,
                                           price_type="after_inspection", branch_ids=[str(branch.pk)])
        contact = m.Contact.objects.create(company=company, name="Synthetic customer")
    status, login = http(origin, "/api/v1/auth/login/", {"email": email, "password": password})
    assert status == 200 and login.get("token"), ("synthetic admin login", status, sorted(login))
    headers = {"Authorization": "Bearer " + login["token"], "X-Company-ID": str(scope)}
    b = "/api/v1/business/calendar/"
    status, slots = http(origin, b + f"slots/?resourceId={resource.pk}&serviceId={service.pk}&date={day}", headers=headers)
    assert status == 200 and sum(x["available"] for x in slots["slots"]) == 1, ("slot fixture", status, slots)
    payload = {"resourceId": str(resource.pk), "serviceId": str(service.pk), "contactId": str(contact.pk),
               "startsAt": start.isoformat()}
    gate = Barrier(50, timeout=15)
    def call():
        gate.wait()
        try:
            code, data = http(origin, b + "bookings/", payload, headers)
            return (code, data.get("code", ""), data.get("id", ""))
        except Exception as error:
            return ("transport", type(error).__name__, "")
    with ThreadPoolExecutor(max_workers=50) as pool:
        futures = [pool.submit(call) for _ in range(50)]
        observations = [x.result(timeout=55) for x in futures]
    with transaction.atomic():
        set_tenant(scope)
        rows = list(m.Appointment.objects.filter(company_id=scope, resource_id=resource.pk,
                                                  starts_at=start).values_list("pk", flat=True))
    counts = Counter((c, d) for c, d, _ in observations)
    print(json.dumps({"submitted_concurrently": 50, "success_201": counts[(201, "")],
                      "conflict_409_slot_unavailable": counts[(409, "slot_unavailable")],
                      "other": 50-counts[(201, "")]-counts[(409, "slot_unavailable")],
                      "persisted": len(rows), "runtime_role": runtime[0], "rolsuper": runtime[2],
                      "rolbypassrls": runtime[3], "owns_appointment_table": runtime[4],
                      "row_security_active": runtime[5]}, ensure_ascii=False))
    assert counts == {(201, ""): 1, (409, "slot_unavailable"): 49}, counts
    assert len(rows) == 1 and [str(x) for x in rows] == [data for code, _, data in observations if code == 201]


if __name__ == "__main__":
    main()
