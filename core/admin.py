import json

from django.contrib import admin, messages
from django.core.exceptions import PermissionDenied
from django.db import transaction
from django.db.models import Case, F, When
from django.http import Http404, HttpResponseNotAllowed, HttpResponseRedirect
from django.urls import path, reverse
from rest_framework.exceptions import ValidationError as DRFValidationError

from . import models as m, moderation
from .services import BLOCKS


# Django admin is the internal platform console, limited to superusers.
class PlatformAdmin(admin.ModelAdmin):
    list_per_page = 50

    def has_module_permission(self, request):
        return request.user.is_superuser

    def has_view_permission(self, request, obj=None):
        return request.user.is_superuser

    def has_change_permission(self, request, obj=None):
        return request.user.is_superuser

    def has_add_permission(self, request):
        return request.user.is_superuser

    def has_delete_permission(self, request, obj=None):
        return request.user.is_superuser


class ReadonlyAdmin(PlatformAdmin):
    def has_change_permission(self, request, obj=None):
        return False

    def has_add_permission(self, request):
        return False

    def has_delete_permission(self, request, obj=None):
        return False


for model in [
    m.Company,
    m.Membership,
    m.Branch,
    m.Resource,
    m.Ticket,
    m.Subscription,
    m.Invoice,
    m.Integration,
]:
    admin.site.register(model, PlatformAdmin)
for model in [m.Audit, m.Questionnaire, m.Outbox]:
    admin.site.register(model, ReadonlyAdmin)

# The platform console also requires TOTP. Enrol superusers with enrol_mfa.
import pyotp
from django import forms
from django.contrib.admin.forms import AdminAuthenticationForm
from django.utils import timezone
from .auth import cipher


class MFAAdminForm(AdminAuthenticationForm):
    otp = forms.CharField(
        label="Код 2FA",
        max_length=6,
        widget=forms.TextInput(attrs={"inputmode": "numeric", "autocomplete": "one-time-code"}),
    )

    @transaction.atomic
    def clean(self):
        data = super().clean()
        user = self.get_user()
        if not user:
            return data
        device = (
            m.MFADevice.objects.select_for_update()
            .filter(user=user, confirmed=True)
            .first()
        )
        counter = int(timezone.now().timestamp()) // 30
        if (
            not device
            or device.last_counter >= counter
            or not pyotp.TOTP(
                cipher().decrypt(device.encrypted_secret.encode()).decode()
            ).verify(data.get("otp", ""))
        ):
            raise forms.ValidationError(
                "Неверный код 2FA. Настройка — через команду enrol_mfa."
            )
        device.last_counter = counter
        device.save(update_fields=["last_counter"])
        self.request.session["admin_mfa"] = True
        return data


admin.site.login_form = MFAAdminForm
admin.site.login_template = "admin/mfa_login.html"
_original_has_permission = admin.site.has_permission
admin.site.has_permission = lambda request: (
    _original_has_permission(request)
    and request.user.is_superuser
    and request.session.get("admin_mfa", False)
)


def record_admin_change(self, request, obj, message):
    company_id = (
        obj.pk if isinstance(obj, m.Company) else getattr(obj, "company_id", None)
    )
    if company_id:
        m.Audit.objects.create(
            company_id=company_id,
            actor_name=f"Платформа: {request.user.username}",
            action="platform.change",
            entity=f"{obj._meta.label}:{obj.pk}",
            detail=str(message)[:2000],
        )
    return super(PlatformAdmin, self).log_change(request, obj, message)


PlatformAdmin.log_change = record_admin_change


@admin.register(m.Moderation)
class ModerationAdmin(ReadonlyAdmin):
    """Queue and decisions. Rows are never edited by hand: every change goes through core.moderation."""

    change_form_template = "admin/core/moderation/decision.html"
    list_display = ["company_name", "status", "category", "version", "waiting", "assigned_to", "decided_by", "decided_at"]
    list_filter = ["status", "company__sphere", ("assigned_to", admin.RelatedOnlyFieldListFilter)]
    list_select_related = ["company", "assigned_to", "decided_by"]
    search_fields = ["company__name"]
    fields = ["company_name", "status", "category", "version", "submitted", "waiting", "assigned_to", "reason", "decided_by", "decided_at"]
    readonly_fields = fields

    def get_ordering(self, request):
        # Open requests first, the oldest on top; then the archive.
        return [
            Case(When(status="queued", then=0), default=1),
            Case(When(status="queued", then=F("created_at"))),
            "-created_at",
        ]

    @admin.display(description="Компания", ordering="company__name")
    def company_name(self, obj):
        return obj.company.name

    @admin.display(description="Отправлено, UTC")
    def submitted(self, obj):
        return obj.created_at

    @admin.display(description="Категория")
    def category(self, obj):
        return "Чувствительная" if obj.company.sphere in moderation.SENSITIVE else "Обычная"

    @admin.display(description="Ожидание")
    def waiting(self, obj):
        if obj.status != "queued":
            return "—"
        age = timezone.now() - obj.created_at
        text = f"{int(age.total_seconds() // 3600)} ч"
        return f"{text} — просрочено" if age > moderation.REVIEW_TIME else text

    def get_urls(self):
        return [
            path("<path:object_id>/decide/", self.admin_site.admin_view(self.decide_view), name="core_moderation_decide"),
            *super().get_urls(),
        ]

    def change_view(self, request, object_id, form_url="", extra_context=None):
        item = self.get_object(request, object_id)
        context = {}
        if item:
            published = moderation.published_version(item.company)
            labels = {f["key"]: f["label"] for b in BLOCKS for f in b["fields"]}
            show = lambda v: "\n".join(map(str, v)) if isinstance(v, list) else json.dumps(v, ensure_ascii=False) if isinstance(v, dict) else v
            snapshot = published.snapshot if published else {}
            rows = m.Moderation.objects.filter(company=item.company).select_related("decided_by").order_by("-created_at")
            context = dict(
                item=item,
                published=published,
                checks=moderation.checks(item.company, published),
                answers=[(labels.get(k, k), show(v)) for k, v in (published.fields or {}).items()] if published else [],
                services=snapshot.get("services", []),
                faq=snapshot.get("faq", []),
                history=rows,
                can_reopen=item.status in ["approved", "rejected"] and rows[0].pk == item.pk,
            )
        return super().change_view(request, object_id, form_url, {**context, **(extra_context or {})})

    def decide_view(self, request, object_id):
        if request.method != "POST":
            return HttpResponseNotAllowed(["POST"])
        if not self.has_view_permission(request):
            raise PermissionDenied
        item = self.get_object(request, object_id)
        if not item:
            raise Http404
        action, reason, target = request.POST.get("decision", ""), request.POST.get("reason", ""), item
        try:
            if action == "take":
                moderation.take(item.pk, request.user)
            elif action == "reopen":
                target = moderation.reopen(item.pk, request.user, reason)
            else:
                moderation.decide(item.pk, request.user, action, reason, request.POST.get("version", ""))
        except DRFValidationError as exc:
            detail = exc.detail
            self.message_user(request, " ".join(map(str, detail)) if isinstance(detail, list) else str(detail), messages.ERROR)
        else:
            text = {"take": "Заявка закреплена за вами.", "reopen": "Решение отозвано, заявка снова в очереди, владелец уведомлён в кабинете."}
            self.message_user(request, text.get(action, "Решение сохранено, владелец уведомлён в кабинете."), messages.SUCCESS)
        return HttpResponseRedirect(reverse("admin:core_moderation_change", args=[target.pk]))
