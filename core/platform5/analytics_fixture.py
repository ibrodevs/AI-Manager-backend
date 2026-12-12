"""Synthetic analytics cohort: separate branches, staff and midnight exclusion."""
from datetime import datetime, timedelta
from zoneinfo import ZoneInfo

from django.db import transaction
from core import models as m
from core.business_clinic_models import ClinicDoctor, ClinicEvent, ClinicRoom, ClinicSpecialty, ClinicTicket
from core.communications.models_inbox import InboxAction, InboxThread
from core.communications.models_phone import PhoneLeg
from core.middleware import set_tenant

DAY = "2024-11-06"
NORTH = "Аналитика Север"
SOUTH = "Аналитика Юг"


def local(co, hour=10, minute=0):
    return datetime(2024,11,6,hour,minute,tzinfo=ZoneInfo(co.timezone))


@transaction.atomic
def seed_analytics(company, employee, other_employee=None):
    """Call only in a disposable synthetic DB. No identity tokens created or printed."""
    set_tenant(company.pk)
    if m.Branch.objects.filter(company=company,name__in=(NORTH,SOUTH)).exists():
        raise RuntimeError("Analytics synthetic cohort already exists; existing data not overwritten.")
    second=other_employee or employee
    north=m.Branch.objects.create(company=company,name=NORTH)
    south=m.Branch.objects.create(company=company,name=SOUTH)
    def call(branch,actor,number,start,seconds,reason,direction,*,missed=False,transferred=False):
        n=m.PhoneNumber.objects.create(company=company,branch=branch,e164=number)
        c=m.Call.objects.create(company=company,number=n,caller="+12025550152",started_at=start,
            connected_at=None if missed else start+timedelta(seconds=3),ended_at=start+timedelta(seconds=seconds),
            duration_s=seconds,state="ended",end_reason=reason,outcome="missed" if missed else "lead_created",assignee=actor,transferred=transferred)
        if direction:
            PhoneLeg.objects.create(company=company,call=c,direction=direction,source="synthetic")
        return c
    at=local(company)
    # Derive virtual test-number suffix from the tenant to avoid global unique collisions.
    base=str(company.pk.int % 1_000_000).zfill(6)
    first=call(north,employee,"+1202"+base+"1",at,120,"completed","inbound",transferred=True)
    call(north,employee,"+1202"+base+"2",at+timedelta(minutes=15),0,"no_answer","inbound",missed=True)
    call(south,second,"+1202"+base+"3",at+timedelta(hours=1),60,"hangup","outbound")
    call(south,second,"+1202"+base+"4",(at+timedelta(days=1)).replace(hour=0),45,"completed",None)

    chat=m.Conversation.objects.create(company=company,channel="widget",state="closed",assignee=employee,created_at=at,external_id="s5-analytics-north")
    neighbor=m.Conversation.objects.create(company=company,channel="telegram",state="operator",assignee=second,created_at=at,external_id="s5-analytics-south")
    def lead(no,name,branch,actor,**fields):
        return m.Lead.objects.create(company=company,number=no,title=name,type="consultation",branch=branch,assignee=actor,created_at=at,**fields)
    a=lead(1,"Synthetic linked call",north,employee,source="call",source_id=first.pk,status="won",closed_at=at+timedelta(seconds=600))
    b=lead(2,"Synthetic linked chat",north,employee,source="chat",source_id=chat.pk,status="waiting")
    lead(3,"Synthetic overdue",north,employee,source="manual",status="in_progress",due_at=at+timedelta(hours=1))
    d=lead(4,"Synthetic other branch",south,second,source="manual",status="new")
    InboxThread.objects.create(company=company,channel="widget",conversation=chat,thread_key=chat.external_id,lead=b)
    InboxThread.objects.create(company=company,channel="telegram",conversation=neighbor,thread_key=neighbor.external_id)
    def msg(conv,direction,author,ts):
        return m.Message.objects.create(company=company,conversation=conv,direction=direction,author=author,
            author_id=str(employee.pk) if direction=="out" else "",body="Synthetic analytics event",created_at=ts)
    msg(chat,"in","client",at)
    msg(chat,"out","operator",at+timedelta(minutes=5))
    msg(chat,"in","client",at+timedelta(minutes=10))
    msg(neighbor,"in","client",at)
    InboxAction.objects.create(company=company,conversation=chat,actor=employee,kind="take",created_at=at)
    InboxAction.objects.create(company=company,conversation=chat,actor=employee,kind="close",created_at=at+timedelta(minutes=30))
    for branch,entry,name in ((north,a,"North scheduled"),(north,None,"North unattributed"),(south,d,"South scheduled")):
        r=m.Resource.objects.create(company=company,branch=branch,name=name)
        m.Appointment.objects.create(company=company,resource=r,lead=entry,starts_at=at+timedelta(hours=2),ends_at=at+timedelta(hours=2,minutes=20),status="booked")
    if company.sphere in ("clinic","polyclinic"):
        physician=m.Resource.objects.create(company=company,branch=north,name="Синтетический врач",kind="clinic_doctor")
        room=m.Resource.objects.create(company=company,branch=north,name="Синтетический кабинет",kind="clinic_room")
        s=ClinicSpecialty.objects.create(company=company,name="Синтетическая специальность")
        rm=ClinicRoom.objects.create(company=company,branch=north,resource=room,name="Синтетический кабинет")
        doc=ClinicDoctor.objects.create(company=company,resource=physician,room=rm,specialty=s,name="Синтетический врач")
        t=m.Ticket.objects.create(company=company,doctor=doc.name,specialty=s.name,starts_at=at,opens_at=at-timedelta(days=1),status="taken")
        holds=[m.Appointment.objects.create(company=company,resource=r,starts_at=at,ends_at=at+timedelta(minutes=20),status="booked") for r in (physician,room)]
        row=ClinicTicket.objects.create(company=company,ticket=t,doctor=doc,state="confirmed",appointment=holds[0],room_appointment=holds[1])
        ClinicEvent.objects.create(company=company,ticket=row,kind="waitlist.offer",occurred_at=at-timedelta(minutes=30),delivery="recorded_no_provider")
    return {"north":north,"south":south}
