"""Only create new reserved identities and isolated companies for explicit automated UAT.

This is never invoked on application startup. No operations reset users, reuse tenant
data, send messages, call providers, or enable the demo login shortcut.
"""
import base64
import os
from uuid import NAMESPACE_DNS, uuid5

from django.conf import settings
from django.contrib.auth import get_user_model
from django.contrib.auth.password_validation import validate_password
from django.core.management.base import BaseCommand, CommandError
from django.db import transaction
from django.utils import timezone

from core import models as m
from core.auth import cipher
from core.identity_models import AccountProfile, VerifiedContact
from core.middleware import set_tenant
from core.services import BLOCKS

ROLES = ("ONBOARDING","KNOWLEDGE","CRM","CRM_STAFF","CALENDAR","CLINIC","OTHER")
OWNERS = {"ONBOARDING","KNOWLEDGE"}
WEEK = ("mon","tue","wed","thu","fri","sat","sun")
HOURS = {day:[{"start":"08:00","end":"18:00"}] for day in WEEK}
def address(role): return "s3."+role.lower().replace("_",".")+"@example.invalid"
def fixture_id(role): return uuid5(NAMESPACE_DNS,"stage3."+role.lower()+".example.invalid")

def related_rows(role, c):
    if role == "OTHER":
        m.KnowledgeEntry.objects.create(company=c,kind="rule",title="Внутренний пример соседней компании",
            category="Синтетика",body="Не предназначено для публикации.",assistant_allowed=False)
        return
    if role not in {"ONBOARDING","CLINIC","CALENDAR"}: return
    b=m.Branch.objects.create(company=c,name="Главный филиал",address="Синтетический адрес 1",hours=HOURS)
    if role=="CLINIC":
        for name,phone in (("Синтетика Один","+12025550121"),("Синтетика Два","+12025550122")):
            m.Contact.objects.create(company=c,name=name,phone=phone)
        return
    if role=="CALENDAR":
        st=m.Staff.objects.create(company=c,branch=b,name="S3 Calendar Specialist",hours=HOURS)
        m.Resource.objects.create(company=c,name=st.name,branch=b,staff=st)
        sv=m.Service.objects.create(company=c,name="S3 Calendar Service",duration_min=45,
            price_type="after_inspection",branch_ids=[str(b.pk)],staff_ids=[str(st.pk)])
        st.service_ids=[str(sv.pk)];st.save(update_fields=["service_ids"])
        m.Contact.objects.create(company=c,name="S3 Calendar Contact",phone="+12025550123")
        return
    st=m.Staff.objects.create(company=c,branch=b,name="Специалист синтетического стенда",hours=HOURS)
    m.Service.objects.create(company=c,name="Синтетическая услуга",price_type="exact",price_min=30000,duration_min=30,
        staff_ids=[str(st.pk)],branch_ids=[str(b.pk)])
    for i in range(10):
        m.Faq.objects.create(company=c,question=f"Синтетический вопрос {i+1}?",short_answer="Уточнить у сотрудника.")
    fields={}
    for block in BLOCKS:
        for f in block["fields"]:
            if f["level"]!="required":continue
            fields[f["key"]]=(["Образец"] if f["kind"]=="list" else (f.get("options") or ["Синтетический ответ"])[0])
    fields.update({"company.name":c.name,"company.name_stress":"СинтЕтика","company.sphere":c.sphere,
        "company.description":"Синтетический сервис для проверки мастера настройки.",
        "branch.address":b.address,"branch.hours":{d:[["08:00","18:00"]] for d in WEEK},"branch.phones":["+12025550124"],
        "style.greeting":"Здравствуйте. Это тестовая компания.","style.languages":["ru"],"handoff.how":"callback",
        "client.required":["Способ связи"],"payment.methods":["Наличные на месте"],"stop.never_promise":["Гарантированный результат"]})
    m.Questionnaire.objects.create(company=c,status="draft",version=1,fields=fields)

class Command(BaseCommand):
    help="Install only reserved synthetic Stage 3 fixtures on a fresh disposable database."
    @transaction.atomic
    def handle(self,*args,**kwargs):
        if os.getenv("STAGE3_SYNTHETIC_ONLY")!="1":
            raise CommandError("Stage3 synthetic-only marker required.")
        U=get_user_model()
        stage2={"s2."+k+"@example.invalid" for k in ("owner","staff","identity","platform","engineer","legacy.staff","legacy.admin","legacy.accountant")}
        allowed_existing=stage2|({"demo.owner@example.com"} if settings.DEBUG else set())
        if U.objects.exclude(username__in=allowed_existing).exists():
            raise CommandError("Unexpected or previous users; refusing to alter any existing account. Use a fresh synthetic DB.")
        companies={}
        for role in ROLES:
            email=address(role)
            if os.getenv("E2E_S3_"+role+"_EMAIL", email)!=email: raise CommandError("Only reserved synthetic addresses are accepted.")
            passwd=os.getenv("E2E_S3_"+role+"_PASSWORD") or (os.getenv("PROVISION_PASSWORD") if settings.DEBUG else "")
            if not passwd or len(passwd)<(12 if settings.DEBUG else 20):raise CommandError("Private synthetic password is required: "+role)
            validate_password(passwd)
            u=U.objects.create_user(username=email,email=email,password=passwd,first_name="Синтетика",last_name=role)
            VerifiedContact.objects.create(user=u,channel="email",value=email)
            AccountProfile.objects.create(user=u,terms_version="stage2-v1",terms_accepted_at=timezone.now())
            if role in OWNERS:
                seed=os.getenv("E2E_S3_"+role+"_TOTP","").strip().upper()
                try:
                    if len(base64.b32decode(seed,casefold=False))<20:raise ValueError
                except (ValueError, TypeError):
                    raise CommandError("A unique private synthetic authenticator is required: "+role) from None
                m.MFADevice.objects.create(user=u,encrypted_secret=cipher().encrypt(seed.encode()).decode(),confirmed=True)
            company_role="CRM" if role=="CRM_STAFF" else role
            cid=fixture_id(company_role);set_tenant(cid)
            if company_role not in companies:
                c=m.Company.objects.create(id=cid,name="S3 "+company_role+" — синтетика",
                    sphere="polyclinic" if role=="CLINIC" else "service",
                    timezone="Asia/Bishkek",country="" if role=="ONBOARDING" else "KG",
                    status="onboarding" if role=="ONBOARDING" else "active",
                    hours=HOURS,contact_email="" if role=="ONBOARDING" else email)
                org=m.Organization.objects.create(company=c,name=c.name)
                c.organization=org;c.save(update_fields=["organization"]);companies[company_role]=c
                related_rows(company_role,c)
            c=companies[company_role]
            m.Membership.objects.create(company=c,user=u,role="owner" if role in OWNERS else "staff" if role=="CRM_STAFF" else "admin")
        self.stdout.write("Created seven synthetic identities in six separate test companies. No provider calls.")
