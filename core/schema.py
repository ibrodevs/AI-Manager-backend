from drf_spectacular.extensions import OpenApiAuthenticationExtension


class BearerScheme(OpenApiAuthenticationExtension):
    target_class = "core.auth.BearerAuthentication"
    name = "BearerAuth"

    def get_security_definition(self, auto_schema):
        return {"type": "http", "scheme": "bearer"}


def document_error_envelope(result, generator, request, public):
    """Reuse one validation/authorization response contract for core v1 REST lists."""
    from . import business_crm_schema as crm

    schemas = result.setdefault("components", {}).setdefault("schemas", {})
    schemas["CoreApiError"] = {
        "type": "object",
        "required": ["detail", "code"],
        "properties": {
            "detail": {"type": "string", "example": "Проверьте формат полей."},
            "code": {"type": "string", "example": "invalid"},
            "fields": {
                "type": "object", "additionalProperties": True,
                "example": {"limit": ["Укажите целое число от 1 до 100."]},
            },
        },
    }
    # These v1 collections use DRF validation/authorization and the unified
    # wrapper for explicit 4xx responses; other versioned contracts are added
    # with their own paths, not over service integrations' custom schemas.
    collections = {
        "/api/v1/contacts/", "/api/v1/leads/", "/api/v1/branches/",
        "/api/v1/services/", "/api/v1/staff/", "/api/v1/faq/",
        "/api/v1/resources/", "/api/v1/tickets/", "/api/v1/invoices/",
        "/api/v1/calls/", crm.CONTACTS, crm.LEADS,
    }
    for path, route in result.get("paths", {}).items():
        if path not in collections:
            continue
        for method in ("get", "post"):
            operation = route.get(method)
            if not operation:
                continue
            for status, description in (
                ("400", "Invalid parameters or fields"),
                ("401", "A valid session is required"),
                ("403", "This role does not permit the requested operation"),
                ("404", "The selected company is not available"),
                ("429", "Request limit reached"),
            ):
                operation["responses"].setdefault(status, {
                    "description": description,
                    "content": {"application/json": {
                        "schema": {"$ref": "#/components/schemas/CoreApiError"},
                    }},
                })
        if path in (crm.CONTACTS, crm.LEADS):
            crm.describe_collection(path, route, schemas)
    return result
