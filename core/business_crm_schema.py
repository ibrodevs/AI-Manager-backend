"""OpenAPI projection for the four CRM collection operations used by the cabinet.

These APIViews return dictionaries, not a ModelSerializer. Describe their actual
wire shape in the existing schema hook without altering validation or rendering.
"""
from .business_crm import CRMLeadInput, LEAD_TYPES, SOURCES, STAGES
from .pagination import CorePagination


CONTACTS = "/api/v1/business/crm/contacts/"
LEADS = "/api/v1/business/crm/leads/"

CONTACT = {"name": "CRM Example", "email": "crm@example.invalid", "source": "referral",
           "tags": ["trial"], "channels": ["email"], "assigneeId": None}
CONTACT_ID = "11111111-1111-4111-8111-111111111111"
LEAD = {"title": "CRM consultation", "type": "consultation", "priority": "urgent", "status": "new",
        "tags": ["trial"], "contactId": CONTACT_ID, "assigneeId": None, "dueAt": None}
WHEN = "2026-12-13T12:00:00Z"
PRIORITIES = list(CRMLeadInput().fields["priority"].choices)
FORM_ID_LIMIT = CRMLeadInput().fields["assigneeId"].MAX_STRING_LENGTH


def ref(name):
    return {"$ref": "#/components/schemas/" + name}


def row_schema(contact):
    text = {"type": "string"}
    timestamp = {"type": "string", "format": "date-time"}
    strings = {"type": "array", "items": text}
    fields = {"id": {**text, "format": "uuid"}, "createdAt": timestamp, "source": text,
              "tags": strings, "assigneeId": {**text, "nullable": True}}
    if contact:
        # A contact created outside the CRM may have no profile (source/email are empty).
        fields.update(name=text, phone={**text, "nullable": True}, email=text, organization=text,
                      channels=strings, archivedAt={**timestamp, "nullable": True}, lastSeenAt=timestamp)
    else:
        fields.update(number={"type": "integer"}, title=text, type={**text, "enum": list(LEAD_TYPES)},
                      status={**text, "enum": list(STAGES)}, priority={**text, "enum": PRIORITIES},
                      contactId={**text, "format": "uuid", "nullable": True}, updatedAt=timestamp,
                      dueAt={**timestamp, "nullable": True}, closedAt={**timestamp, "nullable": True})
    return {"type": "object", "required": list(fields), "properties": fields}


def filters(operation, contact):
    limits = {
        "limit": dict(minimum=1, maximum=CorePagination.max_limit, default=CorePagination.default_limit),
        "offset": dict(minimum=0, maximum=CorePagination.max_offset, default=0),
        "assigneeId": dict(minimum=1, maximum=2**63-1, format="int64"),
        "search": dict(maxLength=100), "tag": dict(maxLength=40),
        "source": dict(enum=list(SOURCES)), "status": dict(enum=list(STAGES)),
        "priority": dict(enum=PRIORITIES),
    }
    examples = {"limit": 25, "offset": 0, "search": "CRM", "source": "referral",
                "tag": "trial", "priority": "urgent", "status": "new"}
    for parameter in operation["parameters"]:
        key = parameter["name"]
        parameter["schema"].update(limits.get(key, {}))
        if key == "archived":
            parameter["description"] = "1 selects the owner's archive. Otherwise returns active contacts."
        if key == "search":
            parameter["description"] = ("Substring of name, phone, organization or email." if contact else
                                        "Substring of title/contact name, or exact number up to nine ASCII digits.")
        if key in examples:
            parameter["example"] = examples[key]


def describe_collection(path, route, schemas):
    contact = path == CONTACTS
    name = "CRMContact" if contact else "CRMLead"
    example = ({**CONTACT, "id": CONTACT_ID, "createdAt": WHEN, "phone": None,
                "organization": "", "archivedAt": None, "lastSeenAt": WHEN} if contact else
               {**LEAD, "id": "22222222-2222-4222-8222-222222222222", "number": 1, "source": "manual",
                "createdAt": WHEN, "updatedAt": WHEN, "closedAt": None})
    schemas[name + "Row"] = row_schema(contact)
    for method in ("get", "post"):
        operation = route.get(method)
        if not operation:
            continue
        operation.setdefault("parameters", []).append({
            "name": "X-Company-ID", "in": "header", "schema": {"type": "string", "format": "uuid"},
            "description": "Send the selected company's UUID. If omitted, the first available membership is used.",
        })
        responses = operation["responses"]
        responses["403"]["description"] = "Role or plan does not permit this action"
        responses["404"]["description"] = "Company or referenced record not available"
        if method == "get":
            filters(operation, contact)
            page = CorePagination().get_paginated_response_schema(
                {"type": "array", "items": ref(name + "Row"), "maxItems": CorePagination.max_limit})
            page["required"] = list(page["properties"])
            for field in page["properties"].values():
                field.pop("example", None)  # DRF defaults point to an unrelated accounts URL.
            schemas[name + "Page"] = page
            responses["200"]["content"]["application/json"].update(
                schema=ref(name + "Page"), example=dict(count=1, next=None, previous=None, results=[example]))
            error = {"detail": "Проверьте формат полей.", "code": "invalid",
                     "fields": {"limit": "Укажите целое число от 1 до 100."}}
        else:
            operation["requestBody"]["content"]["application/json"]["example"] = CONTACT if contact else LEAD
            responses["201"]["content"]["application/json"].update(schema=ref(name + "Row"), example=example)
            responses["409"] = {"description": "Data conflict, for example an existing contact phone",
                                "content": {"application/json": {"schema": ref("CoreApiError")}}}
            error = {"code": "invalid", "detail": "Укажите телефон или email." if contact else
                     "Выберите контакт или внесите новый, но не оба сразу."}
            # Full-create inputs only. PATCH uses separate partial serializers.
            body = schemas[name + "Input"]
            body["additionalProperties"] = False
            # The cabinet submits the selected numeric ID as form text; DRF accepts both forms.
            fields = body["properties"]
            fields["assigneeId"] = {
                "description": "Use a positive int64 or its decimal string, or null where permitted. "
                               "The server parses and range-checks form text, accepting surrounding spaces "
                               "and leading zeros.",
                "oneOf": [fields["assigneeId"], {"type": "string", "minLength": 1,
                                                 "maxLength": FORM_ID_LIMIT, "example": "42"}],
            }
            fields["name" if contact else "title"]["minLength"] = 1
            if contact:
                body["description"] = "Provide an email or a phone (E.164 after removing spaces, hyphens and parentheses)."
                body["anyOf"] = [{"required": [key], "properties": {key: {"type": "string", "minLength": 1}}}
                                 for key in ("phone", "email")]
            else:
                body["description"] = "Use an existing contactId or newContact, not both. Neither is required."
                body["not"] = {"required": ["contactId", "newContact"], "properties": {"contactId": {"type": "string"}}}
        responses["400"]["content"]["application/json"]["example"] = error
