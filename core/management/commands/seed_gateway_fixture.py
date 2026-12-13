"""Provision ONLY reserved identities/consents on a new, isolated synthetic PostgreSQL database."""
import base64
import json
import os
from datetime import timedelta
from pathlib import Path
from types import SimpleNamespace
from uuid import NAMESPACE_DNS, uuid5

from django.conf import settings
from django.contrib.auth import get_user_model
from django.contrib.auth.password_validation import validate_password
from django.core.management.base import BaseCommand, CommandError
from django.db import connection, transaction
from django.utils import timezone

from core import models as m, services
from core.auth import cipher
from core.business_clinic_models import ClinicSpecialty
from core.gateway6.models import GatewayConsent, GatewayTenantPolicy
from core.identity_models import AccountProfile, VerifiedContact
from core.management.commands.seed_business_fixture import HOURS, related_rows
from core.middleware import set_tenant
from core.platform5.plans_models import CompanyPlanAccess, PlanAccessRevision, PlanDefinition, PlanVersion

ADDRESS = 's6.gateway.owner@example.invalid'
COMPANY = uuid5(NAMESPACE_DNS, 'isolated.gateway6.tenant.example.invalid')
CASES = ('local', 'published', 'reserve')
def assert_fresh():
    if (connection.vendor != 'postgresql' or os.getenv('STAGE6_SYNTHETIC_ONLY') != '1'
            or not getattr(settings, 'GATEWAY6_SYNTHETIC_ENABLED', False)
            or settings.COMMUNICATIONS_OUTBOUND_ENABLED or getattr(settings,'ALLOW_OUTBOUND_EMAIL',False)):
        raise CommandError('A new explicitly isolated PostgreSQL DB with all outbound switched off is required.')
    from core.management.commands.seed_core_fixture import SYNTHETIC,address as a2
    from core.management.commands.seed_business_fixture import ROLES as r3,address as a3
    from core.management.commands.seed_communications_fixture import ROLES as r4,addr as a4
    from core.management.commands.seed_platform_fixture import ROLES as r5,address as a5
    allowed = {a4(k) for k in r4}|{a5(k) for k in r5}
    if settings.DEBUG:
        allowed |= {a2(k) for k in SYNTHETIC}|{a3(k) for k in r3}|{'demo.owner@example.com'}
    U = get_user_model()
    # Existing real or previously seeded identities are never reused or modified.
    if U.objects.exclude(username__in=allowed).exists() or m.Company.objects.filter(pk=COMPANY).exists():
        raise CommandError('Unexpected or previously seeded accounts: refusing to provision.')
    from core.management.commands.seed_communications_fixture import laboratory, ROLES as groups
    from core.management.commands.seed_platform_fixture import TENANT, company_id
    companies = {laboratory(g) for g in groups.values()}|{company_id(code) for code,_ in TENANT.values()}
    if not settings.DEBUG and m.Company.objects.exclude(pk__in=companies).exists():
        raise CommandError('Unknown persisted companies; use a fresh isolated database.')

class Command(BaseCommand):
    help = 'Create reserved Stage 6 test company, signed-in owner, genuine published snapshot, consented conversations and plan. No providers.'
    def add_arguments(self, parser):
        parser.add_argument('--manifest', required=True, help='New private file for fixture object IDs only.')
    @transaction.atomic
    def handle(self, *args, **options):
        assert_fresh()
        manifest=Path(options['manifest'])
        if manifest.exists(): raise CommandError('Refusing to overwrite an existing manifest.')
        email=os.environ.get('E2E_S6_OWNER_EMAIL',ADDRESS)
        passwd=os.environ.get('E2E_S6_OWNER_PASSWORD') or (os.environ.get('PROVISION_PASSWORD') if settings.DEBUG else '')
        seed=os.environ.get('E2E_S6_OWNER_TOTP','')
        if email != ADDRESS or not passwd or len(passwd)<(12 if settings.DEBUG else 20):
            raise CommandError('Private reserved Stage 6 identity required.')
        validate_password(passwd)
        try:
            if len(base64.b32decode(seed))<20:raise ValueError
        except (ValueError,TypeError):raise CommandError('Private unique fixture authenticator required.') from None
        user=get_user_model().objects.create_user(username=email,email=email,password=passwd)
        VerifiedContact.objects.create(user=user,channel='email',value=email)
        AccountProfile.objects.create(user=user,terms_version='stage2-v1',terms_accepted_at=timezone.now())
        m.MFADevice.objects.create(user=user,encrypted_secret=cipher().encrypt(seed.encode()).decode(),confirmed=True)
        set_tenant(COMPANY)
        c=m.Company.objects.create(pk=COMPANY,name='Stage 6 Gateway Lab',sphere='polyclinic',status='active',ai_mode='off',
            timezone='Asia/Bishkek',country='KG',contact_email=email,hours=HOURS)
        c.organization=m.Organization.objects.create(company=c,name=c.name);c.save(update_fields=['organization'])
        member=m.Membership.objects.create(company=c,user=user,role='owner')
        q=SimpleNamespace(company=c,user=user,member=member,META={})
        related_rows('ONBOARDING',c)
        # A real, empty clinic directory is needed to exercise the normal
        # consent-based waitlist. Never widen this capability on service tenants.
        specialty = ClinicSpecialty.objects.create(company=c, name='Синтетическая специальность')
        staff=m.Staff.objects.get(company=c);service=m.Service.objects.get(company=c)
        staff.service_ids=[str(service.pk)];staff.save(update_fields=['service_ids'])
        resource=m.Resource.objects.create(company=c,branch=staff.branch,staff=staff,name='Тестовый специалист')
        m.KnowledgeEntry.objects.create(company=c,kind='rule',title='Разрешённый порядок записи',body='Сначала выберите свободное время.',assistant_allowed=True)
        m.KnowledgeEntry.objects.create(company=c,kind='rule',title='Закрытая заметка',body='Служебная заметка синтетического стенда.',assistant_allowed=False)
        m.AssistantConfigurationVersion.objects.create(company=c,version=1,configuration={'mode':'booking','primaryLanguage':'ru','tone':'neutral'},actor=user)
        services.publish(q)
        now=timezone.now(); plan=PlanDefinition.objects.create(code='s6-offline')
        version=PlanVersion.objects.create(plan=plan,version=1,label='Внутренний синтетический',state='draft',author=user,limits={
            'features':['crm','calendar','clinic','inbox','phone','widget'],'channels':['widget'],'assistantModes':['booking'],'apiAccess':True,
            'dialogs':12,'users':2,'minutes':0,'numbers':0,'lines':0,'branches':1,'integrations':[]})
        access={'company':c,'version':version,'active':True,'starts_at':now-timedelta(minutes=1),'ends_at':now+timedelta(days=14)}
        CompanyPlanAccess.objects.create(**access)
        PlanAccessRevision.objects.create(**access,revision=1,actor=user,reason='Isolated offline validation; no charging.')
        GatewayTenantPolicy.objects.create(company=c,synthetic_enabled=True)
        case_map={}
        for key in CASES:
            # The approver pre-authorizes one future synthetic dialog. Only the
            # normal authenticated gateway start can consume it via Inbox.
            grant = GatewayConsent.objects.create(company=c,conversation=None,allow_create_dialog=True,
                granted_by=user,expires_at=access['ends_at'])
            case_map[key] = str(grant.pk)
        payload={'contractVersion':1,'companyId':str(c.pk),'resourceId':str(resource.pk),'serviceId':str(service.pk),
                 'timezone':c.timezone,'consents':case_map,'specialtyId':str(specialty.pk)}
        def emit_file():
            fd=os.open(manifest,os.O_CREAT|os.O_EXCL|os.O_WRONLY,0o600)
            with os.fdopen(fd,'w') as fp: json.dump(payload,fp)
        transaction.on_commit(emit_file)
        self.stdout.write('Isolated synthetic owner, published knowledge, assigned non-public plan and three scoped dialog consents provisioned (no conversations pre-created); no external sends.')
