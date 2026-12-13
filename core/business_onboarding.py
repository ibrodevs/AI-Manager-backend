"""Tenant-owned business onboarding. Readiness derives from persisted domain data."""
import re
from django.db import transaction
from django.utils import timezone
from drf_spectacular.utils import extend_schema
from rest_framework import serializers
from rest_framework.exceptions import APIException, ValidationError
from rest_framework.response import Response
from rest_framework.views import APIView

from . import business_knowledge as kb, models as m, services as s
from .business_onboarding_models import AssistantConfigurationVersion, BusinessOnboarding
from .organization import CompanyInput, StrictSerializer, owner_context, prepare, schedule


STEPS = [
    "Основная информация о компании", "Сфера деятельности", "Филиалы", "Анкета компании",
    "Услуги и цены", "Сотрудники", "Рабочий график", "База знаний",
    "Будущий ассистент", "Телефония и каналы связи", "Проверка полноты", "Модерация",
]
TEMPLATES = {
    "autoservice": {"sections":["Марки автомобилей", "Диагностика и осмотр", "Сроки ремонта"],"stopTopics":["Обещание точной цены без осмотра"],"hints":["Перечислите марки, которые принимаете."]},
    "salon": {"sections":["Мастера", "Подготовка к услуге", "Отмена записи"],"stopTopics":["Гарантия результата"],"hints":["Уточните, можно ли выбрать мастера."]},
    "clinic": {"sections":["Специальности", "Врачи", "Подготовка к визиту"],"stopTopics":["Диагнозы", "Назначение лечения"],"hints":["Укажите, как подготовиться к визиту, без медицинских рекомендаций."]},
    "dental": {"sections":["Специалисты", "Первичный осмотр", "Порядок записи"],"stopTopics":["Диагнозы", "Обещание результата"],"hints":["Разграничьте консультацию и лечение."]},
    "service": {"sections":["Зона выезда", "Время приезда", "Гарантия и возврат"],"stopTopics":["Обещание срока без проверки"],"hints":["Укажите, где работает выездная команда."]},
    "polyclinic": {"sections":["Врачи и специальности", "Кабинеты", "Лист ожидания"],"stopTopics":["Диагнозы", "Оценка состояния пациента"],"hints":["Укажите, как пациент получит талон."]},
    "other": {"sections":["Услуги", "График", "Связь с человеком"],"stopTopics":["Неподтверждённые обещания"],"hints":["Опишите обычные вопросы клиентов."]},
}
LANGUAGES = ("ru", "ky", "en")
MODES = ("leads", "consultation", "booking", "semi", "human", "off")
CHANNELS = ("widget", "telegram", "whatsapp", "instagram", "email")
SENSITIVE = {"clinic", "dental", "polyclinic"}


class Conflict(APIException):
    status_code = 409
    default_code = "onboarding_conflict"
    default_detail = "Мастер уже обновлён в другом окне. Обновите страницу."


class ConfigurationInput(StrictSerializer):
    name = serializers.CharField(max_length=120)
    primaryLanguage = serializers.ChoiceField(choices=LANGUAGES)
    additionalLanguages = serializers.ListField(child=serializers.ChoiceField(choices=LANGUAGES), max_length=2)
    voice = serializers.ChoiceField(choices=("unset", "neutral", "warm", "low", "bright"))
    tone = serializers.ChoiceField(choices=("formal", "friendly", "neutral"))
    greeting = serializers.CharField(max_length=1000, allow_blank=True)
    answerStyle = serializers.CharField(max_length=1000, allow_blank=True)
    rules = serializers.CharField(max_length=2000, allow_blank=True)
    hours = serializers.JSONField(validators=[schedule])
    stopTopics = serializers.ListField(child=serializers.CharField(max_length=160), max_length=20)
    complaintRules = serializers.CharField(max_length=1000, allow_blank=True)
    handoffRules = serializers.CharField(max_length=1000, allow_blank=True)
    endingRules = serializers.CharField(max_length=1000, allow_blank=True)
    mode = serializers.ChoiceField(choices=MODES)

    def validate(self, data):
        rest = data["additionalLanguages"]
        if len(rest) != len(set(rest)) or data["primaryLanguage"] in rest:
            raise ValidationError({"additionalLanguages": "Выберите уникальные дополнительные языки."})
        return data


class ConnectionPlanInput(StrictSerializer):
    telephony = serializers.ChoiceField(choices=("later", "forwarding", "platform_number", "sip"))
    channels = serializers.ListField(child=serializers.ChoiceField(choices=CHANNELS), max_length=len(CHANNELS))

    def validate_channels(self, values):
        if len(values) != len(set(values)):
            raise ValidationError("Каналы не могут повторяться.")
        return values


class WizardCompanyInput(CompanyInput):
    name = serializers.CharField(max_length=160, required=False)
    settings = None


class DraftInput(StrictSerializer):
    step = serializers.IntegerField(min_value=1, max_value=12)
    revision = serializers.IntegerField(min_value=0)
    company = WizardCompanyInput(required=False)
    assistant = ConfigurationInput(required=False)
    connectionPlan = ConnectionPlanInput(required=False)

    def validate(self, data):
        company = data.get("company", {})
        if set(company) - {"name", "sphere", "timezone", "currency", "country", "contact_phone", "contact_email", "hours"}:
            raise ValidationError({"company": "Неизвестная настройка мастера."})
        return data


class WizardState(serializers.Serializer):
    companyId = serializers.UUIDField()
    currentStep = serializers.IntegerField()
    revision = serializers.IntegerField()
    progress = serializers.IntegerField()
    steps = serializers.ListField(child=serializers.DictField())
    company = serializers.DictField()
    counts = serializers.DictField()
    template = serializers.DictField()
    assistant = serializers.DictField(allow_null=True)
    connectionPlan = serializers.DictField()
    moderator = serializers.DictField(allow_null=True)
    actualAiStatus = serializers.CharField()


class SubmitInput(StrictSerializer):
    revision = serializers.IntegerField(min_value=0)


def configured_hours(hours):
    if not hours:
        return False
    try:
        schedule(hours)
        return any(hours.values())
    except ValidationError:
        return False


def latest_configuration(company):
    return AssistantConfigurationVersion.objects.filter(company=company).order_by("-version").first()


def resolved_state(ctx, saved, *, summary=False):
    company = ctx.company
    assistant = latest_configuration(company)
    plan = saved.connection_plan if saved else {}
    branches = list(m.Branch.objects.filter(company=company, archived_at__isnull=True))
    services = s.serialize(m.Service.objects.filter(company=company, active=True), True)
    faq = s.serialize(m.Faq.objects.filter(company=company, active=True), True)
    service_count = len(services)
    staff = m.Staff.objects.filter(company=company)
    team_count = m.Membership.objects.filter(company=company, disabled_at=None, role__in=["admin", "staff"]).count()
    rows = [[] for _ in STEPS]
    def need(step, key, label, predicate):
        if not predicate:
            rows[step - 1].append({"key":key, "label":label})
    need(1, "name", "Название компании", bool(company.name.strip()))
    need(1, "country", "Страна", bool(company.country.strip()))
    need(1, "timezone", "Часовой пояс", bool(company.timezone))
    need(1, "contact", "Рабочий телефон или email компании", bool(company.contact_email or company.contact_phone))
    need(2, "sphere", "Сфера деятельности", bool(company.sphere in TEMPLATES))
    need(3, "branches", "Добавьте действующий филиал с адресом", any(b.address.strip() for b in branches))
    questionnaire = m.Questionnaire.objects.filter(company=company, status="draft").first()
    published = m.Questionnaire.objects.filter(company=company, status="published").order_by("-version").first()
    fields = (questionnaire or published).fields if (questionnaire or published) else {}
    need(4, "questionnaire", "Сохраните анкету компании", bool(fields))
    mode = (assistant.configuration.get("mode") or "off") if assistant else "off"
    knowledge_state = {"fields":fields, "services":services, "faq":faq, "sphere":company.sphere}
    missing = s.required_missing(knowledge_state,mode)
    if fields:
        need(4, "company.sphere.matches", "Согласуйте сферу в анкете с профилем компании",
             fields.get("company.sphere") == company.sphere)
        labels = {f["key"]: f["label"] for b in s.BLOCKS for f in b.get("fields", [])}
        for key in missing:
            if key not in ("services", "services.duration", "faq"):
                need(4, key, labels.get(key, key), False)
    need(5, "services", "Добавьте действующую услугу и укажите цену или способ её расчёта", service_count > 0)
    need(5, "services.duration", "Для записи укажите длительность действующих услуг", "services.duration" not in missing)
    need(6, "staff", "Добавьте сотрудника или сохраните рабочую карточку специалиста", team_count or staff.exists())
    need(7, "hours", "Сохраните непустой рабочий график компании или филиала", configured_hours(company.hours) or any(configured_hours(b.hours) for b in branches))
    need(8, "publishedKnowledge", "Опубликуйте проверенную версию базы знаний", bool(published))
    need(8, "faq", "Добавьте 10 разных вопросов с ответами", "faq" not in missing)
    for pos, reason in enumerate(kb.contradictions(knowledge_state)):
        need(8, f"contradiction.{pos}", reason, False)
    if published:
        snapshot = published.snapshot or {}
        def same_rows(old, current):
            return sorted(old, key=lambda row: row.get("id","")) == sorted(current, key=lambda row: row.get("id",""))
        need(8, "unpublishedChanges", "Опубликуйте свежую анкету, цены, FAQ и материалы базы знаний", (
            fields == published.fields
            and same_rows(snapshot.get("services", []), services)
            and same_rows(snapshot.get("faq", []), faq)
            and same_rows(snapshot.get("staff", []), s.serialize(staff,True))
            and same_rows(snapshot.get("branches", []), s.serialize(m.Branch.objects.filter(company=company),True))
            and snapshot.get("knowledge") == kb.knowledge_snapshot(ctx, draft_fields=fields if summary else None)
        ))
    need(9, "assistant", "Сохраните проверенную конфигурацию будущего ассистента", bool(assistant))
    if assistant and mode != "off":
        rules = assistant.configuration
        greeting = rules.get("greeting", "").casefold()
        ai_disclosure = re.search(r"\b(?:ai|ии)\b|виртуальн|искусствен|жасалма|виртуалдык|virtual assistant", greeting)
        need(9, "assistant.greeting", "В приветствии назовите компанию и поясните, что отвечает виртуальный ассистент",
             bool(company.name.strip() and company.name.casefold() in greeting and ai_disclosure))
        need(9, "assistant.stopTopics", "Укажите запрещённые темы будущего ассистента", bool(rules.get("stopTopics")))
        need(9, "assistant.handoffRules", "Укажите, как передать сложное обращение человеку", bool(rules.get("handoffRules","").strip()))
    need(10, "connectionPlan", "Выберите отложить подключение или сохраните план каналов", bool(plan))
    complete = sum(not missing for missing in rows[:10])
    if complete != 10:
        need(11, "incomplete", "Заполните обязательные данные в отмеченных шагах", False)
    submitted = bool(saved and saved.submitted_at)
    need(12, "moderation", "Отправьте готовый профиль на ручную модерацию", submitted or company.status == "active")
    progress = {"currentStep": saved.current_step if saved else 1,
                "progress": (complete + int(not rows[10]) + int(not rows[11])) * 100 // 12}
    if summary:
        return progress
    latest_review = m.Moderation.objects.filter(company=company).order_by("-created_at", "-pk").first()
    return {
        "companyId": str(company.pk), "revision": saved.revision if saved else 0, **progress,
        "steps":[{"step":n, "title":title, "complete":not rows[n-1], "missing":rows[n-1]} for n,title in enumerate(STEPS, 1)],
        "company": {"name":company.name,"sphere":company.sphere,"timezone":company.timezone,"currency":company.currency,
                    "country":company.country,"contactEmail":company.contact_email,"contactPhone":company.contact_phone,
                    "hours":company.hours,"status":company.status},
        "counts":{"branches":len(branches),"services":service_count,"staff":max(team_count, staff.count()),"knowledgeVersion":published.version if published else None},
        "template":TEMPLATES.get(company.sphere, TEMPLATES["other"]),
        "assistant": {"version":assistant.version,"configuration":assistant.configuration} if assistant else None,
        "connectionPlan":plan, "moderator":{"status":latest_review.status,"reason":latest_review.reason,
              "submittedAt":saved.submitted_at} if latest_review and saved else None,
        "actualAiStatus":"not_connected",
    }


def owner_overview(ctx):
    """Project the existing owner's wizard and moderation state, not a second readiness policy."""
    if ctx.member.role != "owner":
        return {}
    from .platform5.moderation import REASONS_LABEL, events

    saved = BusinessOnboarding.objects.filter(company=ctx.company).first()
    try:
        onboarding = resolved_state(ctx, saved, summary=True)
    except ValidationError:
        # A knowledge snapshot over its validation limit is not 0% completion.
        onboarding = None
    state = events(ctx.company).values_list("state", flat=True).first() or "draft"
    return {"onboarding": onboarding, "moderation": {"state": state, "stateLabel": REASONS_LABEL[state]}}


class WizardView(APIView):
    @extend_schema(responses=WizardState)
    def get(self, request):
        ctx = owner_context(request)
        return Response(resolved_state(ctx, BusinessOnboarding.objects.filter(company=ctx.company).first()))

    @extend_schema(request=DraftInput, responses=WizardState)
    @transaction.atomic
    def patch(self, request):
        ctx = owner_context(request, lock=True)
        if not isinstance(request.data, dict):
            raise ValidationError("Ожидается объект.")
        # Most steps update just the matching subset of existing company fields.
        data = prepare(DraftInput, request.data)
        draft, _ = BusinessOnboarding.objects.get_or_create(company=ctx.company)
        if draft.revision != data["revision"]:
            raise Conflict()
        company_fields = data.get("company", {})
        if company_fields:
            for key,val in company_fields.items():
                setattr(ctx.company,key,val)
            ctx.company.save(update_fields=list(company_fields))
            s.audit(ctx, "onboarding.company.update", ctx.company.pk, after={"fields":list(company_fields)})
        if "assistant" in data:
            from .platform5.plans_guard import ensure_capability
            if data["assistant"]["mode"]!="off":
                ensure_capability(ctx.company.pk,"assistantModes",data["assistant"]["mode"],lock=False)
            current = latest_configuration(ctx.company)
            if not current or current.configuration != data["assistant"]:
                version = current.version + 1 if current else 1
                AssistantConfigurationVersion.objects.create(company=ctx.company,version=version,
                                                                configuration=data["assistant"],actor=request.user)
                s.audit(ctx,"onboarding.assistant.version",ctx.company.pk,after={"version":version})
        if "connectionPlan" in data and draft.connection_plan != data["connectionPlan"]:
            draft.connection_plan = data["connectionPlan"]
            s.audit(ctx, "onboarding.connection.plan", ctx.company.pk)
        draft.current_step = data["step"]
        draft.revision += 1
        draft.save(update_fields=["current_step","revision","connection_plan","updated_at"])
        return Response(resolved_state(ctx,draft))


class VersionOutput(serializers.Serializer):
    version = serializers.IntegerField()
    createdAt = serializers.DateTimeField()
    configuration = ConfigurationInput()


class AssistantVersionsView(APIView):
    @extend_schema(responses=VersionOutput(many=True))
    def get(self, request):
        ctx = owner_context(request)
        rows = AssistantConfigurationVersion.objects.filter(company=ctx.company).order_by("-version")[:50]
        return Response([{"version":v.version,"configuration":v.configuration,"createdAt":v.created_at} for v in rows])


class SubmitView(APIView):
    @extend_schema(request=SubmitInput, responses=WizardState)
    @transaction.atomic
    def post(self, request):
        ctx = owner_context(request,lock=True)
        data = prepare(SubmitInput,request.data)
        draft, _ = BusinessOnboarding.objects.get_or_create(company=ctx.company)
        existing = m.Moderation.objects.filter(company=ctx.company).order_by("-created_at", "-pk").first()
        if existing and existing.status == "queued" and draft.submitted_at:
            return Response(resolved_state(ctx,draft))
        if draft.revision != data["revision"]:
            raise Conflict()
        if ctx.company.status not in {"onboarding","moderation"} or (existing and existing.status not in {"needs_changes","changes_requested"}):
            raise Conflict("Текущий статус компании не позволяет снова отправить анкету.")
        from .platform5.moderation_models import ModerationReviewEvent
        previous=ModerationReviewEvent.objects.filter(company=ctx.company).order_by("-revision").first()
        if previous and previous.state=="changes_requested" and previous.event!="corrected":
            raise Conflict("Сначала опишите исправления в разделе Модерация.")
        state = resolved_state(ctx,draft)
        missing = {str(row["step"]):[x["label"] for x in row["missing"]] for row in state["steps"][:10] if row["missing"]}
        if missing:
            raise ValidationError({"steps":missing})
        review = m.Moderation.objects.create(company=ctx.company,status="queued")
        ctx.company.status = "moderation"
        ctx.company.save(update_fields=["status"])
        draft.current_step = 12
        draft.submitted_at = timezone.now()
        draft.revision += 1
        draft.save(update_fields=["current_step","submitted_at","revision","updated_at"])
        from .platform5.moderation import enrol_submission
        enrol_submission(ctx.company,ctx.user,review)
        s.audit(ctx, "onboarding.submit", review.pk, after={
            "manualReview":True, "sensitiveSphere":ctx.company.sphere in SENSITIVE,
            "knowledgeVersion":state["counts"]["knowledgeVersion"],
            "assistantConfigurationVersion":state["assistant"]["version"],
        })
        return Response(resolved_state(ctx,draft))
