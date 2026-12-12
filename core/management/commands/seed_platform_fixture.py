"""Fresh synthetic test identities only. Never reset, annotate or import an existing company's users."""
import base64,os,uuid
from django.conf import settings
from django.contrib.auth import get_user_model
from django.contrib.auth.models import Group
from django.contrib.auth.password_validation import validate_password
from django.core.management.base import BaseCommand,CommandError
from django.db import transaction
from django.utils import timezone
from core import models as m
from core.auth import cipher
from core.identity_models import AccountProfile,VerifiedContact
from core.middleware import set_tenant
from core.platform_access import PREFIX
INTERNAL={'MODERATOR':'moderator','MOD_DENIED':'sales','PLATFORM':'platform_owner','ACCESS_OWNER':'platform_owner','ACCESS_STAFF':'support','ACCESS_TARGET':'engineer','SUPPORT_STAFF':'support','PUBLIC':'sales','PUBLIC_DENIED':'engineer'}
TENANT={'MOD_COMPANY':('MOD_COMPANY','owner'),'PLANS':('PLANS','owner'),'ACCESS_TENANT':('ACCESS_TENANT','owner'),'ANALYTICS':('ANALYTICS','owner'),'ANALYTICS_STAFF':('ANALYTICS','staff'),'ANALYTICS_STAFF2':('ANALYTICS','staff'),'ANALYTICS_OTHER':('ANALYTICS_OTHER','admin'),'SUPPORT_CLIENT':('SUPPORT_CLIENT','owner'),'SUPPORT_OTHER':('SUPPORT_OTHER','admin'),'RECOVERY':('RECOVERY','admin')}
MFA=set(INTERNAL)|{r for r,(_,role) in TENANT.items() if role=='owner'}
ROLES=tuple(INTERNAL)+tuple(TENANT)
def address(k):return 's5.'+k.lower().replace('_','.')+'@example.invalid'
def company_id(k):return uuid.uuid5(uuid.NAMESPACE_DNS,'isolated.platform5.'+k.lower()+'.example.invalid')
class Command(BaseCommand):
    help='Seed an empty database or known synthetic-only CI stack. Does not contact external systems.'
    @transaction.atomic
    def handle(self,*args,**options):
        if os.getenv('STAGE5_SYNTHETIC_ONLY')!='1' or settings.COMMUNICATIONS_OUTBOUND_ENABLED or getattr(settings,'ALLOW_OUTBOUND_EMAIL',False):
            raise CommandError('An isolated synthetic DB with external delivery disabled is required.')
        U=get_user_model();allowed=set()
        if settings.DEBUG:
            from core.management.commands.seed_core_fixture import SYNTHETIC,address as s2
            from core.management.commands.seed_business_fixture import ROLES as B,address as s3
            from core.management.commands.seed_communications_fixture import ROLES as C,addr as s4
            allowed={s2(k) for k in SYNTHETIC}|{s3(k) for k in B}|{s4(k) for k in C}|{'demo.owner@example.com'}
        if not settings.DEBUG and os.getenv('STAGE5_INCLUDE_STAGE4_FIXTURES')=='1':
            # Only a newly prepared, pristine stage-four synthetic fixture is accepted.
            from core.management.commands.seed_communications_fixture import ROLES as C,addr as s4,laboratory as s4company
            allowed={s4(k) for k in C}
            if set(U.objects.values_list('username',flat=True))!=allowed or set(m.Company.objects.values_list('pk',flat=True))!={s4company(g) for g in C.values()}:
                raise CommandError('Stage four fixture contents do not match the isolated known identities and company IDs.')
        if U.objects.exclude(username__in=allowed).exists():raise CommandError('A fresh isolated synthetic database is required; existing identities will not be changed.')
        companies={};users={}
        for key in ROLES:
            email=address(key)
            if os.getenv('E2E_S5_'+key+'_EMAIL',email)!=email:raise CommandError('Reserved identity required.')
            p=os.getenv('E2E_S5_'+key+'_PASSWORD') or (os.getenv('PROVISION_PASSWORD') if settings.DEBUG else '')
            if not p or len(p)<(12 if settings.DEBUG else 20):raise CommandError('Synthetic password is missing for '+key)
            validate_password(p)
            u=U.objects.create_user(username=email,email=email,password=p,first_name='Синтетика',last_name=key,is_staff=key in INTERNAL,is_superuser=INTERNAL.get(key)=='platform_owner');users[key]=u
            AccountProfile.objects.create(user=u,terms_version='stage2-v1',terms_accepted_at=timezone.now());VerifiedContact.objects.create(user=u,channel='email',value=email)
            if key in MFA:
                secret=os.getenv('E2E_S5_'+key+'_TOTP','')
                try:valid=len(base64.b32decode(secret))>=20
                except (ValueError,TypeError):valid=False
                if not valid:raise CommandError('Private MFA seed missing for '+key)
                m.MFADevice.objects.create(user=u,encrypted_secret=cipher().encrypt(secret.encode()).decode(),confirmed=True)
            if key in INTERNAL:
                if INTERNAL[key]!='platform_owner':u.groups.add(Group.objects.get(name=PREFIX+INTERNAL[key]))
            else:
                code,role=TENANT[key];cid=company_id(code);set_tenant(cid)
                if code not in companies:
                    name={'MOD_COMPANY':'Stage 5 Moderation Lab','ACCESS_TENANT':'Stage 5 Control Lab','PLANS':'Stage 5 Plans Lab','ANALYTICS':'Stage 5 Analytics Lab'}.get(code,'Stage 5 '+code+' Lab')
                    c=m.Company.objects.create(pk=cid,name=name,status='onboarding' if code=='MOD_COMPANY' else 'active',sphere='polyclinic' if code=='ANALYTICS' else 'service',timezone='Asia/Bishkek',country='KG',contact_email=email)
                    c.organization=m.Organization.objects.create(company=c,name=name);c.save(update_fields=['organization']);companies[code]=c
                m.Membership.objects.create(company=companies[code],user=u,role=role)
        from core.platform5.moderation_fixture import seed_moderation
        from core.platform5.plan_fixture import seed_plan_fixture
        from core.platform5.analytics_fixture import seed_analytics
        seed_moderation(companies['MOD_COMPANY'],users['MOD_COMPANY'])
        set_tenant(companies['PLANS'].pk);seed_plan_fixture(companies['PLANS'],users['PLATFORM'])
        set_tenant(companies['ANALYTICS'].pk);seed_analytics(companies['ANALYTICS'],users['ANALYTICS_STAFF'],users['ANALYTICS_STAFF2'])
        from core.platform5.recovery_fixture import install as recovery
        set_tenant(companies['RECOVERY'].pk);recovery(companies['RECOVERY'],users['RECOVERY'],users['SUPPORT_STAFF'],users['ACCESS_OWNER'])
        self.stdout.write('Stage 5 isolated fixture prepared; no external send or payment.')
