"""Поиск в синтетических документах. OCR подменён, обращения к экрану и сети не нужны."""
from __future__ import annotations

import base64
import hashlib
import io
import os
from datetime import date, datetime
from unittest.mock import Mock

import pytest
from PIL import Image, PngImagePlugin, UnidentifiedImageError

from desktop.core.control import documents as D
from desktop.core.control.document_query import IMAGES, Query
from desktop.core.control.document_text import describe


@pytest.fixture
def roots(tmp_path, monkeypatch):
    folder = tmp_path / "Pictures" / "Учебные материалы"
    folder.mkdir(parents=True)
    monkeypatch.setenv("USERPROFILE", str(tmp_path))
    monkeypatch.delenv("OneDrive", raising=False)
    monkeypatch.delenv("SAKURA_DOCUMENT_OCR", raising=False)
    monkeypatch.setenv("SAKURA_DOCUMENT_ROOTS", str(folder))
    assert D.allowed_roots() == (folder,)
    return D.allowed_roots()


@pytest.fixture
def offers():
    return D.Offers()


def find(offers, roots, query):
    msg = offers.search(query, roots, lambda: True)
    assert msg["ok"], msg
    return msg["files"]


def picture(fmt="PNG", color="red", annotation="Семинар", taken="2025:09:16 12:45:17"):
    stream = io.BytesIO()
    with Image.new("RGB", (132, 92), color) as image:
        exif = Image.Exif()
        exif[36867] = taken
        exif[272] = "ExampleCam"
        metadata = PngImagePlugin.PngInfo()
        metadata.add_itxt("Description", annotation)
        image.save(stream, format=fmt, exif=exif, pnginfo=metadata)
    return stream.getvalue()


@pytest.mark.parametrize(("file", "fmt"), [
    ("a.jpg", "JPEG"), ("a.jpeg", "JPEG"), ("a.webp", "WEBP"), ("a.png", "PNG"),
])
def test_capture_date_precedes_file_time(offers, roots, file, fmt):
    original = picture(fmt)
    path = roots[0] / file
    path.write_bytes(original)
    os.utime(path, (1700000000, 1700000000))
    record, = find(offers, roots, "найди фотографию 16 сентября 2025")
    assert record["taken"] == int(datetime(2025, 9, 16, 12, 45, 17).timestamp())
    assert record["match"] == "дата съёмки" and record["mtime"] == 1700000000
    assert "ExampleCam" not in str(record)
    assert base64.b64decode(offers.fetch(record["token"], roots)["document"]["data"]) == original
    assert not offers.search("фото за сентябрь 2024", roots, lambda: True)["ok"]


def test_descriptive_image_features(offers, roots):
    (roots[0] / "1.png").write_bytes(picture())
    (roots[0] / "2.png").write_bytes(picture(color="blue", annotation="Занятия"))
    msg, = find(offers, roots, "найди красную картинку")
    assert msg["name"] == "1.png" and msg["match"] == "метаданные"
    msg, = find(offers, roots, "фото «семинар»")
    assert msg["name"] == "1.png" and "Семинар" not in str(msg)
    assert len(find(offers, roots, "горизонтальное фото ExampleCam")) == 2


def test_spatial_photo_and_private_labels(offers, roots, monkeypatch):
    with Image.new("RGB", (192, 128), "red") as image:
        image.paste("blue", (0, 0, 192, 64))
        image.save(roots[0] / "IMG12.png")
        image.paste("red", (0, 0, 192, 64))
        image.paste("blue", (0, 64, 192, 128))
        image.save(roots[0] / "IMG14.png")
    (roots[0] / "IMG16.png").write_bytes(picture(color="grey"))
    monkeypatch.setenv("SAKURA_DOCUMENT_LABELS", '{"Учебные материалы/IMG14.png":"Маша у автомобиля"}')
    matches = find(offers, roots, "фото сверху синий снизу красный")
    assert matches[0]["name"] == "IMG12.png" and "strong" not in matches[0]
    matches = find(offers, roots, "фото Маша рядом с машиной")
    assert matches[0]["name"] == "IMG14.png" and matches[0]["match"] == "описание"
    assert "Маша" not in str(matches) and "strong" not in matches[0]
    item, = find(offers, roots, "чёрно-белая фотография")
    assert item["name"] == "IMG16.png"


def test_ocr_is_optional_and_only_by_explicit_request(offers, roots, monkeypatch):
    recognize = Mock(return_value="Дипломная работа")
    monkeypatch.setattr("desktop.core.ocr.recognize", recognize)
    raw = picture()
    (roots[0] / "1.png").write_bytes(raw)
    row, = find(offers, roots, "скриншот")
    assert "ocr" not in row
    assert not offers.fetch(row["token"] + ":ocr", roots)["ok"]
    recognize.assert_not_called()
    monkeypatch.setenv("SAKURA_DOCUMENT_OCR", "1")
    row, = find(offers, roots, "скриншот с текстом «дипломная работа»")
    assert row["ocr"] is True and row["match"] == "текст на снимке"
    assert "Дипломная" not in str(row)
    sent = offers.fetch(row["token"], roots)["document"]
    assert "preview_text" not in sent
    row, = find(offers, roots, "скриншот ВКР")
    result = offers.fetch(row["token"] + ":ocr", roots)["document"]
    assert result == {
        "name": "1.png", "size": len(raw), "preview_text": recognize.return_value,
        "preview_sha256": hashlib.sha256(recognize.return_value.encode()).hexdigest(),
    }
    recognize.assert_called_once()


def test_sensitive_image_text_rejected(offers, roots, monkeypatch):
    (roots[0] / "1.png").write_bytes(picture(annotation="api_key: something"))
    (roots[0] / "2.jpg").write_bytes(picture())
    monkeypatch.setenv("SAKURA_DOCUMENT_OCR", "1")
    monkeypatch.setattr("desktop.core.ocr.recognize", Mock(return_value="password = value"))
    result = offers.search("фотографию", roots, lambda: True)
    assert not result["ok"] and result["files"] == []
    assert "password" not in str(result) and "something" not in str(result)


def test_missing_ocr_marks_search_partial(offers, roots, monkeypatch):
    (roots[0] / "пример.png").write_bytes(picture())
    monkeypatch.setenv("SAKURA_DOCUMENT_OCR", "1")
    monkeypatch.setattr("desktop.core.ocr.recognize", Mock(return_value=None))
    result = offers.search("фото", roots, lambda: True)
    assert result["ok"] and result["partial"] and "ocr" not in result["files"][0]


def test_large_ocr_sends_only_text(offers, roots, monkeypatch):
    noise = Image.effect_noise((1024, 1024), 32)
    path = roots[0] / "пример.png"
    noise.save(path)
    assert path.stat().st_size > D.CHUNK_SIZE
    monkeypatch.setenv("SAKURA_DOCUMENT_OCR", "1")
    monkeypatch.setattr("desktop.core.ocr.recognize", Mock(return_value="Данные" * 2000))
    row, = find(offers, roots, "скриншот")
    msg = offers.fetch_part(row["token"] + ":0:ocr", roots)
    assert "data" not in msg["document"] and len(msg["document"]["preview_text"]) == 10000
    assert not offers.fetch_part(row["token"] + f":{D.CHUNK_SIZE}", roots)["ok"]


def test_wrong_format_and_bad_dates():
    with pytest.raises(UnidentifiedImageError):
        describe(picture(), "jpg")
    assert describe(picture(taken="invalid"), "png").taken is None


def test_office_with_table_inside(offers, roots):
    import zipfile
    stream = io.BytesIO()
    with zipfile.ZipFile(stream, "w") as archive:
        archive.writestr("[Content_Types].xml", "<types/>")
        archive.writestr("word/document.xml", "<doc><tbl>Экономика</tbl></doc>")
    (roots[0] / "1.docx").write_bytes(stream.getvalue())
    (roots[0] / "2.txt").write_text("экономика", encoding="utf-8")
    rows = find(offers, roots, "найди документ по экономике, там еще таблица была")
    assert rows[0]["name"] == "1.docx"


@pytest.mark.parametrize(("text", "start", "end"), [
    ("фото за лето", date(2026, 6, 1), date(2026, 9, 1)),
    ("фотографии прошлым летом", date(2025, 6, 1), date(2025, 9, 1)),
    ("картинка на прошлой неделе", date(2026, 12, 14), date(2026, 12, 21)),
    ("найди снимки 24 сентября", date(2026, 9, 24), date(2026, 9, 25)),
    ("фото в начале января 2025", date(2025, 1, 1), date(2025, 1, 11)),
    ("фото за последние 14 дней", date(2026, 12, 12), date(2026, 12, 26)),
    ("снимок 3 дня назад", date(2026, 12, 22), date(2026, 12, 23)),
    ("фото 2025-03-16", date(2025, 3, 16), date(2025, 3, 17)),
    ("снимок за 2024 год", date(2024, 1, 1), date(2025, 1, 1)),
    ("фото с 01.05.2024 по 12.06.2024", date(2024, 5, 1), date(2024, 6, 13)),
])
def test_query_period(text, start, end):
    q = Query(text, today=date(2026, 12, 25))
    assert q.dates == (start, end) and q.formats == IMAGES and not q.words


def test_phrase_synonym_and_priority(offers, roots):
    (roots[0] / "a.txt").write_text("Доходы от продаж автомобилей", encoding="cp1251")
    (roots[0] / "b.txt").write_text("Доходы от продаж", encoding="utf-8")
    (roots[0] / "c.txt").write_text("Анализ расходов", encoding="utf-8")
    first = find(offers, roots, "Я не помню название файла, там выручка от продажи машин")
    assert first[0]["name"] == "a.txt"
    exact, = find(offers, roots, "найди документ «анализ расходов»")
    assert exact["name"] == "c.txt"


def test_subfolder_and_typo(offers, roots):
    sub = roots[0] / "Бухгалтерия"
    sub.mkdir()
    (sub / "Практика.txt").write_bytes(b"sample")
    item, = find(offers, roots, "найди файл в папке бухгалтерия")
    assert item["match"] == "папка" and sub.name not in str(item)
    item, = find(offers, roots, "практкиа")
    assert item["match"] == "похожее название"


def test_repeated_search_rechecks_bytes(offers, roots, monkeypatch):
    describe_spy = Mock(wraps=describe)
    monkeypatch.setattr(D, "describe", describe_spy)
    path = roots[0] / "demo.txt"
    path.write_bytes(b"first")
    info = path.stat()
    row, = find(offers, roots, "first")
    assert find(offers, roots, "first")[0]["token"] != row["token"]
    describe_spy.assert_called_once()
    path.write_bytes(b"other")
    os.utime(path, ns=(info.st_atime_ns, info.st_mtime_ns))
    assert not offers.search("first", roots, lambda: True)["ok"]
    assert describe_spy.call_count == 2


def test_pdf_worker(offers, roots):
    pytest.importorskip("pypdf")
    canvas = pytest.importorskip("reportlab.pdfgen.canvas")
    data = io.BytesIO()
    page = canvas.Canvas(data)
    page.drawString(50, 50, "Management theory")
    page.save()
    path = roots[0] / "1.pdf"
    path.write_bytes(data.getvalue())
    row, = find(offers, roots, "файл пдф management")
    assert row["name"] == "1.pdf" and row["match"] == "содержимое"
    assert "Management" not in str(row)
    for raw in (b"not a pdf", data.getvalue().replace(b"%%EOF", b"/JavaScript %%EOF")):
        with pytest.raises(ValueError):
            describe(raw, "pdf")


def test_whole_file_limit_and_chunk_order(offers, roots):
    path = roots[0] / "big.txt"
    path.write_bytes(b"x" * D.MAX_SIZE)
    row, = find(offers, roots, "big")
    token = row["token"]
    digest = hashlib.sha256()
    for pos in range(0, D.MAX_SIZE, D.CHUNK_SIZE):
        doc = offers.fetch_part(f"{token}:{pos}", roots)["document"]
        part = base64.b64decode(doc["data"], validate=True)
        assert doc["offset"] == pos and doc["size"] == D.MAX_SIZE and len(part) == D.CHUNK_SIZE
        digest.update(part)
    assert digest.hexdigest() == doc["sha256"]
    assert not offers.fetch_part(f"{token}:0", roots)["ok"]


@pytest.mark.parametrize("change", ["order", "replay", "mutation", "expired", "downgrade"])
def test_failed_part_invalidates_token(offers, roots, change):
    path = roots[0] / "big.txt"
    path.write_bytes(b"x" * (D.CHUNK_SIZE + 1))
    row, = find(offers, roots, "big")
    token = row["token"]
    if change == "downgrade":
        assert not offers.fetch(token, roots)["ok"]
    else:
        assert offers.fetch_part(f"{token}:0", roots)["ok"]
        pos = D.CHUNK_SIZE
        if change == "mutation":
            path.write_bytes(b"x" * D.CHUNK_SIZE + b"Y")
        if change == "expired":
            offers.offers[token] = (0, None)
        if change == "order":
            pos += 1
        if change == "replay":
            pos = 0
        assert not offers.fetch_part(f"{token}:{pos}", roots)["ok"]
    assert not offers.fetch_part(f"{token}:{D.CHUNK_SIZE}", roots)["ok"]
