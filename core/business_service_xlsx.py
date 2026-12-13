"""Strict, local subset for adding services. Not a spreadsheet engine.

Only a flat, visible, values-only sheet is meaningful for a quoted price.
Validate the package before the shared extractor sees either the worksheet
or its string references. Nothing is extracted to disk or fetched by URI.
"""
import re
from xml.etree import ElementTree as ET
from zipfile import BadZipFile, ZIP_DEFLATED, ZIP_STORED
from zlib import error as CompressionError

from rest_framework.exceptions import ValidationError

from .knowledge_extract import MAX_COLUMNS, MAX_ROWS, MAX_TEXT, bounded_zip, parse_xml, spreadsheet

MAX_XLSX = 1024 * 1024
VERSION = "xlsx-v1"
SHEET = "xl/worksheets/sheet1.xml"
STRINGS = "xl/sharedStrings.xml"
BOOK = "xl/workbook.xml"
STYLES = "xl/styles.xml"
TYPES = "[Content_Types].xml"
ROOT_REL = "_rels/.rels"
BOOK_REL = "xl/_rels/workbook.xml.rels"
BASE = "http://schemas.openxmlformats.org"
S = "{" + BASE + "/spreadsheetml/2006/main}"
DOC_REL = BASE + "/officeDocument/2006/relationships"
PKG_REL = BASE + "/package/2006/relationships"
MIME = "application/vnd.openxmlformats-officedocument."
PARTS = {
    BOOK: MIME + "spreadsheetml.sheet.main+xml",
    SHEET: MIME + "spreadsheetml.worksheet+xml",
    STRINGS: MIME + "spreadsheetml.sharedStrings+xml",
    STYLES: MIME + "spreadsheetml.styles+xml",
    "xl/theme/theme1.xml": MIME + "theme+xml",
    "docProps/app.xml": MIME + "extended-properties+xml",
    "docProps/core.xml": "application/vnd.openxmlformats-package.core-properties+xml",
}
ROOTS = {
    DOC_REL + "/officeDocument": BOOK,
    DOC_REL + "/extended-properties": "docProps/app.xml",
    PKG_REL + "/metadata/core-properties": "docProps/core.xml",
}
SOURCES = {
    DOC_REL + "/worksheet": SHEET,
    DOC_REL + "/sharedStrings": STRINGS,
    DOC_REL + "/styles": STYLES,
    DOC_REL + "/theme": "xl/theme/theme1.xml",
}


def _check(ok):
    if not ok:
        raise ValueError("Unsupported worksheet")


def _relationships(archive, part, accepted):
    relationships = parse_xml(archive, part)
    _check(relationships.tag == f"{{{PKG_REL}}}Relationships")
    found = {}
    for item in relationships:
        target = accepted.get(item.get("Type"))
        identifier = item.get("Id")
        _check(item.tag == f"{{{PKG_REL}}}Relationship" and target and identifier and identifier not in found)
        _check(item.get("TargetMode", "Internal") == "Internal" and target in archive.namelist())
        relative = target.removeprefix("xl/") if part == BOOK_REL else target
        _check(item.get("Target") in (relative, "/" + target) and target not in found.values())
        found[identifier] = target
    _check(set(found.values()) == set(accepted.values()).intersection(archive.namelist()))
    return found


def _package(archive):
    names = set(archive.namelist())
    fixed = {TYPES, ROOT_REL, BOOK_REL}
    _check(fixed | {BOOK, SHEET} <= names <= fixed | set(PARTS))
    _check(sum(item.file_size for item in archive.infolist()) <= 4 * MAX_XLSX)
    for item in archive.infolist():
        limit = {SHEET: 2 * MAX_XLSX, STRINGS: MAX_XLSX}.get(item.filename, 128 * 1024)
        _check(item.file_size <= limit and item.compress_type in (ZIP_STORED, ZIP_DEFLATED) and not item.flag_bits & 1)
    content = parse_xml(archive, TYPES)
    namespace = "{" + BASE + "/package/2006/content-types}"
    _check(content.tag == namespace + "Types")
    parts = set()
    defaults = {"xml": "application/xml", "rels": "application/vnd.openxmlformats-package.relationships+xml"}
    for entry in content:
        if entry.tag == namespace + "Default":
            extension = entry.get("Extension")
            _check(extension in defaults and defaults.pop(extension) == entry.get("ContentType"))
        else:
            path = entry.get("PartName", "").removeprefix("/")
            _check(entry.tag == namespace + "Override" and path in PARTS and path not in parts)
            _check(entry.get("ContentType") == PARTS[path])
            parts.add(path)
    _check(not defaults and parts == names - fixed)
    _relationships(archive, ROOT_REL, ROOTS)
    sources = _relationships(archive, BOOK_REL, SOURCES)
    book = parse_xml(archive, BOOK)
    _check(book.tag == S + "workbook")
    _check(not any(node.tag in {S + "definedName", S + "externalReferences"} for node in book.iter()))
    sheets = book.findall(S + "sheets/" + S + "sheet")
    _check(len(sheets) == 1 and sheets[0].get("state", "visible") == "visible")
    _check(sources.get(sheets[0].get(f"{{{DOC_REL}}}id")) == SHEET)
    if STYLES in names:
        styles = parse_xml(archive, STYLES)
        _check(styles.tag == S + "styleSheet" and styles.find(".//" + S + "numFmt") is None)
        for group in ("cellStyleXfs", "cellXfs"):
            formats = styles.findall(S + group + "/" + S + "xf")
            _check(formats and all(x.get("numFmtId", "0") == "0" for x in formats))


def _simple_text(parent):
    _check(len(parent) == 1 and parent[0].tag == S + "t" and not len(parent[0]))
    _check(len(parent[0].text or "") <= 2000 and not parent.text and not parent[0].tail)


def _shared_count(archive):
    if STRINGS not in archive.namelist():
        return 0
    strings = parse_xml(archive, STRINGS)
    _check(strings.tag == S + "sst" and len(strings) <= (MAX_ROWS + 1) * MAX_COLUMNS)
    for item in strings:
        _check(item.tag == S + "si")
        _simple_text(item)
    return len(strings)


def _cell(cell, number, name_index, shared_count):
    ref = re.fullmatch(r"([A-Z]{1,2})([1-9][0-9]*)", cell.get("r", ""))
    _check(cell.tag == S + "c" and ref and ref[2] == str(number) and cell.get("s", "0") == "0")
    column = 0
    for letter in ref[1]:
        column = column * 26 + ord(letter) - 64
    _check(column <= MAX_COLUMNS)
    kind = cell.get("t", "n")
    if number == 1 or column - 1 == name_index:
        _check(kind in ("s", "inlineStr"))
    # A formula cell, even with a cached numeric value, is never a literal.
    _check(len(cell) == 1 and kind in ("n", "inlineStr", "s"))
    if kind == "inlineStr":
        _check(cell[0].tag == S + "is")
        _simple_text(cell[0])
        return
    _check(cell[0].tag == S + "v" and not len(cell[0]))
    value = cell[0].text or ""
    if kind == "s":
        _check(re.fullmatch(r"[0-9]{1,5}", value) and int(value) < shared_count)
    else:
        _check(re.fullmatch(r"[0-9]{1,16}(?:\.[0-9]{1,16})?", value))


def _worksheet(archive, name_index):
    count = _shared_count(archive)
    sheet = parse_xml(archive, SHEET)
    allowed = {"sheetPr", "dimension", "sheetViews", "sheetFormatPr", "sheetData", "cols", "pageMargins",
               "printOptions", "pageSetup"}
    _check(sheet.tag == S + "worksheet" and all(child.tag in {S + tag for tag in allowed} for child in sheet))
    for node in sheet.iter():
        _check(node.tag not in (S + "f", S + "formula"))
        if node.tag in (S + "row", S + "col", S + "sheetFormatPr"):
            _check(all(node.get(k, "0") in ("0", "false") for k in ("hidden", "zeroHeight", "collapsed")))
            _check(node.get("style", "0") == "0" and node.get("s", "0") == "0")
            _check(all(float(node.get(k, "1")) > 0 for k in ("width", "ht", "defaultRowHeight")))
    tables = sheet.findall(S + "sheetData")
    _check(len(tables) == 1 and 2 <= len(tables[0]) <= MAX_ROWS + 1)
    for number, row in enumerate(tables[0], 1):
        _check(row.tag == S + "row" and row.get("r") == str(number) and 0 < len(row) <= MAX_COLUMNS)
        for cell in row:
            _cell(cell, number, name_index, count)
    return len(tables[0])


def rows(raw, name_index=None):
    """Check the flat-sheet subset, then reuse the bounded local XLSX reader."""
    try:
        _check(0 < len(raw) <= MAX_XLSX)
        with bounded_zip(raw) as archive:
            _package(archive)
            count = _worksheet(archive, name_index)
            table = spreadsheet(archive)
        _check(len(table) == count and len(table[0]) >= 2 and all(v.strip() for v in table[0]))
        width = len(table[0])
        for row in table:
            # Office writers omit trailing empty cells. Only the optional
            # duration can remain empty after ordinary mapped validation.
            _check(len(row) <= width)
            row.extend([""] * (width - len(row)))
        _check(sum(len(value) + 1 for row in table for value in row) - 1 <= MAX_TEXT)
        return table
    except (BadZipFile, CompressionError, ET.ParseError, ValueError, OSError, RuntimeError, LookupError,
            TypeError, OverflowError, ValidationError):
        raise ValidationError("Нужен один видимый лист XLSX без формул и форматирования цен. "
                              "Используйте обычные числа или сохраните таблицу как CSV.", code="invalid_xlsx") from None
