"""Platform side of moderation (TZ 9): automatic hints for the moderator and the decision itself.

Only people decide. The checks below mark what to look at and never approve or refuse anything.
"""

from datetime import timedelta

from django.core.cache import cache
from django.db import transaction
from django.utils import timezone
from rest_framework.exceptions import ValidationError

from . import models as m

SENSITIVE = {"clinic", "dental", "polyclinic"}
DECISIONS = {"approve": "approved", "return": "returned", "reject": "rejected"}
REVIEW_TIME = timedelta(days=1)
NOTICE = {
    "approved": ("Модерация пройдена", "Анкета одобрена. Осталось выполнить остальные шаги запуска.", "/app"),
    "returned": ("Анкету нужно доработать", "", "/onboarding/10"),
    "rejected": ("В подключении отказано", "", "/onboarding/10"),
    "queued": ("Решение по анкете пересматривается", "", "/onboarding/10"),
}


def published_version(company):
    return m.Questionnaire.objects.filter(company=company, status="published").first()


def checks(company, published):
    """[(ok, text)] for the moderator. Based on the published version, which is what callers will hear."""
    from .telephony import AI_DISCLOSURE, KB_COMPLETENESS_MIN

    if not published:
        return [(False, "Нет опубликованной анкеты")]
    fields = published.fields or {}
    greeting = str(fields.get("style.greeting") or "")
    name = str(fields.get("company.name") or company.name)
    services = (published.snapshot or {}).get("services", [])
    return [
        (published.completeness >= KB_COMPLETENESS_MIN, f"Анкета заполнена на {published.completeness}%, нужно не менее {KB_COMPLETENESS_MIN}%"),
        (bool(fields.get("stop.topics")), "Заполнены темы, на которые ассистент не отвечает"),
        (bool(fields.get("handoff.how")), "Указано, что делать в сложных случаях"),
        (bool(fields.get("branch.hours")), "Указан график работы"),
        (bool(services), f"Есть услуги: {len(services)}"),
        (bool(AI_DISCLOSURE.search(greeting)), "Приветствие сообщает, что отвечает AI-ассистент"),
        (bool(name) and name.lower() in greeting.lower(), "Приветствие называет компанию"),
        (company.sphere not in SENSITIVE, "Обычная сфера" if company.sphere not in SENSITIVE else "Чувствительная сфера: проверьте обещания результата и медицинские советы"),
    ]


def _audit(company, user, action, item, **after):
    m.Audit.objects.create(
        company=company, actor_name=f"Платформа: {user.username}"[:150], action=action, entity=str(item.pk), after=after
    )


def _lock(item_id):
    """Company first, the same order as in submit_moderation: the two can never deadlock."""
    company_id = m.Moderation.objects.values_list("company_id", flat=True).get(pk=item_id)
    company = m.Company.objects.select_for_update().get(pk=company_id)
    return company, m.Moderation.objects.select_for_update().get(pk=item_id)


@transaction.atomic
def take(item_id, user):
    company, item = _lock(item_id)
    if item.status != "queued":
        raise ValidationError("Решение по заявке уже принято.")
    if item.assigned_to_id != user.pk:
        item.assigned_to = user
        item.save(update_fields=["assigned_to"])
        _audit(company, user, "moderation.take", item)
    return item


@transaction.atomic
def decide(item_id, user, decision, reason="", version=None):
    if decision not in DECISIONS:
        raise ValidationError("Неизвестное решение.")
    status, reason = DECISIONS[decision], (reason or "").strip()
    company, item = _lock(item_id)
    if item.status == status and item.decided_by_id == user.pk and item.reason == ("" if status == "approved" else reason):
        return item  # the same button pressed twice
    if item.status != "queued":
        raise ValidationError("Решение по заявке уже принято.")
    if status != "approved" and len(reason) < 5:
        raise ValidationError("Укажите причину: владелец увидит её в кабинете.")
    if len(reason) > 2000:
        raise ValidationError("Причина не должна быть длиннее 2000 символов.")
    published = published_version(company)
    if status == "approved":
        from .telephony import KB_COMPLETENESS_MIN

        if not published or published.completeness < KB_COMPLETENESS_MIN:
            raise ValidationError("Одобрить нельзя: нет опубликованной анкеты с нужным заполнением.")
        # The owner may publish again while the page is open. Nobody approves a text they have not seen.
        # An empty version means the page was opened before anything was published.
        if version is not None and str(version) != str(published.version):
            raise ValidationError(f"Анкета изменилась: опубликована версия {published.version}. Проверьте её и повторите.")
    item.status = status
    item.reason = "" if status == "approved" else reason
    item.version = published.version if published else item.version
    item.assigned_to = item.assigned_to or user
    item.decided_by = user
    item.decided_at = timezone.now()
    item.save()
    _set_company_status(company, status)
    _audit(company, user, f"moderation.{status}", item, version=item.version, reason=item.reason)
    _notify_owners(company, item)
    return item


@transaction.atomic
def reopen(item_id, user, reason):
    """Take an approval or a refusal back. The line stops answering until a new decision."""
    reason = (reason or "").strip()
    if not 5 <= len(reason) <= 2000:
        raise ValidationError("Укажите причину пересмотра, не длиннее 2000 символов: её увидит владелец.")
    company, item = _lock(item_id)
    latest = m.Moderation.objects.filter(company=company).order_by("-created_at").first()
    if latest.pk != item.pk or item.status not in ["approved", "rejected"]:
        raise ValidationError("Пересмотреть можно только последнее решение: одобрение или отказ.")
    published = published_version(company)
    fresh = m.Moderation.objects.create(
        company=company, status="queued", version=published.version if published else None, assigned_to=user
    )
    _set_company_status(company, "queued")
    _audit(company, user, "moderation.reopen", fresh, previous=str(item.pk), reason=reason)
    # The line has just stopped answering: the owner must not learn it from missed calls.
    _notify_owners(company, fresh, reason)
    return fresh


def _set_company_status(company, status):
    # Blocking and closing are separate platform decisions; moderation never lifts them.
    # "active" alone does not open the line: payment, number and questionnaire are still checked per call.
    target = "active" if status == "approved" else "moderation"
    if company.status in ["onboarding", "moderation", "active"] and company.status != target:
        company.status = target
        company.save(update_fields=["status"])
    transaction.on_commit(lambda: cache.delete(f"voice-admission:{company.pk}"), robust=True)


def _notify_owners(company, item, reason=""):
    title, body, href = NOTICE[item.status]
    body = body or reason or item.reason
    owners = m.Membership.objects.select_related("user").filter(company=company, role="owner", disabled_at=None)
    for member in owners:
        m.Notification.objects.create(
            company=company, user=member.user, kind="moderation", title=title, body=body, href=href
        )
        if member.user.email:
            # Stays "unconfigured" until SMTP is set up; never reported as delivered before that.
            m.Outbox.objects.get_or_create(
                idempotency_key=f"moderation:{item.pk}:{member.user_id}",
                defaults=dict(
                    company=company,
                    kind="email",
                    payload={"to": member.user.email, "subject": f"ALL-менеджер: {title}", "body": f"{company.name}\n\n{body}"},
                ),
            )
