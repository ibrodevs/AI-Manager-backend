"""Read-only aggregate diagnostics over ordinary worker scopes; no identifiers or payloads."""
from django.db import transaction
from django.db.models import Count, Min, Q

from core.communications.models_delivery import DeliveryJob
from core.gateway6.event_models import GatewayEvent
from core.middleware import set_tenant
from core.models import Outbox
from core.tasks import operable_company_ids


def stage7_queue_observation(now):
    result = {name: 0 for name in ("due", "oldestDueSeconds", "dead", "blocked", "unknown",
                                   "expiredLeases", "legacyPending", "legacyUnconfigured", "legacyNonDeliverable",
                                   "unprocessedEvents", "oldestUnprocessedEventSeconds")}

    def age(instant):
        return max(0, int((now - instant).total_seconds())) if instant else 0

    for company in operable_company_ids():
        with transaction.atomic():
            set_tenant(company)
            due = Q(status__in=["queued", "retrying"], available_at__lte=now)
            queue = DeliveryJob.objects.filter(company_id=company).aggregate(
                due=Count("pk", filter=due), oldest=Min("available_at", filter=due),
                dead=Count("pk", filter=Q(status="dead")), blocked=Count("pk", filter=Q(status="blocked")),
                unknown=Count("pk", filter=Q(status="unknown")),
                expiredLeases=Count("pk", filter=Q(status="processing", lease_until__lte=now)),
            )
            legacy = Outbox.objects.filter(company_id=company).aggregate(
                legacyPending=Count("pk", filter=Q(kind="email", status__in=["pending", "retry"], available_at__lte=now)),
                legacyUnconfigured=Count("pk", filter=Q(kind="email", status="unconfigured")),
                legacyNonDeliverable=Count("pk", filter=~Q(kind="email")),
            )
            pending = GatewayEvent.objects.filter(company_id=company, processed_at__isnull=True).aggregate(
                unprocessedEvents=Count("pk"), oldest=Min("occurred_at"),
            )
        result["oldestDueSeconds"] = max(result["oldestDueSeconds"], age(queue.pop("oldest")))
        result["oldestUnprocessedEventSeconds"] = max(result["oldestUnprocessedEventSeconds"], age(pending.pop("oldest")))
        for group in (queue, legacy, pending):
            for key, number in group.items():
                result[key] += number
    return result
