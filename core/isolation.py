"""Guardrails for tenant namespaces and the PostgreSQL runtime credential."""
from uuid import UUID

from django.apps import apps
from django.db import connection as default_connection


def tenant_cache_key(company_id, purpose):
    """Stable deployment-local namespace; company IDs never come from a cache caller's raw header."""
    return f"tenant:v1:{UUID(str(company_id))}:{purpose}"


def required_tenant_tables():
    return sorted(
        model._meta.db_table
        for model in apps.get_app_config("core").get_models()
        if model._meta.model_name == "company" or any(
            field.concrete and field.name == "company" for field in model._meta.fields
        )
    )


def runtime_database_issues(connection=None):
    """Names only: no credentials, personal data or SQL fragments in diagnostics."""
    connection = connection or default_connection
    if connection.vendor != "postgresql":
        return ["postgresql_required"]

    from django.conf import settings
    tables = required_tenant_tables()
    demo = "core_demosession" if settings.DEMONSTRATION_ENABLED else None
    with connection.cursor() as cursor:
        cursor.execute(
            """
            SELECT rolsuper, rolbypassrls, rolcreaterole
            FROM pg_roles WHERE rolname = current_user
            """
        )
        superuser, bypassrls, creator = cursor.fetchone()
        # Runtime must not be able to become the database/table owner or switch
        # to another privileged role through a granted membership.
        cursor.execute(
            """
            SELECT count(*) FROM pg_roles
            WHERE (rolsuper OR rolbypassrls OR rolcreaterole)
              AND pg_has_role(oid, 'MEMBER')
            """
        )
        privileged_memberships = cursor.fetchone()[0]
        cursor.execute(
            """
            SELECT relname, relrowsecurity, relforcerowsecurity,
                   pg_has_role(relowner, 'MEMBER'), row_security_active(c.oid),
                   EXISTS (SELECT 1 FROM pg_policy p WHERE p.polrelid = c.oid
                           AND p.polname = 'tenant_isolation')
            FROM pg_class c
            WHERE pg_table_is_visible(c.oid) AND relname = ANY(%s)
            """,
            [tables],
        )
        visibility = {
            name: (enabled, forced, can_own, active, policy)
            for name, enabled, forced, can_own, active, policy in cursor.fetchall()
        }
        if demo:
            cursor.execute("""
                SELECT c.relrowsecurity, c.relforcerowsecurity, NOT pg_has_role(c.relowner, 'MEMBER'),
                       row_security_active(c.oid), array_agg(p.polname ORDER BY p.polname)
                FROM pg_class c LEFT JOIN pg_policy p ON p.polrelid = c.oid
                WHERE c.oid = to_regclass(%s)
                GROUP BY c.oid, c.relrowsecurity, c.relforcerowsecurity, c.relowner
                """, [demo])
            anonymous = cursor.fetchone()
    issues = []
    if demo and (not anonymous or not all(anonymous[:4]) or anonymous[4] != [
        "demo_session_cleanup", "demo_session_create", "demo_session_read", "demo_session_write"
    ]):
        issues.append("unsafe_demonstration_session_policy")
    if superuser or bypassrls or creator or privileged_memberships:
        issues.append("privileged_runtime_role")
    for table in tables:
        entry = visibility.get(table)
        if entry is None:
            issues.append(f"missing_table:{table}")
        elif not all((entry[0], entry[1], not entry[2], entry[3], entry[4])):
            issues.append(f"unsafe_tenant_table:{table}")
    return issues
