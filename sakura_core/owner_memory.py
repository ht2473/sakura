"""Явные настройки владельца. Сохранённое описание всегда остаётся данными поиска."""

from __future__ import annotations

import asyncio
import logging
import re
import sqlite3
from copy import deepcopy
from dataclasses import replace
from datetime import date, datetime

import config
from memory import db
from sakura_core import errands
from sakura_core import job_devices as devices
from sakura_core.job_requests import MOSCOW, Request
from sakura_core.owner_profile import DEVICE, KINDS, PERIODS, safe, transact

log = logging.getLogger("sakura.owner_memory")
_DB_ERRORS = (sqlite3.Error, OSError, TypeError, ValueError, AttributeError, OverflowError)
_PC = {"search", "semantic", "mail", "sync", "watch_doc", "process", "pc.health", "pc.pair", "on_pc"}
_PHONE = {"phone.app", "phone.calendar", "phone.dial", "phone.photo", "phone.timer", "phone.alarm",
          "phone.event_place",
          "phone.search", "phone.share", "phone.note", "phone.ui", "phone.mail", "phone.route", "phone.event",
          "phone.volume", "phone.settings", "phone.media", "phone.file", "phone.navigate", "phone.sendfile"}
_COUNTS = {"daily": "daily", "pc.health": "health", "search": "docs", "phone.app": "app", "where": "project"}
_NAMES = {"pc": "ПК", "phone": "Телефон", "app": "Приложение"}
_PRIVATE = "Личная память приостановлена настройками приватности."
_OFFLINE = "Не удалось открыть личную память. Попробуй позже."
_SHORT = "Личные настройки и список названий доступны в моём личном чате по команде /mine."
_HELP = """Личная память
/mine show — посмотреть настройки
/mine pc @pc и /mine phone @phone — выбрать подключённые устройства
/mine app Telegram — приложение для /myapp
/mine doc курсовая = презентация по физике — поиск по команде /mydoc курсовая
/mine project диплом = солнечные панели — создать проект и выбрать его
/mine progress собраны данные и /mine next проверить расчёты — две отдельные команды
/mine where — на чём остановились. /materials [слова] — поиск по теме на ПК
/mine use диплом, /mine leave, /mine forget project диплом
/mine step собрать данные — добавить шаг. /mine done собрать данные — отметить выполненным
/mine due 2027-05-01 — срок и подсказки для выбранного проекта. /mine forget due — снять срок
/mine why — почему предлагаются действия в это время
/mine context on|off — подсказывать про пересечения занятий, сроки и проект
/mine habit morning daily — предлагать сводку утром
Время по Москве. morning 7–12, day 12–17, evening 17–22.
Действия daily, health, docs, app, project. В каждом окне одна явная привычка.
/mine learn — учитывать частоту успешных действий для предложений
/mine stop — остановить учёт и стереть счётчики
/mine forget doc курсовая, /mine forget habit morning, /mine forget pc|phone|app
/mine pause, /mine resume — приостановить или вернуть настройки
/mine clear — удалить личные настройки, названия и счётчики"""
_PHRASES = {
    "покажи мои личные настройки": "show", "мои личные настройки": "show",
    "приостанови личную память": "pause", "возобнови личную память": "resume",
    "учитывай частоту моих действий": "learn", "не учитывай частоту моих действий": "stop",
    "открой любимое приложение на телефоне": "myapp",
    "на чём остановились": "where", "на чем остановились": "where",
    "на чём мы остановились": "where", "на чем мы остановились": "where",
    "выйди из проекта": "leave", "найди материалы проекта": "materials",
}
_PREFIX = re.compile(
    r"^(?:добавь шаг проекта\b|заверши шаг проекта\b|срок проекта\b)|"
    r"^(?:/(?:mine|myapp|mydoc|materials)\b|(?:запомни|забудь) (?:проект|документ|основной пк|основной телефон|"
    r"прогресс|следующий шаг|"
    r"любимое приложение)\b|(?:вернись к проекту|найди материалы проекта|на ч[её]м (?:мы )?остановились)\b|"
    r"(?:найди|поищи) по метке\b)", re.IGNORECASE,
)


def _strip(text):
    return re.sub(r"^сакура[ ,:]+", "", text.strip(), flags=re.IGNORECASE)


def for_history(text):
    if isinstance(text, str) and _PREFIX.match(_strip(text)):
        return "Личная настройка Сакуры"
    return text


def parse(text):
    if not isinstance(text, str):
        return None
    clean = _strip(text)
    if len(clean) > 250 or not clean.isprintable():
        return "help" if _PREFIX.match(clean) else None
    clean = " ".join(clean.split())
    phrase = clean.casefold().rstrip(".!?")
    if phrase in _PHRASES:
        return _PHRASES[phrase]
    if match := re.fullmatch(r"(?:по )?(утрам|вечерам|днём|днем) предлагай "
                             r"(сводку дня|проверить нагрузку на пк|список документов|любимое приложение)", phrase):
        part = {"утрам": "morning", "вечерам": "evening"}.get(match[1], "day")
        kind = {"сводку дня": "daily", "проверить нагрузку на пк": "health",
                "список документов": "docs", "любимое приложение": "app"}[match[2]]
        return f"habit {part} {kind}"
    if not _PREFIX.match(clean):
        return None
    if m := re.fullmatch(r"/mine(?: (.+))?", clean, re.IGNORECASE):
        return m[1] or "help"
    if m := re.fullmatch(r"/(mydoc .+|myapp|materials(?: .+)?)", clean, re.IGNORECASE):
        return m[1]
    if not clean.startswith("/"):
        clean = clean.rstrip(".!")
    if m := re.fullmatch(r"(добавь шаг проекта|заверши шаг проекта|срок проекта) (.+)", clean, re.IGNORECASE):
        verb = {"добавь шаг проекта": "step", "заверши шаг проекта": "done", "срок проекта": "due"}
        return verb[m[1].casefold()] + " " + m[2]
    if m := re.fullmatch(r"запомни проект (.+?) по теме (.+)", clean, re.IGNORECASE):
        return f"project {m[1]} = {m[2]}"
    if m := re.fullmatch(r"(вернись к проекту|запомни прогресс|запомни следующий шаг|забудь проект|"
                         r"найди материалы проекта) (.+)", clean, re.IGNORECASE):
        verb = {"вернись к проекту": "use", "запомни прогресс": "progress", "запомни следующий шаг": "next",
                "забудь проект": "forget project", "найди материалы проекта": "materials"}[m[1].casefold()]
        return verb + " " + m[2]
    if m := re.fullmatch(r"запомни документ (.+?) как (.+)", clean, re.IGNORECASE):
        return f"doc {m[1]} = {m[2]}"
    if m := re.fullmatch(r"забудь документ (.+)", clean, re.IGNORECASE):
        return "forget doc " + m[1]
    if m := re.fullmatch(r"(?:найди|поищи) по метке (.+)", clean, re.IGNORECASE):
        return "mydoc " + m[1]
    if m := re.fullmatch(r"запомни (основной пк|основной телефон|любимое приложение) (.+)", clean, re.IGNORECASE):
        slot = {"основной пк": "pc", "основной телефон": "phone", "любимое приложение": "app"}
        return slot[m[1].casefold()] + " " + m[2]
    return "help"


def blocked():
    try:
        return not config.MASTER_ID or not db.write_gate_open() or errands.blocked()
    except _DB_ERRORS:
        return True


async def read():
    owner = config.MASTER_ID
    if blocked():
        return None
    try:
        profile = await asyncio.to_thread(transact, owner)
    except _DB_ERRORS as exc:
        log.warning("Личная память недоступна (%s)", type(exc).__name__)
        return None
    return profile if config.MASTER_ID == owner and not blocked() else None


async def resolve(req: Request) -> Request:
    """Заполнить только пустой адрес устройства. Получатели, аргументы и действие неизменны."""
    if req.target or req.action not in _PC | _PHONE:
        return req
    profile = await read()
    if not profile or profile.paused:
        return req
    target = profile.pc if req.action in _PC else profile.phone
    return replace(req, target=target) if isinstance(target, str) and DEVICE.fullmatch(target) else req


async def observe(req: Request):
    """Вызывать один раз после успешной проверки результата обычной команды."""
    kind = _COUNTS.get(req.action)
    if not kind or req.interval or req.after or blocked():
        return
    owner = config.MASTER_ID

    def count(profile):
        if kind == "app" and (not profile.app or profile.app.casefold() != req.arg.casefold()):
            return False
        if kind == "docs" and not profile.docs:
            return False
        if kind == "project" and not profile.active:
            return False
        return owner == config.MASTER_ID and not blocked() and profile.observe(kind, datetime.now(MOSCOW))

    try:
        await asyncio.to_thread(transact, owner, count)
    except _DB_ERRORS as exc:
        log.warning("Частоту не сохранила (%s)", type(exc).__name__)


def _show(profile):
    lines = ["Личная память " + ("на паузе." if profile.paused else "включена."),
             "Учёт частоты " + ("включён." if profile.learning else "отключён."),
             "Подсказки по плану дня " + ("включены." if profile.contextual else "отключены.")]
    lines.extend(f"{label} — {getattr(profile, slot)}" for slot, label in _NAMES.items() if getattr(profile, slot))
    online = {peer.device for action in devices.ACTIONS for peer in devices.candidates(action)
              if DEVICE.fullmatch(peer.device)}
    if online:
        lines.append("Сейчас подключены " + ", ".join("@" + name for name in sorted(online)[:8]))
    lines.extend(f"Предложение {PERIODS[part]} — {KINDS[kind]}" for part, kind in profile.habits.items())
    today = datetime.now(MOSCOW).date().toordinal()
    for slot, days in profile.days.items():
        part, kind = slot.split(":")
        count = sum(today - 14 <= d <= today for d in days)
        if count:
            lines.append(f"{KINDS[kind].capitalize()} {PERIODS[part]} — дней с запросами: {count}")
    for slot, until in profile.quiet.items():
        if until > today:
            if slot == "day:context":
                lines.append(f"План дня — дней до следующей подсказки: {until - today}")
                continue
            part, kind = slot.split(":")
            lines.append(f"{KINDS[kind].capitalize()} {PERIODS[part]} — дней до следующей подсказки: {until - today}")
    lines.extend(f"/mydoc {name} — {query}" for name, query in profile.docs.items())
    lines.extend(f"/mine use {name}" + (" (выбран)" if name == profile.active else "") for name in profile.projects)
    return "\n".join(lines)


def checkpoint(profile):
    if profile.paused:
        return _PRIVATE
    if not profile.active:
        return "Выбери проект через /mine use или создай через /mine project диплом = солнечные панели."
    item = profile.projects[profile.active]
    lines = [f"Проект «{profile.active}». Тема поиска — {item['topic']}."]
    if "progress" in item:
        lines.append("Остановились на этом — " + item["progress"] + ".")
    if "next" in item:
        lines.append("Следующий шаг — " + item["next"] + ".")
    for i, step in enumerate(profile.backlog.get(profile.active, []), 2):
        lines.append(f"{i}. {step}")
    if day := profile.due.get(profile.active):
        remaining = day - datetime.now(MOSCOW).date().toordinal()
        hint = "сегодня" if not remaining else (f"осталось дней — {remaining}" if remaining > 0
                                                else f"просрочено дней — {-remaining}")
        lines.append(f"Срок {date.fromordinal(day):%d.%m.%Y} ({hint}).")
    return "\n".join([*lines, "Найти материалы на ПК — /materials."])


def _why(profile):
    from sakura_core.owner_profile import period

    now = datetime.now(MOSCOW)
    if profile.paused:
        return _PRIVATE
    slot = period(now)
    choices = profile.choices(now)
    if not choices and not profile.contextual:
        return ("Сейчас подходящих предложений нет. Учитываю время, паузы и сегодняшние действия. "
                "Список настроек — /mine show.")
    lines = ["Сначала проверяю доступность устройства, режим тишины и дневной лимит."]
    if profile.contextual:
        lines.append("С 7 до 22 МСК сверяю занятия, сроки на сегодня и тему проекта. Когда срочных дел нет, "
                     "проверяю незакрытые задачи за последние сутки, планы на паузе и следующий шаг проекта. "
                     "Откладываю необязательные предложения при звонке, игре и воспроизведении на ПК. "
                     "Явная привычка важнее.")
    for kind in choices:
        if profile.habits.get(slot) == kind:
            reason = "явная настройка для этого времени"
        elif kind == "project" and profile.due_soon(now):
            reason = "срок выбранного проекта"
        else:
            today = now.date().toordinal()
            count = sum(today - 14 <= d < today for d in profile.days[f"{slot}:{kind}"])
            reason = f"дней с обращениями за две недели — {count}. Учитываю будни и выходные"
        lines.append(f"{KINDS[kind].capitalize()} — {reason}.")
    return "\n".join(lines)


def _step(profile, verb, value):
    name = profile.active
    if not name:
        return checkpoint(profile)
    if verb == "due":
        try:
            day = date.fromisoformat(value)
        except ValueError:
            return "Укажи дату в формате ГГГГ-ММ-ДД."
        if value != day.isoformat() or day < datetime.now(MOSCOW).date():
            return "Нужна сегодняшняя или будущая дата в формате ГГГГ-ММ-ДД."
        profile.due[name] = day.toordinal()
        return "Запомнила срок. Могу предложить вернуться к проекту за два дня до него. Снять — /mine forget due."
    if not safe(value, 100):
        return "Нужна короткая подпись шага без команд и личных данных."
    item = profile.projects[name]
    current = item.get("next", "")
    rest = profile.backlog.get(name, [])
    if verb == "done":
        if current.casefold() != value.casefold():
            return "Можно завершить только текущий шаг по его точной подписи. Проверь /mine where."
        item["progress"] = item.pop("next")
        if rest:
            item["next"] = rest.pop(0)
        if not rest:
            profile.backlog.pop(name, None)
        return "Шаг отмечен. Осталось шагов — " + str(len(rest) + int("next" in item)) + "."
    if any(v.casefold() == value.casefold() for v in rest):
        return "Такой шаг уже в списке."
    if verb == "next" or not current:
        item["next"] = value
    elif current.casefold() == value.casefold():
        return "Такой шаг уже выбран."
    elif len(rest) >= 6:
        return "В списке уже семь шагов."
    else:
        profile.backlog.setdefault(name, []).append(value)
    return "Обновила шаги проекта. Проверить — /mine where."


def _change(profile, command):
    lower = command.casefold()
    verb, _, value = command.partition(" ")
    verb = verb.casefold()
    if lower == "context off":
        profile.contextual = False
        profile.quiet.pop("day:context", None)
        return "Выключила подсказки по плану дня."
    if lower in ("pause", "resume"):
        profile.paused = lower == "pause"
        return "Приостановила личную память." if profile.paused else "Возобновила личную память."
    if lower == "stop":
        profile.learning = False
        profile.days.clear()
        return "Остановила учёт частоты и удалила счётчики."
    if profile.paused and verb != "forget":
        return "Личная память на паузе. Для продолжения — /mine resume."
    if lower == "context on":
        profile.contextual = True
        return "Включила подсказки по плану дня. Выключить — /mine context off."
    if verb == "project":
        name, _, topic = value.partition("=")
        name, topic = name.strip().casefold(), topic.strip()
        if not safe(name, 30) or not safe(topic, 100):
            return "Нужны короткое название и тема проекта без путей, номеров, команд и секретов."
        if name not in profile.projects and len(profile.projects) >= 8:
            return "Сохранено 8 проектов. Удали ненужный через /mine forget project."
        profile.projects.setdefault(name, {})["topic"] = topic
        profile.active = name
        return "Выбрала проект и запомнила тему. Проверить — /mine where."
    if verb == "use":
        if value.casefold() not in profile.projects:
            return "Нет такого проекта. Проверь /mine show."
        profile.active = value.casefold()
        return "Переключилась на проект. Посмотреть заметки — /mine where."
    if lower == "leave":
        profile.active = ""
        return "Вышла из проекта, заметки сохранены."
    if verb in ("step", "next", "done", "due"):
        return _step(profile, verb, value)
    if verb == "progress":
        if not profile.active:
            return checkpoint(profile)
        if not safe(value, 100):
            return "Нужна короткая заметка без путей, номеров, команд и секретов."
        profile.projects[profile.active][verb] = value
        return "Обновила заметку проекта. Проверить — /mine where."
    if lower == "learn":
        profile.learning = True
        return ("Буду учитывать дни и время суток для сводки, нагрузки ПК, поиска и любимого "
                "приложения, просмотра проекта. Текст в счётчики не входит. Остановить — /mine stop.")
    if verb == "doc":
        name, _, query = value.partition("=")
        name, query = name.strip().casefold(), query.strip()
        if not safe(name, 30) or not safe(query, 100):
            return "Нужны короткое название и описание без путей, номеров, команд и секретов."
        if len(profile.docs) >= 12 and name not in profile.docs:
            return "Сохранено 12 названий. Удали ненужное через /mine forget doc."
        profile.docs[name] = query
        return "Запомнила описание. Поиск запущу по просьбе, выбор файла останется за тобой."
    if verb == "app" and safe(value, 60):
        profile.app = value
        return "Запомнила любимое приложение. Команда для открытия — /myapp."
    if verb in ("pc", "phone"):
        setattr(profile, verb, value.removeprefix("@"))
        return f"Запомнила основное устройство ({_NAMES[verb]}). Явный выбор через @ важнее."
    if verb == "habit":
        part, _, kind = value.casefold().partition(" ")
        if part in PERIODS and kind in KINDS:
            profile.habits[part] = kind
            profile.quiet.pop(f"{part}:{kind}", None)
            return f"Запомнила предложение {PERIODS[part]} — {KINDS[kind]}. Дождусь согласия."
    if verb == "forget":
        slot, _, name = value.casefold().partition(" ")
        if value.casefold() in _NAMES:
            setattr(profile, value.casefold(), "")
        elif slot == "doc" and name in profile.docs:
            del profile.docs[name]
        elif slot == "project" and name in profile.projects:
            del profile.projects[name]
            profile.backlog.pop(name, None)
            profile.due.pop(name, None)
            if name == profile.active:
                profile.active = ""
        elif value.casefold() == "due" and profile.active:
            profile.due.pop(profile.active, None)
        elif value.casefold() == "steps" and profile.active:
            profile.backlog.pop(profile.active, None)
            profile.projects[profile.active].pop("next", None)
        elif value.casefold() in ("progress", "next") and profile.active:
            profile.projects[profile.active].pop(value.casefold(), None)
            if value.casefold() == "next" and profile.backlog.get(profile.active):
                profile.projects[profile.active]["next"] = profile.backlog[profile.active].pop(0)
        elif slot == "habit" and name in profile.habits:
            del profile.habits[name]
        else:
            return "Не нашла такой записи. Список доступен в /mine show."
        return "Удалила настройку."
    return _HELP


def _connected(command):
    verb, _, arg = command.partition(" ")
    if verb.casefold() not in ("pc", "phone"):
        return True
    target = arg.removeprefix("@")
    if not DEVICE.fullmatch(target):
        return False
    # Роль определяется по возможностям зарегистрированного клиента, не по имени.
    prefix = ("phone.",) if verb.casefold() == "phone" else ("pc.", "documents.", "process.")
    return any(devices.candidates(feature, target) for feature in devices.ACTIONS if feature.startswith(prefix))


async def _shortcut(profile, command, key, trusted):
    if profile.paused or blocked() or not trusted():
        return _PRIVATE
    if command.casefold() == "myapp":
        if not safe(profile.app, 60):
            return "Сначала укажи приложение через /mine app."
        req = Request("phone.app", profile.app, profile.phone)
        feature = "phone.app"
    elif command.partition(" ")[0].casefold() == "materials":
        if not profile.active:
            return checkpoint(profile)
        extra = command.partition(" ")[2]
        if extra and not safe(extra, 80):
            return "Для уточнения нужны слова без команд, номеров и путей."
        query = (profile.projects[profile.active]["topic"] + " " + extra).strip()
        req = Request("search", query, profile.pc)
        feature = "documents.search"
    else:
        query = profile.docs.get(command.partition(" ")[2].casefold())
        if not safe(query, 100):
            return "Не нашла такого названия. Проверь /mine show."
        req = Request("search", query, profile.pc)
        feature = "documents.search"
    peers = devices.candidates(feature, req.target)
    if len(peers) != 1:
        return "Нужно одно подключённое устройство с этой функцией. Проверь /mine show."
    # Даже без избранного ПК поиск ограничен одним проверенным устройством.
    reply, _ = await errands.handle(replace(req, target=peers[0].device), key=key)
    return reply


async def _handle(command, *, key, trusted, private_chat):
    owner = config.MASTER_ID
    if not trusted() or not owner:
        return _PRIVATE
    lower = command.casefold()
    if lower == "help":
        return _HELP if private_chat else _SHORT
    if lower == "clear" and not private_chat:
        return "Очистка доступна в личном чате по команде /mine clear."
    if lower == "context on" and not private_chat:
        return "Включить подсказки можно в личном чате — /mine context on."
    if blocked() and lower not in ("pause", "clear", "stop", "context off"):
        return _PRIVATE
    try:
        if lower == "clear":
            await asyncio.to_thread(transact, owner, clear=True)
            return "Удалила личные настройки, проекты, названия документов, привычки и счётчики."
        if lower in ("show", "why", "myapp", "where", "materials") or lower.startswith(("mydoc ", "materials ")):
            profile = await read()
            if profile is None or not trusted() or config.MASTER_ID != owner:
                return _OFFLINE
            if lower == "show":
                return _show(profile) if private_chat else _SHORT
            if lower == "why":
                return _why(profile) if private_chat else _SHORT
            if lower == "where":
                if not private_chat:
                    return "Заметки проекта доступны в личном чате по команде /mine where."
                return checkpoint(profile)
            return await _shortcut(profile, command, key, trusted)
        if not _connected(command):
            return "Не вижу такого устройства с защищённым подключением владельца."
        reply = _PRIVATE

        def edit(profile):
            nonlocal reply
            if owner != config.MASTER_ID or not trusted() or not _connected(command):
                return False
            previous = deepcopy(profile)
            reply = _change(profile, command)
            # Опечатка и повторная доставка команды не должны отменять уже принятый план.
            return profile != previous

        await asyncio.to_thread(transact, owner, edit, create=True)
        return _SHORT if reply == _HELP and not private_chat else reply
    except _DB_ERRORS as exc:
        log.warning("Ошибка личной памяти (%s)", type(exc).__name__)
        return _OFFLINE


async def telegram(message, text, bot):
    from sakura_core.chat_hooks import private_telegram_reply

    command = parse(text)

    def trusted():
        return errands.private(message, message.from_user)

    if not command or not trusted():
        return False
    if not any(getattr(message, attr, None) for attr in (
        "forward_origin", "forward_date", "forward_from", "forward_from_chat", "via_bot"
    )):
        reply = await _handle(command, key=f"tg:{message.chat.id}:{message.message_id}",
                              trusted=trusted, private_chat=True)
        with private_telegram_reply():
            await message.answer(reply, parse_mode=None)
        if command.casefold() == "where" and trusted():
            await observe(Request("where"))
    return True


async def voice(socket, data, speak):
    command = parse(data.get("text"))
    if not command:
        return False
    device = data.get("device_id")
    origin = data.get("_errand_source", (device, socket))

    def trusted():
        return (devices.trusted(device, socket) and isinstance(origin, tuple) and len(origin) == 2
                and devices.trusted(*origin))

    if not trusted():
        await speak("Для личной памяти нужно защищённое устройство владельца.")
        return True
    mid = data.get("_chat_msg_id")
    reply = await _handle(command, key=f"chat:{origin[0]}:{mid}" if mid else None,
                          trusted=trusted, private_chat=False)
    await speak(reply)
    return True


async def callback(call, bot):
    from sakura_core.owner_habits import respond
    await respond(call, bot)
