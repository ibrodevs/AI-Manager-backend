"""Actual scoped plan limits. Unassigned legacy companies retain previous behavior."""
from datetime import timedelta

from django.db import transaction
from django.db.models import Case, F, Sum, When
from django.utils import timezone
from rest_framework.exceptions import APIException

from .. import models as m
from .plans_models import CompanyPlanAccess


QUOTA_KEYS=("users","branches","numbers","lines","minutes","dialogs")
FEATURES=("crm","calendar","clinic","inbox","phone","widget")
CHANNELS=("widget","telegram","whatsapp","instagram","facebook","vk","phone","email")
ASSISTANT_MODES=("off","leads","consult","consultation","booking","semi","human","all_human","leads_only","on")
INTEGRATIONS=("google_calendar","google_sheets","amocrm","bitrix24","yclients","altegio","medical","external_rest","webhook","one_c","postgres")
OPEN_STATES=("received","connecting","active","transferring")


class PlanDenied(APIException):
    status_code=403
    default_code="plan_access_denied"
    default_detail="Доступ компании по тарифу отключён."


class QuotaExceeded(APIException):
    status_code=409
    default_code="plan_limit_reached"
    default_detail="Достигнут лимит тарифа."


def current(company_id, *, lock=False):
    if lock:
        if not transaction.get_connection().in_atomic_block:
            raise RuntimeError("Plan admission must be part of the same write transaction")
        m.Company.objects.select_for_update().filter(pk=company_id).get()
    return CompanyPlanAccess.objects.select_related("version","version__plan").filter(company_id=company_id).first()


def is_active(access, now=None):
    now=now or timezone.now()
    return bool(access and access.active and access.starts_at <= now < access.ends_at)


def numbers_used(company_id):
    return m.PhoneNumber.objects.filter(company_id=company_id).count()


def active_lines(company_id):
    from ..communications.models_phone import PhoneLeg
    open_calls=m.Call.objects.filter(company_id=company_id,state__in=OPEN_STATES)
    pending=PhoneLeg.objects.filter(company_id=company_id,route_state__in=("queued","callback","finished")).values_list("call_id",flat=True)
    return open_calls.exclude(pk__in=pending).count()


def billed_minutes(company_id, access):
    q=m.Call.objects.filter(company_id=company_id,started_at__gte=access.starts_at,started_at__lt=access.ends_at)
    used=q.aggregate(total=Sum(Case(When(billed_seconds__gt=0,then=F("billed_seconds")),default=F("duration_s"))))
    return (used["total"] or 0)/60


def dialog_count(company_id, access):
    recent={}
    result=0
    rows=m.Conversation.objects.filter(company_id=company_id,created_at__gte=access.starts_at,created_at__lt=access.ends_at)
    for channel, contact_id, external_id, identifier, created in rows.order_by("created_at","pk").values_list(
            "channel","contact_id","external_id","id","created_at").iterator():
        key=(channel,contact_id or external_id or identifier)
        before=recent.get(key)
        if not before or created-before>=timedelta(hours=24):
            result+=1
            recent[key]=created
    return result


def measured(company_id, access, resource):
    if resource=="users": return m.Membership.objects.filter(company_id=company_id,disabled_at=None,removed_at=None).count()
    if resource=="branches": return m.Branch.objects.filter(company_id=company_id,archived_at=None).count()
    if resource=="numbers": return numbers_used(company_id)
    if resource=="lines": return active_lines(company_id)
    if resource=="minutes": return billed_minutes(company_id,access)
    if resource=="dialogs": return dialog_count(company_id,access)
    raise ValueError("Unknown resource quota")


def quotas(company_id, access):
    if not access:
        return {}
    results={}
    for key in QUOTA_KEYS:
        limit=access.version.limits.get(key)
        used=measured(company_id,access,key)
        threshold=100 if limit and used>=limit else 80 if limit and used>=limit*.8 else None
        results[key]={"used":used,"limit":limit,"threshold":threshold}
    return results


def ensure_access(company_id, *, lock=False):
    access=current(company_id,lock=lock)
    if access and not is_active(access):
        raise PlanDenied()
    return access


def ensure_limit(company_id, resource, *, lock=True, access=None):
    access=access or ensure_access(company_id,lock=lock)
    if access:
        limit=access.version.limits.get(resource)
        if limit is not None and measured(company_id,access,resource)>=limit:
            raise QuotaExceeded({"detail":"Достигнут лимит тарифа.","resource":resource,"limit":str(limit)},
                                code="plan_limit_reached")
    return access


def check_request_entitlement(company_id, request):
    access = ensure_access(company_id)
    if not access:
        return
    path = request.path
    mapping = {
        "crm": ("/api/v1/business/crm/","/api/v1/contacts/","/api/v1/leads/"),
        "calendar": ("/api/v1/business/calendar/","/api/v1/appointments/","/api/v1/resources/"),
        "clinic": ("/api/v1/business/clinic/","/api/v1/tickets/","/api/v1/waitlist/"),
        "inbox": ("/api/v1/communications/inbox/",),
        "phone": ("/api/v1/communications/phone/",),
    }
    command_map={
        "createContact":"crm","updateContact":"crm","createLead":"crm","updateLead":"crm","bulkUpdateLeads":"crm",
        "createAppointment":"calendar","moveAppointment":"calendar","updateAppointment":"calendar",
        "addToWaitlist":"clinic","sendMessage":"inbox","createLeadFromConversation":"inbox",
    }
    feature = command_map.get(path.rstrip("/").split("/")[-1]) if path.startswith("/api/v1/commands/") else None
    if not feature:
        feature = next((key for key,prefixes in mapping.items() if path.startswith(prefixes)),None)
    if feature and feature not in access.version.limits.get("features",[]):
        raise PlanDenied({"detail":"Действие недоступно по тарифу.","capability":feature},code="plan_feature_unavailable")


def ensure_capability(company_id, group, value, *, lock=True):
    access=ensure_access(company_id,lock=lock)
    if access and value not in access.version.limits.get(group,[]):
        raise PlanDenied({"detail":"Действие недоступно по тарифу.","capability":value},code="plan_feature_unavailable")
    return access


def ensure_api(company_id, *, lock=True):
    access=ensure_access(company_id,lock=lock)
    if access and not access.version.limits.get("apiAccess",False):
        raise PlanDenied("Интеграционный API отключён по тарифу.",code="plan_api_unavailable")


def recording_available(company_id, created_at):
    access=current(company_id)
    if not access:
        return True
    days=access.version.limits.get("audioRetentionDays")
    return days is None or (days>0 and created_at>=timezone.now()-timedelta(days=days))


def emit_quota_warnings(company_id):
    """Requires worker's authorized company scope; dedupe by assignment revision/period."""
    from ..communications.notifications import publish_notification
    access=current(company_id)
    if not is_active(access):
        return
    for resource, item in quotas(company_id,access).items():
        thresholds=(80,100) if item["threshold"]==100 else (80,) if item["threshold"]==80 else ()
        for threshold in thresholds:
            publish_notification(company_id,"limit.warning" if threshold==80 else "limit.reached",f"p5:{access.revision}:{resource}:{threshold}",entity_id=access.pk)
