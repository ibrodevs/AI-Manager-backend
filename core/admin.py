from django.contrib import admin
from django.contrib.auth.models import Group
from django.db import transaction
from . import models as m
from .platform_admin_scope import AuditedTenantAdmin


# Django admin is the internal platform console, limited to superusers.
class PlatformAdmin(AuditedTenantAdmin):
    list_per_page = 50

    def has_module_permission(self, request):
        return request.user.is_superuser

    def has_view_permission(self, request, obj=None):
        return request.user.is_superuser

    def has_change_permission(self, request, obj=None):
        return False



class ReadonlyAdmin(PlatformAdmin):
    def get_readonly_fields(self, request, obj=None):
        if self.model is m.Company:
            return ("id", "name", "sphere", "status", "created_at")
        return ("id", "role", "created_at", "disabled_at", "removed_at")

    def get_fields(self, request, obj=None):
        return self.get_readonly_fields(request, obj)

    def get_list_display(self, request):
        if self.model is m.Company:
            return ("id", "name", "status")
        return ("id", "role", "disabled_at")

    def has_change_permission(self, request, obj=None):
        return False

    def has_add_permission(self, request):
        return False

    def has_delete_permission(self, request, obj=None):
        return False


for model in [m.Company, m.Membership]:
    admin.site.register(model, ReadonlyAdmin)

# The platform console also requires TOTP. Enrol superusers with enrol_mfa.
from django import forms
from django.contrib.admin.forms import AdminAuthenticationForm
from django.contrib.auth import get_user_model
from rest_framework.exceptions import Throttled
from .identity import admin_session_is_current, confirm_totp, reserve

# Directory and role mutations must pass the audited reason-aware API.
for managed in (get_user_model(), Group):
    if admin.site.is_registered(managed):
        admin.site.unregister(managed)


class MFAAdminForm(AdminAuthenticationForm):
    otp = forms.CharField(label="Код 2FA", min_length=6, max_length=6)

    def clean(self):
        # Commit rate reservations even if the credentials fail validation.
        try:
            with transaction.atomic():
                reserve("admin-login-ip", self.request.META.get("REMOTE_ADDR"), 25)
                reserve("admin-login-account", self.cleaned_data.get("username", "").casefold(), 10)
        except Throttled:
            raise forms.ValidationError("Слишком много попыток. Попробуйте позже.") from None
        data = super().clean()
        user = self.get_user()
        if not user or not user.is_superuser:
            raise forms.ValidationError("Доступ к консоли закрыт.")
        with transaction.atomic():
            locked = get_user_model().objects.select_for_update().filter(pk=user.pk, is_active=True,
                                                                        is_staff=True, is_superuser=True).first()
            if locked is None or locked.password != user.password:
                raise forms.ValidationError("Повторите вход.")
            device = m.MFADevice.objects.select_for_update().filter(user=locked, confirmed=True).first()
            if not confirm_totp(device, data.get("otp", "")):
                raise forms.ValidationError("Неверный код 2FA. Настройка — через команду enrol_mfa.")
            profile, _ = m.AccountProfile.objects.get_or_create(user=locked)
            self.request.session["admin_mfa"] = True
            self.request.session["admin_session_epoch"] = profile.admin_session_epoch
        return data


admin.site.login_form = MFAAdminForm
_original_has_permission = admin.site.has_permission
admin.site.has_permission = lambda request: (
    _original_has_permission(request)
    and admin_session_is_current(request)
)
