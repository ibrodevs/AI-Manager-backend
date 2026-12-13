"""Stage-2 organization and access lifecycle. All lookups have explicit scope."""
from datetime import timedelta
import re
import secrets
import uuid
from urllib.parse import urlsplit
from zoneinfo import ZoneInfo, ZoneInfoNotFoundError

from django.conf import settings

from django.db import transaction
from django.db.models import Case, Q, Value, When
from django.utils import timezone
from drf_spectacular.utils import extend_schema, inline_serializer, OpenApiExample, OpenApiParameter, OpenApiTypes
from rest_framework import serializers
from rest_framework.exceptions import APIException, NotFound, PermissionDenied, ValidationError
from rest_framework.parsers import MultiPartParser
from rest_framework.response import Response
from rest_framework.views import APIView

from . import models as m
from . import services as s
from .auth import digest
from .images import normalize_image, protected_image_response
from .middleware import set_tenant
from .pagination import CorePagination, SEARCH_PARAMETER
from .serializers import phone

PAGE_PARAMS = [SEARCH_PARAMETER, OpenApiParameter("limit", int), OpenApiParameter("offset", int)]

MANAGED_ROLES = ("admin", "staff", "accountant")
DAYS = {"mon", "tue", "wed", "thu", "fri", "sat", "sun"}
TIME = re.compile(r"(?:[01][0-9]|2[0-3]):[0-5][0-9]")
PERMISSIONS = {"edit_questionnaire", "integrations"}


class InviteDeliveryUnavailable(APIException):
    status_code = 503
    default_code = "delivery_unavailable"
    default_detail = "Почтовый канал или публичный адрес приложения для приглашений не настроен."


def paged(request, records, project):
    pager = CorePagination()
    part = pager.paginate_queryset(records, request)
    return pager.get_paginated_response([project(item) for item in part])


def search(request):
    value = request.query_params.get("search", "").strip()
    if len(value) > 100:
        raise ValidationError({"search": "До 100 символов."})
    return value


def prepare(klass, data, partial=False):
    form = klass(data=data, partial=partial)
    form.is_valid(raise_exception=True)
    return form.validated_data


def schedule(value):
    if not isinstance(value, dict) or set(value) - DAYS:
        raise ValidationError("Используйте дни mon–sun и интервалы {start,end}.")
    for spans in value.values():
        if not isinstance(spans, list) or len(spans) > 8:
            raise ValidationError("До 8 интервалов на один день.")
        checked = []
        for span in spans:
            if (
                not isinstance(span, dict) or set(span) != {"start", "end"}
                or not all(isinstance(v, str) and TIME.fullmatch(v) for v in span.values())
                or span["start"] >= span["end"]
            ):
                raise ValidationError("Интервалы должны иметь начало и конец ЧЧ:ММ в одном дне.")
            checked.append((span["start"], span["end"]))
        ordered = sorted(checked)
        if any(a[1] > b[0] for a, b in zip(ordered, ordered[1:])):
            raise ValidationError("Рабочие интервалы не должны пересекаться.")
    return value


def zone(value):
    try:
        ZoneInfo(value)
    except (ZoneInfoNotFoundError, ValueError):
        raise ValidationError("Укажите часовой пояс IANA.")
    return value


def phone_or_empty(value):
    return phone(value) if value else ""


class StrictSerializer(serializers.Serializer):
    def to_internal_value(self, data):
        if isinstance(data, dict):
            unknown = set(data) - set(self.fields)
            if unknown:
                raise ValidationError({key: "Неизвестное поле." for key in sorted(unknown)})
        return super().to_internal_value(data)


class CompanyInput(StrictSerializer):
    name = serializers.CharField(max_length=160)
    sphere = serializers.ChoiceField(choices=m.Company._meta.get_field("sphere").choices, required=False)
    timezone = serializers.CharField(max_length=64, required=False, validators=[zone])
    currency = serializers.ChoiceField(choices=m.Company._meta.get_field("currency").choices, required=False)
    country = serializers.RegexField(r"^(?:[A-Za-z]{2})?$", max_length=2, required=False, allow_blank=True)
    contactEmail = serializers.EmailField(source="contact_email", required=False, allow_blank=True)
    contactPhone = serializers.CharField(source="contact_phone", max_length=30, required=False, allow_blank=True)
    hours = serializers.JSONField(validators=[schedule], required=False)
    settings = serializers.JSONField(required=False)

    def validate_country(self, value):
        return value.upper()

    def validate_contactPhone(self, value):
        return phone_or_empty(value)

    def validate_settings(self, value):
        if not isinstance(value, dict) or set(value) - {"language", "notificationsEnabled"}:
            raise ValidationError("Допустимы настройки language и notificationsEnabled.")
        if ("language" in value and value["language"] not in ("ru", "ky")) or (
            "notificationsEnabled" in value and type(value["notificationsEnabled"]) is not bool
        ):
            raise ValidationError("Проверьте значения настроек.")
        return value


class BranchInput(StrictSerializer):
    name = serializers.CharField(max_length=160)
    address = serializers.CharField(max_length=500, required=False, allow_blank=True)
    landmarks = serializers.CharField(max_length=500, required=False, allow_blank=True)
    hours = serializers.JSONField(validators=[schedule], required=False)
    phones = serializers.ListField(child=serializers.CharField(max_length=30), max_length=8, required=False)
    email = serializers.EmailField(required=False, allow_blank=True)
    memberIds = serializers.ListField(child=serializers.UUIDField(), max_length=100, required=False)
    serviceIds = serializers.ListField(child=serializers.UUIDField(), max_length=100, required=False)
    phoneNumberIds = serializers.ListField(child=serializers.UUIDField(), max_length=100, required=False)

    def validate_phones(self, value):
        return list(dict.fromkeys(phone(x) for x in value))


class MemberInput(StrictSerializer):
    role = serializers.ChoiceField(choices=MANAGED_ROLES, required=False)
    branchIds = serializers.ListField(child=serializers.UUIDField(), max_length=100, required=False)
    serviceIds = serializers.ListField(child=serializers.UUIDField(), max_length=100, required=False)
    hours = serializers.JSONField(validators=[schedule], required=False)
    transferPhone = serializers.CharField(source="transfer_phone", max_length=30, required=False, allow_blank=True)
    displayName = serializers.CharField(source="display_name", max_length=120, required=False, allow_blank=True)
    active = serializers.BooleanField(required=False)
    permissions = serializers.JSONField(required=False)

    def validate_transferPhone(self, value):
        return phone_or_empty(value)

    def validate_permissions(self, value):
        if not isinstance(value, dict) or set(value) - PERMISSIONS or any(type(x) is not bool for x in value.values()):
            raise ValidationError("Поддерживаются только явно указанные разрешения администратора.")
        return value


class InviteInput(StrictSerializer):
    email = serializers.EmailField()
    role = serializers.ChoiceField(choices=MANAGED_ROLES)
    delivery = serializers.ChoiceField(choices=("manual", "email"), default="manual")
    branchIds = serializers.ListField(child=serializers.UUIDField(), max_length=100, required=False)


class TokenInput(StrictSerializer):
    token = serializers.CharField(max_length=200, write_only=True)


class TransferInput(StrictSerializer):
    memberId = serializers.UUIDField()


class LogoInput(StrictSerializer):
    logo = serializers.FileField()


class CompanyPayload(serializers.Serializer):
    id = serializers.UUIDField()
    name = serializers.CharField()
    sphere = serializers.CharField()
    timezone = serializers.CharField()
    currency = serializers.CharField()
    status = serializers.CharField()
    country = serializers.CharField(allow_blank=True)
    contactEmail = serializers.EmailField(allow_blank=True)
    contactPhone = serializers.CharField(allow_blank=True)
    hours = serializers.JSONField()
    settings = serializers.JSONField()
    hasLogo = serializers.BooleanField()
    archivedAt = serializers.DateTimeField(allow_null=True)
    deletionRequestedAt = serializers.DateTimeField(allow_null=True)
    role = serializers.CharField(help_text="owner, admin, staff или accountant")
    organization = inline_serializer("OrganizationReference", {"id": serializers.UUIDField(), "name": serializers.CharField()}, allow_null=True)


class BranchPayload(serializers.Serializer):
    id = serializers.UUIDField()
    name = serializers.CharField()
    address = serializers.CharField(allow_blank=True)
    landmarks = serializers.CharField(allow_blank=True)
    hours = serializers.JSONField()
    phones = serializers.ListField(child=serializers.CharField())
    email = serializers.EmailField(allow_blank=True)
    archivedAt = serializers.DateTimeField(allow_null=True)
    memberIds = serializers.ListField(child=serializers.UUIDField(), required=False)
    serviceIds = serializers.ListField(child=serializers.UUIDField(), required=False)
    phoneNumberIds = serializers.ListField(child=serializers.UUIDField(), required=False)


class MemberPayload(serializers.Serializer):
    id = serializers.UUIDField()
    userId = serializers.CharField()
    name = serializers.CharField()
    displayName = serializers.CharField(allow_blank=True)
    email = serializers.EmailField(allow_blank=True)
    role = serializers.CharField(help_text="owner, admin, staff или accountant")
    permissions = serializers.DictField(child=serializers.BooleanField())
    branchIds = serializers.ListField(child=serializers.UUIDField())
    serviceIds = serializers.ListField(child=serializers.UUIDField())
    hours = serializers.JSONField()
    transferPhone = serializers.CharField(allow_blank=True)
    disabledAt = serializers.DateTimeField(allow_null=True)
    removedAt = serializers.DateTimeField(allow_null=True)


class InvitationPayload(serializers.Serializer):
    id = serializers.UUIDField()
    email = serializers.EmailField()
    role = serializers.CharField(help_text="admin, staff или accountant")
    branchIds = serializers.ListField(child=serializers.UUIDField())
    expiresAt = serializers.DateTimeField()
    acceptedAt = serializers.DateTimeField(allow_null=True)
    revokedAt = serializers.DateTimeField(allow_null=True)
    delivery = serializers.ChoiceField(choices=("unavailable", "manual", "smtp_accepted"))
    inviteUrl = serializers.CharField(required=False)


class AuditPayload(serializers.Serializer):
    id = serializers.UUIDField()
    createdAt = serializers.DateTimeField()
    actorName = serializers.CharField()
    action = serializers.CharField()
    entity = serializers.CharField()
    before = serializers.JSONField(allow_null=True)
    after = serializers.JSONField(allow_null=True)
    ip = serializers.IPAddressField(allow_null=True)


def page_payload(name, row):
    return inline_serializer(name, {
        "count": serializers.IntegerField(min_value=0),
        "next": serializers.URLField(allow_null=True),
        "previous": serializers.URLField(allow_null=True),
        "results": row(many=True),
    })


COMPANY_EXAMPLE = OpenApiExample("Вымышленная компания", request_only=True, value={
    "name": "Тестовый офис", "sphere": "other", "timezone": "Asia/Bishkek",
    "country": "KG", "hours": {"mon": [{"start": "09:00", "end": "18:00"}]},
})


def email_verified(user):
    from .identity import verified_email
    return verified_email(user)


def verified_contact(user):
    from .identity import has_verified_contact
    return has_verified_contact(user)


def recent_mfa(request):
    from .identity import require_recent_mfa
    require_recent_mfa(request)
    if not m.MFADevice.objects.filter(user=request.user, confirmed=True).exists():
        raise PermissionDenied("Включите 2FA перед выполнением действия.", code="recent_mfa_required")


def owner_context(request, *, archived=False, lock=False, owner=True):
    company_id = request.headers.get("X-Company-ID")
    members = m.Membership.objects.filter(user=request.user, disabled_at__isnull=True).order_by("created_at", "id")
    if company_id:
        try:
            members = members.filter(company_id=uuid.UUID(company_id))
        except ValueError as exc:
            raise NotFound() from exc
    for member in members:
        set_tenant(member.company_id)
        companies = m.Company.objects
        if lock:
            companies = companies.select_for_update()
        company = companies.filter(pk=member.company_id).first()
        if not company or (company.archived_at and not archived) or (company.status == "closed" and not company.archived_at):
            continue
        if lock:
            member = m.Membership.objects.select_for_update().filter(
                pk=member.pk, disabled_at__isnull=True
            ).first()
            if member is None:
                continue
        if company.archived_at and member.role != "owner":
            continue
        if owner and member.role != "owner":
            raise PermissionDenied("Требуются права собственника.")
        request.member, request.company = member, company
        return request
    raise NotFound("Компания не найдена.")


def values(model, ctx, ids, **extra):
    keys = set(ids)
    qs = model.objects.filter(company_id=ctx.company.pk, pk__in=keys, **extra)
    if qs.count() != len(keys):
        raise NotFound("Указанный объект не найден.")
    return [str(key) for key in dict.fromkeys(ids)]


def object_in(model, ctx, pk, **extra):
    obj = model.objects.filter(company_id=ctx.company.pk, pk=pk, **extra).first()
    if obj is None:
        raise NotFound("Объект не найден.")
    return obj


def company_json(company, member):
    organization = m.Organization.objects.filter(pk=company.organization_id, company=company).first() if company.organization_id else None
    return dict(
        id=str(company.pk), name=company.name, sphere=company.sphere, timezone=company.timezone,
        organization={"id": str(organization.pk), "name": organization.name} if organization else None,
        currency=company.currency, status=company.status, country=company.country,
        contactEmail=company.contact_email, contactPhone=company.contact_phone,
        hours=company.hours, settings=company.settings, archivedAt=company.archived_at,
        deletionRequestedAt=company.deletion_requested_at, role=member.role, hasLogo=m.CompanyLogo.objects.filter(company_id=company.pk).exists(),
    )


def member_json(member):
    return dict(
        id=str(member.pk), userId=str(member.user_id),
        name=member.display_name or member.user.get_full_name() or member.user.email,
        displayName=member.display_name, email=member.user.email, role=member.role, permissions={k: v for k, v in member.permissions.items() if k in PERMISSIONS},
        branchIds=member.branch_ids, serviceIds=member.service_ids, hours=member.hours,
        transferPhone=member.transfer_phone, disabledAt=member.disabled_at, removedAt=member.removed_at,
    )


def branch_summary(branch):
    return dict(
        id=str(branch.pk), name=branch.name, address=branch.address, landmarks=branch.landmarks,
        hours=branch.hours, phones=branch.phones, email=branch.email, archivedAt=branch.archived_at,
    )


def branch_json(branch):
    def model_ids(model, **filters):
        return [str(pk) for pk, ids in model.objects.filter(company_id=branch.company_id, **filters)
                .values_list("pk", "branch_ids") if str(branch.pk) in ids]
    return dict(
        **branch_summary(branch),
        memberIds=model_ids(m.Membership, disabled_at__isnull=True), serviceIds=model_ids(m.Service, active=True),
        phoneNumberIds=[str(key) for key in m.PhoneNumber.objects.filter(company_id=branch.company_id, branch=branch).values_list("pk", flat=True)],
    )


def invitation_json(invite):
    return dict(
        id=str(invite.pk), email=invite.email, role=invite.role, branchIds=invite.branch_ids,
        expiresAt=invite.expires_at, acceptedAt=invite.accepted_at, revokedAt=invite.revoked_at,
        delivery=invite.delivery,
    )


def branch_links(ctx, branch, data):
    for key, model in (("memberIds", m.Membership), ("serviceIds", m.Service)):
        if key not in data:
            continue
        extra = {"disabled_at__isnull": True} if model is m.Membership else {"active": True}
        chosen = set(values(model, ctx, data[key], **extra))
        for obj in model.objects.select_for_update().filter(company=ctx.company):
            links = [x for x in obj.branch_ids if x != str(branch.pk)]
            if str(obj.pk) in chosen:
                links.append(str(branch.pk))
            if links != obj.branch_ids:
                obj.branch_ids = links
                obj.save(update_fields=["branch_ids"])
    if "phoneNumberIds" in data:
        chosen = values(m.PhoneNumber, ctx, data["phoneNumberIds"])
        qs = m.PhoneNumber.objects.filter(company=ctx.company)
        qs.filter(branch=branch).exclude(pk__in=chosen).update(branch=None)
        qs.filter(pk__in=chosen).update(branch=branch)


def invite_origin():
    try:
        configured = urlsplit(getattr(settings, "PUBLIC_APP_ORIGIN", ""))
        if (
            configured.scheme == "https" and configured.hostname and not configured.username
            and not configured.password and configured.path in ("", "/") and not configured.query
            and not configured.fragment
        ):
            return f"{configured.scheme}://{configured.netloc}"
    except ValueError:
        pass
    return None


def new_invitation(ctx, email, role, branch_ids=(), delivery="manual"):
    from .platform5.plans_guard import ensure_limit
    ensure_limit(ctx.company.pk,"users")
    email = email.lower()
    ids = values(m.Branch, ctx, branch_ids, archived_at__isnull=True)
    if m.Membership.objects.filter(company=ctx.company, user__email__iexact=email, disabled_at__isnull=True).exists():
        raise ValidationError("У пользователя уже есть доступ.")
    now = timezone.now()
    m.Invitation.objects.filter(company=ctx.company, email__iexact=email, accepted_at__isnull=True, revoked_at__isnull=True).update(revoked_at=now)
    token = secrets.token_urlsafe(32)
    invite = m.Invitation.objects.create(
        company=ctx.company, email=email, role=role, token_hash=digest(token),
        branch_ids=ids, expires_at=now + timedelta(days=3),
        delivery="manual" if delivery == "manual" else "smtp_accepted",
    )
    relative_url = f"/invite/{ctx.company.pk}.{token}"
    if delivery == "email":
        from .identity import send_contact_code
        origin = invite_origin()
        if not origin:
            raise InviteDeliveryUnavailable()
        send_contact_code("email", email, f"{origin}{relative_url}", purpose="invitation")
    s.audit(ctx, "team.invite", invite.pk, after={"role": role, "delivery": invite.delivery})
    return {**invitation_json(invite), **({"inviteUrl": relative_url} if delivery == "manual" else {})}


def revoke_member(ctx, member, *, remove=False, replacement=None):
    if replacement:
        if str(member.user_id) == str(replacement):
            raise ValidationError("Назначьте другого сотрудника.")
        if not m.Membership.objects.filter(company=ctx.company, user_id=replacement, disabled_at__isnull=True).exists():
            raise NotFound()
    now = timezone.now()
    m.Lead.objects.filter(company=ctx.company, assignee_id=member.user_id).update(assignee_id=replacement)
    # Revoking membership is not a reopen action. Release the current
    # assignment on archived conversations, retaining their close history.
    # Only live work may move to a replacement. Decide against the current
    # state in one UPDATE, not two passes racing with a normal Inbox close.
    transfer = None
    if replacement:
        user_id_field = m.Conversation._meta.get_field("assignee").target_field
        transfer = Case(When(state="closed", then=None), default=Value(replacement, output_field=user_id_field))
    m.Conversation.objects.filter(company=ctx.company, assignee_id=member.user_id).update(
        assignee_id=transfer,
        state=Case(When(state="closed", then=Value("closed")), default=Value("ai")),
    )
    member.disabled_at = now
    if remove:
        member.removed_at = now
    member.save(update_fields=["disabled_at", "removed_at"])
    # Do not revoke this account's legitimate sessions for other companies.
    # Each tenant operation rechecks active membership.


def change_member(ctx, member, payload):
    if member.role == "owner" or member.user_id == ctx.user.pk:
        raise ValidationError("Нельзя изменить собственника этой операцией.")
    if member.removed_at:
        raise ValidationError("Удалённый доступ возобновляется новым приглашением.")
    data = dict(payload)
    before = {"role": member.role, "permissions": member_json(member)["permissions"], "active": member.disabled_at is None}
    if "branchIds" in data:
        member.branch_ids = values(m.Branch, ctx, data.pop("branchIds"), archived_at__isnull=True)
    if "serviceIds" in data:
        member.service_ids = values(m.Service, ctx, data.pop("serviceIds"), active=True)
    state = data.pop("active", None)
    next_role = data.get("role", member.role)
    if data.get("permissions") and next_role != "admin":
        raise ValidationError("Дополнительные права разрешены только администратору.")
    if next_role != "admin":
        data["permissions"] = {}
    elif "permissions" not in data:
        data["permissions"] = before["permissions"]
    for key, val in data.items():
        setattr(member, key, val)
    if state is True:
        if member.disabled_at:
            from .platform5.plans_guard import ensure_limit
            ensure_limit(ctx.company.pk,"users")
        member.disabled_at = None
    member.save()
    if state is False:
        revoke_member(ctx, member)
    result = member_json(member)
    s.audit(ctx, "team.role_changed" if before["role"] != member.role else "team.update", member.pk,
            before=before, after={"role": member.role, "permissions": result["permissions"],
                                  "active": member.disabled_at is None, "fields": sorted(payload)})
    return result


class CompaniesView(APIView):
    @extend_schema(parameters=PAGE_PARAMS, responses=page_payload("CompanyPage", CompanyPayload))
    def get(self, request):
        term = search(request)
        members = m.Membership.objects.filter(user=request.user, disabled_at__isnull=True).order_by("created_at", "id")
        records = []
        for member in members:
            set_tenant(member.company_id)
            company = m.Company.objects.filter(pk=member.company_id).first()
            if company and (not company.archived_at or member.role == "owner") and term.casefold() in company.name.casefold():
                records.append(company_json(company, member))
        return paged(request, records, lambda x: x)

    @extend_schema(request=CompanyInput, responses={201: CompanyPayload}, examples=[COMPANY_EXAMPLE])
    @transaction.atomic
    def post(self, request):
        if not verified_contact(request.user):
            raise PermissionDenied("Подтвердите контакт перед созданием компании.")
        recent_mfa(request)
        data = prepare(CompanyInput, request.data)
        company_id = uuid.uuid4()
        set_tenant(company_id)
        company = m.Company.objects.create(pk=company_id, **data)
        company.organization = m.Organization.objects.create(company=company, name=company.name)
        company.save(update_fields=["organization"])
        member = m.Membership.objects.create(company=company, user=request.user, role="owner")
        request.company, request.member = company, member
        s.audit(request, "company.create", company.pk)
        return Response(company_json(company, member), status=201)


class CompanyView(APIView):
    @extend_schema(responses=CompanyPayload)
    def get(self, request):
        ctx = owner_context(request, archived=True, owner=False)
        return Response(company_json(ctx.company, ctx.member))

    @extend_schema(request=CompanyInput, responses=CompanyPayload)
    @transaction.atomic
    def patch(self, request):
        ctx = owner_context(request, lock=True)
        data = prepare(CompanyInput, request.data, partial=True)
        for key, val in data.items():
            setattr(ctx.company, key, val)
        if data:
            ctx.company.save(update_fields=list(data))
            s.audit(ctx, "company.update", ctx.company.pk, after={"fields": sorted(data)})
        return Response(company_json(ctx.company, ctx.member))


class ArchiveCompanyView(APIView):
    restore = False

    @extend_schema(request=None, responses=CompanyPayload)
    @transaction.atomic
    def post(self, request):
        ctx = owner_context(request, lock=True, archived=True)
        obj = ctx.company
        before = obj.archived_at
        if self.restore and before:
            obj.deletion_requested_at = None
            obj.archived_at = None
            obj.status = obj.status_before_archive or "onboarding"
            obj.status_before_archive = ""
        elif not self.restore and not before:
            if obj.status == "closed":
                raise ValidationError("Закрытой компанией управляет поддержка.")
            obj.archived_at = timezone.now()
            obj.status_before_archive = obj.status
            obj.status = "closed"
        if before != obj.archived_at:
            obj.save(update_fields=["archived_at", "status", "status_before_archive", "deletion_requested_at"])
            s.audit(ctx, "company.restore" if self.restore else "company.archive", obj.pk,
                    before={"archived": before is not None}, after={"archived": obj.archived_at is not None})
        return Response(company_json(obj, ctx.member))


class DeletionRequestView(APIView):
    @extend_schema(request=None, responses={202: OpenApiTypes.OBJECT})
    @transaction.atomic
    def post(self, request):
        ctx = owner_context(request, archived=True, lock=True)
        recent_mfa(ctx)
        company = ctx.company
        if not company.archived_at:
            raise ValidationError("Сначала архивируйте компанию.")
        if not company.deletion_requested_at:
            company.deletion_requested_at = timezone.now()
            company.save(update_fields=["deletion_requested_at"])
            s.audit(ctx, "company.deletion_requested", company.pk)
        # No automatic erasure until the production retention policy, legal
        # hold, responsibility, and recovery procedures are approved.
        return Response({"status": "pending_retention_review", "requestedAt": company.deletion_requested_at}, status=202)


class LogoView(APIView):
    parser_classes = [MultiPartParser]

    @extend_schema(responses={(200, "image/png"): OpenApiTypes.BINARY})
    def get(self, request):
        ctx = owner_context(request, owner=False)
        logo = m.CompanyLogo.objects.filter(company=ctx.company).first()
        if not logo:
            raise NotFound()
        return protected_image_response(logo.content)

    @extend_schema(request=LogoInput, responses=OpenApiTypes.OBJECT)
    @transaction.atomic
    def post(self, request):
        ctx = owner_context(request, lock=True)
        content = normalize_image(prepare(LogoInput, request.data)["logo"])
        m.CompanyLogo.objects.update_or_create(company=ctx.company, defaults={"content": content})
        s.audit(ctx, "company.logo_uploaded", ctx.company.pk)
        return Response({"hasLogo": True})

    @extend_schema(responses={204: None})
    @transaction.atomic
    def delete(self, request):
        ctx = owner_context(request, lock=True)
        removed, _ = m.CompanyLogo.objects.filter(company=ctx.company).delete()
        if removed:
            s.audit(ctx, "company.logo_removed", ctx.company.pk)
        return Response(status=204)


class BranchesView(APIView):
    @extend_schema(operation_id="org_branches_list", parameters=[*PAGE_PARAMS, OpenApiParameter("includeArchived", str)], responses=page_payload("BranchPage", BranchPayload))
    def get(self, request):
        ctx = owner_context(request, owner=False)
        rows = m.Branch.objects.filter(company=ctx.company)
        if not (ctx.member.role == "owner" and request.query_params.get("includeArchived") == "1"):
            rows = rows.filter(archived_at__isnull=True)
        if ctx.member.role in ("staff", "accountant"):
            rows = rows.filter(pk__in=ctx.member.branch_ids if ctx.member.role == "staff" else [])
        rows = rows.filter(Q(name__icontains=search(request)) | Q(address__icontains=search(request))).order_by("name", "id")
        return paged(request, rows, branch_json if ctx.member.role == "owner" else branch_summary)

    @extend_schema(request=BranchInput, responses={201: BranchPayload})
    @transaction.atomic
    def post(self, request):
        ctx = owner_context(request, lock=True)
        data = prepare(BranchInput, request.data)
        from .platform5.plans_guard import ensure_limit
        ensure_limit(ctx.company.pk,"branches")
        branch = m.Branch.objects.create(company=ctx.company, **{k: v for k, v in data.items() if not k.endswith("Ids")})
        branch_links(ctx, branch, data)
        s.audit(ctx, "branch.create", branch.pk)
        return Response(branch_json(branch), status=201)


class BranchView(APIView):
    @extend_schema(responses=BranchPayload)
    def get(self, request, pk):
        ctx = owner_context(request, owner=False)
        obj = object_in(m.Branch, ctx, pk, archived_at__isnull=True)
        if ctx.member.role == "accountant" or (ctx.member.role == "staff" and str(obj.pk) not in ctx.member.branch_ids):
            raise NotFound()
        return Response(branch_json(obj) if ctx.member.role == "owner" else branch_summary(obj))

    @extend_schema(request=BranchInput, responses=BranchPayload)
    @transaction.atomic
    def patch(self, request, pk):
        ctx = owner_context(request, lock=True)
        obj = object_in(m.Branch, ctx, pk, archived_at__isnull=True)
        data = prepare(BranchInput, request.data, partial=True)
        for key, val in data.items():
            if not key.endswith("Ids"):
                setattr(obj, key, val)
        obj.save()
        branch_links(ctx, obj, data)
        s.audit(ctx, "branch.update", obj.pk, after={"fields": sorted(data)})
        return Response(branch_json(obj))

    @extend_schema(responses={204: None})
    @transaction.atomic
    def delete(self, request, pk):
        ctx = owner_context(request, lock=True)
        obj = object_in(m.Branch, ctx, pk)
        if obj.archived_at is None:
            obj.archived_at = timezone.now()
            obj.save(update_fields=["archived_at"])
            s.audit(ctx, "branch.archive", obj.pk)
        return Response(status=204)


class BranchRestoreView(APIView):
    @extend_schema(request=None, responses=BranchPayload)
    @transaction.atomic
    def post(self, request, pk):
        ctx = owner_context(request, lock=True)
        obj = object_in(m.Branch, ctx, pk)
        if obj.archived_at:
            from .platform5.plans_guard import ensure_limit
            ensure_limit(ctx.company.pk,"branches")
            obj.archived_at = None
            obj.save(update_fields=["archived_at"])
            s.audit(ctx, "branch.restore", obj.pk)
        return Response(branch_json(obj))


class BranchAnalyticsView(APIView):
    @extend_schema(responses=OpenApiTypes.OBJECT)
    def get(self, request, pk):
        ctx = owner_context(request, owner=False)
        s.demand(ctx, "edit_ops")
        obj = object_in(m.Branch, ctx, pk, archived_at__isnull=True)
        return Response({
            "calls": m.Call.objects.filter(company=ctx.company, number__company=ctx.company, number__branch=obj).count(),
            "leads": m.Lead.objects.filter(company=ctx.company, branch=obj).count(),
            "appointments": m.Appointment.objects.filter(company=ctx.company, resource__company=ctx.company, resource__branch=obj).count(),
        })


class MembersView(APIView):
    @extend_schema(parameters=PAGE_PARAMS, responses=page_payload("MemberPage", MemberPayload))
    def get(self, request):
        ctx = owner_context(request)
        term = search(request)
        rows = m.Membership.objects.filter(company=ctx.company).select_related("user")
        rows = rows.filter(Q(user__email__icontains=term) | Q(user__first_name__icontains=term) | Q(user__last_name__icontains=term) | Q(display_name__icontains=term))
        return paged(request, rows.order_by("created_at", "id"), member_json)


class MemberView(APIView):
    @extend_schema(request=MemberInput, responses=MemberPayload)
    @transaction.atomic
    def patch(self, request, pk):
        ctx = owner_context(request, lock=True)
        member = object_in(m.Membership, ctx, pk)
        return Response(change_member(ctx, member, prepare(MemberInput, request.data, partial=True)))

    @extend_schema(responses={204: None})
    @transaction.atomic
    def delete(self, request, pk):
        ctx = owner_context(request, lock=True)
        member = object_in(m.Membership, ctx, pk)
        if member.role == "owner" or member.user_id == ctx.user.pk:
            raise ValidationError("Нельзя удалить доступ собственника.")
        if not member.removed_at:
            revoke_member(ctx, member, remove=True)
            s.audit(ctx, "team.access_removed", member.pk, before={"role": member.role}, after={"active": False})
        return Response(status=204)


class InvitationsView(APIView):
    @extend_schema(parameters=PAGE_PARAMS, responses=page_payload("InvitationPage", InvitationPayload))
    def get(self, request):
        ctx = owner_context(request)
        rows = m.Invitation.objects.filter(company=ctx.company, email__icontains=search(request)).order_by("-created_at", "-id")
        return paged(request, rows, invitation_json)

    @extend_schema(request=InviteInput, responses={201: InvitationPayload})
    @transaction.atomic
    def post(self, request):
        ctx = owner_context(request, lock=True)
        data = prepare(InviteInput, request.data)
        return Response(new_invitation(ctx, data["email"], data["role"], data.get("branchIds", []), data["delivery"]), status=201)


class InvitationView(APIView):
    @extend_schema(responses={204: None})
    @transaction.atomic
    def delete(self, request, pk):
        ctx = owner_context(request, lock=True)
        inv = object_in(m.Invitation, ctx, pk)
        if inv.accepted_at:
            raise ValidationError("Отзовите доступ сотрудника, а не принятое приглашение.")
        if not inv.revoked_at:
            inv.revoked_at = timezone.now()
            inv.save(update_fields=["revoked_at"])
            s.audit(ctx, "team.invite_revoked", inv.pk)
        return Response(status=204)


class AcceptInvitationView(APIView):
    @extend_schema(request=TokenInput, responses=inline_serializer(
        "InvitationAccepted", {"companyId": serializers.UUIDField(), "member": MemberPayload()}
    ))
    @transaction.atomic
    def post(self, request):
        address = email_verified(request.user)
        if not address:
            raise PermissionDenied("Подтвердите email, на который отправлено приглашение.")
        data = prepare(TokenInput, request.data)
        try:
            prefix, token = data["token"].split(".", 1)
            company_id = uuid.UUID(prefix)
        except ValueError as exc:
            raise NotFound() from exc
        set_tenant(company_id)
        company = m.Company.objects.select_for_update().filter(pk=company_id, archived_at__isnull=True).exclude(status__in=("closed", "suspended")).first()
        if company is None:
            raise NotFound()
        inv = m.Invitation.objects.select_for_update().filter(
            company_id=company_id, token_hash=digest(token), email__iexact=address,
            accepted_at__isnull=True, revoked_at__isnull=True, expires_at__gt=timezone.now(),
        ).first()
        if inv is None:
            raise NotFound("Нет действующего приглашения для этого email.")
        from .platform5.plans_guard import ensure_limit
        ensure_limit(company_id,"users")
        member, created = m.Membership.objects.get_or_create(
            company_id=company_id, user=request.user, defaults={"role": inv.role}
        )
        if not created and member.disabled_at is None:
            raise ValidationError("У вас уже есть доступ к компании.")
        if member.role == "owner":
            raise ValidationError("Восстановление собственника требует отдельной проверки.")
        active_branches = set(str(x) for x in m.Branch.objects.filter(company_id=company_id,
            pk__in=inv.branch_ids, archived_at__isnull=True).values_list("pk", flat=True))
        member.role, member.permissions = inv.role, {}
        member.branch_ids = [x for x in inv.branch_ids if x in active_branches]
        member.service_ids, member.hours, member.transfer_phone, member.display_name = [], {}, "", ""
        member.disabled_at = member.removed_at = None
        member.save()
        inv.accepted_at = timezone.now()
        inv.save(update_fields=["accepted_at"])
        request.company, request.member = company, member
        s.audit(request, "team.accept_invite", inv.pk, after={"role": member.role})
        return Response({"companyId": str(company.pk), "member": member_json(member)})


class OptionsView(APIView):
    @extend_schema(responses=OpenApiTypes.OBJECT)
    def get(self, request):
        ctx = owner_context(request)
        def options(model, key, **filters):
            return [{"id": str(pk), key: val} for pk, val in model.objects.filter(
                company=ctx.company, **filters
            ).order_by(key, "pk").values_list("pk", key)[:250]]
        members = m.Membership.objects.filter(company=ctx.company, disabled_at__isnull=True).select_related("user").order_by("created_at", "id")[:250]
        from .identity import channel_status
        return Response({
            "emailInvitations": bool(invite_origin() and channel_status("email")),
            "branches": options(m.Branch, "name", archived_at__isnull=True),
            "services": options(m.Service, "name", active=True),
            "phoneNumbers": options(m.PhoneNumber, "e164"),
            "members": [{"id": str(x.pk), "name": x.display_name or x.user.get_full_name() or x.user.email} for x in members],
        })


class AuditView(APIView):
    @extend_schema(parameters=PAGE_PARAMS, responses=page_payload("AuditPage", AuditPayload))
    def get(self, request):
        ctx = owner_context(request, archived=True)
        term = search(request)
        rows = m.Audit.objects.filter(company=ctx.company).filter(Q(action__icontains=term) | Q(entity__icontains=term)).order_by("-created_at", "-id")
        return paged(request, rows, lambda x: dict(
            id=str(x.pk), createdAt=x.created_at, actorName=x.actor_name, action=x.action,
            entity=x.entity, before=x.before, after=x.after, ip=x.ip,
        ))


def ownership_email(address, token):
    from .identity import send_contact_code
    send_contact_code("email", address, token, purpose="ownership")


class OwnershipTransferView(APIView):
    @extend_schema(request=TransferInput, responses={202: OpenApiTypes.OBJECT})
    @transaction.atomic
    def post(self, request):
        ctx = owner_context(request, lock=True)
        recent_mfa(ctx)
        address = email_verified(ctx.user)
        if not address:
            raise PermissionDenied("Подтвердите email текущего собственника.")
        data = prepare(TransferInput, request.data)
        member = object_in(m.Membership, ctx, data["memberId"], disabled_at__isnull=True, removed_at__isnull=True)
        if member.pk == ctx.member.pk or member.role == "owner":
            raise ValidationError("Выберите действующего сотрудника.")
        if not email_verified(member.user) or not m.MFADevice.objects.filter(user=member.user, confirmed=True).exists():
            raise ValidationError("Новый собственник должен подтвердить email и включить 2FA.")
        now = timezone.now()
        if m.OwnershipTransfer.objects.filter(company=ctx.company, old_owner=ctx.member, consumed_at__isnull=True, expires_at__gt=now).exists():
            raise ValidationError("Дождитесь истечения уже отправленного подтверждения.")
        token = secrets.token_urlsafe(32)
        record = m.OwnershipTransfer.objects.create(
            company=ctx.company, old_owner=ctx.member, next_owner=member, token_hash=digest(token),
            confirmed_email=address, expires_at=now + timedelta(minutes=15),
        )
        ownership_email(record.confirmed_email, token)
        s.audit(ctx, "team.transfer_requested", record.pk, after={"nextMemberId": str(member.pk)})
        return Response({"pending": True}, status=202)


class ConfirmOwnershipView(APIView):
    @extend_schema(request=TokenInput, responses=OpenApiTypes.OBJECT)
    @transaction.atomic
    def post(self, request):
        ctx = owner_context(request, lock=True)
        recent_mfa(ctx)
        address = email_verified(ctx.user)
        if not address:
            raise PermissionDenied("Подтвердите email текущего собственника.")
        data = prepare(TokenInput, request.data)
        record = m.OwnershipTransfer.objects.select_for_update().filter(
            company=ctx.company, old_owner=ctx.member, token_hash=digest(data["token"]),
            confirmed_email__iexact=address, consumed_at__isnull=True, expires_at__gt=timezone.now(),
        ).first()
        if record is None:
            raise NotFound("Подтверждение не найдено или истекло.")
        member = object_in(m.Membership, ctx, record.next_owner_id, disabled_at__isnull=True, removed_at__isnull=True)
        if member.role == "owner" or not email_verified(member.user) or not m.MFADevice.objects.filter(user=member.user, confirmed=True).exists():
            raise ValidationError("Настройки нового собственника изменились. Начните передачу заново.")
        old_next = member.role
        ctx.member.role, ctx.member.permissions = "admin", {}
        member.role, member.permissions = "owner", {}
        ctx.member.save(update_fields=["role", "permissions"])
        member.save(update_fields=["role", "permissions"])
        now = timezone.now()
        record.consumed_at = now
        record.save(update_fields=["consumed_at"])
        m.AccessSession.objects.filter(user_id__in=[ctx.user.pk, member.user_id], revoked_at__isnull=True).update(revoked_at=now)
        s.audit(ctx, "team.role_changed", ctx.member.pk, before={"role": "owner"}, after={"role": "admin"})
        s.audit(ctx, "team.role_changed", member.pk, before={"role": old_next}, after={"role": "owner"})
        s.audit(ctx, "team.ownership_transferred", record.pk, after={"nextMemberId": str(member.pk)})
        return Response({"transferred": True, "reauthenticationRequired": True})
