"""What is connected and what is missing, for people. Reasons are stable codes; no addresses or keys."""

from datetime import timedelta

from django.conf import settings
from django.core.cache import cache
from django.utils import timezone
from rest_framework.exceptions import ValidationError

from . import models as m
from . import storage, voice_test

STALE_AFTER = timedelta(seconds=60)
STATES = {"ok", "test_mode", "not_configured", "unavailable"}
# Reported by the voice worker, which is the only process that talks to these services.
WORKER_COMPONENTS = ("livekit", "sip", "stt", "tts")
REASONS = {
    "": "",
    "ok": "",
    "not_configured": "Не заданы реквизиты подключения.",
    "unavailable": "Сервис не отвечает.",
    "overloaded": "Сервер перегружен и временно не принимает новые звонки.",
    "rejected": "Сервис отклонил ключ или параметры.",
    "test_mode": "Включён тестовый режим: реальные звонки не обслуживаются.",
    "worker_offline": "Голосовой воркер не запущен или не выходит на связь.",
    "no_trunk": "SIP-транк не создан.",
    "storage_disabled": "Хранилище записей не подключено.",
    "storage_unreachable": "Хранилище записей не отвечает.",
    "storage_rejected": "Хранилище отклонило ключ доступа.",
    "object_missing": "Не создан bucket для записей.",
    "no_key": "Не задан ключ провайдера.",
}
ADMISSION_TEXT = {
    "company_inactive": "Компания не активирована.",
    "ai_off": "AI выключен.",
    "all_human": "Включён режим «только сотрудники».",
    "moderation_pending": "Требуется одобрение модератора.",
    "billing_inactive": "Необходимо оплатить действующий тариф.",
    "minutes_exhausted": "Минуты тарифа израсходованы.",
    "kb_incomplete": "Опубликуйте анкету с заполнением не ниже 70%.",
    "no_paid_lines": "На тарифе нет доступных линий.",
    "no_phone": "Подключите телефонный номер и SIP-транк.",
}


def save_report(data):
    instance = str(data.get("instanceId", ""))[:80]
    components = data.get("components")
    if not instance or not isinstance(components, dict):
        raise ValidationError("Некорректный отчёт о состоянии.")
    clean = {}
    for name in WORKER_COMPONENTS:
        item = components.get(name)
        if isinstance(item, dict) and item.get("state") in STATES:
            reason = str(item.get("reason", ""))
            clean[name] = {"state": item["state"], "reason": reason if reason in REASONS else "",
                           "provider": str(item.get("provider", ""))[:40]}

    def number(key):
        value = data.get(key)
        return max(0, value) if isinstance(value, int) else 0

    m.VoiceGatewayStatus.objects.update_or_create(instance_id=instance, defaults=dict(
        reported_at=timezone.now(), components=clean, active_calls=number("activeCalls"), outbox_pending=number("outboxPending")))
    m.VoiceGatewayStatus.objects.filter(reported_at__lt=timezone.now() - timedelta(days=1)).delete()
    return {"ok": True}


def _llm():
    if settings.AI_PRIMARY_PROVIDER == "offline_test" and settings.AI_OFFLINE_TEST_MODE:
        return "test_mode", "test_mode", "offline_test"
    if settings.AI_PRIMARY_PROVIDER == "anthropic" and settings.ANTHROPIC_API_KEY:
        # A key is present. A paid request is not made just to draw a status.
        return "ok", "", settings.AI_MODEL
    return "not_configured", "no_key", settings.AI_PRIMARY_PROVIDER


def components():
    """Platform services in the order in which a call uses them."""
    fresh = m.VoiceGatewayStatus.objects.filter(reported_at__gte=timezone.now() - STALE_AFTER).order_by("-reported_at")
    workers = list(fresh)
    out = [_item("worker", "ok" if workers else "unavailable", "" if workers else "worker_offline")]
    for name in WORKER_COMPONENTS:
        reports = [w.components[name] for w in workers if name in w.components]
        # One healthy worker is enough to answer a call.
        best = min(reports, key=lambda r: ("ok", "test_mode", "unavailable", "not_configured").index(r["state"]), default=None)
        if best is None:
            out.append(_item(name, "unavailable", "worker_offline"))
        else:
            out.append(_item(name, best["state"], best["reason"] or ("" if best["state"] == "ok" else best["state"]), best.get("provider", "")))
    out.append(_item("llm", *_llm()))
    bucket = cache.get("voice-status:storage")
    if bucket is None:  # a dead storage answers slowly; pages must not wait for it every time
        bucket = storage.check()
        cache.set("voice-status:storage", bucket, 15)
    out.append(_item("storage", "ok" if bucket == "ok" else "not_configured" if bucket == "storage_disabled" else "unavailable",
                     "" if bucket == "ok" else bucket))
    return out, workers


def _item(key, state, reason="", provider=""):
    return {"key": key, "state": state, "reason": reason, "detail": REASONS.get(reason, ""), "provider": provider}


def activation_reasons(company, include_mode=True):
    """Everything that keeps the AI from answering this company's calls. The single source for the cabinet."""
    from .telephony import admission_reasons

    reasons, _, subscription = admission_reasons(company)
    if not include_mode:
        reasons = [r for r in reasons if r not in {"ai_off", "all_human"}]
    if not subscription or not subscription.lines_total:
        reasons.append("no_paid_lines")
    if not m.PhoneNumber.objects.filter(company=company, lines__gt=0).exclude(trunk_id="").exists():
        reasons.append("no_phone")
    return reasons


def company_status(company):
    items, workers = components()
    reasons = activation_reasons(company)
    blocking = [x for x in items if x["state"] not in {"ok", "test_mode"} and x["key"] != "storage"]
    return {
        "components": items,
        "line": {
            # A call is answered only when both the company and the platform are ready.
            "ready": not reasons and not blocking,
            "testMode": any(x["state"] == "test_mode" for x in items),
            "reasons": [{"code": r, "detail": ADMISSION_TEXT.get(r, r)} for r in reasons]
            + [{"code": f"service_{x['key']}", "detail": x["detail"]} for x in blocking],
        },
        "browserTest": voice_test.configured(),
        "workers": len(workers),
        "checkedAt": timezone.now().isoformat(),
    }
