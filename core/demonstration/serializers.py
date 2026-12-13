"""Strict, small schemas. Demo forms never accept arbitrary request objects."""
from collections.abc import Mapping
import re

from rest_framework import serializers

from core.business_knowledge import CONTACT_PATTERN
from . import services
from .templates import ROLES


class ExplicitFields(serializers.Serializer):
    def to_internal_value(self, data):
        if isinstance(data, Mapping) and set(data) - set(self.fields):
            raise serializers.ValidationError({"non_field_errors": ["Недопустимые поля запроса."]})
        return super().to_internal_value(data)


class ExplicitBoolean(serializers.BooleanField):
    def to_internal_value(self, data):
        if type(data) is not bool:
            raise serializers.ValidationError("Явное подтверждение передаётся значением true или false.")
        return data


class SyntheticText(serializers.CharField):
    def to_internal_value(self, data):
        if not isinstance(data, str):
            raise serializers.ValidationError("Ожидается текст.")
        value = super().to_internal_value(data)
        if CONTACT_PATTERN.search(value) or re.search(r"[\x00-\x1f\x7f<>]|(?i:https?://)", value):
            raise serializers.ValidationError("Не указывайте контакты, HTML или ссылки.")
        return value


class DemoNamed(ExplicitFields):
    name = SyntheticText(max_length=120)


class DemoPrice(DemoNamed):
    amount = serializers.IntegerField(min_value=0, max_value=1000000)
    currency = serializers.ChoiceField(choices=("KGS", "KZT", "RUB", "USD"))


class DemoFaq(ExplicitFields):
    question = SyntheticText(max_length=240)
    answer = SyntheticText(max_length=500)


class DemoSlot(ExplicitFields):
    id = serializers.RegexField(r"\A[a-z0-9][a-z0-9-]{0,31}\Z", max_length=32)
    label = SyntheticText(max_length=120)
    service = SyntheticText(max_length=120)


class DemoAssistant(ExplicitFields):
    greeting = SyntheticText(max_length=200)
    tone = SyntheticText(max_length=80)


class DemoTemplateConfig(ExplicitFields):
    companyName = SyntheticText(max_length=120)
    description = SyntheticText(max_length=500)
    services = DemoNamed(many=True, allow_empty=False, max_length=8)
    prices = DemoPrice(many=True, allow_empty=False, max_length=8)
    staff = DemoNamed(many=True, allow_empty=False, max_length=8)
    schedule = SyntheticText(max_length=250)
    faq = DemoFaq(many=True, allow_empty=False, max_length=12)
    bookingRules = SyntheticText(max_length=500)
    slots = DemoSlot(many=True, allow_empty=False, max_length=12)
    assistantSettings = DemoAssistant()

    def validate(self, attrs):
        def unique(items, field_name):
            source = [x[field_name].casefold() for x in items]
            if len(set(source)) != len(source):
                raise serializers.ValidationError(f"Повтор {field_name}.")
            return set(source)
        unique(attrs["staff"], "name")
        offered = unique(attrs["services"], "name")
        unique(attrs["slots"], "id")
        if not unique(attrs["prices"], "name").issubset(offered) or not {
            x["service"].casefold() for x in attrs["slots"]
        }.issubset(offered):
            raise serializers.ValidationError("Цены и слоты должны ссылаться на указанные учебные услуги.")
        return attrs


class DemoTemplateOutput(DemoTemplateConfig):
    slug = serializers.ChoiceField(choices=ROLES)
    version = serializers.IntegerField(min_value=1)


class DemoTemplateIndexOutput(serializers.Serializer):
    enabled = serializers.BooleanField()
    templates = DemoTemplateOutput(many=True)


class DemoTemplateSingleOutput(serializers.Serializer):
    template = DemoTemplateOutput()


class DemoTemplatePatchInput(DemoTemplateConfig):
    expectedVersion = serializers.IntegerField(min_value=1, max_value=1000000000)

    def validate(self, attrs):
        # The complete merged document is checked by DemoTemplateConfig after locking.
        if "expectedVersion" not in attrs or len(attrs) < 2:
            raise serializers.ValidationError("Укажите версию и минимум одно поле для изменения.")
        return attrs


class DemoStartInput(ExplicitFields):
    role = serializers.ChoiceField(choices=ROLES)
    mode = serializers.ChoiceField(choices=("template", "your_business"))
    sourceUrl = serializers.CharField(max_length=254, required=False)
    sourceConfirmed = ExplicitBoolean(required=False)

    def validate(self, attrs):
        if attrs["mode"] == "your_business":
            if not attrs.get("sourceUrl") or attrs.get("sourceConfirmed") is not True:
                raise serializers.ValidationError("Нужен разрешённый сайт компании и подтверждение.")
        elif "sourceUrl" in attrs or "sourceConfirmed" in attrs:
            raise serializers.ValidationError("Этот учебный режим не использует сайт компании.")
        return attrs


class DemoHistory(serializers.Serializer):
    action = serializers.ChoiceField(choices=tuple(services.ACTIONS))
    at = serializers.DateTimeField()
    label = serializers.CharField()


class DemoLead(serializers.Serializer):
    id = serializers.UUIDField()
    role = serializers.CharField()


class DemoBooking(DemoLead):
    slotId = serializers.CharField()
    label = serializers.CharField()


class DemoSessionOutput(serializers.Serializer):
    id = serializers.UUIDField()
    mode = serializers.ChoiceField(choices=("template", "your_business"))
    role = serializers.ChoiceField(choices=ROLES)
    template = DemoTemplateOutput()
    createdAt = serializers.DateTimeField()
    expiresAt = serializers.DateTimeField()
    state = serializers.ChoiceField(choices=("active", "finished", "revoked"))
    history = DemoHistory(many=True)
    lead = DemoLead(allow_null=True)
    booking = DemoBooking(allow_null=True)
    resultLinkStatus = serializers.ChoiceField(choices=("not_requested", "prepared_only", "revoked"))
    sourceUrl = serializers.CharField(allow_null=True)
    reviewStatus = serializers.ChoiceField(choices=("not_requested", "pending", "approved", "rejected"))
    accessCode = serializers.CharField(required=False)


class DemoSessionEnvelope(serializers.Serializer):
    session = DemoSessionOutput()


class DemoStarted(DemoSessionEnvelope):
    token = serializers.CharField()


class DemoChanged(DemoSessionEnvelope):
    replayed = serializers.BooleanField()
    resultToken = serializers.CharField(required=False)


class DemoActionInput(ExplicitFields):
    action = serializers.ChoiceField(choices=tuple(services.ACTIONS))
    requestId = serializers.UUIDField()
    role = serializers.ChoiceField(choices=ROLES, required=False)
    slotId = serializers.RegexField(r"\A[a-z0-9][a-z0-9-]{0,31}\Z", max_length=32, required=False)
    consent = ExplicitBoolean(required=False)

    def validate(self, attrs):
        required = {"switch_role": "role", "create_booking": "slotId", "approve_result_link": "consent"}.get(attrs["action"])
        extras = set(attrs) - {"action", "requestId"}
        if extras != ({required} if required else set()) or (required == "consent" and not attrs[required]):
            raise serializers.ValidationError("Для действия требуются соответствующие поля и явное согласие на ссылку.")
        return attrs


class DemoReviewFields(ExplicitFields):
    brandName = SyntheticText(max_length=120, required=False)
    businessDescription = SyntheticText(max_length=500, required=False)


class DemoCodeInput(ExplicitFields):
    code = serializers.RegexField(rf"\A{services.CODE}\Z", max_length=32)


class DemoReviewLookup(DemoCodeInput):
    reason = serializers.CharField(max_length=150)

    def validate(self, attrs):
        if attrs["code"] in attrs["reason"]:
            raise serializers.ValidationError({"reason": "Код доступа не должен попадать в журнал оснований."})
        return attrs


class DemoReviewInput(DemoReviewLookup):
    expectedVersion = serializers.IntegerField(min_value=1, max_value=1000000000)
    decision = serializers.ChoiceField(choices=("approved", "rejected"))
    fields = DemoReviewFields(required=False)

    def validate(self, attrs):
        attrs = super().validate(attrs)
        if (attrs["decision"] == "approved") != bool(attrs.get("fields")):
            raise serializers.ValidationError("Для одобрения нужны проверенные поля, а для отказа оставьте их пустыми.")
        return attrs


class DemoReviewOutput(serializers.Serializer):
    mode = serializers.ChoiceField(choices=("your_business",))
    sourceUrl = serializers.CharField()
    reviewStatus = serializers.CharField()
    version = serializers.IntegerField()
    fields = DemoReviewFields()
    expiresAt = serializers.DateTimeField()


class DemoTransferInput(DemoCodeInput):
    confirm = ExplicitBoolean()
    expectedCompanyId = serializers.UUIDField()
    expectedVersion = serializers.IntegerField(min_value=1)
    expectedFields = serializers.ListField(child=serializers.ChoiceField(choices=tuple(services.TRANSFER_FIELDS.values())),
                                           max_length=2, allow_empty=True)

    def validate_expectedFields(self, value):
        if len(value) != len(set(value)):
            raise serializers.ValidationError("Поля не должны повторяться.")
        return value

    def validate_confirm(self, value):
        if value is not True:
            raise serializers.ValidationError("Подтвердите перенос в выбранную компанию.")
        return value


class DemoTransferOutput(serializers.Serializer):
    status = serializers.ChoiceField(choices=("transferred", "already_transferred", "preview", "no_changes"))
    importedFields = serializers.ListField(child=serializers.CharField())
    skippedFields = serializers.ListField(child=serializers.CharField())
    targetCompanyName = serializers.CharField()
    targetCompanyId = serializers.UUIDField()
    version = serializers.IntegerField()
    reviewStatus = serializers.ChoiceField(choices=("approved",))
    fields = serializers.DictField(child=serializers.CharField())


class DemoError(serializers.Serializer):
    detail = serializers.CharField()
    code = serializers.CharField(required=False)
