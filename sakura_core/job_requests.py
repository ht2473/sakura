"""Локальный разбор явных поручений. Произвольный текст не становится командой агента."""
from __future__ import annotations

import re
from dataclasses import dataclass
from datetime import date, datetime, timedelta
from zoneinfo import ZoneInfo

MOSCOW = ZoneInfo("Europe/Moscow")
TIME = r"([01]?\d|2[0-3]):([0-5]\d)"
PROCESS = r"([a-zA-Z0-9][a-zA-Z0-9._-]{0,80}\.exe)"
DEVICE = r"([a-zA-Z0-9_.-]{1,64})"
SEND_TO_OWNER = re.compile(r"[, ]+(?:и )?(?:отправь|пришли|скинь)(?: её| ее| его)? мне"
                           r" в (?:телегу|телеграм|telegram)[.!]*$", re.IGNORECASE)


@dataclass(frozen=True)
class Request:
    action: str
    arg: str = ""
    target: str = ""
    interval: int = 0
    run_at: float | None = None
    after: str = ""


PHONE_COMMAND = re.compile(r"^(?:сакура[ ,:]+)?(?:/(?:sms|dial|navigate|alarm|photo|phone_\w+)\b"
                           r"|(?:подготовь|напиши) (?:смс|sms)\b)", re.IGNORECASE)
MEDIA = {"включи музыку": "play", "продолжи воспроизведение": "play", "поставь музыку на паузу": "pause",
         "следующий трек": "next", "предыдущий трек": "previous"}
SETTINGS = {"вайфай": "wifi", "wi-fi": "wifi", "wifi": "wifi", "блютуз": "bluetooth",
            "bluetooth": "bluetooth", "батареи": "battery", "звука": "sound", "уведомлений": "notifications",
            "хранилища": "storage", "приложений": "apps", "экрана": "display", "геолокации": "location"}
SEMANTIC = re.compile(r"^(?:/semantic\b|(?:найди|поищи) (?:мне )?(?:на пк )?по смыслу\b)", re.IGNORECASE)
SOURCES = {"во вложениях": "mail", "в почте": "mail", "в облаке": "sync", "mail": "mail", "sync": "sync"}
SOURCE = re.compile(r"^(?:/find_in\b|(?:найди|поищи) (?:мне )?(?=во вложениях\b|в почте\b|в облаке\b))", re.IGNORECASE)
GOAL = re.compile(r"^(?:/plan\b|составь и выполни план\b|подготовь меня к\b)", re.IGNORECASE)
_CHAIN = re.compile(r"^(?:найди (?:файл|документ|таблицу|презентацию) |дождись (?:(?:нового |обновления )?(?:файла|документа)) )"
                    r".+?[,; ]+(?:(?:и|а) )?(?:затем|потом|после этого) ", re.IGNORECASE)
CROSS = re.compile(r"^(/find_everywhere|найди везде|поищи везде|/refine_everywhere|уточни поиск везде|"
                   r"/everywhere_status|статус поиска везде)\b", re.IGNORECASE)
PHONE_TEXT = re.compile(r"^(?:/phone_(?:search|share|note)\b|создай заметку на телефоне\b|"
                        r"(?:найди|подготовь) в приложении .+? на телефоне\b)", re.IGNORECASE)
PHONE_UI = re.compile(r"^(?:/phone_ui\b|на телефоне в (?:youtube|ют[ую]бе?|википедии|wikipedia)\b)", re.IGNORECASE)
PHONE_ROUTE = re.compile(r"^(?:/phone_route\b|(?:построй|покажи|проложи) маршрут на телефоне\b)", re.IGNORECASE)
PHONE_EVENT = re.compile(r"^(?:/phone_event\b|(?:создай|добавь) событие на телефоне\b)", re.IGNORECASE)
PHONE_SENDFILE = re.compile(r"^(?:/phone_sendfile\b|найди на телефоне файл .+? и подготовь в\b)", re.IGNORECASE)
_SHARE_APPS = {"telegram": "Telegram", "телеграм": "Telegram", "телеграме": "Telegram",
               "whatsapp": "WhatsApp", "ватсап": "WhatsApp", "ватсапе": "WhatsApp",
               "gmail": "Gmail", "outlook": "Outlook", "*": "*"}
_TRAVEL = {"пешком": "walking", "на машине": "driving", "на велосипеде": "bicycling",
           "на транспорте": "transit", "на общественном транспорте": "transit"}
_APPS = {"ютубе": "YouTube", "ютюбе": "YouTube", "youtube": "YouTube",
         "википедии": "Wikipedia", "wikipedia": "Wikipedia", "браузере": "Браузер",
         "гугл картах": "Google Maps", "google maps": "Google Maps", "яндекс картах": "Яндекс Карты",
         "google play": "Google Play", "гугл плей": "Google Play", "хроме": "Chrome",
         "chrome": "Chrome", "firefox": "Firefox", "edge": "Edge", "яндекс браузере": "Яндекс Браузер"}
_APP_SEARCH = re.compile(r"^(?:найди|поищи) на телефоне в (" + "|".join(_APPS) + r")\b", re.IGNORECASE)
_TABS = {"YouTube": {"главная", "home", "shorts", "шортс"},
         "Wikipedia": {"лента", "explore", "главная", "обзор", "поиск", "search"}}
_SENSITIVE = re.compile(r"парол|секрет|одноразов|подтверждени|password|passcode|secret|token|otp|\b(pin|код|пин)\b", re.IGNORECASE)
PROGRAMS = {"ворд": "winword", "word": "winword", "эксель": "excel", "блокнот": "notepad",
            "хром": "chrome", "телеграм": "telegram", "телеграмм": "telegram",
            "яндекс браузер": "browser", "powerpoint": "powerpnt"}


def _sendfile(s):
    target = ""
    if m := re.fullmatch(r"/phone_sendfile(?: @" + DEVICE + r")? ([^|]+)\|([^|]+)", s, re.IGNORECASE):
        target, app, query = m[1] or "", m[2], m[3]
    elif m := re.fullmatch(r"найди на телефоне файл (.+?) и подготовь в (.+)", s, re.IGNORECASE):
        query, app = m[1], m[2].rstrip(".!")
    else:
        return Request("jobs_help")
    app = _SHARE_APPS.get(app.strip().casefold())
    query = query.strip()
    if (not app or len(query.encode("utf-16-le")) > 360 or not any(c.isalnum() for c in query)
            or _SENSITIVE.search(query) or any(c in query for c in "/\\|@")):
        return Request("jobs_help")
    return Request("phone.sendfile", app + "\n" + query, target)


def _event(s):
    day_time = r"((?:19|20)[0-9]{2}-[0-9]{2}-[0-9]{2}) (?:в )?([01][0-9]:[0-5][0-9]|2[0-3]:[0-5][0-9]) "
    target = ""
    place = ""
    if m := re.fullmatch(r"/phone_event(?: @" + DEVICE + r")? " + day_time
                         + r"([1-9][0-9]{0,3}) *\| *(.+)", s, re.IGNORECASE):
        target = m[1] or ""
        day, clock, duration, title = m.groups()[1:]
        title, sep, place = title.partition("|")
    elif m := re.fullmatch(r"(?:создай|добавь) событие на телефоне " + day_time
                           + r"на ([1-9][0-9]{0,3}) минут[уы]?[,:]? (.+)", s, re.IGNORECASE):
        day, clock, duration, title = m.groups()
        parts = re.split(r"(, место )", title, maxsplit=1, flags=re.IGNORECASE)
        title, sep, place = parts if len(parts) == 3 else (title, "", "")
    else:
        return Request("jobs_help")
    try:
        date.fromisoformat(day)
    except ValueError:
        return Request("jobs_help")
    title = title.strip()
    if (int(duration) > 1440 or not title or len(title.encode("utf-16-le")) > 200
            or "|" in title or _SENSITIVE.search(title)):
        return Request("jobs_help")
    data = f"{day}\n{clock}\n{duration}\n{title}"
    if sep:
        place = place.strip()
        if not _point(place):
            return Request("jobs_help")
        return Request("phone.event_place", data + "\n" + place, target)
    return Request("phone.event", data, target)


def _point(point):
    return (len(point.encode("utf-16-le")) <= 320 and any(c.isalnum() for c in point)
            and not any(c in point for c in "*|@") and "://" not in point and not _SENSITIVE.search(point))


def _route(s):
    target = ""
    if m := re.fullmatch(r"/phone_route(?: @" + DEVICE + r")? (.+)", s, re.IGNORECASE):
        target = m[1] or ""
        fields = [v.strip() for v in m[2].split("|")]
        if len(fields) != 3:
            return Request("jobs_help")
        mode, start, end = fields
        mode = _TRAVEL.get(mode.casefold(), mode.casefold())
    elif m := re.fullmatch(r"(?:построй|покажи|проложи) маршрут на телефоне (.+?)(?: от (.+?))? до (.+)", s,
                           re.IGNORECASE):
        mode, start, end = _TRAVEL.get(m[1].casefold()), m[2] or "*", m[3].rstrip(".!")
    else:
        return Request("jobs_help")
    if mode not in _TRAVEL.values():
        return Request("jobs_help")
    for point in (end,) if start == "*" else (start, end):
        if not _point(point):
            return Request("jobs_help")
    return Request("phone.route", f"{mode}\n{start}\n{end}", target)


def _phone_ui(s):
    target = ""
    if m := re.fullmatch(r"/phone_ui(?: @" + DEVICE + r")? (.+)", s, re.IGNORECASE):
        target = m[1] or ""
        fields = [v.strip() for v in m[2].split("|")]
        if len(fields) not in (2, 3):
            return Request("jobs_help")
        app, action, *extra = fields
        action = action.casefold()
    elif m := re.fullmatch(r"на телефоне в (\w+) (найди|выбери вкладку|прокрути) (.+)", s, re.IGNORECASE):
        app = m[1]
        if m[2].casefold() == "прокрути":
            action = {"вниз": "down", "вверх": "up"}.get(m[3].rstrip(".!").casefold())
            extra = []
        else:
            action = "search" if m[2].casefold() == "найди" else "tab"
            extra = [m[3].strip()]
    else:
        return Request("jobs_help")
    canonical = {"ютуб": "YouTube", "ютубе": "YouTube", "youtube": "YouTube", "ютюб": "YouTube", "ютюбе": "YouTube",
                 "википедия": "Wikipedia", "википедии": "Wikipedia", "wikipedia": "Wikipedia"}.get(app.casefold())
    if not canonical or action not in ("search", "tab", "up", "down"):
        return Request("jobs_help")
    limit = {"search": 100, "tab": 32}.get(action)
    if limit:
        if not extra or not extra[0] or len(extra[0].encode("utf-16-le")) > 2 * limit:
            return Request("jobs_help")
        value = extra[0]
        if action == "tab" and value.casefold() not in _TABS[canonical]:
            return Request("jobs_help")
        if action == "search" and (not any(c.isalpha() for c in value) or _SENSITIVE.search(value)
                                   or sum(c.isdigit() for c in value) > 3
                                   or any(not c.isalpha() and c not in "0123456789 ,?!'’()-" for c in value)):
            return Request("jobs_help")
    elif extra:
        return Request("jobs_help")
    return Request("phone.ui", "\n".join([canonical, action, *extra]), target)


def _mail(s):
    match = re.fullmatch(r"/phone_mail(?: @" + DEVICE + r")? (.+)", s, re.IGNORECASE)
    if not match or not s.isprintable():
        return Request("jobs_help")
    fields = [v.strip() for v in match[2].split("|", 2)]
    if len(fields) != 3 or not all(fields):
        return Request("jobs_help")
    address, subject, body = fields
    if address != "*":
        local, _, domain = address.partition("@")
        if (len(address) > 120 or len(local) > 64
                or not re.fullmatch(r"[a-zA-Z0-9_+-]+(?:\.[a-zA-Z0-9_+-]+)*", local)
                or not re.fullmatch(r"(?:[a-zA-Z0-9](?:[a-zA-Z0-9-]{0,61}[a-zA-Z0-9])?\.)+[a-zA-Z]{2,63}", domain)):
            return Request("jobs_help")
    if len(subject.encode("utf-16-le")) > 200 or len(body.encode("utf-16-le")) > 1000:
        return Request("jobs_help")
    return Request("phone.mail", "\n".join(fields), match[1] or "")


def _phone_text(s):
    target = ""
    if m := re.fullmatch(r"/phone_(search|share|note)(?: @" + DEVICE + r")? (.+)", s, re.IGNORECASE):
        action, target, arg = m[1].casefold(), m[2] or "", m[3].strip()
        if arg.startswith("@"):
            return Request("jobs_help")
        if action != "note":
            app, sep, body = arg.partition("|")
            app, arg = (app.strip(), body.strip()) if sep else ("*", arg)
    elif m := re.fullmatch(r"создай заметку на телефоне[,:]? (.+)", s, re.IGNORECASE):
        action, arg = "note", m[1].strip()
    elif m := re.fullmatch(r"(найди|подготовь) в приложении (.+?) на телефоне[,:]? (.+)", s, re.IGNORECASE):
        action = "search" if m[1].casefold() == "найди" else "share"
        app, arg = m[2].strip(), m[3].strip()
    else:
        return Request("jobs_help")
    if not arg or not arg.isprintable() or len(arg.encode("utf-16-le")) > (360 if action == "search" else 1000):
        return Request("jobs_help")
    if action == "search" and _SENSITIVE.search(arg):
        return Request("jobs_help")
    if action != "note":
        if (not app.isprintable() or len(app.encode("utf-16-le")) > 160
                or app != "*" and not any(ch.isalnum() for ch in app)):
            return Request("jobs_help")
        arg = app + "\n" + arg
    return Request("phone." + action, arg, target)


def _phone(action, arg, target="", now=None):
    value = arg.casefold()
    if action == "app" and len(arg) <= 80 and re.search(r"[^\W_]", arg):
        return Request("phone.app", arg, target)
    if action == "file" and len(arg) <= 180 and (not arg or arg == "*" or re.search(r"[^\W_]", arg)):
        return Request("phone.file", arg or "*", target)
    if action == "volume" and re.fullmatch(r"[0-9]{1,3}%?", value) and int(value.rstrip("%")) <= 100:
        return Request("phone.volume", str(int(value.rstrip("%"))), target)
    if action == "timer" and re.fullmatch("[0-9]{1,5}", value) and 1 <= int(value) <= 86400:
        return Request("phone.timer", str(int(value)), target)
    if action == "media" and value in MEDIA.values():
        return Request("phone.media", value, target)
    if action == "settings" and value in SETTINGS.values():
        return Request("phone.settings", value, target)
    if action == "calendar":
        days = {"сегодня": 0, "завтра": 1, "послезавтра": 2}
        if value in days:
            day = (now or datetime.now(MOSCOW)).date() + timedelta(days=days[value])
            return Request("phone.calendar", day.isoformat(), target)
        if re.fullmatch(r"(?:19|20)[0-9]{2}-[0-9]{2}-[0-9]{2}", value):
            try:
                return Request("phone.calendar", date.fromisoformat(value).isoformat(), target)
            except ValueError:
                pass
    return Request("jobs_help")


def _phone_request(s, now):
    if m := re.fullmatch(r"/phone_([a-z]+)(?: @" + DEVICE + r")?(?: (.+))?", s, re.IGNORECASE):
        if m[3] and m[3].startswith("@"):
            return Request("jobs_help")
        return _phone(m[1].casefold(), m[3] or "", m[2] or "", now)
    if "на телефоне" not in s.casefold() or "?" in s:
        return None
    if m := re.fullmatch(r"(?:выбери|найди|покажи) (?:мне )?файл на телефоне(?: (.+))?", s, re.IGNORECASE):
        return _phone("file", m[1] or "")
    if m := re.fullmatch(r"(?:открой|покажи) календарь на телефоне(?: на (.+))?", s, re.IGNORECASE):
        return _phone("calendar", m[1] or "сегодня", now=now)
    if m := re.fullmatch(r"открой настройки (.+) на телефоне", s, re.IGNORECASE):
        return _phone("settings", SETTINGS.get(m[1].casefold(), ""))
    if m := re.fullmatch(r"(?:открой|запусти) (?:приложение )?(.+) на телефоне", s, re.IGNORECASE):
        return _phone("app", m[1])
    if m := re.fullmatch(r"(?:поставь|установи) громкость на телефоне (?:на )?([0-9]{1,3})"
                         r"(?:%| процент(?:а|ов)?)?", s, re.IGNORECASE):
        return _phone("volume", m[1])
    if m := re.fullmatch(r"(?:поставь|установи|запусти) таймер на телефоне на ([0-9]{1,5}) "
                         r"(секунд[уы]?|минут[уы]?|час(?:а|ов)?)", s, re.IGNORECASE):
        factor = {"с": 1, "м": 60, "ч": 3600}[m[2][0].casefold()]
        return _phone("timer", str(int(m[1]) * factor))
    if s.casefold().endswith(" на телефоне") and (verb := s.casefold().removesuffix(" на телефоне")) in MEDIA:
        return _phone("media", MEDIA[verb])
    return None


def for_history(text):
    """Запись и рассылка истории обходятся без телефонных команд и описаний искомых файлов."""
    from sakura_core import owner_memory
    masked = owner_memory.for_history(text)
    if masked != text:
        return masked
    clean = re.sub(r"^сакура[ ,:]+", "", text.strip(), flags=re.IGNORECASE)
    if clean.casefold().startswith(("/devices_check", "/selfcheck", "проверь работу сакуры", "запусти самодиагностику")):
        return "Проверка устройств"
    if GOAL.match(clean) or _CHAIN.match(clean[:640]) or clean.casefold().startswith("/plan_edit"):
        return "План поручения"
    if CROSS.match(clean):
        return "Поиск на устройствах"
    if (PHONE_COMMAND.match(text.strip()) or PHONE_TEXT.match(clean) or PHONE_UI.match(clean)
            or PHONE_ROUTE.match(clean) or PHONE_EVENT.match(clean) or PHONE_SENDFILE.match(clean)
            or _APP_SEARCH.match(clean)):
        return "Запрос к телефону"
    if SEMANTIC.match(clean) or SOURCE.match(clean):
        return "Поиск файла на ПК"
    if re.match(r"^(?:сакура[ ,:]+)?/(?:find_doc|watch_doc|send_doc|prepare_doc|refine|wait_send)\b",
                text.strip(), re.IGNORECASE):
        return "Поиск файла на ПК"
    req = parse(text)
    if req and req.action.startswith("phone."):
        return "Запрос к телефону"
    if req and req.action in ("search", "watch_doc", "send_doc", "prepare_doc", "refine"):
        return "Поиск файла на ПК"
    return text


def parse(text: str, now=None):
    if not isinstance(text, str) or not text:
        return None
    s = re.sub(r"^сакура[ ,:]+", "", text.strip(), flags=re.IGNORECASE)
    if s.casefold().rstrip(".!") in ("/selfcheck", "проверь работу сакуры", "запусти самодиагностику"):
        return Request("selfcheck")
    if s.casefold().startswith("/selfcheck"):
        if pair := re.fullmatch(r"/selfcheck @" + DEVICE + " @" + DEVICE, s, re.IGNORECASE):
            return Request("selfcheck", pair[2], pair[1])
        return Request("jobs_help")
    if s.casefold() in ("/devices_check", "проверь готовность устройств", "проверь готовность устройств."):
        return Request("devices_check")
    if s.casefold().startswith("/devices_check "):
        if pair := re.fullmatch(r"/devices_check @" + DEVICE + " @" + DEVICE, s, re.IGNORECASE):
            return Request("devices_check", pair[2], pair[1])
        return Request("jobs_help")
    if s.casefold().startswith("/plan_edit"):
        if s.isprintable() and (edit := re.fullmatch(r"/plan_edit ([1-9]\d{0,11} (?:[1-9]|1[0-6]) .{1,180})", s, re.IGNORECASE)):
            return Request("goal_edit", edit[1])
        return Request("jobs_help")
    if _CHAIN.match(s[:640]):
        return Request("goal", s) if len(text) <= 640 and s.isprintable() else Request("jobs_help")
    if m := GOAL.match(s):
        if not s.isprintable() or len(text) > 640:
            return Request("jobs_help")
        rest = s[m.end():].lstrip(" ,:")
        if m[0].casefold() == "подготовь меня к":
            rest = "подготовка " + rest
        start = None
        if timer := re.fullmatch(r"(?:в )?" + TIME + r" (.+)", rest, re.IGNORECASE):
            now = now or datetime.now(MOSCOW)
            at = now.replace(hour=int(timer[1]), minute=int(timer[2]), second=0, microsecond=0)
            start = (at + timedelta(days=1) if at <= now else at).timestamp()
            rest = timer[3]
        if pc := re.fullmatch(r"@" + DEVICE + r" (.+)", rest):
            return Request("goal", pc[2], pc[1], run_at=start)
        return Request("goal", rest, run_at=start) if rest else Request("jobs_help")
    if m := SOURCE.match(s):
        rest = s[m.end():].strip()
        if len(text) > 320 or not s.isprintable():
            return Request("jobs_help")
        target = ""
        if m[0].startswith("/") and (pc := re.fullmatch(r"@" + DEVICE + r" (.+)", rest)):
            target, rest = pc.groups()
        for prefix, source in SOURCES.items():
            if rest.casefold().startswith(prefix + " "):
                query = rest[len(prefix):].strip()
                if 1 <= len(query) <= 180 and not query.startswith(("@", "/")):
                    return Request(source, query, target)
        return Request("jobs_help")
    if m := CROSS.match(s):
        arg = s[m.end():].strip()
        verb = m[1].casefold()
        if verb in ("/everywhere_status", "статус поиска везде"):
            return Request("everywhere_status") if not arg else Request("jobs_help")
        if len(text) > 640 or not arg or not s.isprintable() or not s[m.end():].startswith(" "):
            return Request("jobs_help")
        return Request("refine_everywhere" if verb in ("/refine_everywhere", "уточни поиск везде")
                       else "everywhere", arg)
    if s.casefold().startswith("/phone_mail"):
        return _mail(s) if len(text) <= 840 else Request("jobs_help")
    if PHONE_ROUTE.match(s):
        return _route(s) if len(text) <= 420 and s.isprintable() else Request("jobs_help")
    if PHONE_EVENT.match(s):
        return _event(s) if len(text) <= 390 and s.isprintable() else Request("jobs_help")
    if PHONE_SENDFILE.match(s):
        return _sendfile(s) if len(text) <= 300 and s.isprintable() else Request("jobs_help")
    if m := _APP_SEARCH.match(s):
        query = s[m.end():].lstrip(" ,:")
        if (len(text) > 250 or not s.isprintable() or not query or s[m.end()] not in " :,"
                or _SENSITIVE.search(query)
                or len(query.encode("utf-16-le")) > 360):
            return Request("jobs_help")
        app = _APPS.get(m[1].casefold())
        return Request("phone.search", app + "\n" + query) if app else Request("jobs_help")
    if PHONE_UI.match(s):
        return _phone_ui(s) if len(text) <= 280 and s.isprintable() else Request("jobs_help")
    if PHONE_TEXT.match(s):
        return _phone_text(s) if len(text) <= 640 and s.isprintable() else Request("jobs_help")
    if len(text) > 640 or "\n" in text or "\r" in text:
        return Request("jobs_help") if PHONE_COMMAND.match(text.strip()) or SEMANTIC.match(s) else None
    if m := re.fullmatch(r"/sms (?:@" + DEVICE + r" )?(\+?[0-9]{3,15}) (.{1,500})", s, re.IGNORECASE):
        return Request("phone.message", m[2] + "\n" + m[3], m[1] or "")
    if m := re.fullmatch(r"(?:подготовь|напиши) (?:смс|sms) на номер (\+?[0-9]{3,15}) с текстом (.{1,500})", s, re.IGNORECASE):
        return Request("phone.message", m[1] + "\n" + m[2])
    s = s.rstrip(".!")
    s = " ".join(s.split())
    lower = s.casefold()
    if phone := _phone_request(s, now):
        return phone
    if prefix := SEMANTIC.match(s):
        if m := re.fullmatch(r"(?: @" + DEVICE + r")? ([^@].{0,219})", s[prefix.end():]):
            return Request("semantic", m[2], m[1] or "")
        return Request("jobs_help")
    if lower in ("/jobs", "мои поручения", "покажи поручения", "что с поручениями"):
        return Request("list")
    if m := re.fullmatch(r"/jobs ([1-9]\d?)", lower):
        return Request("list", m[1])
    if lower in ("/jobs_help", "/jobs_clear"):
        return Request(lower[1:])
    if m := re.fullmatch(r"/job (pause|cancel|resume|show) (\d{1,12})", lower):
        return Request(*m.groups())
    if m := re.fullmatch(r"(отмени|приостанови|продолжи|покажи) поручение (?:номер |№ ?)?(\d{1,12})", lower):
        return Request({"отмени": "cancel", "приостанови": "pause", "продолжи": "resume",
                        "покажи": "show"}[m[1]], m[2])
    if lower in ("/watch_schedule", "следи за изменениями в расписании",
                 "сообщай об изменениях в расписании"):
        return Request("schedule", interval=1800)
    if lower in ("/watch_deadlines", "следи за сроками задач", "следи за дедлайнами"):
        return Request("deadlines", interval=1800)
    if m := re.fullmatch(r"/on_pc(?: @" + DEVICE + r")? (.{1,240})", s, re.IGNORECASE):
        return Request("on_pc", m[2], m[1] or "")
    if m := re.fullmatch(r"/(prepare_doc|send_doc|wait_send)(?: @" + DEVICE + r")? (.{1,220})", s, re.IGNORECASE):
        if m[3].startswith("@"):
            return Request("jobs_help")
        if m[1].casefold() == "wait_send":
            return Request("send_doc", m[3], m[2] or "", after="file")
        return Request(m[1].casefold(), m[3], m[2] or "")
    if m := re.fullmatch(r"(?:/refine |уточни поиск(?: файла)?[,:]? )(.{1,160})", s, re.IGNORECASE):
        return Request("refine", m[1])
    if m := re.fullmatch(r"когда (?:на пк )?появится ((?:файл|документ|презентация|таблица|pdf) .{1,160}?)"
                         r",? (?:пришли|отправь|скинь)(?: его| её| ее)? мне в (?:телеграм|телегу|telegram)", s, re.IGNORECASE):
        return Request("send_doc", m[1], after="file")
    if m := re.fullmatch(r"когда закроется " + PROCESS + r",? (?:пришли|отправь) мне (?:в телеграм )?"
                         r"((?:файл|документ) .{1,160})", s, re.IGNORECASE):
        return Request("send_doc", m[2], after=m[1])
    if m := re.fullmatch(r"(?:найди|возьми) (?:на пк )?((?:файл|документ|таблицу|презентацию) .{1,160}?)"
                         r" и (?:пришли|отправь) мне (?:текст )?в (?:pdf|пдф)", s, re.IGNORECASE):
        return Request("prepare_doc", m[1])
    if m := re.fullmatch(r"когда (?:я )?(?:включу (?:пк|компьютер)|подключится пк),? "
                         r"найди (?:мне )?(.{1,200})", s, re.IGNORECASE):
        return Request("search", m[1], after="pc")
    if m := re.fullmatch(r"когда закроется " + PROCESS + r",? пришли сводку дня( в pdf)?", s, re.IGNORECASE):
        return Request("daily", "pdf" if m[2] else "", after=m[1])
    if m := re.fullmatch(r"когда (?:я )?(?:включу (?:пк|компьютер)|подключится пк),? "
                         r"напомни (?:мне )?(.{1,240})", s, re.IGNORECASE):
        return Request("on_pc", m[1])
    if lower in ("почему тормозит пк", "почему тормозит компьютер", "проверь нагрузку на пк",
                 "почему тормозит компьютер?", "почему тормозит пк?"):
        return Request("pc.health")
    if m := re.fullmatch(r"/pc_health(?: @" + DEVICE + ")?", s, re.IGNORECASE):
        return Request("pc.health", target=m[1] or "")
    if m := re.fullmatch(r"/pc_pair(?: @" + DEVICE + r")? " + PROCESS + " " + PROCESS, s, re.IGNORECASE):
        return Request("pc.pair", f"{m[2]} {m[3]}", m[1] or "")
    if m := re.fullmatch(r"/pc_undo(?: @" + DEVICE + ")?", s, re.IGNORECASE):
        return Request("pc.pair", "undo", m[1] or "")
    if lower in ("верни расположение окон на пк", "верни окна на место на пк"):
        return Request("pc.pair", "undo")
    if m := re.fullmatch(r"(?:поставь|расположи) рядом (.{1,60}) и (.{1,60}) на (?:пк|компьютере)", lower):
        names = [PROGRAMS.get(title, title).removesuffix(".exe") + ".exe" for title in m.groups()]
        if all(re.fullmatch(PROCESS, name) for name in names):
            return Request("pc.pair", " ".join(names))
        return Request("jobs_help")
    if m := re.fullmatch(r"/watch_doc(?: @" + DEVICE + r")? (.{1,220})", s, re.IGNORECASE):
        if m[2].startswith("@"):
            return Request("jobs_help")
        return Request("watch_doc", m[2], m[1] or "")
    if m := re.fullmatch(r"сообщи,? когда (?:на пк )?появится ((?:файл|документ|презентация|таблица|pdf) .{1,180})", s, re.IGNORECASE):
        return Request("watch_doc", m[1])
    if lower == "/brief pdf":
        return Request("daily", "pdf")
    if lower in ("/brief", "пришли сводку дня", "подготовь сводку дня"):
        return Request("daily")
    if m := re.fullmatch(r"(?:/brief |(?:каждый день|ежедневно) в )" + TIME
                         + r"(?: пришли сводку дня)?(?: (pdf|в pdf))?", lower):
        if not (lower.startswith("/") or "пришли сводку дня" in lower):
            return None
        now = now or datetime.now(MOSCOW)
        start = now.replace(hour=int(m[1]), minute=int(m[2]), second=0, microsecond=0)
        if start <= now:
            start += timedelta(days=1)
        return Request("daily", "pdf" if m[3] else "", interval=86400, run_at=start.timestamp())
    target = ""
    if m := re.fullmatch(r"(/(?:find_doc|watch_process|dial|navigate|alarm|photo)) @" + DEVICE + r" (.+)", s, re.IGNORECASE):
        s, target = m[1] + " " + m[3], m[2]
    if s.casefold().startswith("/find_doc @"):
        return Request("jobs_help")
    if m := re.fullmatch(r"(?:/photo |проверь фото за )(\d{4}-\d{2}-\d{2})", s, re.IGNORECASE):
        try:
            return Request("phone.photo", date.fromisoformat(m[1]).isoformat(), target)
        except ValueError:
            return Request("jobs_help")
    if m := re.fullmatch(r"(?:/watch_process |сообщи,? когда закроется )" + PROCESS, s, re.IGNORECASE):
        return Request("process", m[1], target)
    if lower.startswith(("найди ", "поищи ")) and re.search(
        r"\b(?:(?:в|из) (?:интернет[ае]|сети|гугл[ае]|яндекс[ае]|google|yandex)|на телефоне)\b", lower
    ):
        return None
    if m := re.fullmatch(r"(?:/find_doc |(?:найди|поищи) (?:мне )?(?:на (?:пк|компьютере) )?"
                         r"(?:(?:тот|ту|мою|мой|то|моё|мое) )?"
                         r"((?:(?:последн(?:ий|юю|ее)|свеж(?:ий|ую|ее)) )?"
                         r"(?:документ|файл|презентацию|таблицу|текстовый файл|pdf|пдф|фото|фотографию|"
                         r"снимок|скриншот|договор|смету|отчёт|отчет|квитанцию|чек|счёт|счет)[, ]+))"
                         r"(.{1,220})", s, re.IGNORECASE):
        query = (m[1] or "") + m[2]
        if m[1]:
            query = re.sub(r"[, ]+(?:и )?(?:отправь|пришли|скинь)(?: её| ее| его)?(?: мне)?"
                           r" в (?:телегу|телеграм|telegram)$", "", query, flags=re.IGNORECASE)
            query = re.sub(r" на (?:пк|компьютере)$", "", query, flags=re.IGNORECASE)
            query = re.sub(r"[, ]+(?:я )?не помню,? (?:как (?:он[ао]? )?называ(?:ется|л(?:ся|ась|ось))"
                           r"|(?:его |её |ее )?название|где (?:он[ао]? )?лежит)[, ]*", " ", query,
                           flags=re.IGNORECASE).strip()
        return Request("search", query, target)
    if m := re.fullmatch(r"(?:/alarm |(?:поставь|установи) будильник на )" + TIME, s, re.IGNORECASE):
        return Request("phone.alarm", f"{int(m[1]):02}:{m[2]}", target)
    if m := re.fullmatch(r"(?:/dial |позвони (?:контакту )?)([\w +().'-]{1,70})", s, re.IGNORECASE):
        return Request("phone.dial", m[1], target)
    if m := re.fullmatch(r"(?:/navigate |проложи маршрут до )([^?]{1,160})", s, re.IGNORECASE):
        return Request("phone.navigate", m[1], target)
    if PHONE_COMMAND.match(s) or lower.split(" ", 1)[0] in {
        "/job", "/brief", "/find_doc", "/watch_process", "/watch_doc", "/pc_pair", "/pc_undo",
        "/prepare_doc", "/send_doc", "/wait_send", "/refine",
    }:
        return Request("jobs_help")
    return None
