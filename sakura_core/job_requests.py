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


@dataclass(frozen=True)
class Request:
    action: str
    arg: str = ""
    target: str = ""
    interval: int = 0
    run_at: float | None = None
    after: str = ""


PHONE_COMMAND = re.compile(r"^(?:сакура[ ,:]+)?/(?:sms|dial|navigate|alarm|photo)\b", re.IGNORECASE)


def for_history(text):
    """Запись и рассылка истории обходятся без контактов, адресов и текста SMS."""
    if PHONE_COMMAND.match(text.strip()):
        return "Запрос к телефону"
    req = parse(text)
    if req and req.action.startswith("phone."):
        return "Запрос к телефону"
    return text


def parse(text: str, now=None):
    if not isinstance(text, str) or not text:
        return None
    if len(text) > 640 or "\n" in text or "\r" in text:
        return Request("jobs_help") if PHONE_COMMAND.match(text.strip()) else None
    s = re.sub(r"^сакура[ ,:]+", "", text.strip(), flags=re.IGNORECASE)
    if m := re.fullmatch(r"/sms (?:@" + DEVICE + r" )?(\+?[0-9]{3,15}) (.{1,500})", s, re.IGNORECASE):
        return Request("phone.message", m[2] + "\n" + m[3], m[1] or "")
    s = s.rstrip(".!")
    s = " ".join(s.split())
    lower = s.casefold()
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
    if m := re.fullmatch(r"(?:/photo |проверь фото за )(\d{4}-\d{2}-\d{2})", s, re.IGNORECASE):
        try:
            return Request("phone.photo", date.fromisoformat(m[1]).isoformat(), target)
        except ValueError:
            return Request("jobs_help")
    if m := re.fullmatch(r"(?:/watch_process |сообщи,? когда закроется )" + PROCESS, s, re.IGNORECASE):
        return Request("process", m[1], target)
    if m := re.fullmatch(r"(?:/find_doc |(?:найди|поищи) (?:мне )?(?:на (?:пк|компьютере) )?"
                         r"((?:документ|файл|презентацию|таблицу|текстовый файл) ))(.{1,220})", s, re.IGNORECASE):
        query = (m[1] or "") + m[2]
        if m[1]:
            query = re.sub(r"[, ]+(?:и )?(?:отправь|пришли|скинь)(?: её| его)?(?: мне)?"
                           r" в (?:телегу|телеграм|telegram)$", "", query, flags=re.IGNORECASE)
        return Request("search", query, target)
    if m := re.fullmatch(r"(?:/alarm |(?:поставь|установи) будильник на )" + TIME, s, re.IGNORECASE):
        return Request("phone.alarm", f"{int(m[1]):02}:{m[2]}", target)
    if m := re.fullmatch(r"(?:/dial |позвони (?:контакту )?)([\w +().'-]{1,70})", s, re.IGNORECASE):
        return Request("phone.dial", m[1], target)
    if m := re.fullmatch(r"(?:/navigate |проложи маршрут до )([^?]{1,160})", s, re.IGNORECASE):
        return Request("phone.navigate", m[1], target)
    if PHONE_COMMAND.match(s) or lower.split(" ", 1)[0] in {"/job", "/brief", "/find_doc", "/watch_process"}:
        return Request("jobs_help")
    return None
