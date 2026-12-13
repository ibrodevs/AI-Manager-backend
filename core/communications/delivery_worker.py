"""One recoverable scheduler for deterministic jobs and time-based business events."""
from datetime import timedelta
from types import SimpleNamespace

from django.db import transaction
from django.utils import timezone

from ..business_clinic import advance_locked
from ..models import Subscription
from ..services import usage
from ..tasks import lock_operable_company, operable_company_ids
from .delivery import process_next
from .models_delivery import CommunicationsWorkerHeartbeat
from .notifications import publish_notification



_limit_checks = {}


def observe_limits(company, now):
    if now - _limit_checks.get(company.pk, now - timedelta(minutes=2)) < timedelta(minutes=1):
        return
    if len(_limit_checks) > 4096:
        _limit_checks.clear()
    from ..platform5.plans_guard import current, emit_quota_warnings
    if current(company.pk):
        emit_quota_warnings(company.pk)
        _limit_checks[company.pk] = now
        return
    sub = Subscription.objects.filter(company=company,period_start__lte=now,period_end__gt=now).order_by("-period_start").first()
    if sub and sub.minutes_total + sub.dialogs_total:
        values = usage(SimpleNamespace(company=company))
        for kind in ("minutes","dialogs"):
            if values[kind+"Total"] > 0 and values[kind+"Used"] >= values[kind+"Total"]:
                publish_notification(company.pk,"limit.reached",f"{sub.pk}:{kind}",entity_id=sub.pk)
    _limit_checks[company.pk] = now

def tick(restrict_company=None, budget=50):
    from .inbox import remind_idle
    from .phone import recover_human_timeouts
    from ..telephony import expire_stale_calls
    from ..business_knowledge_worker import expire_uploads, purge_inactive_uploads
    from ..business_service_import import expire_imports, purge_inactive_imports
    from ..platform5.analytics_jobs import expire_reports, purge_inactive_reports

    failed = processed = 0
    try:
        purge_inactive_uploads(restrict_company)
        purge_inactive_reports(restrict_company)
        purge_inactive_imports(restrict_company)
    except Exception:
        failed += 1
    if restrict_company is None:
        try:
            expire_stale_calls()
        except Exception:
            failed += 1
    companies = [restrict_company] if restrict_company is not None else operable_company_ids()
    for company_id in companies:
        try:
            with transaction.atomic():
                company = lock_operable_company(company_id)
                if company is not None and company.status != "suspended":
                    now = timezone.now()
                    expire_uploads(company_id, now)
                    expire_reports(company_id, now)
                    expire_imports(company_id, now)
                    if company.sphere in ("clinic","polyclinic"):
                        advance_locked(company, now)
                    remind_idle(company_id, at=now)
                    recover_human_timeouts(company_id)
                    observe_limits(company, now)
            for i in range(budget):
                if not process_next(company_id, include_gateway_events=True, prefer_gateway_events=(i % 5 == 4)):
                    break
                processed += 1
        except Exception:
            # Avoid dumping SQL, payloads, personal data or provider responses.
            failed += 1
    if restrict_company is None:
        CommunicationsWorkerHeartbeat.objects.update_or_create(name="communications",defaults={
            "checked_at":timezone.now(),"failed_count":failed,"processed_count":processed,
        })
    return {"processed":processed,"failed":failed}
