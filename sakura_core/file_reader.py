"""Untrusted input boundary. Run with python -I; no access to the bot or its tools."""

from __future__ import annotations

import csv
import io
import json
import math
import re
import sys
import zipfile

READABLE = {"txt", "md", "csv", "json", "docx", "xlsx", "pdf", "pptx"}
MAX_TEXT = 100_000
MAX_ROWS = 1500
MAX_COLS = 36


def check_table(rows):
    if (
        len(rows) > MAX_ROWS
        or any(len(row) > MAX_COLS for row in rows)
        or sum(len(str(x)) for row in rows for x in row) > MAX_TEXT
    ):
        raise ValueError("Слишком большая таблица")
    return rows


def check_package(raw):
    from defusedxml.ElementTree import fromstring

    with zipfile.ZipFile(io.BytesIO(raw)) as z:
        if (
            len(z.infolist()) > 1200
            or sum(i.file_size for i in z.infolist()) > 20 * 1024**2
        ):
            raise ValueError("Превышен размер пакета")
        for item in z.infolist():
            name = item.filename.lower()
            if any(
                k in name
                for k in ("vbaproject", "activex/", "embeddings/", "externallinks/")
            ):
                raise ValueError("Активное содержимое")
            if name.endswith((".xml", ".rels")):
                tree = fromstring(z.read(item), forbid_dtd=True)
                if name.endswith(".rels") and any(
                    node.get("TargetMode") == "External"
                    and not node.get("Type", "").endswith("/hyperlink")
                    for node in tree
                ):
                    raise ValueError("Внешние данные")


def cell(value):
    if value is None:
        return ""
    if isinstance(value, (int, float)) and math.isfinite(value):
        return value
    return str(value)


def extract(ext, raw):
    if ext not in READABLE or not 0 < len(raw) <= 4 * 1024**2:
        raise ValueError("Формат или размер")
    if ext in ("docx", "xlsx", "pptx"):
        check_package(raw)
    stream = io.BytesIO(raw)
    rows, body = [], ""
    if ext == "xlsx":
        import openpyxl

        book = openpyxl.load_workbook(
            stream, read_only=True, keep_links=False, data_only=False
        )
        try:
            if len(book.sheetnames) != 1:
                raise ValueError("Нужен один лист")
            sheet = book.active
            if (sheet.max_row or 0) > MAX_ROWS or (sheet.max_column or 0) > MAX_COLS:
                raise ValueError("Размер листа")
            for row in sheet.values:
                if len(rows) >= MAX_ROWS:
                    raise ValueError("Размер листа")
                rows.append([cell(v) for v in row])
        finally:
            book.close()
    elif ext == "docx":
        from docx import Document

        doc = Document(stream)
        body = "\n".join(p.text for p in doc.paragraphs)
        for table in doc.tables:
            rows.extend([[c.text for c in r.cells] for r in table.rows])
    elif ext == "pptx":
        from pptx import Presentation

        body = "\n\n".join(
            "\n".join(s.text for s in slide.shapes if s.has_text_frame)
            for slide in Presentation(stream).slides
        )
    elif ext == "pdf":
        from pypdf import PdfReader

        pdf = PdfReader(stream)
        if pdf.is_encrypted or len(pdf.pages) > 60:
            raise ValueError("PDF")
        body = "\n".join(p.extract_text() or "" for p in pdf.pages)
    else:
        body = raw.decode("utf-8-sig")
        if ext == "csv":
            sample = body.splitlines()[0]
            delim = max((";", ",", "\t"), key=sample.count)
            rows = list(csv.reader(io.StringIO(body), delimiter=delim, strict=True))
            body = ""
        elif ext == "json":
            data = json.loads(body)
            if (
                isinstance(data, list)
                and data
                and all(isinstance(item, dict) for item in data)
            ):
                keys = list(dict.fromkeys(k for item in data for k in item))
                if len(keys) > MAX_COLS or len(data) >= MAX_ROWS:
                    raise ValueError("Размер JSON")
                rows = [keys] + [[cell(item.get(k)) for k in keys] for item in data]
                body = ""
            else:
                body = json.dumps(data, ensure_ascii=False, indent=2, allow_nan=False)
    if not body.strip() and not rows:
        raise ValueError("Нет читаемого текста")
    if len(body) > MAX_TEXT or re.search(r"[\x00-\x08\x0b\x0c\x0e-\x1f]", body):
        raise ValueError("Текст повреждён или слишком велик")
    return {"body": body, "rows": check_table(rows)}


if __name__ == "__main__":
    sys.path.extend(sys.argv[2:])
    if sys.platform.startswith("linux"):
        import resource

        resource.setrlimit(resource.RLIMIT_AS, (512 * 1024**2, 512 * 1024**2))
        resource.setrlimit(resource.RLIMIT_CPU, (8, 8))
    try:
        result = extract(sys.argv[1], sys.stdin.buffer.read(4 * 1024**2 + 1))
        sys.stdout.buffer.write(
            json.dumps(result, ensure_ascii=False, allow_nan=False).encode()
        )
    except Exception:  # noqa: BLE001 - malformed documents fail closed across parser versions
        sys.exit(2)
