"""Positive flat workbooks and fail-closed metadata checks, all synthetic."""
from datetime import timedelta
from unittest import skipUnless
from unittest.mock import patch
from xml.etree import ElementTree as ET

from django.core.files.uploadedfile import SimpleUploadedFile
from django.db import connection
from django.test import SimpleTestCase, TestCase, override_settings
from django.utils import timezone
from rest_framework.exceptions import ValidationError

from . import business_service_import as jobs, business_service_xlsx as xlsx, models as m
from .business_knowledge_models import ServiceImportJob as Job
from .communications.models_delivery import DeliveryJob
from .platform5 import analytics_exports
from .test_business_service_import import BASE, PREVIEW, Fixtures, actor, table

COLUMNS = BASE + "columns/"
HEADER = ("Цена", "Длительность", "Услуга")
VALUES = (HEADER, (12.50, 30, "Осмотр"), (0, "", "Промо"))
CSV = "Цена;Длительность;Услуга\n12,50;30;Осмотр\n0;;Промо\n".encode()


def workbook(values=VALUES):
    # Reuse the project's actual XML and ZIP writer. No spreadsheet runtime.
    with patch.object(analytics_exports, "export_rows", return_value=values):
        return analytics_exports.write_xlsx({})


def file(raw):
    return {"file": SimpleUploadedFile("prices.xlsx", raw)}


class PlainWorkbookTests(SimpleTestCase):
    def test_bounds_and_values_only(self):
        good = [HEADER] + [(i, 30, f"Item {i}") for i in range(300)]
        self.assertEqual(len(xlsx.rows(workbook(good))), 301)
        for invalid in (good + [(300, 30, "Extra")], [HEADER, (1, 2, "A" * 2001)],
                        [HEADER] + [(1, 2, "B" * 2000) for _ in range(20)]):
            with self.assertRaises(ValidationError):
                xlsx.rows(workbook(invalid))

    def test_only_general_numeric_literals_or_simple_text_entries_are_allowed(self):
        # Inert XML nodes only. No formula text, executable or external content.
        tag = xlsx.S
        for kind in ("d", "e", "b", "str"):
            cell = ET.Element(tag + "c", {"r": "A2", "t": kind})
            ET.SubElement(cell, tag + "v").text = "1"
            with self.assertRaises(ValueError):
                xlsx._cell(cell, 2, 1, 0)
        cell = ET.Element(tag + "c", {"r": "A2"})
        ET.SubElement(cell, tag + "f")
        ET.SubElement(cell, tag + "v").text = "10"
        with self.assertRaises(ValueError):
            xlsx._cell(cell, 2, 1, 0)

    def test_unsupported_metadata_stops_before_reading_values(self):
        original = xlsx.parse_xml
        raw = workbook()
        cases = ("extra_sheet", "hidden_sheet", "hidden_row", "styled_number", "merged_cells", "external_mode")

        def metadata(archive, part):
            tree = original(archive, part)
            if part == xlsx.BOOK:
                sheets = tree.find(xlsx.S + "sheets")
                if case == "extra_sheet":
                    ET.SubElement(sheets, xlsx.S + "sheet")
                if case == "hidden_sheet":
                    sheets[0].set("state", "hidden")
            if part == xlsx.SHEET:
                data = tree.find(xlsx.S + "sheetData")
                if case == "hidden_row":
                    data[1].set("hidden", "1")
                if case == "styled_number":
                    data[1][0].set("s", "1")
                if case == "merged_cells":
                    ET.SubElement(tree, xlsx.S + "mergeCells")
            if case == "external_mode" and part == xlsx.BOOK_REL:
                tree[0].set("TargetMode", "External")
            return tree

        with patch.object(xlsx, "parse_xml", side_effect=metadata), patch.object(xlsx, "spreadsheet") as parse:
            for case in cases:
                with self.subTest(case=case), self.assertRaises(ValidationError):
                    xlsx.rows(raw)
            parse.assert_not_called()

    def test_only_known_plain_package_parts_and_content_types_are_accepted(self):
        # Flag a non-spreadsheet manifest in memory without creating a file of
        # the unsupported type or embedding any macros or links.
        raw = workbook()
        original = xlsx.parse_xml

        def metadata(archive, part):
            tree = original(archive, part)
            if part == xlsx.TYPES:
                tree[-1].set("ContentType", "application/octet-stream")
            return tree

        with patch.object(xlsx, "parse_xml", side_effect=metadata), self.assertRaises(ValidationError):
            xlsx.rows(raw)

    def test_wrong_suffix_and_max_size_refused_up_front(self):
        data = workbook()
        for filename in ("not-a-book.csv", "not-a-book.xlsm", "not-a-book.xls"):
            with self.assertRaises(ValidationError):
                jobs.read_file(SimpleUploadedFile(filename, data))
        uploaded = SimpleUploadedFile("book.xlsx", data)
        uploaded.size = xlsx.MAX_XLSX + 1
        with self.assertRaises(ValidationError):
            jobs.read_file(uploaded)
        self.assertEqual(uploaded.tell(), 0)


@skipUnless(connection.vendor == "postgresql", "Private staging requires PostgreSQL FORCE RLS")
@override_settings(COMMUNICATIONS_OUTBOUND_ENABLED=False)
class ServiceWorkbookTests(Fixtures, TestCase):
    def verified(self, raw):
        form = table(raw, name="prices.xlsx")
        preview = self.call("post", PREVIEW, form)
        self.assertEqual(preview.status_code, 200, preview.data.get("code"))
        return preview.data, {"requestId": form["requestId"], "previewToken": preview.data["previewToken"],
                              "confirm": "true"}

    def enqueue(self, raw, confirmation):
        response = self.call("post", BASE, table(raw, name="prices.xlsx", **confirmation))
        self.assertEqual(response.status_code, 202, response.data)
        return response.data["id"]

    def test_columns_preview_match_csv_zero_and_fraction_then_commit_once(self):
        raw = workbook()
        columns = self.call("post", COLUMNS, file(raw))
        self.assertEqual(columns.status_code, 200)
        self.assertEqual(columns.data, {"columns": list(HEADER), "count": 3})
        preview, form = self.verified(raw)
        csv = self.call("post", PREVIEW, table(CSV))
        self.assertEqual(preview["items"], csv.data["items"])
        self.assertEqual([item["priceMin"] for item in preview["items"]], [1250, 0])
        self.assertEqual(preview["currency"], "KGS")
        for model in (m.Service, Job, m.Audit, DeliveryJob, m.Questionnaire):
            self.assertFalse(model.objects.exists())
        without_confirmation = {k: v for k, v in form.items() if k != "confirm"}
        self.assertEqual(self.call("post", BASE, table(raw, name="prices.xlsx", **without_confirmation)).status_code, 400)
        self.assertEqual(self.call("post", BASE, table(CSV, **form)).status_code, 409)
        changed = workbook((HEADER, (25, 30, "Осмотр"), VALUES[2]))
        self.assertEqual(self.call("post", BASE, table(changed, name="prices.xlsx", **form)).status_code, 409)
        with patch.object(xlsx, "rows") as parser:
            key = self.enqueue(raw, form)
            self.assertEqual(self.enqueue(raw, form), key)
            parser.assert_not_called()
        self.assertEqual(Job.objects.get(pk=key).version, "xlsx-v1")
        self.assertEqual(self.task(key).payload, {"importId": key})
        self.assertFalse(m.Service.objects.exists())
        self.work()
        self.assertEqual(self.enqueue(raw, form), key)
        self.assertEqual(Job.objects.filter(status="ready", pending_file=None).count(), 1)
        self.assertEqual(self.task(key).status, "saved")
        self.assertEqual(m.Audit.objects.filter(action="kb.service.import").count(), 1)
        self.assertEqual(list(m.Service.objects.order_by("-price_min").values_list("name", "price_min", "duration_min")),
                         [("Осмотр", 1250, 30), ("Промо", 0, None)])
        self.assertFalse(m.Questionnaire.objects.exists())

    def test_no_rounding_prices_no_coercion_of_numeric_names_or_duplicate_names(self):
        for value in ((12.345, 20, "Extra precision"), ("12%", 20, "Rate"), (15, 30, 100), (15, 45, "осмотр")):
            raw = workbook((HEADER, VALUES[1], value))
            with self.subTest(value=value):
                response = self.call("post", PREVIEW, table(raw, name="prices.xlsx"))
                self.assertEqual(response.status_code, 400)
                self.assertIn(response.data["code"], {"invalid_xlsx", "invalid_row", "duplicate_row"})
        self.assertFalse(Job.objects.exists())
        self.assertFalse(m.Service.objects.exists())

    def test_mixed_jobs_with_same_names_cannot_change_existing_prices(self):
        self.start(data=CSV)
        raw = workbook((HEADER, (88.88, 60, "Осмотр"), (5, 45, "Третья услуга")))
        _, confirmed = self.verified(raw)
        key = self.enqueue(raw, confirmed)
        self.work()
        self.assertEqual(Job.objects.get(version="csv-v1").status, "ready")
        self.assertEqual(Job.objects.get(pk=key).error_code, "duplicate_name")
        self.assertEqual(m.Service.objects.get(name="Осмотр").price_min, 1250)
        self.assertEqual(m.Service.objects.count(), 2)
        self.assertFalse(Job.objects.filter(pending_file__isnull=False).exists())

    def test_scoped_admin_rejected_author_confirmed_then_revoked(self):
        raw = workbook()
        restricted_member, limited = actor(self.company, "limited")
        restricted_member.permissions = {}
        restricted_member.save(update_fields=["permissions"])
        self.assertEqual(self.call("post", COLUMNS, file(raw), limited).status_code, 403)
        self.assertEqual(self.call("post", PREVIEW, table(raw, name="prices.xlsx"), limited).status_code, 403)
        _, confirmed = self.verified(raw)
        self.assertEqual(self.call("post", BASE, table(raw, name="prices.xlsx", **confirmed), limited).status_code, 403)
        key = self.enqueue(raw, confirmed)
        self.member.disabled_at = timezone.now()
        self.member.save(update_fields=["disabled_at"])
        with patch.object(xlsx, "rows") as parser:
            self.work()
            parser.assert_not_called()
        self.assertEqual(Job.objects.get(pk=key).status, "cancelled")
        self.assertFalse(m.Service.objects.exists())

    def test_cancel_and_expiry_purge_without_processing(self):
        raw = workbook()
        first = self.enqueue(raw, self.verified(raw)[1])
        second = self.enqueue(raw, self.verified(raw)[1])
        self.assertEqual(self.call("delete", BASE + first + "/").status_code, 204)
        Job.objects.filter(pk=second).update(expires_at=timezone.now() - timedelta(seconds=1))
        with patch.object(xlsx, "rows") as parser:
            self.work()
            parser.assert_not_called()
        self.assertEqual(Job.objects.get(pk=first).status, "cancelled")
        self.assertEqual(Job.objects.get(pk=second).status, "expired")
        self.assertFalse(Job.objects.filter(pending_file__isnull=False).exists())
        self.assertFalse(m.Service.objects.exists())
