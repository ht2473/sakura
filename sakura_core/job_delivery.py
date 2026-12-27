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


def options(peer, items, partial):
    expire()
    lines = ["Выбери документ. Ссылки действуют до 10 минут в текущем подключении ПК."]
    rows = []
    keys = []
    for i, item in enumerate(items, 1):
        key = secrets.token_hex(12)
        while len(_choices) >= 30:
            _choices.pop(next(iter(_choices)))
        _choices[key] = Selection(config.MASTER_ID, peer, item, time.monotonic() + 600)
        keys.append(key)
        date = datetime.fromtimestamp(item["mtime"], MOSCOW).strftime("%d.%m.%Y %H:%M")
        match = item.get("match")
        evidence = f", {match}" if match in ("название", "содержимое", "тип и дата", "тип", "дата") else ""
        lines.append(f'{i}. {item["name"]} · {date} МСК · {item["size"]} Б{evidence}')
        rows.append([(f"Получить №{i}", f"file:{key}:raw"), (f"Текст в PDF №{i}", f"file:{key}:pdf")])
    if len(keys) >= 2:
        _choices[keys[0]].pair = keys[1]
        rows.append([("Сравнить №1 и №2", f"file:{keys[0]}:compare"),
                     ("В один PDF №1 и №2", f"file:{keys[0]}:merge")])
    if partial:
        lines.append("Поиск неполный. Часть файлов недоступна или превышен лимит.")
    return "\n".join(lines), keyboard(rows)


def as_pdf(title, content):
    from sakura_core.documents import render
    from sakura_core.file_generator import validate_generated
    pdf = render("pdf", title, **content)
    validate_generated(pdf, "pdf")
    return pdf


def convert(name, raw):
    from sakura_core.documents import read
    return as_pdf(name, read(name, raw))


def combine(fmt, files):
    """Сравниваем только извлечённые строки. Само содержимое не передаётся модели."""
    from sakura_core.documents import lines, read

    def extract(name, raw):
        content = read(name, raw)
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


async def deliver(bot, key, fmt):
    from sakura_core.errands import blocked
    expire()
    choice = _choices.pop(key, None)
    if not choice or choice.owner != config.MASTER_ID or fmt not in ("raw", "pdf", "compare", "merge"):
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
        if blocked() or selection.expires <= time.monotonic():
            return "Передача приостановлена или выбор устарел."
        item = selection.item
        result = await devices.request(peer, "documents.fetch", item["token"], confirmed=True)
        try:
            files.append((item["name"], devices.unpack(item, result)))
        except ValueError:
            return "Не удалось проверить документ. Повтори поиск на подключённом ПК."
    name, raw = files[0]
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
    if blocked() or not devices.current(peer):
        return "Изменились настройки приватности или подключение ПК. Повтори поиск."
    try:
        sent = await bot.send_document(config.MASTER_ID, BufferedInputFile(raw, filename=name))
        if receipt(sent):
            return ""
    except Exception:  # noqa: BLE001 — после ошибки доставки нельзя отправлять повторно
        return "Доставку подтвердить не удалось. Проверь чат перед повтором."
    return "Нет подтверждения доставки. Проверь чат, прежде чем повторить запрос."
