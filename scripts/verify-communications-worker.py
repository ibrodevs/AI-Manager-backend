"""Real elapsed timeout proof; synthetic loopback PostgreSQL only.

Start the persistent restricted role command separately. This test uses API
only to create/release the ticket. It uses scoped ORM reads, not clinic
endpoints, after shortening the first synthetic offer's confirmation window.
"""
import json
import os
from pathlib import Path
import sys
import time
from datetime import timedelta, timezone as utc
from urllib.parse import urlsplit
from uuid import uuid4

if os.environ.get("STAGE4_SYNTHETIC_ONLY") != "1":
    raise SystemExit("Synthetic Stage4 marker is required.")
if urlsplit(os.environ.get("DATABASE_URL","")).hostname not in {"localhost","127.0.0.1","::1"}:
    raise SystemExit("This acceptance proof only supports a loopback PostgreSQL.")
if os.environ.get("COMMUNICATIONS_OUTBOUND_ENABLED","0")!="0":
    raise SystemExit("External communications must be disabled.")
sys.path.insert(0,str(Path(__file__).resolve().parents[1]))
os.environ.setdefault("DJANGO_SETTINGS_MODULE","config.settings")
import django
django.setup()

from django.contrib.auth import get_user_model
from django.db import transaction
from django.utils import timezone
from rest_framework.test import APIClient

from core import models as m
from core.auth import issue_session
from core.business_clinic_models import ClinicEvent, ClinicTicket, ClinicWait
from core.communications.models_delivery import CommunicationsWorkerHeartbeat, DeliveryJob
from core.isolation import runtime_database_issues
from core.middleware import set_tenant


def require(condition, note):
    if not condition:
        raise SystemExit(note)


require(not runtime_database_issues(),"Proof must use a restricted runtime role.")
# A newly launched independent process has to complete its first full pass over
# the seeded companies. Require a fresh, healthy signal observed after this proof
# starts; a stale previous run or a fixed sleep must not satisfy readiness.
proof_started=timezone.now()
heartbeat_deadline=time.monotonic()+35
while time.monotonic()<heartbeat_deadline:
    hb=CommunicationsWorkerHeartbeat.objects.filter(pk="communications").first()
    if hb and hb.failed_count == 0 and hb.checked_at>=proof_started:
        break
    time.sleep(0.25)
else:
    raise SystemExit("No new healthy heartbeat observed from the independent worker.")
cid, label = uuid4(), uuid4().hex[:10]
hours={d:[{"start":"00:00","end":"23:59"}] for d in ("mon","tue","wed","thu","fri","sat","sun")}
with transaction.atomic():
    set_tenant(cid)
    c=m.Company.objects.create(pk=cid,name="Synthetic isolated worker proof",sphere="polyclinic",
        status="active",timezone="Asia/Bishkek")
    branch=m.Branch.objects.create(company=c,name="Synthetic office",hours=hours)
    actor=get_user_model().objects.create_user(f"stage4.worker.{label}@example.invalid")
    m.Membership.objects.create(company=c,user=actor,role="admin")
    names=["Synthetic reserved", "Synthetic first", "Synthetic next"]
    contacts=[m.Contact.objects.create(company=c,name=name,phone=f"+12025550{n:03}") for n,name in enumerate(names)]
    token=issue_session(actor)
client=APIClient()
client.credentials(HTTP_AUTHORIZATION=f"Bearer {token}",HTTP_X_COMPANY_ID=str(cid))
def api(path,data,expected=200):
    response=client.post("/api/v1/business/clinic/"+path,data,format="json")
    require(response.status_code==expected,f"Synthetic clinic preparation failed: {path.split('/')[0]} ({response.status_code}).")
    return response.data
spec=api("directory/specialties/",{"name":"Synthetic specialty"},201)["id"]
room=api("directory/rooms/",{"name":"Synthetic room","branchId":str(branch.pk)},201)["id"]
district=api("directory/districts/",{"name":"Synthetic district","branchId":str(branch.pk)},201)["id"]
doctor=api("directory/doctors/",{"name":"Synthetic doctor","specialtyId":spec,"roomId":room,
          "districtId":district,"hours":hours},201)["id"]
now=timezone.now()
tomorrow=(now.astimezone(utc.utc)+timedelta(days=1)).replace(hour=10,minute=0,second=0,microsecond=0)
ticket=api("tickets/",{"doctorId":doctor,"startsAt":[tomorrow.isoformat()],
           "opensAt":now.isoformat(),"durationMinutes":20},201)["tickets"][0]["id"]
api(f"tickets/{ticket}/reserve/",{"contactId":str(contacts[0].pk)})
api(f"tickets/{ticket}/confirm/",{})
entries=[api("wait/",{"contactId":str(row.pk),"specialtyId":spec,"districtId":district,
    "startsAt":now.isoformat(),"endsAt":(tomorrow+timedelta(hours=2)).isoformat(),"consent":True,
    "priority":1 if row==contacts[1] else 0,"contactPreference":"callback"},201)["id"] for row in contacts[1:]]
api(f"tickets/{ticket}/release/",{})
with transaction.atomic():
    set_tenant(cid)
    first=ClinicWait.objects.select_related("wait").get(company=c,pk=entries[0])
    second=ClinicWait.objects.select_related("wait").get(company=c,pk=entries[1])
    require((first.wait.status,second.wait.status)==("offered","waiting"),"Synthetic initial offer/wait expected.")
    expires=timezone.now()+timedelta(seconds=4)
    m.Waitlist.objects.filter(company=c,pk=first.wait_id).update(expires_at=expires)
until=time.monotonic()+20
while time.monotonic()<until:
    time.sleep(0.5)
    with transaction.atomic():
        set_tenant(cid)
        current=ClinicWait.objects.filter(company=c,pk__in=entries).values_list("pk","wait__status")
        states={str(pk): status for pk,status in current}
        if [states.get(x) for x in entries]==["expired","offered"]:
            history=list(ClinicEvent.objects.filter(company=c,kind="waitlist.offer").order_by("occurred_at").values_list("delivery",flat=True))
            note_jobs=DeliveryJob.objects.filter(company=c,kind="notification.fanout",payload__event="ticket.released").count()
            target=ClinicTicket.objects.get(company=c,pk=ticket)
            require(target.state=="offered" and target.contact_id==contacts[2].pk,"Ticket must be held for the next synthetic candidate.")
            require(history==["recorded_no_provider"]*2 and note_jobs>=2,"Two internal offer events expected; no external delivery. ")
            print(json.dumps({"automaticExpiry":True,"first":"expired","next":"offered","clinicReadsAfterDeadline":0,
                              "elapsedAfterDeadlineSeconds":round((timezone.now()-expires).total_seconds(),2),
                              "internalOffers":len(history),"outboundProviderCalls":0}))
            break
else:
    raise SystemExit("Worker did not progress the next synthetic offer by the deadline.")
