"""Require an explicit support scope before showing tenant records in the internal console."""
import re
from urllib.parse import parse_qs
from uuid import UUID
from django.contrib import admin
from . import models as m
from .identity import admin_session_is_current
from .middleware import set_tenant

def _selection(request, name):
    return request.GET.get(name) or parse_qs(request.GET.get("_changelist_filters", "")).get(name, [""])[0]


def requested_company(request):
    value = _selection(request, "tenant")
    try: return UUID(value)
    except (ValueError, TypeError, AttributeError): return None


class TenantScopeFilter(admin.SimpleListFilter):
    title = "Компания"
    parameter_name = "tenant"
    def lookups(self, request, model_admin):
        # Do not disclose a directory of unrelated company contacts in a filter.
        return ()
    def has_output(self):
        return True
    def queryset(self, request, queryset):
        return queryset  # Scope is also required on object/detail/history views.


class ProcedureFilter(TenantScopeFilter):
    title = "Номер обращения"
    parameter_name = "procedure"


class AuditedTenantAdmin(admin.ModelAdmin):
    list_filter = (TenantScopeFilter, ProcedureFilter)
    change_list_template = "admin/scoped_change_list.html"
    actions = None

    def get_queryset(self, request):
        qs = super().get_queryset(request)
        tenant = requested_company(request)
        procedure = _selection(request, "procedure")
        if not re.fullmatch(r"(?:SUP|OPS|SEC|INC)-[0-9]{4,12}", procedure):
            return qs.none()
        if not tenant or not admin_session_is_current(request):
            return qs.none()
        # Bind only the selected tenant for the rest of this admin transaction.
        set_tenant(tenant)
        # The granted operator may inspect only the selected company's rows.
        if not m.Company.objects.filter(pk=tenant).exists():
            return qs.none()
        if not getattr(request, "_platform_scope_logged", False):
            m.Audit.objects.create(company_id=tenant, actor_name=f"platform:{request.user.pk}",
                action="platform.scope.read", entity=self.model._meta.label_lower, detail=procedure)
            from .platform5.access import audit_internal
            audit_internal(request.user, "legacy.admin.scope.read", target_type="company",
                           target_id=tenant, reason=procedure, metadata={"model": self.model._meta.label_lower})
            request._platform_scope_logged = True
        lookup = {"pk": tenant} if self.model is m.Company else {"company_id": tenant}
        return qs.filter(**lookup)

    def has_delete_permission(self, request, obj=None):
        # No raw SQL cascade/deletion through the console. Use retention workflows.
        return False

    def has_add_permission(self, request):
        # Creation that needs tenant invariants belongs in its domain service.
        return False

    def formfield_for_foreignkey(self, db_field, request, **kwargs):
        model = db_field.remote_field.model
        if model is m.Company:
            kwargs["queryset"] = model.objects.filter(pk=requested_company(request))
        elif any(f.name == "company" for f in model._meta.fields):
            kwargs["queryset"] = model.objects.filter(company_id=requested_company(request))
        return super().formfield_for_foreignkey(db_field, request, **kwargs)
