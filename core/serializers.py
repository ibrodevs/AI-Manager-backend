import re, json
from uuid import UUID
from django.core.serializers.json import DjangoJSONEncoder
from zoneinfo import ZoneInfo, ZoneInfoNotFoundError
from django.db import IntegrityError, models, transaction
from rest_framework import serializers
from . import models as m


def camel(key):
    return re.sub(r"_([a-z])", lambda x: x[1].upper(), key)


def snake(key):
    return re.sub(r"[A-Z]", lambda x: "_" + x[0].lower(), key)


def phone(value):
    value = re.sub(r"[\s()\-]", "", value)
    if not re.fullmatch(r"\+[1-9]\d{7,14}", value):
        raise serializers.ValidationError(
            "Телефон должен быть в формате E.164, например +996555123456."
        )
    return value


class DomainSerializer(serializers.ModelSerializer):
    """Camel case contract shared with Next.js; JSON payload keys stay untouched."""

    def _save_contact(self, save):
        try:
            # Keep the outer request transaction usable when a concurrent
            # insert wins the unique company/phone constraint.
            with transaction.atomic():
                return save()
        except IntegrityError:
            phone_value = self.validated_data.get("phone")
            if phone_value and m.Contact.objects.filter(
                company=self.context["company"], phone=phone_value
            ).exclude(pk=self.instance.pk if self.instance else None).exists():
                raise serializers.ValidationError({"phone": "Контакт с таким номером уже существует."})
            raise

    def create(self, validated_data):
        if self.Meta.model is m.Contact:
            return self._save_contact(lambda: super(DomainSerializer, self).create(validated_data))
        return super().create(validated_data)

    def update(self, instance, validated_data):
        if self.Meta.model is m.Contact:
            return self._save_contact(lambda: super(DomainSerializer, self).update(instance, validated_data))
        return super().update(instance, validated_data)

    def to_representation(self, obj):
        data = super().to_representation(obj)
        out = {}
        for k, v in data.items():
            f = self.Meta.model._meta.get_field(k) if k not in ["pk"] else None
            key = k + "_id" if isinstance(f, models.ForeignKey) else k
            if k not in ("company", "created_by"):
                out[camel(key)] = (
                    str(v) if isinstance(f, models.ForeignKey) and v is not None else v
                )
        if hasattr(obj, "contact_id"):
            out["contactName"] = obj.contact.name or None if obj.contact else None
            out["contactPhone"] = obj.contact.phone if obj.contact else None
        if isinstance(obj, m.Appointment):
            out["serviceName"] = obj.service.name if obj.service else None
        if isinstance(obj, m.Membership):
            out.update(
                name=obj.user.get_full_name() or obj.user.email,
                email=obj.user.email,
                telegramLinked=False,
            )
        if isinstance(obj, m.Call):
            # Only the bounded owner export supplies this server-side, tenant-scoped map.
            export_leads = self.context.get("phone_export_lead_ids")
            out.update(
                isNewCaller=False,
                numberId=str(obj.number_id or ""),
                leadIds=export_leads.get(obj.pk, []) if export_leads is not None else [
                    str(x)
                    for x in m.Lead.objects.filter(
                        company=obj.company, source="call", source_id=obj.pk
                    ).values_list("id", flat=True)
                ],
            )
        return out

    def to_internal_value(self, data):
        if not isinstance(data, dict):
            return super().to_internal_value(data)
        mapped = {}
        fields = {f.name: f for f in self.Meta.model._meta.fields}
        for key, value in data.items():
            k = snake(key)
            if (
                k.endswith("_id")
                and k[:-3] in fields
                and isinstance(fields[k[:-3]], models.ForeignKey)
            ):
                k = k[:-3]
            mapped[k] = value
        # Reject cross-tenant FKs, including IDs nested in JSON arrays.
        for k, v in mapped.items():
            f = fields.get(k)
            if isinstance(f, models.ForeignKey) and v is not None:
                if f.related_model is m.Company:
                    raise serializers.ValidationError(
                        {"company": "Компания задаётся сессией."}
                    )
                if issubclass(f.related_model, m.TenantModel):
                    try:
                        pk = UUID(str(v))
                    except (TypeError, ValueError):
                        raise serializers.ValidationError({camel(k): "Некорректный идентификатор."})
                    scoped = f.related_model.objects.filter(pk=pk, company=self.context["company"])
                    if f.related_model is m.Branch:
                        scoped = scoped.filter(archived_at__isnull=True)
                    if not scoped.exists():
                        raise serializers.ValidationError({camel(k): "Объект не найден."})
                elif k in ["user", "assignee"]:
                    key = str(v)
                    if (
                        not key.isascii() or not key.isdecimal() or len(key) > 19
                        or int(key) > 2**63 - 1
                        or not m.Membership.objects.filter(
                            company=self.context["company"], user_id=key, disabled_at=None
                        ).exists()
                    ):
                        raise serializers.ValidationError({k: "Сотрудник не найден."})
        for k, model in [
            ("branch_ids", m.Branch),
            ("service_ids", m.Service),
            ("staff_ids", m.Staff),
        ]:
            if k not in mapped:
                continue
            value = mapped[k]
            if not isinstance(value, list) or len(value) > 100:
                raise serializers.ValidationError({camel(k): "Ожидается список до 100 объектов."})
            try:
                ids = {UUID(str(item)) for item in value}
            except (TypeError, ValueError):
                raise serializers.ValidationError({camel(k): "Некорректный идентификатор."})
            scoped = model.objects.filter(company=self.context["company"], pk__in=ids)
            if model is m.Branch:
                scoped = scoped.filter(archived_at__isnull=True)
            if scoped.count() != len(ids):
                raise serializers.ValidationError({camel(k): "Объект не найден."})
        return super().to_internal_value(mapped)

    def validate(self, data):
        for k in ["phone", "contact_phone", "transfer_phone", "e164"]:
            if data.get(k):
                data[k] = phone(data[k])
        if self.Meta.model is m.Contact:
            if self.instance is None:
                for key in ("name", "phone", "channels"):
                    if not data.get(key):
                        raise serializers.ValidationError({key: "Обязательное поле."})
            for key in ("name", "phone"):
                if key in data and not str(data[key] or "").strip():
                    raise serializers.ValidationError({key: "Обязательное поле."})
            if "name" in data:
                data["name"] = data["name"].strip()
            if "organization" in data:
                data["organization"] = data["organization"].strip()
            if "channels" in data:
                allowed = {"phone", "telegram", "whatsapp", "instagram", "facebook", "widget"}
                channels = data["channels"]
                if not isinstance(channels, list) or not channels or any(
                    not isinstance(channel, str) or channel not in allowed for channel in channels
                ):
                    raise serializers.ValidationError({"channels": "Выберите способ связи."})
                data["channels"] = list(dict.fromkeys(channels))
            if data.get("phone") and m.Contact.objects.filter(
                company=self.context["company"], phone=data["phone"]
            ).exclude(pk=self.instance.pk if self.instance else None).exists():
                raise serializers.ValidationError({"phone": "Контакт с таким номером уже существует."})
        if "timezone" in data:
            try:
                ZoneInfo(data["timezone"])
            except ZoneInfoNotFoundError:
                raise serializers.ValidationError(
                    {"timezone": "Неизвестный часовой пояс."}
                )
        if (
            self.Meta.model is m.Lead
            and data.get("status") == "lost"
            and not data.get("lost_reason", getattr(self.instance, "lost_reason", ""))
        ):
            raise serializers.ValidationError({"lostReason": "Укажите причину отказа."})
        if self.Meta.model is m.Service:
            if "knowledge_details" in data:
                value = data["knowledge_details"]
                if not isinstance(value,dict) or any(key not in {"limits","upsell","exclusions"} or not isinstance(text,str) or len(text)>1000 for key,text in value.items()):
                    raise serializers.ValidationError({"knowledgeDetails":"Разрешены текстовые ограничения, рекомендации и исключения (до 1000 символов)."})
            get = lambda k: data.get(k, getattr(self.instance, k, None))
            t, lo, hi = get("price_type"), get("price_min"), get("price_max")
            if t == "after_inspection" and (lo is not None or hi is not None):
                raise serializers.ValidationError(
                    "Цена после осмотра не содержит чисел."
                )
            if t == "exact" and (lo is None or hi is not None):
                raise serializers.ValidationError("Укажите точную цену.")
            if t == "range" and (lo is None or hi is None or hi < lo):
                raise serializers.ValidationError("Укажите корректный диапазон цен.")
        return data


# Credential material and gateway bookkeeping are not business-domain fields.
CALL_INTERNAL = {"session_token_hash", "session_expires_at", "lease_expires_at", "trunk_id", "last_sequence"}
CALL_MANUAL = {"contact", "assignee", "rating", "rating_reason", "flags", "callback_done_at"}


def serializer_for(model, readonly=()):
    exclude = (["company", "created_by"] if model is m.Contact else
               ["company"] if issubclass(model, m.TenantModel) else [])
    if model is m.Call:
        exclude = [*exclude, *sorted(CALL_INTERNAL)]
        readonly = sorted({f.name for f in model._meta.fields} - set(exclude) - CALL_MANUAL)

    meta = type(
        "Meta",
        (),
        {
            "model": model,
            "exclude": exclude,
            "read_only_fields": ["id", "created_at", *readonly],
        },
    )
    return type(model.__name__ + "Serializer", (DomainSerializer,), {"Meta": meta})


def serialize(obj, many=False):
    if many:
        return [serialize(x) for x in obj]
    return json.loads(
        json.dumps(serializer_for(type(obj))(obj).data, cls=DjangoJSONEncoder)
    )
