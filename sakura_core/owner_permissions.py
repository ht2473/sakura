"""Разрешения на отдельные быстрые действия. Включение только из личного Telegram."""
from __future__ import annotations

import asyncio
import re
import secrets
import sqlite3
import time
from contextlib import closing
from pathlib import Path

import config
from memory import db

LABELS = {
    "send": "Оригинал или PDF по точному имени файла",
    "match": "Документ по строгому совпадению описания",
    "volume": "Громкость Android",
    "media": "Плеер Android",
    "app": "Разрешённое приложение Android",
}
DETAIL = {
    "send": "Только при явной просьбе прислать файл мне, точном имени с расширением и одном результате. "
            "Оригинал фото может содержать координаты.",
    "match": "По просьбе прислать документ разрешить выдачу без выбора даже без имени. "
             "Два и более слова должны точно совпасть в одном поле. Возможна ошибка выбора. "
             "Снимки по описанию всегда требуют выбора.",
    "volume": "Только на разблокированном телефоне в пределах локального ограничения.",
    "media": "Воспроизведение, пауза и смена трека на разблокированном телефоне.",
    "app": "Только приложение, которое ты разрешил на самом телефоне.",
}
_pending = {}
_lock = asyncio.Lock()


def _file():
    return Path(db.DB_PATH).with_name("owner_permissions.db")


def _read(owner):
    path = _file()
    if not path.is_file():
        return {}
    with closing(sqlite3.connect(path, timeout=1)) as conn:
        return dict(conn.execute("SELECT action,grant_id FROM permissions WHERE owner=?", (str(owner),)))


async def grants():
    """Идентификатор согласия меняется при каждом включении. Старые поручения не получают новых прав."""
    try:
        owner = config.MASTER_ID
        values = await asyncio.to_thread(_read, owner)
        if owner and owner == config.MASTER_ID and db.write_gate_open():
            return {k: v for k, v in values.items() if k in LABELS and isinstance(v, str) and v}
    except (OSError, sqlite3.Error):
        pass
    return {}


def _change(owner, action, enabled):
    path = _file()
    path.parent.mkdir(parents=True, exist_ok=True)
    with closing(sqlite3.connect(path, timeout=2)) as conn, conn:
        conn.execute("""CREATE TABLE IF NOT EXISTS permissions (
                     owner TEXT NOT NULL, action TEXT NOT NULL, grant_id TEXT NOT NULL,
                     PRIMARY KEY(owner,action))""")
        if action == "reset":
            conn.execute("DELETE FROM permissions WHERE owner=?", (str(owner),))
        elif action in LABELS and enabled:
            conn.execute("INSERT OR REPLACE INTO permissions VALUES (?,?,?)",
                         (str(owner), action, secrets.token_hex(16)))
        elif action in LABELS:
            conn.execute("DELETE FROM permissions WHERE owner=? AND action=?", (str(owner), action))


def _command(text):
    if not isinstance(text, str):
        return None
    s = re.sub(r"^сакура[ ,:]+", "", text.strip().casefold()).rstrip(".!")
    if s in ("настройки автономности", "покажи настройки автономности"):
        return "/autonomy"
    return s if s.split(" ", 1)[0] == "/autonomy" else None


def _keyboard(rows):
    from aiogram.types import InlineKeyboardButton, InlineKeyboardMarkup
    return InlineKeyboardMarkup(inline_keyboard=[
        [InlineKeyboardButton(text=title, callback_data="autonomy:" + value) for title, value in row]
        for row in rows
    ])


async def _view():
    from sakura_core.errands import blocked
    try:
        current = await asyncio.to_thread(_read, config.MASTER_ID)
    except (OSError, sqlite3.Error):
        error = ("Не удалось прочитать разрешения. Автономные действия недоступны, "
                 "сохранённые настройки неизвестны. Для отзыва всех разрешений отправь /autonomy off.")
        return error, None
    lines = ["Автономность · только прямые команды владельца",
             "Файлы могут уходить только тебе в личный чат. Для Android нужно также разрешение на телефоне."]
    if blocked() or not db.write_gate_open():
        lines.append("Сейчас действует пауза. Ниже показаны разрешения, которые сохранятся после её снятия.")
    rows = []
    for key, name in LABELS.items():
        enabled = key in current
        lines.append(f"{name} · {'авто' if enabled else 'с подтверждением'}")
        rows.append([(("Вернуть подтверждение · " if enabled else "Настроить · ") + name,
                      ("ask:" if enabled else "show:") + key)])
    lines.extend(["Звонки, SMS и выбор получателя остаются с подтверждением.",
                  "/autonomy off — вернуть подтверждения сразу для всех действий."])
    rows.append([("Вернуть все подтверждения", "reset")])
    return "\n".join(lines), _keyboard(rows)


async def _handle(owner, action, key="", token=""):
    from sakura_core.errands import blocked
    async with _lock:
        if not owner or owner != config.MASTER_ID:
            return "Настройки недоступны.", None
        if action == "view":
            return await _view()
        if action == "show" and key in LABELS:
            if blocked() or not db.write_gate_open():
                return "Включение недоступно, пока действует пауза или приватный режим.", None
            token = secrets.token_hex(12)
            _pending[owner] = (key, token, time.monotonic() + 120)
            return (f"{LABELS[key]}\n{DETAIL[key]}\nВключить до отмены? Кнопка действует две минуты.",
                    _keyboard([[("Включить", f"enable:{key}:{token}"), ("Отмена", "cancel")]]))
        request = _pending.pop(owner, None)
        if action == "cancel":
            return "Настройки не меняла.", None
        if action == "enable" and (not request or request[:2] != (key, token)
                                   or request[2] <= time.monotonic() or blocked() or not db.write_gate_open()):
            return "Подтверждение устарело или недоступно. Открой /autonomy.", None
        if action not in ("enable", "ask", "reset") or (action != "reset" and key not in LABELS):
            return "Пример команды /autonomy send auto или /autonomy send ask.", None
        try:
            await asyncio.to_thread(_change, owner, "reset" if action == "reset" else key, action == "enable")
        except (OSError, sqlite3.Error):
            return "Не удалось записать настройку. Проверь доступ к базе перед повтором.", None
        return await _view()


async def telegram(message, text, bot):
    from sakura_core.errands import private
    s = _command(text)
    if not s or not private(message, message.from_user):
        return False
    if any(getattr(message, attr, None) for attr in ("forward_origin", "forward_date", "forward_from",
                                                     "forward_from_chat", "via_bot")):
        return True
    action, key = "view", ""
    if s in ("/autonomy off", "/autonomy reset"):
        action = "reset"
    elif m := re.fullmatch(r"/autonomy (send|match|volume|media|app) (auto|ask|off)", s):
        key, action = m[1], "show" if m[2] == "auto" else "ask"
    reply, markup = await _handle(message.from_user.id, action, key)
    await message.answer(reply, parse_mode=None, reply_markup=markup)
    return True


async def voice(socket, data, speak):
    if not _command(data.get("text")):
        return False
    await speak("Для настройки автономности открой личный чат с Сакурой и отправь /autonomy.")
    return True


async def callback(call, bot):
    from sakura_core.errands import private
    await call.answer()
    if not private(call.message, call.from_user):
        return
    m = re.fullmatch(r"autonomy:(reset|cancel|show|ask|enable)(?::([a-z]+))?(?::([a-f0-9]{24}))?", call.data)
    if m:
        reply, markup = await _handle(call.from_user.id, m[1], m[2] or "", m[3] or "")
        await bot.send_message(call.from_user.id, reply, parse_mode=None, reply_markup=markup)
