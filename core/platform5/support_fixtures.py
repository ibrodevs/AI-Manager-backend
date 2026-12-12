"""Optional offline fixture; only synthetic caller-provisioned accounts."""
import os
from uuid import uuid5, NAMESPACE_DNS
from django.db import transaction
from django.utils import timezone

from ..middleware import set_tenant
from .support import CONSENT_VERSION,sync_index,write_reply
from .support_models import SupportTicket


@transaction.atomic
def seed_support(client_company,requester,specialist=None):
    if (os.getenv("STAGE5_SYNTHETIC_ONLY")!="1" or not requester.email.endswith("@example.invalid")
            or specialist and not specialist.email.endswith("@example.invalid")):
        raise ValueError("Use only a reserved synthetic fixture account.")
    set_tenant(client_company.pk)
    key=uuid5(NAMESPACE_DNS,"stage5-support-fixture.example.invalid")
    pk=uuid5(NAMESPACE_DNS,str(client_company.pk)+":stage5-support")
    ticket,created=SupportTicket.objects.get_or_create(company=client_company,pk=pk,defaults={
        "subject":"Синтетический исторический тикет","priority":"normal","category":"technical",
        "requester":requester,"specialist":specialist,"consent_at":timezone.now(),"consent_version":CONSENT_VERSION,
        "touched_at":timezone.now()})
    if created:
        write_reply(ticket,requester,"client",{"requestId":key,"body":"Вымышленное обращение для проверки истории."},initial=True)
    sync_index(ticket)
    return ticket
