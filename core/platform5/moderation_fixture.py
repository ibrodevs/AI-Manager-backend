"""Stage 5 synthetic applicant: real published stage-three knowledge, no active external services."""
from types import SimpleNamespace
from core import models as m,services as s
from core.management.commands.seed_business_fixture import related_rows,HOURS
from core.business_onboarding_models import AssistantConfigurationVersion,BusinessOnboarding
from core.middleware import set_tenant
def seed_moderation(company,owner):
    set_tenant(company.pk);company.hours=HOURS;company.save(update_fields=['hours'])
    related_rows('ONBOARDING',company)
    ctx=SimpleNamespace(company=company,user=owner,member=m.Membership.objects.get(company=company,user=owner),META={})
    s.publish(ctx)
    AssistantConfigurationVersion.objects.create(company=company,version=1,configuration={'mode':'off'},actor=owner)
    BusinessOnboarding.objects.create(company=company,current_step=11,connection_plan={'telephony':'later','channels':[]})
