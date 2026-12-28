"""Подсказки по времени суток. Действия запускает только владелец в личном чате."""

from __future__ import annotations

import asyncio
import logging
import re
import secrets
import time
from dataclasses import dataclass
from datetime import datetime

import config
from modules import proactive as policy
from sakura_core import day_brief, errands, job_devices, owner_memory, proactive
from sakura_core.autonomy import Outcome, Step
from sakura_core.chat_hooks import private_telegram_reply
from sakura_core.job_delivery import receipt
from sakura_core.job_requests import MOSCOW, Request
from sakura_core.owner_profile import PERIODS, period, safe, transact
from sakura_core.preparation import key

log = logging.getLogger("sakura.owner_habits")
PROMPTS = {
    "project": "Показать, на чём остановились в текущем проекте?",
    "health": "Проверить нагрузку на ПК?",
    "daily": "Собрать сводку дня с расписанием и открытыми задачами?",
    "docs": "Показать твои названия для поиска документов?",
    "app": "Открыть любимое приложение на телефоне?",
}
LEARNED = {
    "project": "ты возвращался к заметкам проекта. Показать, на чём остановились?",
    "health": "ты несколько раз просил проверить нагрузку на ПК. Проверить сейчас?",
    "daily": "ты несколько раз просил сводку дня. Собрать её сейчас?",
    "docs": "ты несколько раз искал документы. Показать сохранённые названия для поиска?",
    "app": "ты несколько раз просил открыть любимое приложение. Открыть его на телефоне?",
}


@dataclass(frozen=True)
class Choice:
    owner: int
    revision: str
    slot: str
    day: int
    kind: str
    session: str
    explicit: bool
    deadline: bool = False
    signal: str = ""
    stamp: str = ""
    job_id: int = 0


_pending = {}
_retry_after = 0.0


def _peer(kind, profile):
    feature = "pc.health" if kind == "health" else "phone.app"
    target = profile.pc if kind == "health" else profile.phone
    candidates = job_devices.candidates(feature, target)
    return candidates[0] if len(candidates) == 1 else None


def _choice(profile, now):
    for kind in profile.choices(now):
        if kind == "project" and not profile.active:
            continue
        if (kind == "app" and not safe(profile.app, 60)) or (kind == "docs" and not profile.docs):
            continue
        session = ""
        if kind in ("health", "app"):
            peer = _peer(kind, profile)
            if not peer:
                continue
            session = peer.session
        part = period(now)
        return Choice(config.MASTER_ID, profile.revision, part, now.date().toordinal(),
                      kind, session, profile.habits.get(part) == kind,
                      kind == "project" and profile.due_soon(now))
    return None


def _occupied(profile):
    from sakura_core.proto_devices import busy_for_hint
    if not profile.contextual or profile.paused:
        return False
    pcs = job_devices.candidates("pc.check", profile.pc)
    return len(pcs) == 1 and busy_for_hint(pcs[0].device)


async def _paused_plan(profile, today):
    """Предлагаем посмотреть план, не меняя его состояние и не копируя запрос."""
    owner = config.MASTER_ID
    queue = errands.queue()
    if not queue.path.is_file():
        return None
    try:
        jobs = await queue.list(owner, limit=30)
    except owner_memory._DB_ERRORS:
        return None
    paused = [j for j in jobs if j.status == "paused" and j.steps and j.steps[0].action == "goal.advance"
              and time.time() < j.steps[0].args.get("until", 0)
              and (j.note.startswith("Жду выбора файла") or j.note.startswith("Уточни запрос"))]
    if not paused:
        return None
    job = min(paused, key=lambda j: j.steps[0].args["until"])
    return Choice(owner, profile.revision, "day", today, "context", "", False, signal="pending",
                  stamp=key(job.id, job.index, job.note, job.steps), job_id=job.id)


async def _pick(profile, now):
    base = _choice(profile, now)
    today = now.date().toordinal()
    if (profile.paused or not profile.contextual or not period(now) or profile.habits.get(period(now))
            or profile.quiet.get("day:context", 0) > today):
        return base, None
    day = await asyncio.to_thread(day_brief.collect, now, profile)
    if day.signal in ("", "resume") and (pending := await _paused_plan(profile, today)):
        return pending, None
    if not day.signal:
        return base, None
    return Choice(config.MASTER_ID, profile.revision, "day", today, "context", "", False,
                  signal=day.signal, stamp=day.stamp), day


def _buttons(token, focus=None, *, materials=False):
    from aiogram.types import InlineKeyboardButton, InlineKeyboardMarkup
    rows = [[
        InlineKeyboardButton(text="Да", callback_data=f"mine:{token}:go"),
        InlineKeyboardButton(text="Отложить на неделю", callback_data=f"mine:{token}:later"),
    ]]
    if focus:
        rows.append([InlineKeyboardButton(text=f"Напомни в {focus:%H:%M} МСК", callback_data=f"mine:{token}:focus")])
    if materials:
        rows.append([InlineKeyboardButton(text="Найти материалы проекта на ПК", callback_data=f"mine:{token}:materials")])
    return InlineKeyboardMarkup(inline_keyboard=rows)


def _silent(state, owner, now):
    settings = state.get("preparation", {})
    return (state.get("muted_by_owner") or state.get("gentle_until", 0) > now.timestamp()
            or (settings.get("owner") == owner and settings.get("mode") == "off"))


async def suggest(bot):
    """Вызов после обычных поводов. Ошибку доставки не повторяем на следующем тике."""
    try:
        return await _offer(bot)
    except Exception as exc:  # noqa: BLE001 — сбой необязательной реплики не прерывает основной цикл
        log.warning("Предложение по привычке не доставлено (%s)", type(exc).__name__)


@proactive.one_at_a_time
async def _offer(bot):
    global _retry_after
    if time.monotonic() < _retry_after:
        return
    owner = config.MASTER_ID
    profile = await owner_memory.read()
    now = datetime.now(MOSCOW)
    if not profile or profile.paused or not period(now) or owner != config.MASTER_ID:
        return
    if not profile.contextual and not profile.choices(now):
        return
    if _occupied(profile) and not profile.habits.get(period(now)):
        return
    stamp = key("routine", owner, now.date().toordinal())
    state = await asyncio.to_thread(policy.load_state)
    if (stamp in state.get("receipts", {}) or _silent(state, owner, now)
            or not await proactive.optional_allowed("habit")):
        return
    choice, day = await _pick(profile, now)
    if not choice or choice.owner != owner:
        return
    if choice.signal == "pending":
        text = "План ждёт выбора файла или уточнения поиска. Показать оставшиеся шаги и время до остановки?"
    elif choice.signal:
        text = day_brief.PROMPTS[choice.signal]
    elif choice.deadline:
        text = "У текущего проекта близкий или недавно прошедший срок. Показать заметки и оставшиеся шаги?"
    elif choice.explicit:
        text = f"Мастер, как ты и просил, напоминаю {PERIODS[choice.slot]}. {PROMPTS[choice.kind]}"
    else:
        text = f"Мастер, я заметила, что {PERIODS[choice.slot]} {LEARNED[choice.kind]}"
    token = secrets.token_hex(12)
    refreshed = await owner_memory.read()
    if not refreshed or choice != (await _pick(refreshed, datetime.now(MOSCOW)))[0]:
        return
    if owner != config.MASTER_ID or owner_memory.blocked() or (not choice.explicit and _occupied(refreshed)):
        return
    _retry_after = time.monotonic() + 1800
    focus = day.focus if day and choice.signal != "overlap" else None
    if focus:
        text += " Могу напомнить в начале свободных 25 минут."
    peers = (job_devices.candidates("documents.search", profile.pc)
             if choice.kind == "project" or choice.signal in ("project", "resume") else [])
    peer = peers[0] if len(peers) == 1 else None
    message = await bot.send_message(choice.owner, text, parse_mode=None,
                                     reply_markup=_buttons(token, focus, materials=peer is not None))
    if not receipt(message) or choice.owner != config.MASTER_ID:
        return
    _pending.clear()
    _pending[token] = (choice, message.message_id, time.monotonic() + 900, now, focus,
                       peer.session if peer else "")
    await asyncio.to_thread(policy.mark_sent, "habit", receipt=stamp)
    return True


async def respond(call, bot):
    if not errands.private(call.message, call.from_user):
        await call.answer()
        return
    match = re.fullmatch(r"mine:([0-9a-f]{24}):(go|later|focus|materials)", call.data)
    entry = _pending.get(match[1]) if match else None
    if not entry or entry[1] != call.message.message_id or time.monotonic() >= entry[2]:
        await call.answer("Предложение устарело.")
        return
    token, action = match.groups()
    choice, _, expires, anchor, focus, session = _pending.pop(token)
    await call.answer()
    state = await asyncio.to_thread(policy.load_state)
    profile = await owner_memory.read()
    current, day = await _pick(profile, datetime.now(MOSCOW)) if profile else (None, None)
    if (not profile or time.monotonic() >= expires or config.MASTER_ID != choice.owner
            or _silent(state, choice.owner, datetime.now(MOSCOW))
            or choice != current or owner_memory.blocked()):
        if choice.owner == config.MASTER_ID:
            await bot.send_message(choice.owner, "Обстоятельства изменились. Ничего не запускала.")
        return
    if action == "materials":
        from sakura_core import goal_plan

        peers = job_devices.candidates("documents.search", profile.pc)
        if not session or len(peers) != 1 or peers[0].session != session:
            reply = "Подключение ПК изменилось. Для нового поиска используй /materials."
        else:
            try:
                steps = await goal_plan.build(Request("goal", "материалы проекта", peers[0].device))
                args = steps[0].args
                if (args["revision"] != choice.revision or owner_memory.blocked() or time.monotonic() >= expires
                        or config.MASTER_ID != choice.owner or not job_devices.current(peers[0])):
                    return
                args["session"] = session
                args["until"] = args["start"] + 600
                job = await errands.queue().submit(choice.owner, "Материалы проекта", steps, key="materials:" + token)
                reply = f"Поищу по теме проекта на выбранном ПК. Отменить — /job cancel {job.id}."
            except owner_memory._DB_ERRORS:
                reply = "Не удалось запланировать поиск материалов. Проверь /jobs."
    elif action == "focus":
        if not focus or not day or datetime.now(MOSCOW) >= focus:
            reply = "Это окно уже недоступно. Запроси /plan план дня."
        else:
            args = {"anchor": anchor.timestamp(), "at": focus.timestamp(), "stamp": choice.stamp,
                    "revision": choice.revision}
            try:
                job = await errands.queue().submit(choice.owner, "Время для подготовки",
                                                   [Step("goal.focus", args)], run_at=focus.timestamp(),
                                                   key="focus:" + token)
                reply = f"Напомню в {focus:%H:%M} МСК, если план сохранится. Отмена — /job cancel {job.id}."
            except owner_memory._DB_ERRORS:
                reply = "Не удалось поставить напоминание. Проверь /jobs."
    elif action == "later":
        def postpone(current):
            if current.revision != choice.revision or owner_memory.blocked():
                return False
            current.quiet[f"{choice.slot}:{choice.kind}"] = choice.day + 7
            return True

        try:
            stored = await asyncio.to_thread(transact, choice.owner, postpone)
            until = stored.quiet.get(f"{choice.slot}:{choice.kind}")
            reply = ("Отложила это предложение на неделю." if until == choice.day + 7
                     else "Настройки изменились. Пауза не сохранена.")
        except owner_memory._DB_ERRORS:
            reply = "Не удалось сохранить паузу."
    elif choice.signal == "pending":
        from sakura_core import goal_plan
        job = await errands.queue().get(choice.owner, choice.job_id)
        if (not job or job.status != "paused" or config.MASTER_ID != choice.owner or owner_memory.blocked()
                or key(job.id, job.index, job.note, job.steps) != choice.stamp):
            return
        minutes = int((job.steps[0].args["until"] - time.time()) / 60)
        reply = (f"План №{job.id} на паузе. Осталось около {minutes} мин.\n{goal_plan.progress(job)}\n"
                 f"Посмотри варианты в чате или открой /job show {job.id}. "
                 "Чтобы обновить поиск, нажми «Продолжить».") if minutes > 0 else "Время плана на исходе. Проверь /jobs."
    elif choice.signal:
        fresh = await owner_memory.read()
        if not fresh or fresh.revision != choice.revision or config.MASTER_ID != choice.owner:
            return
        reply = (owner_memory.checkpoint(profile) + "\n\n" + day.project
                 if choice.signal in ("project", "resume") else day.text)
    elif choice.kind == "project":
        reply = owner_memory.checkpoint(profile)
    elif choice.kind == "docs":
        reply = "Названия для поиска\n" + "\n".join(f"/mydoc {name}" for name in profile.docs)
    else:
        req = Request("daily")
        if choice.kind in ("health", "app"):
            peer = _peer(choice.kind, profile)
            req = (Request("pc.health", target=peer.device) if choice.kind == "health"
                   else Request("phone.app", profile.app, peer.device))
        reply, _ = await errands.handle(req, key="habit:" + token)
    with private_telegram_reply():
        await bot.send_message(choice.owner, reply, parse_mode=None)


async def remind(job, args, bot):
    """Без повторной отправки и без сохранения названий занятий и задач в очереди."""
    from sakura_core.job_search import _active

    skipped = Outcome.done({"skipped": True}, "Обстоятельства изменились, напоминание пропущено.")
    now = datetime.now(MOSCOW)
    anchor = datetime.fromtimestamp(args["anchor"], MOSCOW)
    if not 0 <= now.timestamp() - args["at"] < 180 or now.date() != anchor.date():
        return skipped
    profile = await owner_memory.read()
    if (not profile or profile.paused or not profile.contextual or profile.revision != args["revision"]
            or profile.quiet.get("day:context", 0) > now.date().toordinal()):
        return skipped
    day = await asyncio.to_thread(day_brief.collect, now, profile, anchor=anchor)
    state = await asyncio.to_thread(policy.load_state)
    fresh = await owner_memory.read()
    if (not day.focus or day.focus.timestamp() != args["at"] or day.stamp != args["stamp"]
            or not fresh or fresh != profile or _silent(state, config.MASTER_ID, now) or not await _active(job)):
        return skipped
    with private_telegram_reply():
        return await errands._send(bot, f"Время для подготовки по расписанию. {day.subject}\n"
                                   + day_brief._window(day.focus))
