"""Replay the checked-in CRM examples through normal synthetic cabinet requests."""
from pathlib import Path

import yaml
from django.conf import settings
from django.contrib.auth import get_user_model
from django.test import TestCase
from jsonschema import Draft4Validator, validators
from rest_framework.test import APIClient

from . import models as m
from .auth import issue_session
from .middleware import set_tenant


def nullable_type(validator, kind, value, schema):
    # OpenAPI 3.0 extends this JSON Schema subset with an explicit nullable flag.
    if value is None and schema.get("nullable"):
        return
    yield from Draft4Validator.VALIDATORS["type"](validator, kind, value, schema)


WireValidator = validators.extend(Draft4Validator, {"type": nullable_type})
CONTACTS = "/api/v1/business/crm/contacts/"
LEADS = "/api/v1/business/crm/leads/"


class CRMCollectionContract(TestCase):
    @classmethod
    def setUpClass(cls):
        super().setUpClass()
        # CI also requires a byte-for-byte regenerated, warning-free schema on PostgreSQL.
        cls.spec = yaml.safe_load((Path(settings.BASE_DIR) / "openapi.yaml").read_bytes())

    def setUp(self):
        self.admin = get_user_model().objects.create_user("crm.schema@example.invalid")
        self.company = m.Company.objects.create(name="CRM schema test", status="active")
        set_tenant(self.company.pk)
        m.Membership.objects.create(user=self.admin, company=self.company, role="admin")
        self.api = APIClient(HTTP_AUTHORIZATION="Bearer " + issue_session(self.admin),
                             HTTP_X_COMPANY_ID=str(self.company.pk))

    def validator(self, schema):
        return WireValidator({"components": self.spec["components"], "allOf": [schema]},
                             format_checker=Draft4Validator.FORMAT_CHECKER)

    def send(self, url, params, expected, *, create=False, valid_input=True):
        operation = self.spec["paths"][url]["post" if create else "get"]
        if create:
            body = operation["requestBody"]["content"]["application/json"]
            self.assertEqual(self.validator(body["schema"]).is_valid(params), valid_input)
            response = self.api.post(url, params, format="json")
        else:
            query = {p["name"]: p["schema"] for p in operation["parameters"] if p["in"] == "query"}
            self.assertEqual(all(self.validator(query[name]).is_valid(value)
                                 for name, value in params.items()), valid_input)
            response = self.api.get(url, params)
        self.assertEqual(response.status_code, expected)
        contract = operation["responses"][str(expected)]["content"]["application/json"]
        data = response.json()
        self.validator(contract["schema"]).validate(data)
        if expected >= 400:
            self.assertEqual(contract["schema"], {"$ref": "#/components/schemas/CoreApiError"})
        if "example" in contract:
            self.validator(contract["schema"]).validate(contract["example"])
        return data

    def test_replay_create_and_filtered_page_examples_after_correcting_forms(self):
        created = {}
        for url in (CONTACTS, LEADS):
            operations = self.spec["paths"][url]
            data = operations["post"]["requestBody"]["content"]["application/json"]["example"].copy()
            if url == CONTACTS:
                invalid = {"name": data["name"]}  # missing both contact methods
            else:
                data["contactId"] = created[CONTACTS]["id"]
                invalid = {**data, "newContact": {"name": "Other", "email": "other@example.invalid"}}
            bad = self.send(url, invalid, 400, create=True, valid_input=False)
            self.assertEqual(bad, operations["post"]["responses"]["400"]["content"]["application/json"]["example"])
            self.assertEqual(self.send(url, {}, 200)["count"], 0)
            row = created[url] = self.send(url, data, 201, create=True)
            example = operations["post"]["responses"]["201"]["content"]["application/json"]["example"]
            # Dynamic IDs and times are generated on this new company, not copied from the example.
            actual = {k: example[k] if k in {"id", "contactId", "createdAt", "updatedAt", "lastSeenAt"} else v
                      for k, v in row.items()}
            self.assertEqual(actual, example)
            filters = {p["name"]: p["example"] for p in operations["get"]["parameters"]
                       if p["in"] == "query" and "example" in p}
            error = self.send(url, {**filters, "limit": 101}, 400, valid_input=False)
            self.assertEqual(error, operations["get"]["responses"]["400"]["content"]["application/json"]["example"])
            page = self.send(url, filters, 200)
            self.assertEqual(page, {"count": 1, "next": None, "previous": None, "results": [row]})
            self.assertEqual({**page, "results": [actual]},
                             operations["get"]["responses"]["200"]["content"]["application/json"]["example"])
        self.assertEqual(created[LEADS]["contactId"], created[CONTACTS]["id"])
        self.assertEqual(self.send(CONTACTS, {}, 200)["count"], 1)
        self.assertEqual(self.send(LEADS, {"priority": "normal"}, 200)["count"], 0)

    def test_field_errors_conflict_and_decimal_assignee_from_the_form(self):
        contact = {"name": "CRM phone", "phone": "+12025550178", "assigneeId": str(self.admin.pk)}
        error = self.send(CONTACTS, {**contact, "email": "crm"}, 400, create=True, valid_input=False)
        self.assertIsInstance(error["fields"]["email"], list)
        row = self.send(CONTACTS, contact, 201, create=True)
        self.assertEqual(row["assigneeId"], str(self.admin.pk))
        conflict = self.send(CONTACTS, contact, 409, create=True)
        self.assertEqual(conflict["code"], "conflict")
        self.assertEqual(self.send(CONTACTS, {"assigneeId": self.admin.pk}, 200)["results"], [row])
        error = self.send(LEADS, {"title": ""}, 400, create=True, valid_input=False)
        self.assertIsInstance(error["fields"]["title"], list)
        lead = self.send(LEADS, {"title": "New contact", "contactId": None, "assigneeId": self.admin.pk,
                                "newContact": {"name": "CRM inline", "email": "inline@example.invalid"}},
                         201, create=True)
        self.assertEqual(lead["assigneeId"], str(self.admin.pk))
        self.assertTrue(lead["contactId"])
        first = self.send(CONTACTS, {"limit": 1}, 200)
        second = self.send(CONTACTS, {"limit": 1, "offset": 1}, 200)
        self.assertTrue(first["next"] and second["previous"])
        self.assertEqual({r["id"] for r in first["results"] + second["results"]}, {row["id"], lead["contactId"]})
        status = self.send(LEADS, {"status": "waiting"}, 400, valid_input=False)
        self.assertEqual(status["code"], "invalid_choice")
        self.assertEqual(self.send(LEADS, {"status": "new"}, 200)["results"], [lead])

    def test_post_contract_allows_padded_form_ids_but_not_unrelated_fields(self):
        for url, payload in ((CONTACTS, {"name": "CRM form", "email": "form@example.invalid"}),
                             (LEADS, {"title": "CRM form"})):
            with self.subTest(collection=url):
                invalid = self.send(url, {**payload, "displayLabel": "Form only"}, 400,
                                    create=True, valid_input=False)
                self.assertIn("displayLabel", invalid["fields"])
                self.assertEqual(self.send(url, {}, 200)["count"], 0)
                row = self.send(url, {**payload, "assigneeId": f" 00{self.admin.pk} "}, 201, create=True)
                self.assertEqual(row["assigneeId"], str(self.admin.pk))
