"""Тесты движка генерации файлов sakura_core/file_generator.py."""

from __future__ import annotations

import io
import json
import zipfile

import openpyxl
import pytest
import yaml
from docx import Document
from pptx import Presentation
from pypdf import PdfReader

from sakura_core.file_generator import generate_file


def test_txt_and_code_utf8():
    txt = generate_file("заметка", "txt", "Привет, Сакура! Проверка кириллицы.")
    assert txt.filename == "заметка.txt"
    assert "Привет, Сакура!".encode("utf-8") in txt.data

    py = generate_file("hello.py", "py", "def greet():\n    return 'Привет'\n")
    assert py.filename == "hello.py"
    assert "def greet():" in py.data.decode("utf-8")

    md = generate_file("notes.md", "md", {"title": "План", "sections": [{"level": 2, "heading": "Шаги", "bullets": ["Раз", "Два"]}]})
    decoded = md.data.decode("utf-8")
    assert "# План" in decoded and "## Шаги" in decoded and "- Раз" in decoded

    html = generate_file("page.html", "html", "<h1>Привет мир</h1>")
    assert "<h1>Привет мир</h1>" in html.data.decode("utf-8")


def test_csv_cyrillic_with_bom_and_injection_guard():
    res = generate_file(
        "users.csv",
        "csv",
        {
            "headers": ["Имя", "Город", "Формула"],
            "rows": [["Алексей", "Москва", "=1+1"], ["Мария", "Казань", "@cmd"]],
        },
        utf8_bom=True,
    )
    assert res.data.startswith(b"\xef\xbb\xbf")
    text = res.data.decode("utf-8-sig")
    assert "Алексей;Москва;'=1+1" in text
    assert "Мария;Казань;'@cmd" in text


def test_json_and_yaml():
    j = generate_file("data.json", "json", {"имя": "Сакура", "число": 42})
    assert json.loads(j.data.decode("utf-8")) == {"имя": "Сакура", "число": 42}

    y = generate_file("cfg.yaml", "yaml", {"сервер": "vps", "порты": [8765, 8772]})
    assert yaml.safe_load(y.data.decode("utf-8")) == {"сервер": "vps", "порты": [8765, 8772]}


def test_docx_rich_structure():
    content = {
        "title": "Квартальный отчёт",
        "subtitle": "Итоги команды",
        "blocks": [
            {"type": "heading", "level": 2, "text": "Основные показатели"},
            {"type": "paragraph", "text": "Выручка **выросла** на *18%* за квартал."},
            {"type": "bullet_list", "items": ["Пункт первый", "Пункт второй"]},
            {"type": "numbered_list", "items": ["Шаг один", "Шаг два"]},
            {"type": "table", "headers": ["Месяц", "Сумма"], "rows": [["Январь", "100"], ["Февраль", "120"]]},
        ],
    }
    res = generate_file("report", "docx", content)
    assert res.filename == "report.docx"
    doc = Document(io.BytesIO(res.data))
    full_text = "\n".join(p.text for p in doc.paragraphs)
    assert "Квартальный отчёт" in full_text
    assert "Основные показатели" in full_text
    assert "Пункт первый" in full_text
    assert "Шаг один" in full_text
    assert len(doc.tables) == 1
    assert doc.tables[0].cell(0, 0).text == "Месяц"
    assert doc.tables[0].cell(2, 1).text == "120"


def test_xlsx_multisheet_and_formulas():
    content = {
        "sheets": [
            {
                "name": "Продажи",
                "headers": ["Товар", "Количество", "Цена", "Итого"],
                "rows": [
                    ["Чайник", 2, 1500.5, "=B2*C2"],
                    ["Кружка", 5, 300, "=B3*C3"],
                    ["Всего", "", "", "=SUM(D2:D3)"],
                ],
            },
            {
                "name": "Сводка",
                "headers": ["Дата", "Комментарий"],
                "rows": [["2026-12-19", "Проверка кириллицы"]],
            },
        ]
    }
    res = generate_file("sales.xlsx", "xlsx", content)
    wb = openpyxl.load_workbook(io.BytesIO(res.data))
    assert wb.sheetnames == ["Продажи", "Сводка"]
    ws = wb["Продажи"]
    assert ws.freeze_panes == "A2"
    assert ws.auto_filter.ref is not None
    assert ws["D2"].data_type == "f"
    assert ws["D4"].value == "=SUM(D2:D3)"
    ws2 = wb["Сводка"]
    assert ws2["B2"].value == "Проверка кириллицы"
    wb.close()


def test_pdf_cyrillic_regular_and_bold():
    content = {
        "title": "Отчёт о продажах Сакура",
        "subtitle": "Автоматическая генерация PDF",
        "blocks": [
            {"type": "heading", "level": 2, "text": "Раздел первый: Аналитика"},
            {"type": "paragraph", "text": "Это **жирный русский текст** и *курсивный текст* с кириллицей: Ёжик съел бублик."},
            {"type": "bullet_list", "items": ["Первый элемент списка", "Второй элемент списка"]},
            {"type": "table", "headers": ["Показатель", "Значение"], "rows": [["Пользователи", "1540"], ["Рост", "24%"]]},
        ],
    }
    res = generate_file("analytics.pdf", "pdf", content)
    reader = PdfReader(io.BytesIO(res.data))
    assert len(reader.pages) >= 1
    extracted = "\n".join(page.extract_text() or "" for page in reader.pages)
    assert "Отчёт о продажах Сакура" in extracted
    assert "Аналитика" in extracted
    assert "жирный русский текст" in extracted
    assert "Ёжик" in extracted
    assert "Первый элемент списка" in extracted
    assert "Пользователи" in extracted


def test_pptx_slides_and_table():
    content = {
        "title": "Презентация проекта",
        "subtitle": "Обзор архитектуры",
        "slides": [
            {
                "title": "Цели",
                "bullets": ["Генерация документов", "Кросс-девайсная доставка"],
            },
            {
                "title": "Метрики",
                "table": {"headers": ["Формат", "Статус"], "rows": [["PDF", "Готово"], ["XLSX", "Готово"]]},
            },
        ],
    }
    res = generate_file("deck.pptx", "pptx", content)
    deck = Presentation(io.BytesIO(res.data))
    assert len(deck.slides) == 3
    all_text = []
    for slide in deck.slides:
        for shape in slide.shapes:
            if shape.has_text_frame:
                all_text.append(shape.text_frame.text)
            if shape.has_table:
                for row in shape.table.rows:
                    all_text.extend(cell.text for cell in row.cells)
    joined = "\n".join(all_text)
    assert "Презентация проекта" in joined
    assert "Кросс-девайсная доставка" in joined
    assert "PDF" in joined and "Готово" in joined


def test_zip_archive_with_nested_files():
    content = {
        "files": [
            {"filename": "readme.txt", "content": "Инструкция на русском"},
            {"filename": "data.json", "format": "json", "content": {"ok": True}},
        ]
    }
    res = generate_file("bundle.zip", "zip", content)
    with zipfile.ZipFile(io.BytesIO(res.data), "r") as zf:
        names = set(zf.namelist())
        assert names == {"readme.txt", "data.json"}
        assert "Инструкция на русском" in zf.read("readme.txt").decode("utf-8")
        assert json.loads(zf.read("data.json").decode("utf-8")) == {"ok": True}


def test_size_limit_validation():
    with pytest.raises(ValueError, match="лимит"):
        generate_file("big.txt", "txt", "A" * 5000, max_bytes=100)


def test_unsupported_format_raises():
    with pytest.raises(ValueError, match="Неподдерживаемый"):
        generate_file("bad.exe", "exe", "data")
