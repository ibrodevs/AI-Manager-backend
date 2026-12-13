"""Internal staff roles are not tenant memberships and grant no tenant bypass."""
from django.contrib.admin.models import CHANGE, LogEntry
from django.contrib.auth import get_user_model
from django.contrib.auth.models import Group
from django.contrib.contenttypes.models import ContentType
from django.db import transaction
from drf_spectacular.utils import extend_schema
from rest_framework import serializers
from rest_framework.exceptions import NotFound, PermissionDenied, ValidationError
from rest_framework.response import Response
from rest_framework.views import APIView

DEPARTMENTS = {
    "sales": "Отдел продаж", "moderator": "Модератор", "support": "Поддержка",
    "finance": "Финансовый отдел", "engineer": "Инженер",
}
PREFIX = "allmanager.platform."


def platform_roles(user):
    if not user.is_active or not user.is_staff:
        return []
    roles = ["platform_owner"] if user.is_superuser else []
    groups = set(user.groups.filter(name__startswith=PREFIX).values_list("name", flat=True))
    return roles + [key for key in DEPARTMENTS if PREFIX + key in groups]


def require_platform_owner(user, verified):
    if not (user.is_active and user.is_staff and user.is_superuser and verified):
        raise PermissionDenied("Нужна подтверждённая сессия владельца платформы.")


@transaction.atomic
def set_departments(actor, verified, user_id, roles):
    require_platform_owner(actor, verified)
    if len(roles) != len(set(roles)) or set(roles) - DEPARTMENTS.keys():
        raise ValidationError({"roles": "Выберите действительные неповторяющиеся отделы."})
    user = get_user_model().objects.select_for_update().filter(pk=user_id, is_active=True, is_staff=True).first()
    if not user:
        raise NotFound()
    old = platform_roles(user)
    desired = {PREFIX + role for role in roles}
    groups = {g.name:g for g in Group.objects.filter(name__in=[PREFIX+k for k in DEPARTMENTS])}
    if len(groups) != len(DEPARTMENTS):
        raise ValidationError("Справочник не установлен. Выполните миграции.")
    existing = {PREFIX + key for key in old if key != "platform_owner"}
    if existing != desired:
        user.groups.remove(*(groups[k] for k in sorted(existing-desired)))
        user.groups.add(*(groups[k] for k in sorted(desired-existing)))
        message = "platform.departments " + ",".join(sorted(old)) + " → " + ",".join(platform_roles(user))
        LogEntry.objects.log_actions(user_id=actor.pk, queryset=[user], action_flag=CHANGE, change_message=message)
    return platform_roles(user)


class DepartmentInput(serializers.Serializer):
    reason = serializers.CharField(min_length=8, max_length=150)
    roles = serializers.ListField(child=serializers.ChoiceField(choices=tuple(DEPARTMENTS)), allow_empty=True, max_length=5)


class PlatformMeOutput(serializers.Serializer):
    roles = serializers.ListField(child=serializers.CharField())
    tenantAccessGranted = serializers.BooleanField()


class PlatformMe(APIView):
    @extend_schema(responses=PlatformMeOutput, tags=["Platform staff"])
    def get(self, request):
        roles = platform_roles(request.user)
        if not roles or not getattr(request.auth, "mfa_verified", False):
            raise PermissionDenied("Внутренняя роль платформы не назначена.")
        return Response({"roles": roles, "tenantAccessGranted": False})


class StaffDepartments(APIView):
    @extend_schema(request=DepartmentInput, responses=PlatformMeOutput, tags=["Platform staff"])
    @transaction.atomic
    def put(self, request, user_id: int):
        from .platform5.access import require_internal
        from .platform5.access_views import change_roles

        # Keep the old URL during transition, but never the old reason-free privilege.
        s = DepartmentInput(data=request.data); s.is_valid(raise_exception=True)
        actor = require_internal(request, "account.roles", reason=s.validated_data["reason"])
        roles = change_roles(actor, user_id, s.validated_data["roles"])
        return Response({"roles": roles, "tenantAccessGranted": False})
