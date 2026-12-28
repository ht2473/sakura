"""Выбор и выдача файла только в личном чате владельца. Токены живут в памяти."""
from __future__ import annotations

import asyncio
import difflib
import secrets
import time
from dataclasses import dataclass
from datetime import datetime

from aiogram.types import BufferedInputFile, InlineKeyboardButton, InlineKeyboardMarkup

import config
from sakura_core import job_devices as devices
from sakura_core.job_requests import MOSCOW


@dataclass
class Selection:
    owner: int
    peer: devices.Peer
    item: dict
    expires: float
    pair: str | None = None


_choices: dict[str, Selection] = {}


def expire(*, clear=False):
    for key, choice in list(_choices.items()):
        if clear or choice.expires <= time.monotonic() or not devices.current(choice.peer):
            _choices.pop(key, None)


def keyboard(rows):
    return InlineKeyboardMarkup(inline_keyboard=[
        [InlineKeyboardButton(text=title, callback_data="errand:" + command)
         for title, command in row] for row in rows
    ])


def convertible(item):
    from memory.worklog import MAX_FILE
    return item["size"] <= MAX_FILE and item["name"].rsplit(".", 1)[1].lower() not in devices.IMAGES | {"pdf"}


def has_text(item):
    return item.get("ocr") is True and item["name"].rsplit(".", 1)[1].lower() in devices.IMAGES


def discard(keys):
    for key in keys:
        _choices.pop(key, None)


def options(groups, partial):
    expire()
    lines = ["Выбери документ. Ссылки действуют до 10 минут в текущем подключении ПК."]
    rows = []
    pairs = {}
    choices = [(peer, item) for peer, items in groups for item in items]
    for i, (peer, item) in enumerate(choices, 1):
        key = secrets.token_hex(12)
        while len(_choices) >= 30:
            _choices.pop(next(iter(_choices)))
        _choices[key] = Selection(config.MASTER_ID, peer, item, time.monotonic() + 600)
        date = datetime.fromtimestamp(item.get("taken", item["mtime"]), MOSCOW).strftime("%d.%m.%Y %H:%M")
        date = ("снято " if "taken" in item else "изменён ") + date
        match = item.get("match")
        evidence = f", {match}" if match in ("название", "содержимое", "тип и дата", "тип", "дата",
                                             "метаданные", "текст на снимке", "дата съёмки",
                                             "папка", "похожее название", "описание", "похожая фраза",
                                             "по смыслу", "по изображению", "вложение") else ""
        if i == 1 or choices[i - 2][0] is not peer:
            lines.append("ПК · " + peer.device[:64])
        lines.append(f'{i}. {item["name"]} · {date} МСК · {item["size"]} Б{evidence}')
        row = [(f"Получить №{i}", f"file:{key}:raw")]
        if convertible(item):
            row.append((f"Текст в PDF №{i}", f"file:{key}:pdf"))
        elif has_text(item):
            row.append((f"Текст снимка №{i}", f"file:{key}:ocr"))
        rows.append(row)
        if convertible(item):
            pairs.setdefault(peer.session, []).append((i, key))
    for docs in pairs.values():
        if len(docs) >= 2:
            (n, ref), (i, key) = docs[:2]
            _choices[ref].pair = key
            rows.append([(f"Сравнить №{n} и №{i}", f"file:{ref}:compare"),
                         (f"В один PDF №{n} и №{i}", f"file:{ref}:merge")])
    if partial:
        lines.append("Поиск неполный. Часть файлов недоступна или превышен лимит.")
    return "\n".join(lines), keyboard(rows)


def as_pdf(title, content):
    from sakura_core.documents import render
    from sakura_core.file_generator import validate_generated
    pdf = render("pdf", title, **content)
    validate_generated(pdf, "pdf")
    return pdf


def _read_selected(name, raw):
    """Те же кодировки, что у поиска на ПК. Исправление применяется только к рабочей копии."""
    from sakura_core.documents import read
    if name.rsplit(".", 1)[-1].lower() in {"txt", "md", "csv"}:
        try:
            raw.decode("utf-8-sig")
        except UnicodeDecodeError:
            if b"\x00" in raw:
                raise ValueError("Бинарные данные вместо текста") from None
            raw = raw.decode("cp1251").encode("utf-8")
    return read(name, raw)


def convert(name, raw):
    return as_pdf(name, _read_selected(name, raw))


def combine(fmt, files):
    """Сравниваем только извлечённые строки. Само содержимое не передаётся модели."""
    from sakura_core.documents import lines

    def extract(name, raw):
        content = _read_selected(name, raw)
        return lines(content["body"], content["rows"])

    first, second = (extract(*file) for file in files)
    a, b = (file[0] for file in files)
    if fmt == "merge":
        body = "\n".join([a, *first, "", b, *second])
        return "combined.pdf", as_pdf("Документы", {"body": body})
    if max(len(first), len(second)) > 2500:
        raise ValueError("Слишком много строк для сравнения")
    changes = difflib.unified_diff(first, second, fromfile=a, tofile=b, lineterm="")
    text = "\n".join(changes) or f"{a} и {b}\nИзвлечённый текст совпадает."
    return "changes.txt", text.encode("utf-8-sig")


def receipt(message):
    return (getattr(message, "message_id", 0) > 0
            and getattr(getattr(message, "chat", None), "id", None) == config.MASTER_ID)


async def deliver(bot, key, fmt, *, guard=None):
    from sakura_core.errands import blocked
    expire()
    choice = _choices.pop(key, None)
    if (not choice or choice.owner != config.MASTER_ID or fmt not in ("raw", "pdf", "compare", "merge", "ocr")
            or (fmt == "ocr" and not has_text(choice.item))
            or (fmt in ("pdf", "compare", "merge") and not convertible(choice.item))):
        return "Выбор устарел или уже использован. Повтори поиск."
    peer = choice.peer
    selected = [choice]
    if fmt in ("compare", "merge"):
        other = _choices.pop(choice.pair, None)
        if not other or other.owner != choice.owner or other.peer is not peer:
            return "Для сравнения и объединения нужны два доступных файла. Повтори поиск."
        selected.append(other)
    files = []
    for selection in selected:
        if blocked() or selection.expires <= time.monotonic() or (guard is not None and not guard()):
            return "Передача приостановлена или выбор устарел."
        item = selection.item
        def allowed(current=selection):
            return (not blocked() and devices.current(peer) and current.owner == config.MASTER_ID
                    and time.monotonic() < current.expires and (guard is None or guard()))

        try:
            async with asyncio.timeout(90):
                raw = await devices.download(peer, item, allowed=allowed, ocr=fmt == "ocr")
            files.append((item["name"], raw))
        except (ValueError, TimeoutError):
            return "Не удалось проверить документ. Повтори поиск на подключённом ПК."
    name, raw = files[0]
    if fmt == "ocr":
        name = name.rsplit(".", 1)[0] + ".txt"
    if len(files) == 2:
        try:
            name, raw = await asyncio.to_thread(combine, fmt, files)
        except Exception:  # noqa: BLE001 — отказ парсера или превышен лимит документа
            return "Не удалось обработать обе версии. Проверь форматы и размеры."
    if fmt == "pdf":
        try:
            raw = await asyncio.to_thread(convert, name, raw)
        except Exception:  # noqa: BLE001 — формат входного документа неизвестен
            return "Не удалось подготовить текстовый PDF. Для получения оригинала повтори поиск."
        name = name.rsplit(".", 1)[0] + ".pdf"
    if (blocked() or not devices.current(peer) or choice.owner != config.MASTER_ID
            or any(t.expires <= time.monotonic() for t in selected) or (guard is not None and not guard())):
        return "Изменились настройки приватности или подключение ПК. Повтори поиск."
    try:
        sent = await bot.send_document(config.MASTER_ID, BufferedInputFile(raw, filename=name))
        if receipt(sent):
            return ""
    except Exception:  # noqa: BLE001 — после ошибки доставки нельзя отправлять повторно
        return "Доставку подтвердить не удалось. Проверь чат перед повтором."
    return "Нет подтверждения доставки. Проверь чат, прежде чем повторить запрос."
