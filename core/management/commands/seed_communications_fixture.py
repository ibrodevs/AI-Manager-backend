"""Create only the stage-four disposable fixture. No external network, phone or mail services."""
import base64
import os
import uuid
from django.conf import settings
from django.contrib.auth import get_user_model
from django.contrib.auth.password_validation import validate_password
from django.core.management.base import BaseCommand, CommandError
from django.db import transaction
from django.utils import timezone
from core import models as m
from core.auth import cipher
from core.middleware import set_tenant
from core.identity_models import AccountProfile, VerifiedContact
from core.communications.inbox import ingest
from core.communications.widget import seed_widget
from core.communications.phone_fixture import seed_phone_fixture

ROLES={'PHONE':'PHONE','SYNC':'SYNC','CHANNELS':'CHANNELS','WIDGET':'WIDGET','WIDGET_STAFF':'WIDGET','INBOX':'INBOX','INBOX_STAFF':'INBOX','INBOX_STAFF2':'INBOX','OTHER':'OTHER','NOTIFICATIONS':'NOTIFICATIONS','CLINIC':'CLINIC'}
OWNERS={'PHONE','SYNC','CHANNELS','WIDGET','NOTIFICATIONS'}
PUBLIC_WIDGET_ID='d47e626f-6ad0-5bbe-9941-3646e199e3b0'
def addr(key):return 's4.'+key.lower().replace('_','.')+'@example.invalid'
def laboratory(key):return uuid.uuid5(uuid.NAMESPACE_DNS,'all-manager.stage4.'+key.lower()+'.example.invalid')
class Command(BaseCommand):
    help='Install a new, synthetic Stage 4 communications laboratory without reusing existing accounts.'
    @transaction.atomic
    def handle(self,*args,**kwargs):
        if os.getenv('STAGE4_SYNTHETIC_ONLY')!='1':raise CommandError('Explicit stage-four synthetic guard required.')
        if settings.COMMUNICATIONS_OUTBOUND_ENABLED:raise CommandError('External delivery must be disabled.')
        U=get_user_model()
        known=set()
        if settings.DEBUG:
            from core.management.commands.seed_core_fixture import SYNTHETIC,address as core_address
            from core.management.commands.seed_business_fixture import ROLES as oldroles,address as s3_addr
            known={core_address(k) for k in SYNTHETIC}|{s3_addr(k) for k in oldroles}|{'demo.owner@example.com'}
        if U.objects.exclude(username__in=known).exists():raise CommandError('Fresh disposable database required; will not modify existing accounts.')
        companies={};members={}
        for key,group in ROLES.items():
            email=addr(key)
            if os.getenv('E2E_S4_'+key+'_EMAIL',email)!=email:raise CommandError('Only reserved example.invalid identities allowed.')
            pw=os.getenv('E2E_S4_'+key+'_PASSWORD') or (os.getenv('PROVISION_PASSWORD') if settings.DEBUG else '')
            if not pw or len(pw)<(12 if settings.DEBUG else 20):raise CommandError('Private synthetic password missing: '+key)
            validate_password(pw);u=U.objects.create_user(username=email,email=email,password=pw,first_name='Синтетика',last_name=key)
            VerifiedContact.objects.create(user=u,channel='email',value=email);AccountProfile.objects.create(user=u,terms_version='stage2-v1',terms_accepted_at=timezone.now())
            if key in OWNERS:
                sec=os.getenv('E2E_S4_'+key+'_TOTP','')
                try:
                    valid=len(base64.b32decode(sec,casefold=False))>=20
                except (ValueError,TypeError):valid=False
                if not valid:raise CommandError('Private synthetic authenticator missing: '+key)
                m.MFADevice.objects.create(user=u,encrypted_secret=cipher().encrypt(sec.encode()).decode(),confirmed=True)
            cid=laboratory(group);set_tenant(cid)
            if group not in companies:
                c=m.Company.objects.create(id=cid,name='Stage 4 Widget Lab' if group=='WIDGET' else 'Stage 4 '+group+' Lab',sphere='polyclinic' if group=='CLINIC' else 'service',status='active',timezone='Asia/Bishkek',country='KG')
                org=m.Organization.objects.create(company=c,name=c.name);c.organization=org;c.save(update_fields=['organization']);companies[group]=c
            c=companies[group]
            role='owner' if key in OWNERS else 'staff' if key in {'INBOX_STAFF','INBOX_STAFF2'} else 'admin'
            m.Membership.objects.create(company=c,user=u,role=role,permissions={'integrations':True,'chats':True} if role=='admin' else {});members[key]=u
        c=companies['WIDGET'];set_tenant(c.pk)
        origin=os.getenv('STAGE4_WIDGET_ORIGIN','')
        if not origin:raise CommandError('An explicit approved test-site origin is required.')
        seed_widget(c,uuid.UUID(os.getenv('E2E_S4_WIDGET_ID',PUBLIC_WIDGET_ID)),[origin])
        c=companies['INBOX'];set_tenant(c.pk)
        person=m.Contact.objects.create(company=c,name='Синтетический клиент Inbox',phone='+12025550184',channels=['widget'])
        ingest(c.pk,'widget','synthetic-stage4-inbox','synthetic-stage4-inbox-event','Проверочное сообщение Inbox',contact_id=person.pk)
        c=companies['PHONE'];set_tenant(c.pk);seed_phone_fixture(c,members['PHONE'])
        c=companies['SYNC'];set_tenant(c.pk)
        m.Lead.objects.create(id=uuid.uuid5(uuid.NAMESPACE_DNS,'sync-lead-4.example.invalid'),company=c,number=1,title='Синтетическая заявка для сопоставления',type='other',status='new')
        self.stdout.write('Stage 4 synthetic fixture prepared. No external delivery or provider calls.')
