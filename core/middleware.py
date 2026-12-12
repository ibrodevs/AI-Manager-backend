from django.db import connection, transaction

LONG_RUNNING_PATHS = ("/api/v1/assistant/turns/", "/api/v1/auth/google/complete/")


def _is_long_running(path):
    if path in LONG_RUNNING_PATHS:
        return True
    return path.startswith("/api/v1/voice/calls/") and path.endswith(("/turns/", "/transfer-result/"))


class TenantMiddleware:
    """RLS context is transaction-local: never survives connection pooling."""

    def __init__(self, get_response):
        self.get_response = get_response

    def __call__(self, request):
        if connection.vendor != "postgresql" or not request.path.startswith(
            ("/api/", "/admin/")
        ):
            return self.get_response(request)
        if _is_long_running(request.path):
            # AI turns hold no transaction across LLM/tool network calls (AI 05).
            # The view opens short transactions and sets the tenant in each one.
            return self.get_response(request)
        with transaction.atomic():
            # Default deny. API sets company only after verified membership.
            from .identity import admin_session_is_current

            with connection.cursor() as cursor:
                cursor.execute("SELECT set_config('app.company_id', '', true), set_config('app.user_id', '', true)")
                cursor.execute(
                    "SELECT set_config('app.platform_admin', %s, true)",
                    [
                        "true"
                        if request.path.startswith("/admin/")
                        and admin_session_is_current(request)
                        else "false"
                    ],
                )
            return self.get_response(request)


def set_tenant(company_id):
    if connection.vendor == "postgresql":
        with connection.cursor() as cursor:
            cursor.execute(
                "SELECT set_config('app.company_id', %s, true)", [str(company_id)]
            )
