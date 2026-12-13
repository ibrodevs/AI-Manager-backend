"""Bounded offline extractors. Never render, execute formulas, open links or save original files."""
import csv
import io
import re
import subprocess
import sys
from pathlib import Path
from pathlib import PurePath
from zipfile import BadZipFile, ZipFile
from xml.etree import ElementTree as ET

from rest_framework.exceptions import ValidationError

MAX_FILE = 2 * 1024 * 1024
MAX_TEXT = 40_000
MAX_ROWS = 300
MAX_COLUMNS = 40


def parse_xml(zipped, name):
    data = zipped.read(name)
    data_upper = data.upper()
    if b"\x00" in data or b"<!DOCTYPE" in data_upper or b"<!ENTITY" in data_upper:
        raise ValidationError("Недопустимый XML в документе.")
    return ET.fromstring(data)


def bounded_zip(content):
    archive = ZipFile(io.BytesIO(content))
    files = archive.infolist()
    if len(files) > 250 or sum(i.file_size for i in files) > 8 * MAX_FILE or len(set(archive.namelist())) != len(files):
        archive.close()
        raise ValidationError("Документ превышает допустимые пределы распаковки.")
    return archive


def trim_rows(rows):
    collected = []
    for row in rows:
        if len(collected) >= MAX_ROWS + 1 or len(row) > MAX_COLUMNS:
            raise ValidationError("Максимум 300 строк данных и 40 столбцов.")
        if any(len(cell) > 2000 for cell in row):
            raise ValidationError("В ячейке допустимо не более 2000 символов.")
        collected.append(row)
    return collected


def spreadsheet(zipped):
    sheets = sorted(name for name in zipped.namelist() if re.fullmatch(r"xl/worksheets/sheet\d+\.xml", name))
    if len(sheets) != 1:
        raise ValidationError("Сохраните каждый лист XLSX отдельным файлом.")
    root = parse_xml(zipped, sheets[0])
    shared = []
    if "xl/sharedStrings.xml" in zipped.namelist():
        shared = ["".join(node.itertext()) for node in parse_xml(zipped, "xl/sharedStrings.xml").findall("{*}si")]
    rows = []
    for line in root.findall(".//{*}row"):
        cells = []
        for cell in line.findall("{*}c"):
            ref = re.match(r"^([A-Z]{1,2})[1-9][0-9]*$", cell.attrib.get("r", ""))
            if not ref or cell.find("{*}f") is not None:
                raise ValidationError("Уберите формулы и проверьте столбцы XLSX.")
            col = 0
            for char in ref.group(1):
                col = col * 26 + ord(char) - 64
            if col > MAX_COLUMNS or col <= len(cells):
                raise ValidationError("Слишком много или неверный порядок столбцов.")
            cells.extend([""] * (col - len(cells)))
            value = cell.findtext("{*}v", "")
            kind = cell.attrib.get("t")
            if kind == "s":
                value = shared[int(value)]
            elif kind == "inlineStr":
                value = "".join(cell.find("{*}is").itertext())
            cells[-1] = value
        if cells:
            rows.append(cells)
        if len(rows) > MAX_ROWS + 1:
            raise ValidationError("Максимум 300 строк данных.")
    return trim_rows(rows)


def extract(upload):
    name = PurePath(str(getattr(upload, "name", ""))).name
    kind = name.rsplit(".", 1)[-1].lower()
    if len(name) > 160 or not 0 < upload.size <= MAX_FILE or kind not in {"txt","csv","pdf","docx","xlsx"}:
        raise ValidationError("Поддерживаются PDF, DOCX, TXT, CSV и XLSX до 2 МиБ.")
    raw = upload.read(MAX_FILE + 1)
    if len(raw) > MAX_FILE:
        raise ValidationError("Файл слишком большой.")
    rows = None
    try:
        if kind in {"txt", "csv"}:
            text = raw.decode("utf-8-sig")
            if any(ord(ch) < 32 and ch not in "\n\r\t" for ch in text):
                raise ValidationError("Требуется текст UTF-8.")
            if kind == "csv":
                delimiter = ";" if text.splitlines()[0].count(";") > text.splitlines()[0].count(",") else ","
                rows = trim_rows(csv.reader(io.StringIO(text, newline=""), delimiter=delimiter, strict=True))
        elif kind in {"docx", "xlsx"}:
            with bounded_zip(raw) as archive:
                if kind == "xlsx":
                    rows = spreadsheet(archive)
                    text = "\n".join("\t".join(row) for row in rows)
                else:
                    node = parse_xml(archive, "word/document.xml")
                    text = "\n".join("".join(w.text or "" for w in p.iter() if w.tag.endswith("}t")) for p in node.iter() if p.tag.endswith("}p"))
        else:
            if not raw.startswith(b"%PDF-"):
                raise ValidationError("Неверный формат PDF.")
            try:
                result = subprocess.run([sys.executable, "-I", str(Path(__file__).with_name("pdf_text_worker.py"))], input=raw,
                                        stdout=subprocess.PIPE, stderr=subprocess.DEVNULL, env={"LANG":"C.UTF-8"}, timeout=5, check=True)
                text = result.stdout.decode("utf-8")
            except (subprocess.SubprocessError, OSError, UnicodeError) as exc:
                raise ValidationError("Не удалось извлечь текст PDF в безопасных пределах.") from exc
    except (BadZipFile, ET.ParseError, UnicodeError, KeyError, IndexError, ValueError, TypeError, csv.Error) as exc:
        raise ValidationError("Текст не извлечён: проверьте формат файла.") from exc
    if not text.strip() or len(text) > MAX_TEXT:
        raise ValidationError("Нет текста или превышен предел 40 000 символов. Сканам требуется ручная расшифровка.")
    return {"name":name,"format":kind,"text":text.strip(),"rows":rows or []}
