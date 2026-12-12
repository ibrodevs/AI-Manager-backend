"""Explicit isolated test seed; no HTTP or provider involved."""
import hashlib
import io
import os
import wave
from datetime import timedelta

from django.db import transaction
from django.utils import timezone

from core import models as m
from core.middleware import set_tenant
from .models_phone import PhoneMedia
from .phone import receive_event, receive_route


@transaction.atomic
def seed_phone_fixture(company, owner):
    if os.environ.get("STAGE4_SYNTHETIC_ONLY") != "1" or not owner.email.endswith(("@example.invalid", "@example.test")):
        raise RuntimeError("Only the dedicated stage-4 synthetic fixture is allowed.")
    set_tenant(company.pk)
    n,_=m.PhoneNumber.objects.get_or_create(company=company,e164="+12025550125",defaults={"lines":1})
    common={"numberId":n.pk,"pool":"work","externalId":"s4-synthetic-missed"}
    route=receive_route({**common,"caller":"+12025550126","direction":"inbound"},source="synthetic",tenant=company)
    receive_event({**common,"eventId":"s4-synthetic-missed-end","event":"missed","sequence":1},
                  source="synthetic",tenant=company)
    call=m.Call.objects.get(company=company,pk=route["id"])
    samples=io.BytesIO()
    with wave.open(samples,"wb") as output:
        output.setparams((1,2,8000,0,"NONE","not compressed"))
        output.writeframes(b"\0\0"*1000)
    body=samples.getvalue()
    rec,_=m.CallRecording.objects.update_or_create(company=company,call=call,channel="mixed",defaults={
        "object_key":f"tenant/{company.pk}/phone-fixture/{call.pk}/mixed.wav","format":"audio/wav","size_bytes":len(body),
        "checksum_sha256":hashlib.sha256(body).hexdigest(),"duration_ms":125,"status":"ready",
        "retention_until":timezone.now()+timedelta(days=3),"uploaded_at":timezone.now()})
    PhoneMedia.objects.update_or_create(company=company,recording=rec,defaults={"data":body,"source":"synthetic"})
    return str(call.pk)
