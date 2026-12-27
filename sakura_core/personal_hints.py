"""Личные предложения Сакуры. Единственный путь к действию — актуальная кнопка владельца."""

from __future__ import annotations

import asyncio
import logging
import re
import secrets
import time
from dataclasses import dataclass
from datetime import datetime

import config
from memory import db
from modules import proactive as policy
from sakura_core import errands, job_devices, proactive
from sakura_core.job_delivery import keyboard, receipt
from sakura_core.job_requests import MOSCOW, Request
from sakura_core.preparation import key, suggestions

log = logging.getLogger("sakura.hints")
TOPIC = "preparation"
LABELS = {"study": "Презентации", "document": "Документы", "brief": "Сводка дня"}
HELP = ("/hints auto — только по контексту, /hints on — также перед обычными занятиями, "
        "/hints off — отключить. /hints 60 — предлагать за час (15–180 минут). "
        "/hints reset — сбросить настройки и оценки.")


@dataclass
class Pending:
    owner: int
    message: int
    event: str
    category: str
    subject: str
    session: str
    until: float
    voted: bool = False


_pending: dict[str, Pending] = {}
_retry_after = 0.0


def _blocked():
    return not config.MASTER_ID or errands.blocked() or not db.write_gate_open()


def _prefs(state):
    settings = state.get("preparation", {})
    if settings.get("owner") == config.MASTER_ID:
        return settings
    return {"owner": config.MASTER_ID}


@policy._serialized
def _update(action, pending=None):
    if _blocked():
        return "Настройки подсказок доступны после выхода из приватного режима и включения журнала."
    state = policy.load_state()
    prefs = _prefs(state)
    if action == "reset":
        state.pop("preparation", None)
        policy.save_state(state)
        return "Сбросила настройки и оценки подсказок. Действует автоматический режим."
    if action == "useful":
        priority = prefs.setdefault("priority", {})
        priority[pending.category] = min(3, priority.get(pending.category, 0) + 1)
        if pending.category == "study":
            scores = prefs.setdefault("useful", {})
            score = min(2, scores.pop(pending.subject, 0) + 1)
            scores[pending.subject] = score
            prefs["useful"] = dict(list(scores.items())[-24:])
            reply = ("Ещё одна такая оценка, и буду предлагать презентации по этой теме перед парами."
                     if score == 1 else "Буду предлагать презентации перед занятиями по этой теме.")
        else:
            reply = "Если совпадут несколько поводов, отдам приоритет таким подсказкам."
    elif action == "less":
        prefs.setdefault("pause", {})[pending.category] = time.time() + 7 * 86400
        prefs.get("useful", {}).pop(pending.subject, None)
        prefs.get("priority", {}).pop(pending.category, None)
        reply = f"На неделю приостановила подсказки «{LABELS[pending.category]}»."
    elif action in {"off", "auto", "on"}:
        prefs.update(mode=action, study=True)
        reply = {"off": "Отключила личные подсказки. Обычные напоминания остаются.",
                 "auto": "Буду предлагать помощь, когда для неё есть конкретный повод.",
                 "on": "Буду предлагать поиск презентации и перед обычными занятиями."}[action]
    elif action == "no_slides":
        prefs["study"] = False
        reply = "Больше не буду предлагать презентации."
    elif action.isdigit() and 15 <= int(action) <= 180:
        prefs["minutes"] = int(action)
        reply = f"Если подсказки включены, предложу помощь в последние {int(action)} мин до события."
    elif action == "show":
        mode = {"on": "включая обычные занятия", "off": "отключены",
                "auto": "по контексту"}[prefs.get("mode", "auto")]
        slides = "" if prefs.get("study", True) else " Презентации отключены."
        details = []
        for category, label in LABELS.items():
            end = prefs.get("pause", {}).get(category, 0)
            if end > time.time():
                details.append(f"«{label}» на паузе до {datetime.fromtimestamp(end, MOSCOW):%d.%m %H:%M} МСК.")
            elif prefs.get("priority", {}).get(category):
                details.append(f"«{label}» в приоритете.")
        return "\n".join([f"Личные подсказки — {mode}, за {prefs.get('minutes', 75)} мин.{slides}",
                          *details, "Ищу документы только после нажатия кнопки.",
                          "Пропущенные сообщения оценкой не считаю.", HELP])
    else:
        return HELP
    state["preparation"] = prefs
    policy.save_state(state)
    return reply


def _command(text):
    if not isinstance(text, str) or len(text) > 100:
        return None
    normalized = re.sub("^сакура[ ,:]+", "", text.strip().casefold()).rstrip(".!")
    if m := re.fullmatch(r"/hints(?: (on|auto|off|reset|[0-9]{1,3}))?", normalized):
        return m[1] or "show"
    if m := re.fullmatch(r"предлагай презентации за ([0-9]{1,3}) минут[ыу]?", normalized):
        return m[1]
    return {"не предлагай презентации": "no_slides",
            "предлагай презентации перед занятиями": "on",
            "отключи личные подсказки": "off",
            "включи личные подсказки": "auto",
            "настройки подсказок": "show"}.get(normalized)


async def _configure(action):
    reply = await asyncio.to_thread(_update, action)
    if action != "show":
        _pending.clear()
    return reply


async def telegram(message, text, bot):
    action = _command(text)
    if not action or not errands.private(message, message.from_user):
        return False
    if not any(getattr(message, attr, None) for attr in (
        "forward_origin", "forward_date", "forward_from", "forward_from_chat", "via_bot"
    )):
        await message.answer(await _configure(action), parse_mode=None)
    return True


async def voice(socket, data, speak):
    action = _command(data.get("text"))
    if not action:
        return False
    device = data.get("device_id")
    origin = data.get("_errand_source", (device, socket))
    if (job_devices.trusted(device, socket) and isinstance(origin, tuple)
            and len(origin) == 2 and job_devices.trusted(*origin)):
        await speak(await _configure(action))
    else:
        await speak("Менять подсказки можно только с защищённого устройства владельца.")
    return True


def _buttons(token, search):
    from aiogram.types import InlineKeyboardButton, InlineKeyboardMarkup

    def button(label, action):
        return InlineKeyboardButton(text=label, callback_data=f"hint:{token}:{action}")

    return InlineKeyboardMarkup(inline_keyboard=[
        [button("Найти на ПК" if search else "Собрать сводку", "go")],
        [button("Полезно", "useful"), button("Реже", "less"), button("Отключить", "off")],
    ])


def _select(can_search, expected=None):
    if _blocked():
        return None
    state = policy.load_state()
    now = datetime.now(MOSCOW)
    if state.get("muted_by_owner") or state.get("gentle_until", 0) > now.timestamp():
        return None
    for offer in suggestions(now, _prefs(state), can_search):
        if expected and expected == (offer.event, offer.subject):
            return offer
        if not expected and offer.event not in state.get("receipts", {}) and offer.expires > now.timestamp() + 300:
            return offer
    return None


def _phrase(offer):
    from sakura_core.experience import background_styles
    brief = "кратко" in background_styles()
    return offer.text if brief else "Мастер, " + offer.text[0].lower() + offer.text[1:]


async def tick(bot):
    """Запускается после пустой проверки основных поводов, только в личный Telegram."""
    try:
        return await _offer(bot)
    except Exception as exc:  # noqa: BLE001 — сбой подсказки не прерывает основной цикл
        log.warning("Подсказка недоступна (%s)", type(exc).__name__)


@proactive.one_at_a_time
async def _offer(bot):
    global _retry_after
    if time.monotonic() < _retry_after or not await proactive.optional_allowed(TOPIC):
        return
    peers = job_devices.candidates("documents.search")
    offer = await asyncio.to_thread(_select, len(peers) == 1)
    if not offer:
        return
    text = await asyncio.to_thread(_phrase, offer)
    if not await proactive.optional_allowed(TOPIC) or _blocked():
        return
    if offer != await asyncio.to_thread(_select, len(peers) == 1) or _blocked():
        return
    if offer.search and (not job_devices.current(peers[0]) or len(job_devices.candidates("documents.search")) != 1):
        return
    owner = config.MASTER_ID
    token = secrets.token_hex(12)
    _retry_after = time.monotonic() + 1800
    message = await bot.send_message(owner, text, parse_mode=None, reply_markup=_buttons(token, offer.search))
    if not receipt(message) or config.MASTER_ID != owner:
        return
    _pending.clear()
    _pending[token] = Pending(owner, message.message_id, offer.event, offer.category, offer.subject,
                              peers[0].session if offer.search else "",
                              min(offer.expires, time.time() + 900))
    await asyncio.to_thread(policy.mark_sent, TOPIC, receipt=offer.event)
    return True


async def callback(call, bot):
    if not errands.private(call.message, call.from_user):
        await call.answer()
        return
    match = re.fullmatch(r"hint:([0-9a-f]{24}):(go|useful|less|off)", call.data)
    pending = _pending.get(match[1]) if match else None
    if (not pending or pending.message != call.message.message_id or pending.owner != config.MASTER_ID
            or pending.until <= time.time() or _blocked()):
        await call.answer("Подсказка уже недоступна.")
        return
    token, action = match.groups()
    if action == "useful" and pending.voted:
        await call.answer("Уже учла.")
        return
    if action == "useful":
        pending.voted = True
    else:
        _pending.pop(token)
    if action != "go":
        await call.answer(await asyncio.to_thread(_update, action, pending))
        return
    await call.answer()
    peers = job_devices.candidates("documents.search") if pending.session else []
    current = len(peers) == 1 and peers[0].session == pending.session
    offer = await asyncio.to_thread(_select, current, (pending.event, pending.subject))
    if (not offer or _blocked() or time.time() >= pending.until
            or (offer.search and (not current or not job_devices.current(peers[0])))):
        await bot.send_message(pending.owner, "Обстоятельства изменились. Ничего не запускала.")
        return
    req = Request("search", offer.search, peers[0].device) if offer.search else Request("daily")
    reply, rows = await errands.handle(req, key="hint:" + key(token))
    await bot.send_message(pending.owner, reply, parse_mode=None, reply_markup=keyboard(rows) if rows else None)
