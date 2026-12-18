"""Local data transformations. A request can select an operation, never executable code."""

from __future__ import annotations

import csv
import importlib.util
import io
import json
import os
import re
import subprocess
import sys
import textwrap
from pathlib import Path

from memory.worklog import MAX_FILE
from sakura_core import file_reader

FORMATS = file_reader.READABLE | {"png"}


def read(name, data):
    ext = name.rsplit(".", 1)[-1].lower()
    if ext not in file_reader.READABLE or not 0 < len(data) <= MAX_FILE:
        raise ValueError("Нужен файл до 4 МиБ в поддерживаемом формате.")
    # Allow uv --with / layered installations, without inheriting keys from the parent.
    paths = set()
    for module in ("defusedxml", "openpyxl", "docx", "pptx", "pypdf", "lxml"):
        spec = importlib.util.find_spec(module)
        if spec and spec.origin:
            paths.add(str(Path(spec.origin).parent.parent))
    env = {
        k: os.environ[k]
        for k in ("SystemRoot", "WINDIR", "TMP", "TEMP", "LANG")
        if k in os.environ
    }
    try:
        result = subprocess.run(
            [sys.executable, "-I", "-B", file_reader.__file__, ext, *sorted(paths)],
            input=data,
            stdout=subprocess.PIPE,
            stderr=subprocess.DEVNULL,
            timeout=12,
            check=False,
            env=env,
            creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0),
        )
    except subprocess.TimeoutExpired:
        raise ValueError("Превышено время разбора файла.") from None
    if result.returncode:
        raise ValueError(
            "Не удалось прочитать файл. Проверь размер, кодировку UTF-8, защиту и наличие текста. "
            "Для Excel нужен один лист."
        )
    return json.loads(result.stdout)


def number(value):
    if isinstance(value, str) and re.fullmatch(
        r"-?(?:0|[1-9]\d{0,10})(?:[.,]\d{1,5})?", value
    ):
        return (
            float(value.replace(",", "."))
            if "." in value or "," in value
            else int(value)
        )
    return value


def lines(body, rows):
    return body.splitlines() + [
        " | ".join("" if x is None else str(x) for x in r) for r in rows
    ]


def _font():
    for path in (
        os.getenv("SAKURA_REPORT_FONT"),
        "/usr/share/fonts/truetype/dejavu/DejaVuSans.ttf",
        "/usr/share/fonts/dejavu/DejaVuSans.ttf",
        "C:/Windows/Fonts/arial.ttf",
        "/System/Library/Fonts/Supplemental/Arial.ttf",
    ):
        if path and Path(path).is_file():
            return path
    raise ValueError("Для кириллицы нужен шрифт DejaVu Sans или SAKURA_REPORT_FONT.")


def _sheet(out, rows, total, chart, highlight):
    import openpyxl
    from openpyxl.styles import Font, PatternFill
    from openpyxl.utils import get_column_letter

    book = openpyxl.Workbook()
    sheet = book.active
    sheet.title = "Отчёт"
    sheet.freeze_panes = "A2"
    for i, row in enumerate(rows, 1):
        for j, value in enumerate(row, 1):
            if isinstance(value, str) and len(value) > 32767:
                raise ValueError("Слишком длинный текст для ячейки Excel.")
            c = sheet.cell(i, j, value)
            if isinstance(value, str):
                c.data_type = "s"  # input formulas and hyperlinks are inert
            if i == 1:
                c.font = Font(color="FFFFFF", bold=True)
                c.fill = PatternFill("solid", fgColor="24405C")
            elif highlight and highlight[0] <= len(row):
                v = row[highlight[0] - 1]
                if isinstance(v, (int, float)) and v > highlight[1]:
                    c.fill = PatternFill("solid", fgColor="FFC6CF")
    sheet.auto_filter.ref = sheet.dimensions
    numeric = []
    for j in range(1, sheet.max_column + 1):
        letter = get_column_letter(j)
        values = [r[j - 1] for r in rows if len(r) >= j]
        sheet.column_dimensions[letter].width = min(
            58, max(14, 3 + max((len(str(v)) for v in values), default=0))
        )
        if any(type(x) in (float, int) for x in values[1:]):
            numeric.append(j)
            if total:
                sheet.cell(len(rows) + 1, j, f"=SUM({letter}2:{letter}{len(rows)})")
    if (total or chart) and not numeric:
        raise ValueError("Для расчёта или графика нужен столбец чисел.")
    if chart:
        from openpyxl.chart import BarChart, Reference

        graph = BarChart()
        graph.title = str(rows[0][numeric[0] - 1])[:64]
        graph.add_data(
            Reference(sheet, min_col=numeric[0], min_row=1, max_row=len(rows)),
            titles_from_data=True,
        )
        graph.set_categories(Reference(sheet, min_col=1, min_row=2, max_row=len(rows)))
        sheet.add_chart(graph, f"{get_column_letter(sheet.max_column + 2)}2")
    book.save(out)


def render(ext, title, *, body="", rows=None, total=False, chart=False, highlight=None):
    rows = file_reader.check_table(rows or [])
    if (
        ext not in FORMATS
        or not (body.strip() or rows)
        or len(body) > file_reader.MAX_TEXT
    ):
        raise ValueError("Уточни формат и содержимое документа.")
    out = io.BytesIO()
    text = lines(body, rows)
    if ext == "xlsx":
        if body and rows:
            raise ValueError("Для Excel выбери только таблицу или только текст.")
        _sheet(out, rows or [[line] for line in text], total, chart, highlight)
    elif ext == "docx":
        from docx import Document

        doc = Document()
        doc.add_heading(title, 0)
        for paragraph in body.splitlines():
            doc.add_paragraph(paragraph)
        if rows:
            if len(rows) * max(map(len, rows)) > 5000 or max(map(len, rows)) > 12:
                raise ValueError("Большую таблицу лучше сохранить в Excel.")
            table = doc.add_table(rows=0, cols=max(map(len, rows)))
            table.style = "Table Grid"
            for row in rows:
                for c, value in zip(table.add_row().cells, row):
                    c.text = "" if value is None else str(value)
        doc.save(out)
    elif ext == "pdf":
        from reportlab.lib.utils import simpleSplit
        from reportlab.pdfbase import pdfmetrics
        from reportlab.pdfbase.ttfonts import TTFont
        from reportlab.pdfgen.canvas import Canvas

        pdfmetrics.registerFont(TTFont("SakuraText", _font()))
        canvas = Canvas(out, pagesize=(595, 842))
        canvas.setTitle(title)
        y = 800
        for i, line in enumerate([title, *text]):
            size = 15 if not i else 10
            for part in simpleSplit(line, "SakuraText", size, 515) or [""]:
                for chunk in textwrap.wrap(part, 48 if not i else 74) or [""]:
                    if y < 44:
                        canvas.showPage()
                        y = 800
                    while pdfmetrics.stringWidth(chunk, "SakuraText", size) > 515:
                        cut = max(1, len(chunk) // 2)
                        canvas.setFont("SakuraText", size)
                        canvas.drawString(40, y, chunk[:cut])
                        chunk = chunk[cut:]
                        y -= 15
                    canvas.setFont("SakuraText", size)
                    canvas.drawString(40, y, chunk)
                    y -= 25 if not i else 15
        canvas.save()
    elif ext in ("pptx", "png"):
        wrapped = [s for line in text for s in (textwrap.wrap(line, width=48) or [""])]
        if ext == "png":
            from PIL import Image, ImageDraw, ImageFont

            if len(wrapped) > 90:
                raise ValueError("Для длинного отчёта лучше PDF.")
            image = Image.new("RGB", (1480, 130 + len(wrapped) * 38), "#f6f7fb")
            draw = ImageDraw.Draw(image)
            draw.text(
                (40, 25),
                title[:44],
                fill="#243d5c",
                font=ImageFont.truetype(_font(), 32),
            )
            draw.multiline_text(
                (40, 95),
                "\n".join(wrapped),
                fill="#26334b",
                spacing=7,
                font=ImageFont.truetype(_font(), 25),
            )
            image.save(out, format="PNG")
        else:
            from pptx import Presentation
            from pptx.util import Pt

            if len(wrapped) > 720:
                raise ValueError("Не более 90 слайдов.")
            deck = Presentation()
            for i in range(0, len(wrapped), 8):
                slide = deck.slides.add_slide(deck.slide_layouts[1])
                slide.shapes.title.text = title[:48]
                slide.placeholders[1].text = "\n".join(wrapped[i : i + 8])
                for paragraph in slide.placeholders[1].text_frame.paragraphs:
                    paragraph.font.size = Pt(18)
            deck.save(out)
    elif ext == "csv":
        target = io.StringIO(newline="")
        writer = csv.writer(target, delimiter=";")
        for row in [[s] for s in body.splitlines()] + rows:
            writer.writerow(
                [
                    "'" + x
                    if isinstance(x, str)
                    and x.lstrip().startswith(("=", "+", "-", "@"))
                    else x
                    for x in row
                ]
            )
        out.write(target.getvalue().encode("utf-8-sig"))
    elif ext == "json":
        obj = {"text": body, "rows": rows}
        if (
            rows
            and not body
            and len(set(map(str, rows[0]))) == len(rows[0])
            and all(len(r) == len(rows[0]) for r in rows)
        ):
            obj = [dict(zip(map(str, rows[0]), r)) for r in rows[1:]]
        out.write(
            json.dumps(obj, ensure_ascii=False, indent=2, allow_nan=False).encode()
        )
    else:
        if ext == "md" and rows:
            text = body.splitlines()
            for i, row in enumerate(rows):
                text.append(
                    "| "
                    + " | ".join(
                        str(x if x is not None else "").replace("|", r"\|") for x in row
                    )
                    + " |"
                )
                if not i:
                    text.append("| " + " | ".join("---" for _ in row) + " |")
        out.write("\n".join(text).encode())
    data = out.getvalue()
    if not 0 < len(data) <= MAX_FILE:
        raise ValueError("Получился слишком большой файл.")
    return data
