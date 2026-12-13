from datetime import timedelta
from celery import shared_task
from django.conf import settings
from django.db import transaction
from django.utils import timezone
from . import models as m
from .middleware import set_tenant


def operable_company_ids():
    # The worker database role may enumerate companies, but no archived batch
    # should send mail or progress pre-existing work.
    return m.Company.objects.filter(archived_at__isnull=True).exclude(status="closed").values_list("pk", flat=True).iterator()


def lock_operable_company(company_id):
    set_tenant(company_id)
    return m.Company.objects.select_for_update().filter(archived_at__isnull=True).exclude(status="closed").filter(pk=company_id).first()


def outbound_email_configured():
    return (
        settings.ALLOW_OUTBOUND_EMAIL
        and settings.EMAIL_BACKEND == "django.core.mail.backends.smtp.EmailBackend"
        and bool(settings.EMAIL_HOST and settings.DEFAULT_FROM_EMAIL)
    )


@shared_task
def expire_offers():
    """Open scheduled clinic tickets and advance expired offers under tenant RLS."""
    from .business_clinic import advance_locked

    for company_id in operable_company_ids():
        with transaction.atomic():
            company = lock_operable_company(company_id)
            if company is not None and company.sphere in ("clinic", "polyclinic"):
                advance_locked(company, timezone.now())


@shared_task
def deliver_outbox():
    for company_id in operable_company_ids():
        with transaction.atomic():
            company = lock_operable_company(company_id)
            if company is None:
                continue
            for job in m.Outbox.objects.select_for_update(skip_locked=True).filter(
                company=company,
                status__in=["pending", "retry", "unconfigured"],
                available_at__lte=timezone.now(),
            )[:100]:
                if job.kind != "email" or not outbound_email_configured():
                    job.status = "unconfigured"
                    job.last_error = "provider_not_configured"
                    job.available_at = timezone.now() + timedelta(minutes=5)
                    job.save()
                    continue
                try:
                    # Stable Message-ID permits provider-side de-duplication. SMTP is at-least-once.
                    from django.core.mail import EmailMessage

                    accepted = EmailMessage(
                        subject=job.payload["subject"],
                        body=job.payload["body"],
                        to=[job.payload["to"]],
                        headers={"Message-ID": f"<{job.id}@allmanager>"},
                    ).send(fail_silently=False)
                    if accepted != 1:
                        raise RuntimeError("SMTP backend did not accept the message.")
                    job.status = "sent"
                    job.last_error = ""
                except Exception:
                    job.attempts += 1
                    job.status = "dead" if job.attempts >= 10 else "retry"
                    job.last_error = "delivery_failed"
                    job.available_at = timezone.now() + timedelta(
                        seconds=min(86400, 2**job.attempts * 5)
                    )
                job.save()


@shared_task
def expire_voice_leases():
    # Frees lines of calls whose gateway stopped renewing its lease (TEL 20).
    from .telephony import expire_stale_calls

    return expire_stale_calls()
