"""Строгая выдача не должна наследовать допуски поиска по описанию."""
from __future__ import annotations

import json
import os

import pytest

from desktop.core.control import documents as D
from desktop.core.control.document_query import Query


@pytest.fixture
def folder(tmp_path, monkeypatch):
    folder = tmp_path / "Documents" / "Учёба"
    folder.mkdir(parents=True)
    monkeypatch.setenv("USERPROFILE", str(tmp_path))
    monkeypatch.delenv("OneDrive", raising=False)
    monkeypatch.setenv("SAKURA_DOCUMENT_ROOTS", str(folder))
    monkeypatch.delenv("SAKURA_DOCUMENT_LABELS", raising=False)
    return folder


def search(query):
    return D.Offers().search(query, D.allowed_roots(), lambda: True)


@pytest.mark.parametrize("value", ["смета.xlsx", "файл «Смета.xlsx»", "документ СМЕТА.XLSX", '"Смета.xlsx"'])
def test_exact_not_substring(folder, value):
    import zipfile
    for name in ("Смета.xlsx", "Копия Смета.xlsx", "Смета.1.xlsx", "Сметаxlsx.xlsx"):
        with zipfile.ZipFile(folder / name, "w") as archive:
            archive.writestr("[Content_Types].xml", "<type/>")
            archive.writestr("xl/workbook.xml", "<sheet>Смета.xlsx</sheet>")
    (folder / "Смета.txt").write_bytes(b"demo")
    result = search(value)
    assert not result["partial"]
    row, = result["files"]
    assert row["name"] == "Смета.xlsx" and row["exact"] is True and "strong" not in row


@pytest.mark.parametrize("value", [
    "смета", "файл «смета»", "последняя смета.txt", "смета.txt вчера", "смета за март", "похожая смета.txt",
    "файл «Смета».txt", "по содержимому смета.txt", "смета txt", "смета.txt без копии", "смета.csv",
    "смета.txt -копия", "Смета.txt или смета.csv", "смет.txt", "смета.txt.", "смета.txt.exe",
    "../смета.txt", "файл C:\\смета.txt", "Смета.txt и отправь мне", "Смета.тхт", "смета. txt",
])
def test_never_exact_by_hint(folder, value):
    (folder / "Смета.txt").write_text("По содержимому смета.txt", encoding="utf-8")
    result = search(value)
    assert not any(row.get("exact") for row in result.get("files", []))


def test_filename_periods_and_yo(folder):
    for name in ("План.Отчёт 1.txt", "План.Отчет 1.txt", "План Отчёт 1.txt"):
        (folder / name).write_bytes(b"example")
    row, = search("файл «План.Отчёт 1.txt»")["files"]
    assert row["name"] == "План.Отчёт 1.txt" and row["exact"] is True


def test_identical_names_never_collapsed(folder):
    for i in range(5):
        directory = folder / str(i)
        directory.mkdir()
        (directory / "A.txt").write_bytes(b"demo")
        result = search("файл A.txt")
        assert result["partial"] is (i >= 3)
        assert len(result["files"]) == min(i + 1, 3)
        assert all(row["exact"] is True for row in result["files"])
        assert len({row["token"] for row in result["files"]}) == len(result["files"])


@pytest.mark.parametrize("kind", ["hidden", "blocked", "large", "directory", "other_root", "limit"])
def test_uncertain_availability_blocks_automatic_action(folder, kind, monkeypatch):
    (folder / "План.txt").write_bytes(b"demo")
    elsewhere = folder / (".hidden" if kind == "hidden" else "Other")
    elsewhere.mkdir()
    other = elsewhere / "План.txt"
    if kind == "large":
        monkeypatch.setattr(D, "MAX_SIZE", 4)
        other.write_bytes(b"large")
    elif kind == "blocked":
        other.write_bytes(b"password = demo")
    elif kind == "directory":
        real = os.scandir

        def denied(path):
            if path == elsewhere:
                raise PermissionError
            return real(path)
        monkeypatch.setattr(os, "scandir", denied)
    elif kind == "other_root":
        monkeypatch.setenv("SAKURA_DOCUMENT_ROOTS", f"{folder};{folder.parent / 'Missing'}")
    elif kind == "limit":
        monkeypatch.setattr(D, "MAX_ENTRIES", 1)
    result = search("План.txt")
    assert result["partial"] is True


@pytest.mark.parametrize(("query", "name", "body", "expected"), [
    ("документ ежемесячный отчёт", "A", "Ежемесячный отчёт", True),
    ("файл ежемесячный отчёт", "Ежемесячный отчёт", "---", True),
    ("«ежемесячный отчёт»", "A", "Новый ежемесячный отчёт подготовлен", True),
    ("ежемесячный отчёт", "Ежемесячный", "отчёт", False),
    ("ежемесячный отчёт", "A", "ежемесячный отчет", False),
    ("ежемесячный отчёт", "A", "ежемесячный отчётный", False),
    ("договор поставки", "A", "Контракт поставки", False),
    ("договор поставки", "A", "Договор поставок", False),
    ("договор поставки", "A", "Недоговор поставки", False),
    ("договор поставки", "A", "Договор поставки", True),
    ("договор постакви", "A", "Договор поставки", False),
    ("договор поставки 2025", "A", "Договор поставки 2024", False),
    ("договор поставки РФ", "A", "Договор поставки РБ", False),
    ("договор «поставки сахара»", "A", "Договор на поставки сахара", True),
    ("договор «поставки сахара»", "A", "Договор на поставки белого сахара", False),
    ("договор поставки -черновик", "A", "Договор поставки", False),
    ("последний договор поставки", "A", "Договор поставки", False),
    ("файл договор", "A", "Договор", False),
    ("файл договор договор", "A", "Договор", False),
    ("договор «договор»", "A", "Договор", False),
    ("новый договор", "A", "Новый договор", False),
])
def test_strict_description(folder, query, name, body, expected):
    (folder / (name + ".txt")).write_text(body, encoding="utf-8")
    reply = search(query)
    assert any(r.get("strong") for r in reply.get("files", ())) is expected
    assert not any(r.get("exact") for r in reply.get("files", ()))


def test_nearby_words_and_synonyms(folder):
    (folder / "Бюджет.txt").write_text("транспорт " + ("цена " * 70) + "ремонт", encoding="utf-8")
    (folder / "План.txt").write_text("смета на транспорт и зимний ремонт", encoding="utf-8")
    (folder / "Бюджет старый.txt").write_text("транспортный ремонт", encoding="utf-8")
    rows = search("бюджет транспорт ремонт")["files"]
    assert rows[0]["name"] == "План.txt" and rows[0]["match"] == "похожая фраза"
    assert not any(row.get("strong") for row in rows)


def test_label_does_not_grant_access_or_send_paths(folder, monkeypatch):
    album = folder / "Сентябрь"
    album.mkdir()
    (album / "X.txt").write_bytes(b"demo")
    outside = folder.parent / "Secret.txt"
    outside.write_bytes(b"hidden")
    monkeypatch.setenv("SAKURA_DOCUMENT_LABELS", json.dumps({
        "Учёба/Сентябрь/": "осенняя поездка",
        "Учёба/Сентябрь/X.txt": "красная машина у озера",
        "Учёба/../Secret.txt": "морские волны",
        str(outside): "морские волны",
    }, ensure_ascii=False))
    result = search("файл красная машина")
    row, = result["files"]
    assert row["match"] == "описание" and "strong" not in row and "exact" not in row
    assert all(s not in str(result) for s in ("Сентябрь", "озера", "машина", "поездка", "Учёба"))
    assert search("файл об автомобиле")["ok"]
    assert search("про осеннюю поездку")["ok"]
    assert not search("морские волны")["ok"]


def test_negative_fragment_and_phrases(folder):
    for name in ("Акт", "Акт черновик", "Акт старая версия"):
        (folder / f"{name}.txt").write_text("Покупка без скидки на проект", encoding="utf-8")
    row, = search("акт -черновик -«старая версия»")["files"]
    assert row["name"] == "Акт.txt"
    rows = search("акт без черновика")["files"]
    assert len(rows) == 2 and not any("черновик" in r["name"] for r in rows)
    assert len(search("«без скидки на проект»")["files"]) == 3


def test_not_substrings():
    assert not Query("файл авто").rank("Автомат.txt", "")[0]
    assert not Query("договор").rank("пример.txt", "недоговоренность")[0]
    assert not Query("файл 123").rank("234.txt", "1234")[0]
