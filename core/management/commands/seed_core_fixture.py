"""Install fixed, non-contactable synthetic identities on a disposable test DB only."""
import os
from uuid import uuid4

from django.conf import settings
from django.contrib.auth import get_user_model
from django.contrib.auth.password_validation import validate_password
from django.core.management.base import BaseCommand, CommandError
from django.db import transaction
from django.utils import timezone
from core import models as m
from core.middleware import set_tenant

SYNTHETIC = ("owner", "staff", "identity", "platform", "engineer", "legacy.staff", "legacy.admin", "legacy.accountant")
def address(key):
    return "s2." + key + "@example.invalid"


class Command(BaseCommand):
    help = "Create explicitly synthetic verified fixtures. Never sends contact challenges, changes existing users or resets MFA."

    def add_arguments(self, parser):
        parser.add_argument("--legacy-cabinet", action="store_true", help="Local CI only: attach the three legacy roles to seed_demo.")
        parser.add_argument("--include-platform", action="store_true", help="Also create the isolated synthetic platform owner.")

    @transaction.atomic
    def handle(self, *args, **opts):
        from core.identity_models import VerifiedContact, AccountProfile
        if os.getenv("STAGE2_SYNTHETIC_ONLY") != "1":
            raise CommandError("STAGE2_SYNTHETIC_ONLY=1 required for a dedicated disposable database.")
        legacy = opts["legacy_cabinet"]
        if legacy and not settings.DEBUG:
            raise CommandError("Legacy cabinet fixtures require local DEBUG and seed_demo.")
        U=get_user_model()
        allowed=[address(x) for x in SYNTHETIC]
        if legacy:
            allowed.append("demo.owner@example.com")
        if U.objects.exclude(username__in=allowed).exists():
            raise CommandError("Unexpected users: refusing to modify this database. Use a new empty synthetic database.")
        role_company=None
        if legacy:
            demo=U.objects.filter(username="demo.owner@example.com").first()
            if not demo: raise CommandError("Run seed_demo on the fresh local DB first.")
            # Management process may be a restricted migrator; set the user's RLS scope.
            from django.db import connection
            if connection.vendor == "postgresql":
                with connection.cursor() as cursor:
                    cursor.execute("SELECT set_config('app.user_id',%s,true)",[str(demo.pk)])
            row=m.Membership.objects.filter(user=demo, role="owner").values_list("company_id",flat=True).first()
            if not row: raise CommandError("The local synthetic demo tenant is missing.")
            set_tenant(row); role_company=m.Company.objects.get(pk=row)
        keys=["owner","staff","identity"]+(["platform","engineer"] if opts["include_platform"] else [])+(["legacy.staff","legacy.admin","legacy.accountant"] if legacy else [])
        for key in keys:
            email=address(key)
            if U.objects.filter(username=email).exists():
                raise CommandError("Fixture already exists: no existing identity or MFA will be overwritten; use a fresh DB.")
            env="E2E_CORE_"+key.upper().replace(".","_")+"_PASSWORD"
            password=os.getenv(env) or (os.getenv("PROVISION_PASSWORD") if settings.DEBUG else "")
            if not password or len(password) < (12 if settings.DEBUG else 20):
                raise CommandError(f"Set a strong {env} in the private environment.")
            validate_password(password)
            u=U.objects.create_user(username=email,email=email,password=password,
                first_name="Synthetic",last_name=key,is_staff=key in ("platform","engineer"),is_superuser=key=="platform")
            VerifiedContact.objects.create(user=u,channel="email",value=email)
            AccountProfile.objects.create(user=u,terms_version="stage2-v1",terms_accepted_at=timezone.now())
            if key=="identity":
                cid=uuid4(); set_tenant(cid)
                company=m.Company.objects.create(id=cid,name="Synthetic identity workspace")
                m.Membership.objects.create(user=u, company=company,role="owner")
            elif key.startswith("legacy."):
                set_tenant(role_company.pk)
                m.Membership.objects.create(user=u, company=role_company,role=key.split(".")[-1])
        self.stdout.write(self.style.SUCCESS(f"Created {len(keys)} reserved synthetic identities; no messages sent."))
