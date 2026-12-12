"""Bounded projections of a tenant's published questionnaire; no provider calls."""
import json
import re
from datetime import timezone
from uuid import UUID
from zoneinfo import ZoneInfo, ZoneInfoNotFoundError

from rest_framework import serializers
from rest_framework.exceptions import NotFound, PermissionDenied, ValidationError

from core import models as m
from core.business_knowledge import CONTACT_PATTERN, promo_visible
from core.organization import StrictSerializer, schedule
from core.services import normalize_languages
from .types import Operation


class EmptyInput(StrictSerializer):
    pass


class ListInput(StrictSerializer):
    limit = serializers.IntegerField(min_value=1, max_value=40, default=20)
    offset = serializers.IntegerField(min_value=0, max_value=5000, default=0)


class BranchInput(ListInput):
    branchId = serializers.UUIDField(required=False)


class ServiceInput(ListInput):
    serviceId = serializers.UUIDField(required=False)


class ContextVersion(serializers.Serializer):
    version = serializers.IntegerField()
    publishedAt = serializers.DateTimeField()


class CompanyResult(ContextVersion):
    name = serializers.CharField(allow_null=True)
    sphere = serializers.CharField(allow_null=True)
    timezone = serializers.CharField(allow_null=True)
    currency = serializers.CharField(allow_null=True)
    description = serializers.CharField(allow_null=True)


class BranchRow(serializers.Serializer):
    id = serializers.UUIDField()
    name = serializers.CharField()
    address = serializers.CharField(allow_null=True)


class ServiceRow(serializers.Serializer):
    id = serializers.UUIDField()
    name = serializers.CharField()
    description = serializers.CharField(allow_null=True)
    durationMin = serializers.IntegerField(allow_null=True)


class PriceRow(serializers.Serializer):
    serviceId = serializers.UUIDField()
    priceType = serializers.ChoiceField(choices=("exact", "range", "after_inspection"))
    amountMinMinor = serializers.IntegerField(allow_null=True)
    amountMaxMinor = serializers.IntegerField(allow_null=True)
    currency = serializers.CharField()


class Interval(serializers.Serializer):
    start = serializers.CharField()
    end = serializers.CharField()


class HoursRow(serializers.Serializer):
    branchId = serializers.UUIDField()
    hours = serializers.DictField(child=Interval(many=True))


class EmployeeRow(serializers.Serializer):
    id = serializers.UUIDField()
    branchId = serializers.UUIDField(allow_null=True)
    specialties = serializers.ListField(child=serializers.CharField())
    languages = serializers.ListField(child=serializers.CharField())
    bookable = serializers.BooleanField()


class KnowledgeRow(serializers.Serializer):
    id = serializers.UUIDField()
    kind = serializers.CharField()
    title = serializers.CharField()
    body = serializers.CharField()


class FAQRow(serializers.Serializer):
    question = serializers.CharField()
    answer = serializers.CharField()


class PageResult(ContextVersion):
    nextOffset = serializers.IntegerField(allow_null=True)


class BranchResult(PageResult):
    items = BranchRow(many=True)


class ServicesResult(PageResult):
    items = ServiceRow(many=True)


class PriceResult(PageResult):
    items = PriceRow(many=True)


class HoursResult(PageResult):
    items = HoursRow(many=True)


class EmployeesResult(PageResult):
    items = EmployeeRow(many=True)


class KnowledgeResult(PageResult):
    items = KnowledgeRow(many=True)


class FAQResult(PageResult):
    items = FAQRow(many=True)


class AssistantSettings(serializers.Serializer):
    configuredMode = serializers.CharField()
    primaryLanguage = serializers.CharField(allow_null=True)
    additionalLanguages = serializers.ListField(child=serializers.CharField())
    tone = serializers.CharField(allow_null=True)


class AssistantResult(ContextVersion):
    configurationState = serializers.ChoiceField(choices=("published", "unavailable"))
    configurationVersion = serializers.IntegerField(allow_null=True)
    configuration = AssistantSettings(allow_null=True)
    providerState = serializers.ChoiceField(choices=("not_connected_in_gateway",))


MODES = frozenset(("off", "human", "leads", "consult", "consultation", "semi", "booking"))
TONES = frozenset(("neutral", "friendly", "formal"))
CURRENCIES = frozenset(("KGS", "KZT", "RUB", "USD", "EUR"))
SPHERES = frozenset(x[0] for x in m.Company._meta.get_field("sphere").choices)
MANUAL_KINDS = frozenset(("service", "product", "price", "faq", "address", "schedule",
                         "rule", "instruction", "promotion", "restriction", "handoff"))
SECRET = re.compile(
    r"(?ix) https?://\S+ | \b(?:bearer\s+\S+|(?:api[\s_-]?key|token|password|"
    r"secret|пароль|ключ\s+доступа)\s*[:=]\s*\S+) | [A-Za-z0-9_+/=-]{36,}"
)
CONTROL = re.compile(r"[\x00-\x08\x0b\x0c\x0e-\x1f\x7f]")
DAYS = ("mon", "tue", "wed", "thu", "fri", "sat", "sun")


def mapping(value):
    return value if isinstance(value, dict) else {}


def rows(value):
    return (x for x in value if isinstance(x, dict)) if isinstance(value, list) else ()


def public_text(value, maximum):
    # Published business copy only. A regex is a safety backstop, not a complete PII classifier.
    if not isinstance(value, str):
        return None
    cleaned = SECRET.sub("[скрыто]", CONTACT_PATTERN.sub("[контакт скрыт]", CONTROL.sub("", value)))
    return cleaned.strip()[:maximum] or None


def choice(value, allowed):
    return value if isinstance(value, str) and value in allowed else None


def identifier(value):
    try:
        return str(UUID(str(value)))
    except (TypeError, ValueError):
        return None


def natural(value, maximum):
    return value if type(value) is int and 0 <= value <= maximum else None


def tz_name(value):
    if isinstance(value, str) and len(value) <= 64:
        try:
            return ZoneInfo(value).key
        except (ZoneInfoNotFoundError, ValueError):
            pass
    return None


def sanitized_settings(data, *, legacy=False):
    data = mapping(data)
    mode = choice(data.get("configuredMode", data.get("mode")), MODES)
    if not mode:
        return None
    languages = normalize_languages(data.get("additionalLanguages"))
    main = normalize_languages([data.get("primaryLanguage")])
    return {
        "configuredMode": mode,
        "primaryLanguage": main[0] if main and not legacy else None,
        "additionalLanguages": [x for x in languages if not main or x != main[0]][:2] if not legacy else [],
        "tone": choice(data.get("tone"), TONES) if not legacy else None,
    }


def publication_facts(company):
    """Capture administrative settings at the independent KB publication boundary."""
    from core.business_onboarding_models import AssistantConfigurationVersion
    latest = (AssistantConfigurationVersion.objects.filter(company_id=company.pk)
              .order_by("-version").first())
    if latest is not None:
        settings = sanitized_settings(latest.configuration)
        version = latest.version if settings else None
    else:
        saved = m.Assistant.objects.filter(company_id=company.pk).values_list("settings", flat=True).first()
        settings = sanitized_settings(saved, legacy=True)
        version = None  # legacy Assistant is not independently versioned
    return {
        "company": {"timezone": tz_name(company.timezone), "currency": choice(company.currency, CURRENCIES),
                    "sphere": choice(company.sphere, SPHERES)},
        "assistant": {"version": version, "settings": settings},
    }


def published(ctx):
    if ctx.company.pk != ctx.company_id:
        raise PermissionDenied()
    current = (m.Questionnaire.objects.filter(company_id=ctx.company_id, status="published",
                                               published_at__isnull=False)
               .order_by("-version", "-pk").only("version", "published_at", "snapshot").first())
    if current is None or not isinstance(current.snapshot, dict) or not current.snapshot:
        raise NotFound("Опубликованный контекст не найден.", code="no_published_context")
    return {"version": current.version, "publishedAt": current.published_at}, current.snapshot


def page(data, items, version):
    offset = data["offset"]
    top = min(len(items), 5001)
    selected, size = [], 0
    end = offset
    for row in items[offset:min(top, offset + data["limit"])]:
        width = len(json.dumps(row, ensure_ascii=False, separators=(",", ":")).encode()) + 1
        if size + width > 28_000:
            break
        selected.append(row)
        size += width
        end += 1
    return {**version, "items": selected, "nextOffset": end if end < top else None}


def narrowed(items, value, key="id"):
    if value is None:
        return items
    matches = [x for x in items if x[key] == str(value)]
    if not matches:
        raise NotFound("Объект не найден в опубликованном контексте.", code="published_item_not_found")
    return matches


def company_info(ctx, data):
    version, src = published(ctx)
    f = mapping(src.get("fields"))
    company = mapping(mapping(src.get("gatewayFacts")).get("company"))
    return {**version, "name": public_text(f.get("company.name"), 160),
            "description": public_text(f.get("company.description"), 600),
            "sphere": choice(company.get("sphere"), SPHERES) or choice(f.get("company.sphere"), SPHERES),
            "timezone": tz_name(company.get("timezone")), "currency": choice(company.get("currency"), CURRENCIES)}


def active_branches(src):
    return [x for x in rows(src.get("branches")) if identifier(x.get("id")) and not x.get("archivedAt")]


def branches(ctx, data):
    version, src = published(ctx)
    found = [{"id": identifier(x["id"]), "name": name, "address": public_text(x.get("address"), 240)}
             for x in active_branches(src) if (name := public_text(x.get("name"), 160))]
    return page(data, narrowed(found, data.get("branchId")), version)


def active_services(src):
    return [x for x in rows(src.get("services")) if identifier(x.get("id")) and x.get("active", True) is True]


def services(ctx, data):
    version, src = published(ctx)
    found = [{"id": identifier(x["id"]), "name": name, "description": public_text(x.get("description"), 500),
              "durationMin": natural(x.get("durationMin"), 1440)}
             for x in active_services(src) if (name := public_text(x.get("name"), 120))]
    return page(data, narrowed(found, data.get("serviceId")), version)


def prices(ctx, data):
    version, src = published(ctx)
    chosen = narrowed([{"id": identifier(x["id"]), "row": x} for x in active_services(src)], data.get("serviceId"))
    found = []
    for item in chosen:
        row = item["row"]
        kind, currency = row.get("priceType"), choice(row.get("currency"), CURRENCIES)
        minimum, maximum = (natural(row.get(k), 9_007_199_254_740_991) for k in ("priceMin", "priceMax"))
        valid = (kind == "after_inspection" and row.get("priceMin") is None and row.get("priceMax") is None
                 or kind == "exact" and minimum is not None and row.get("priceMax") is None
                 or kind == "range" and minimum is not None and maximum is not None and maximum >= minimum)
        if valid and currency:
            found.append({"serviceId": item["id"], "priceType": kind, "amountMinMinor": minimum,
                          "amountMaxMinor": maximum, "currency": currency})
    return page(data, found, version)


def working_hours(ctx, data):
    version, src = published(ctx)
    found = []
    for row in active_branches(src):
        hours = row.get("hours", {})
        try:
            schedule(hours)
        except ValidationError:
            hours = {}
        found.append({"branchId": identifier(row["id"]),
                      "hours": {day: sorted(hours[day], key=lambda span: span["start"])
                                for day in DAYS if day in hours}})
    return page(data, narrowed(found, data.get("branchId"), "branchId"), version)


def employees(ctx, data):
    version, src = published(ctx)
    public_branches = {identifier(row["id"]) for row in active_branches(src)}
    branch = data.get("branchId")
    if branch is not None and str(branch) not in public_branches:
        raise NotFound("Объект не найден в опубликованном контексте.", code="published_item_not_found")
    found = []
    for row in rows(src.get("staff")):
        pk, place = identifier(row.get("id")), identifier(row.get("branchId") or row.get("branch"))
        if not pk or (place and place not in public_branches) or (branch and str(branch) != place):
            continue
        specialties = row.get("specialties")
        found.append({"id": pk, "branchId": place,
                      "specialties": [v for x in (specialties[:12] if isinstance(specialties, list) else [])
                                      if (v := public_text(x, 100))],
                      "languages": normalize_languages(row.get("languages"))[:8],
                      "bookable": row.get("bookable") is True})
    return page(data, found, version)


def knowledge(ctx, data):
    version, src = published(ctx)
    facts = mapping(mapping(src.get("gatewayFacts")).get("company"))
    zone = tz_name(facts.get("timezone"))
    day = ctx.now.astimezone(ZoneInfo(zone) if zone else timezone.utc).date()
    found = []
    for row in rows(mapping(src.get("knowledge")).get("entries")):
        pk, kind = identifier(row.get("id")), choice(row.get("kind"), MANUAL_KINDS)
        if not (pk and kind and row.get("assistantAllowed") is True and row.get("status") == "ready"
                and row.get("archived") is False and row.get("sourceKind") in ("", "manual")):
            continue
        if kind == "promotion" and (not zone or not promo_visible(row.get("promotionPeriod"), day)):
            continue
        title, body = public_text(row.get("title"), 160), public_text(row.get("body"), 700)
        if title and body:
            found.append({"id": pk, "kind": kind, "title": title, "body": body})
    return page(data, found, version)


def faq(ctx, data):
    version, src = published(ctx)
    found = [{"question": question, "answer": answer} for x in rows(src.get("faq"))
             if x.get("active", True) is True and (question := public_text(x.get("question"), 300))
             and (answer := public_text(x.get("shortAnswer"), 700))]
    return page(data, found, version)


def assistant_config(ctx, data):
    version, src = published(ctx)
    stored = mapping(mapping(src.get("gatewayFacts")).get("assistant"))
    config = sanitized_settings(stored.get("settings"))
    return {**version, "configurationState": "published" if config else "unavailable",
            "configurationVersion": natural(stored.get("version"), 2_147_483_647) if config else None,
            "configuration": config, "providerState": "not_connected_in_gateway"}


OPERATIONS = {
    "get_company_info": Operation(EmptyInput, CompanyResult, company_info),
    "get_branches": Operation(BranchInput, BranchResult, branches),
    "get_services": Operation(ServiceInput, ServicesResult, services),
    "get_prices": Operation(ServiceInput, PriceResult, prices),
    "get_working_hours": Operation(BranchInput, HoursResult, working_hours),
    "get_employees": Operation(BranchInput, EmployeesResult, employees),
    "get_knowledge_base": Operation(ListInput, KnowledgeResult, knowledge),
    "get_faq": Operation(ListInput, FAQResult, faq),
    "get_assistant_config": Operation(EmptyInput, AssistantResult, assistant_config),
}
