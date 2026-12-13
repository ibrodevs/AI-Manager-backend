"""Queue handlers. Widget confirmation is provided by the rendered visitor."""
from django.db import transaction

from .. import models as m
from ..middleware import set_tenant
from .delivery import Outcome, handler
from .models_inbox import InboxFile, InboxMessage


@handler("inbox.widget_reply")
def widget_delivery(job):
    # It is already available to the authorized visitor poll, not yet seen.
    return Outcome.saved("awaiting_widget_render")


@handler("inbox.provider_reply", external=True)
def provider_delivery(job):
    with transaction.atomic():
        set_tenant(job.company_id)
        m_id=job.payload.get("message_id")
        meta=InboxMessage.objects.filter(company_id=job.company_id,message_id=m_id,delivery_job_id=job.pk).first()
        if not meta:
            return Outcome.blocked("message_missing")
        msg=m.Message.objects.select_related("conversation").filter(company_id=job.company_id,pk=m_id,
            direction="out",author="operator").first()
        if not msg or msg.conversation.company_id!=job.company_id:
            return Outcome.blocked("message_missing")
        active=m.Company.objects.filter(pk=job.company_id,archived_at__isnull=True).exclude(status__in=("closed","suspended")).exists()
        if not active:
            return Outcome.blocked("company_inactive")
        conv=msg.conversation
        from .inbox import customer_opted_out
        if customer_opted_out(conv):
            return Outcome.suppressed("client_opted_out")
        if conv.state!="operator" or str(conv.assignee_id)!=msg.author_id or not m.Membership.objects.filter(
                company_id=job.company_id,user_id=conv.assignee_id,disabled_at__isnull=True,
                removed_at__isnull=True,user__is_active=True,role__in=("owner","admin","staff")).exists():
            return Outcome.blocked("operator_assignment_changed")
        files=list(InboxFile.objects.filter(company_id=job.company_id,message=msg))
    # Do not hold a DB transaction across an approved external call.
    from .channels import dispatch_inbox_message
    return dispatch_inbox_message(job,msg,files)
