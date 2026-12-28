"""Подсказки перед занятием и сроком задачи. Только локальные факты, без запуска действий."""

from __future__ import annotations

import hashlib
import re
from dataclasses import dataclass
from datetime import datetime, timedelta

import config
from modules import tasks
from sakura_core.job_requests import MOSCOW
from sakura_core.schedule import query
from sakura_core.schedule.store import get_store


@dataclass(frozen=True)
class Suggestion:
    event: str
    category: str
    subject: str
    text: str
    expires: float
    search: str = ""


def key(*parts):
    return hashlib.sha256(repr(parts).encode()).hexdigest()


_SLIDES = re.compile(r"\b(?:защит[ауые]|защитить|доклад[ауе]?|выступлени[ея]|презентаци[яию]|слайды?)\b")
_DOCUMENT = re.compile(r"\b(договор[ау]?|отч[её]т[ау]?|смет[ау]|таблиц[ау]|список)\s+(.+)")
_EXCLUDE = re.compile(
    r"\b(?:не|без|отмен\w*|парол\w*|секрет\w*|токен\w*|паспорт\w*|личн\w*|"
    r"приватн\w*|медицин\w*|врач\w*|кредит\w*|сч[её]т\w*|password|token|key)\b"
)
_TEXT = re.compile(r"[а-яёa-z][а-яёa-z -]{2,94}", re.IGNORECASE)
_COMMON = {"лекция", "практика", "дисциплина", "проект", "курсовой", "основы", "занятие",
           "практикум", "введение", "семинар", "работа", "защита", "презентация", "доклад"}


def _words(text):
    words = re.findall(r"[а-яa-z]{4,}", text.casefold().replace("ё", "е"))
    return {re.sub(r"(?<=[а-я]{4})(?:ами|ями|ии|ию|ия|ой|ая|[аеоиуыя])$", "", word)
            for word in words if word not in _COMMON}


def _safe(text):
    return _TEXT.fullmatch(text) and not _EXCLUDE.search(text.casefold()) and len(text.split()) <= 10


def _lessons(now):
    return day_lessons(now) or []


def day_lessons(now):
    """None означает, что свободные промежутки по этим данным определять нельзя."""
    store = get_store()
    latest = store.fetched_at()
    if not latest or not query.covers(now.date(), store):
        return None
    stamp = latest.astimezone(MOSCOW) if latest.tzinfo else latest.replace(tzinfo=MOSCOW)
    if not timedelta() <= now - stamp <= timedelta(days=config.SCHEDULE_STALE_DAYS):
        return None
    return sorted(query.on(now.date(), store), key=lambda x: x.start)


def _today(now):
    for row in tasks.load_tasks():
        if (not isinstance(row, dict) or row.get("done") or row.get("due_date") != str(now.date())
                or not isinstance(row.get("text"), str)):
            continue
        due = tasks._due_dt(row)
        if due and due.time() > now.time():
            yield due.replace(tzinfo=MOSCOW), " ".join(row["text"].split()), bool(row.get("due_time"))


def next_lesson(now):
    """По запросу владельца берём только тему единственного ближайшего занятия на сегодня."""
    from sakura_core.owner_profile import safe

    upcoming = [row for row in _lessons(now) if row.start > now.time()]
    if not upcoming:
        return None
    first = upcoming[0]
    same = {row.subject.strip() for row in upcoming if row.start == first.start}
    topic = first.subject.strip()
    if len(same) != 1 or not _safe(topic) or not safe(topic, 95) or not _words(topic):
        return None
    at = datetime.combine(first.date, first.start, MOSCOW)
    return topic, at


def _materials(now, upcoming, lessons, window, prefs):
    if prefs.get("study", True):
        for lesson in lessons:
            at = datetime.combine(lesson.date, lesson.start, MOSCOW)
            topic = " ".join(lesson.subject.split())
            if not now < at <= window or not _safe(topic) or not _words(topic):
                continue
            terms = _words(topic)
            subject = key("subject", sorted(terms))
            related = any(_SLIDES.search(text.casefold()) and not _EXCLUDE.search(text.casefold())
                          and len(terms & _words(text)) >= min(len(terms), 2)
                          for _, text, _ in upcoming)
            usual = prefs.get("useful", {}).get(subject, 0) >= 2
            if not (related or usual or prefs.get("mode") == "on"
                    or _SLIDES.search(lesson.kind_raw.casefold())):
                continue
            detail = " Эта тема встречается и в задачах на сегодня." if related else ""
            if usual and not related:
                detail = " Ты отмечал такие подсказки как полезные."
            text = f"В {at:%H:%M} у тебя «{topic}».{detail} Поискать презентацию на ПК?"
            yield Suggestion(key(lesson.uid), "study", subject, text, at.timestamp(),
                             "презентацию " + topic)
    for due, text, timed in upcoming:
        if not timed or due > window or not _safe(text):
            continue
        if prefs.get("study", True) and _SLIDES.search(text.casefold()):
            match = re.search(r"\b(?:по|про|на тему) (.{3,70})$", text, re.IGNORECASE)
            if not match or not _words(match[1]):
                continue
            category, topic = "study", match[1]
            search, what = "презентацию " + topic, "презентацию"
        elif doc := _DOCUMENT.search(text.casefold()):
            if not _words(doc[2]):
                continue
            category, topic = "document", doc[2]
            search, what = doc[0], "документ"
        else:
            continue
        # Показываем точное основание. Это предложение, существование файла неизвестно.
        prompt = f"К {due:%H:%M} у тебя задача «{text}». Поискать {what} на ПК?"
        yield Suggestion(key(due.isoformat(), text), category, key("subject", sorted(_words(topic))),
                         prompt, due.timestamp(), search)


def suggestions(now, prefs, can_search):
    """Часы МСК. Цели для предложения пересчитываются при нажатии кнопки."""
    if prefs.get("mode") == "off":
        return []
    window = now + timedelta(minutes=prefs.get("minutes", 75))
    upcoming = sorted(_today(now))
    lessons = _lessons(now)
    offers = list(_materials(now, upcoming, lessons, window, prefs)) if can_search else []
    deadlines = [due for due, _, timed in upcoming if timed and due <= window]
    overlaps = any(lesson.start <= due.time() < lesson.end for lesson in lessons for due in deadlines)
    if overlaps or len(deadlines) > 1:
        fact = ("Срок одной из задач приходится на время занятия." if overlaps
                else f"В ближайшие {prefs.get('minutes', 75)} мин у тебя несколько сроков по задачам.")
        prompt = fact + " Собрать расписание и открытые задачи в сводку дня?"
        offers.append(Suggestion(key("brief", deadlines, overlaps), "brief", "", prompt,
                                 deadlines[0].timestamp()))
    active = [s for s in offers if prefs.get("pause", {}).get(s.category, 0) <= now.timestamp()]
    priority = prefs.get("priority", {})
    return sorted(active, key=lambda s: (-priority.get(s.category, 0), s.expires))
