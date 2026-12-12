"""Audit this connection's effective role and tenant policies."""
from django.core.management.base import BaseCommand, CommandError

from core.isolation import required_tenant_tables, runtime_database_issues


class Command(BaseCommand):
    help = "Check that this PostgreSQL connection is non-owner and cannot bypass tenant RLS."

    def handle(self, *args, **options):
        issues = runtime_database_issues()
        if issues:
            raise CommandError(", ".join(issues))
        self.stdout.write(self.style.SUCCESS(
            f"Restricted runtime; FORCE RLS active on {len(required_tenant_tables())} tenant tables."
        ))
