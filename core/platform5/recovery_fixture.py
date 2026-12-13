"""Non-empty synthetic row witnesses for backup/restore validation; no disbursements or sends."""
from datetime import timedelta
import uuid
from django.utils import timezone
from core import models as m
from .access_models import PlatformOperationAudit
from .marketing_models import PublicRequest
from .moderation_models import ModerationQueue,ModerationReviewEvent
from .plans_models import CompanyPlanAccess,PlanAccessRevision,PlanVersion
from .support_fixtures import seed_support
from .support_models import SupportReply,SupportFile
def install(company,applicant,staff,supervisor):
    """Called exclusively from seed_platform_fixture in its new synthetic workspace."""
    t=timezone.now()
    ticket=seed_support(company,applicant,staff)
    first=SupportReply.objects.get(company=company,ticket=ticket)
    payload=b'Synthetic retention witness; no customer content.'
    SupportFile.objects.create(company=company,reply=first,filename='synthetic-witness.txt',media_type='text/plain',size=len(payload),content=payload)
    ModerationQueue.objects.create(company=company,state='rejected',revision=1)
    ModerationReviewEvent.objects.create(company=company,actor=supervisor,actor_label='Synthetic review fixture',event='decision',state='rejected',revision=1,note='Отдельный синтетический пример для проверки восстановления.')
    version=PlanVersion.objects.order_by('plan__code','version').first()
    facts=dict(company=company,version=version,active=False,revision=1,starts_at=t,ends_at=t+timedelta(days=3))
    CompanyPlanAccess.objects.create(**facts)
    PlanAccessRevision.objects.create(**facts,reason='Synthetic recovery case 501',actor=supervisor)
    PlatformOperationAudit.objects.create(actor=supervisor,action='fixture.recovery',target_type='company',target_id=str(company.pk),reason='Synthetic recovery case 501',metadata={'synthetic':True})
    PublicRequest.objects.create(id=uuid.uuid5(uuid.NAMESPACE_DNS,'s5-recovery-marketing.example.invalid'),kind='demo',source='demo',contact_email='recovery@example.invalid',name='Вымышленный заявитель проверки',company_name='Synthetic restoration',utm={'utm_source':'synthetic-recovery'},consent_version='isolated-synthetic-v1')
