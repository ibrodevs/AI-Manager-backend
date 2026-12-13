"""Measure full HTTP analytics (90 calendar days, fixed synthetic dataset; local only)."""
from datetime import datetime, timedelta, timezone
from pathlib import Path
import json
import os
import sys
from statistics import median
from time import perf_counter
from urllib.parse import urlsplit
import uuid

# Load existing acceptance HTTP helper without running its booking scenario.
import runpy
http = runpy.run_path(str(Path(__file__).with_name("check-calendar-concurrency.py")))["http"]

if __name__ == "__main__":
    if os.environ.get("CALENDAR_RACE_SYNTHETIC") != "1":
        raise SystemExit("Dedicated local synthetic profile required.")
    origin = os.environ["CALENDAR_RACE_API_URL"].rstrip("/")
    api, db, runtime = (urlsplit(x) for x in (origin, os.environ["DATABASE_URL"], os.environ["RUNTIME_DATABASE_URL"]))
    if (api.hostname != "127.0.0.1" or any(p.hostname not in {"127.0.0.1","localhost"} for p in (db,runtime)) or api.scheme != "http"
            or api.path or api.username or api.query or api.fragment or not api.port
            or any(p.query or p.fragment for p in (db, runtime))
            or (db.hostname, db.port, db.path) != (runtime.hostname, runtime.port, runtime.path)
            or not (db.path == "/stage3_business" or db.path.startswith("/allmanager_synthetic_")) or db.scheme != "postgresql"):
        raise SystemExit("Only matching named local synthetic PostgreSQL and a clean loopback HTTP origin are accepted.")

    import psycopg
    with psycopg.connect(os.environ["RUNTIME_DATABASE_URL"]) as conn:
        info = conn.execute("""
            SELECT current_setting('server_version'), rolsuper, rolbypassrls,
                   pg_has_role(relowner, 'MEMBER'), row_security_active(pg_class.oid)
            FROM pg_roles CROSS JOIN pg_class
            WHERE rolname = current_user AND pg_class.oid='core_lead'::regclass
        """).fetchone()
    assert info[1:] == (False, False, False, True), "Run only with a restricted runtime role."
    status, health = http(origin, "/ready/")
    assert status == 200 and health["checks"].get("tenantDatabase") == "ok"

    sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
    os.environ.setdefault("DJANGO_SETTINGS_MODULE", "config.settings")
    import django
    django.setup()
    from django.contrib.auth import get_user_model
    from django.db import transaction
    from core import models as m
    from core.communications.models_phone import PhoneLeg
    from core.middleware import set_tenant

    password = uuid.uuid4().hex + "AnalyticsSample26!"
    email = f"journey-{uuid.uuid4().hex}@example.invalid"
    key = uuid.uuid4()
    start = datetime(2024,1,1,12,tzinfo=timezone.utc)
    days, daily = 90, 80
    scale = days * daily
    with transaction.atomic():
        set_tenant(key)
        tenant = m.Company.objects.create(id=key,name="Stage 7 synthetic analytics profile",timezone="UTC")
        user = get_user_model().objects.create_user(username=email,email=email,password=password)
        m.Membership.objects.create(company=tenant,user=user,role="admin")
        branches = [m.Branch.objects.create(company=tenant,name=f"Synthetic branch {i+1}") for i in range(4)]
        numbers = [m.PhoneNumber.objects.create(company=tenant,branch=b,e164="+1202"+str((key.int+i)%10**7).zfill(7))
                   for i,b in enumerate(branches)]
        resources = [m.Resource.objects.create(company=tenant,branch=b,name=f"Synthetic calendar {i+1}") for i,b in enumerate(branches)]
        times = [start + timedelta(days=i//daily,minutes=i%daily*3) for i in range(scale)]
        batch = 750
        calls = [m.Call(company=tenant,number=numbers[i%4],assignee=user,started_at=at,
                        connected_at=at+timedelta(seconds=2),ended_at=at+timedelta(seconds=50),
                        duration_s=50,state="ended",end_reason="completed") for i,at in enumerate(times)]
        m.Call.objects.bulk_create(calls,batch_size=batch)
        PhoneLeg.objects.bulk_create([PhoneLeg(company=tenant,call=c,direction="inbound",source="synthetic") for c in calls],batch_size=batch)
        leads = [m.Lead(company=tenant,number=i+1,title="Synthetic report row",type="other",branch=branches[i%4],
                        assignee=user,source="call",source_id=c.pk,status="won",created_at=at,closed_at=at+timedelta(minutes=15))
                 for i,(at,c) in enumerate(zip(times,calls))]
        m.Lead.objects.bulk_create(leads,batch_size=batch)
        chats = [m.Conversation(company=tenant,assignee=user,channel="widget",state="closed",created_at=at,
                                external_id=f"j7-profile-{i}") for i,at in enumerate(times)]
        m.Conversation.objects.bulk_create(chats,batch_size=batch)
        m.Message.objects.bulk_create([
            m.Message(company=tenant,conversation=conv,direction=direction,author=author,
                      author_id=str(user.pk) if direction=="out" else "",body="Synthetic",created_at=at+timedelta(seconds=lag))
            for conv,at in zip(chats,times)
            for direction,author,lag in (("in","client",0),("out","operator",30))
        ],batch_size=batch)
        m.Appointment.objects.bulk_create([m.Appointment(company=tenant,resource=resources[i%4],lead=entry,
                status="booked",starts_at=at,ends_at=at+timedelta(minutes=3)) for i,(at,entry) in enumerate(zip(times,leads))],
                batch_size=batch)
        # Control records on both sides of the inclusive date window must not count.
        for control in (start-timedelta(days=1),start+timedelta(days=days)):
            m.Call.objects.bulk_create([m.Call(company=tenant,number=numbers[0],started_at=control,state="ended")])

    status, signed = http(origin, "/api/v1/auth/login/", {"email":email,"password":password})
    assert status==200 and "token" in signed
    auth={"Authorization":"Bearer "+signed["token"],"X-Company-ID":str(key)}
    start_day,end_day=start.date(),(start+timedelta(days=days-1)).date()
    path=f"/api/v1/platform-management/analytics/?from={start_day}&to={end_day}"
    latencies=[]
    for _ in range(9):
        before=perf_counter()
        status, report = http(origin,path,headers=auth)
        latencies.append((perf_counter()-before)*1000)
        assert status==200, f"Unexpected report status {status}"
        counts={x["key"]:{r["key"]:r["value"] for r in x["rows"]} for x in report["sections"]}
        assert [counts[k]["total"] for k in ("calls","leads","chats")] == [scale]*3
        assert counts["bookings"]["appointments"]==scale and counts["chats"]["first_response"]==30
        trend=report["trend"]
        assert len(trend)==days and all(v["calls"]==daily and v["leads"]==daily and v["chats"]==daily for v in trend)
        assert report["filters"]["from"]==str(start_day) and report["filters"]["to"]==str(end_day)
    result={
        "profile":"proposed reproducible synthetic profile; not agreed production benchmark",
        "postgresql":info[0],"non_owner_restricted_role":True,"channel":"local authenticated HTTP via loopback Gunicorn",
        "from":str(start_day),"to":str(end_day),"inclusive_days":days,"calls":scale,"phone_legs":scale,
        "leads":scale,"closed_dialogs":scale,"messages":scale*2,"appointments":scale,"branches":4,
        "expected_rows_asserted":True,"samples":len(latencies),"first_ms":round(latencies[0],1),
        "median_following_ms":round(median(latencies[1:]),1),"max_ms":round(max(latencies),1),
        "samples_ms":[round(t,1) for t in latencies],"all_under_five_seconds":max(latencies)<5000,
    }
    print(json.dumps(result,ensure_ascii=False))
    assert result["all_under_five_seconds"], "The proposed local analytics profile exceeded five seconds."
