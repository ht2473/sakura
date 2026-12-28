"""План дня по расписанию и открытым задачам. Ничего не сохраняет и не переносит."""
from __future__ import annotations

import sqlite3
from dataclasses import dataclass
from datetime import datetime, timedelta

from modules import tasks
from modules.mem_cache import read_collection
from sakura_core import preparation
from sakura_core.owner_profile import safe

PROMPTS = {
    "deadline": "Срок задачи приходится на занятие. Показать план дня и время для подготовки?",
    "overlap": "Два занятия пересекаются. Показать время и план дня?",
    "project": "Нашла в сегодняшнем плане совпадение с темой проекта. Сверим его со следующим шагом?",
    "prepare": "До срока задачи меньше двух часов. Показать свободное время для подготовки?",
    "return": "За последние сутки прошёл срок задачи, а она ещё открыта. Показать, когда можно к ней вернуться?",
    "resume": "У проекта остался следующий шаг. Показать заметки и свободные 25 минут?",
}


@dataclass(frozen=True)
class Brief:
    text: str
    project: str
    signal: str
    stamp: str
    focus: datetime | None = None
    subject: str = ""


def _slot(now, limit, intervals):
    """Первые 25 минут с запасом в пять минут у границ занятий и срока."""
    margin = timedelta(minutes=5)
    span = timedelta(minutes=25)
    cursor = now.replace(second=0, microsecond=0) + margin
    for start, end in intervals:
        if start > limit or cursor + span <= start - margin:
            break
        cursor = max(cursor, end + margin)
    if cursor + span <= limit - margin:
        return cursor
    return None


def _window(cursor):
    if cursor:
        return f"По расписанию можно выделить {cursor:%H:%M}–{cursor + timedelta(minutes=25):%H:%M}."
    return "До срока не вижу в расписании 25 минут с запасом на подготовку."


def _title(value):
    text = " ".join(value.split()) if isinstance(value, str) else ""
    if safe(text, 95) and preparation._safe(text):
        return text
    return "название скрыто"


def collect(now, profile=None, *, anchor=None):
    try:
        rows = preparation.day_lessons(now)
    except (OSError, sqlite3.Error, ValueError, TypeError, KeyError, AttributeError):
        rows = None
    try:
        items = read_collection(tasks.TASKS_FILE, list)
    except (OSError, ValueError, sqlite3.Error):
        items = None
    # При проверке напоминания используем свежие данные на текущий момент,
    # но планируем от времени показа, иначе окно сдвигается на каждом тике.
    if anchor and anchor.date() == now.date() and anchor <= now:
        now = anchor
    lines = [f"Сегодня, {now:%d.%m} (МСК)"]
    if rows is None:
        lines.append("Нет свежего расписания. Свободные промежутки не определяю.")
    if items is None:
        lines.append("Список задач недоступен.")
    intervals, events, deadlines, unfinished = [], [], [], []
    topic = preparation._words(profile.projects[profile.active]["topic"]) if profile and profile.active else set()
    related = []
    overlap = conflict = None
    for row in rows or []:
        start = datetime.combine(now.date(), row.start, now.tzinfo)
        end = datetime.combine(now.date(), row.end, now.tzinfo)
        if end <= now or start >= end:
            continue
        name = _title(row.subject)
        line = f"{start:%H:%M}–{end:%H:%M} · {name}"
        if not overlap and intervals and start < max(e for _, e in intervals):
            overlap = f"Пересечение занятий в {max(start, now):%H:%M}."
        intervals.append((start, end))
        events.append((start, line))
        if topic & preparation._words(name) and name != "название скрыто":
            related.append((start, line))
    for item in items or []:
        if not isinstance(item, dict) or item.get("done"):
            continue
        due = tasks._due_dt(item)
        if not due:
            continue
        due = due.replace(tzinfo=now.tzinfo)
        name = _title(item.get("text"))
        if now - timedelta(days=1) <= due < now and name != "название скрыто":
            unfinished.append((due, name))
        if due.date() != now.date():
            continue
        clock = due.strftime("%H:%M") if item.get("due_time") else "конца дня"
        line = f"До {clock} · {name}"
        if due < now:
            line += " (срок прошёл)"
        else:
            deadlines.append((due, line))
            if topic & preparation._words(name) and name != "название скрыто":
                related.append((due, line))
            if item.get("due_time") and any(a <= due < b for a, b in intervals):
                conflict = min(conflict or due, due)
        events.append((due, line))
    if conflict:
        lines.append(f"Срок в {conflict:%H:%M} попадает на занятие.")
    if overlap:
        lines.append(overlap)
    focus = None
    subject = ""
    if rows is not None and deadlines:
        cursor = now
        lines.append("Подготовка по порядку сроков")
        for due, line in sorted(deadlines)[:3]:
            start = _slot(cursor, due, intervals)
            lines.append(f"{line}. {_window(start)}")
            if start:
                cursor = start + timedelta(minutes=25)
                if not focus and "название скрыто" not in line and (not conflict or due == conflict):
                    focus, subject = start, line
    events.sort()
    lines.extend(line for _, line in events[:16])
    if len(events) > 16:
        lines.append(f"Ещё событий — {len(events) - 16}.")
    if not events and rows is not None and items is not None:
        lines.append("Занятий до конца дня и открытых задач со сроком сегодня нет.")
    project = ["Совпадения по словам темы на сегодня (МСК)"]
    project.extend(line for _, line in sorted(related)[:8])
    if not related:
        project.append("В доступных данных совпадений не нашла.")
    if rows is not None and related:
        target, line = min(related)
        project_slot = _slot(now, target, intervals)
        project.append(_window(project_slot))
        if not conflict and not overlap:
            focus, subject = project_slot, line
    if rows is None or items is None:
        project.append("Часть данных недоступна.")
    signal = "deadline" if conflict else "overlap" if overlap else "project" if related else ""
    if focus and focus + timedelta(minutes=25) > now.replace(hour=22, minute=0, second=0, microsecond=0):
        focus = None
    if not signal and focus and min(deadlines)[0] <= now + timedelta(hours=2):
        signal = "prepare"
    # Не занимаем последнее свободное окно перед дедлайном другой задачей.
    # Предлагаем вернуться к работе только после обязательных дел дня.
    if (not signal and not deadlines and rows is not None and items is not None
            and profile and profile.contextual and not profile.paused):
        end = now.replace(hour=22, minute=0, second=0, microsecond=0)
        slot = _slot(now, end, intervals)
        if slot and unfinished:
            due, name = min(unfinished)
            focus, signal = slot, "return"
            subject = f"Открытая задача — {name}. Срок прошёл {due:%d.%m в %H:%M}."
            lines.extend([subject, _window(slot)])
        elif slot and profile.active and (step := profile.projects[profile.active].get("next")):
            focus, signal = slot, "resume"
            subject = "Следующий шаг проекта — " + step + "."
            project.append(_window(slot))
    return Brief("\n".join(lines), "\n".join(project), signal,
                 preparation.key(events, rows is None, items is None, signal, subject), focus, subject)
