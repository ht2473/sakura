"""Локальные снимки для поручений владельца. Без сети, модели и изменения источников."""

from __future__ import annotations

import hashlib
import math
from datetime import datetime, timedelta
from zoneinfo import ZoneInfo

import config
from modules import tasks, vps_monitor
from modules.mem_cache import read_collection
from sakura_core.schedule import query
from sakura_core.schedule.store import get_store

MSK = ZoneInfo("Europe/Moscow")


def _bounded(lines, limit):
    text = "\n".join(lines)
    if len(text) <= limit:
        return text
    head = text[:limit - 40].rsplit("\n", 1)[0]
    return head + f"\nЕщё строк: {len(lines) - head.count(chr(10)) - 1}"


def _line(text):
    return " ".join(text.split())


def _schedule(now, week):
    start = now.date()
    end = start + timedelta(days=6) if week else start
    store = get_store()
    latest = store.fetched_at()
    if not latest:
        return ["Расписание недоступно. Нет сохранённой выгрузки."]
    if latest.tzinfo:
        latest = latest.astimezone(MSK).replace(tzinfo=None)
    stale = now.replace(tzinfo=None) - latest > timedelta(days=config.SCHEDULE_STALE_DAYS)
    rows = ["Расписание на 7 дней" if week else "Расписание на сегодня"]
    if stale:
        rows.append(f"Данные устарели. Последняя выгрузка {latest:%d.%m.%Y}.")
    if not query.covers(start, store):
        return rows + ["Нет данных на этот период."]
    complete = query.covers(end, store)
    if not complete:
        rows.append("Выгрузка охватывает только часть недели.")
    lessons = query.between(start, end, store)
    if not lessons:
        if stale or not complete:
            return rows + ["В сохранённой части расписания занятий нет."]
        return rows + ["Занятий нет."]
    for lesson in sorted(lessons, key=lambda x: (x.date, x.start, query.line(x))):
        prefix = f"{lesson.date:%d.%m} " if week else ""
        rows.append(prefix + _line(query.line(lesson)))
    return rows


def _tasks(now, *, deadlines=False):
    # load_tasks() подставляет [] при ошибке, для сводки важно отличать отсутствие данных.
    items = read_collection(tasks.TASKS_FILE, list)
    if items is None:
        return ["Список задач недоступен."], False
    pending = []
    local = now.replace(tzinfo=None)
    horizon = local + timedelta(hours=24)
    for item in items:
        if item.get("done"):
            continue
        due = tasks._due_dt(item)
        if deadlines and (due is None or due > horizon):
            continue
        if due is None:
            label = "без срока" if not item.get("due_date") else "срок не распознан"
        else:
            label = due.strftime("%d.%m.%Y %H:%M" if item.get("due_time") else "%d.%m.%Y")
            if due < local:
                label += " (просрочено)"
        text = _line(item["text"])
        pending.append((due is None, due, label + " — " + text))
    header = "Просрочено или срок в ближайшие 24 часа (МСК)" if deadlines else "Открытых задач"
    return [f"{header}: {len(pending)}"] + [text for _, _, text in sorted(pending)], bool(pending)


def _server(now):
    data = vps_monitor.get_metrics()
    age = now.timestamp() - data["ts"]
    if not -60 <= age <= 180:
        return "Сервер — показатели устарели."
    cpu, ram, disk = (data[key] for key in ("cpu", "ram", "disk"))
    if not all(math.isfinite(v) and 0 <= v <= 100 for v in (cpu, ram, disk)):
        return "Сервер — показатели недоступны."
    return f"Сервер — процессор {cpu:.0f}%, память {ram:.0f}%, занято на диске {disk:.0f}%."


def snapshot(kind: str, *, now=None) -> dict[str, str | bool]:
    """Для сравнения расписаний и сроков учитываем все строки до сокращения текста."""
    if kind not in ("daily", "schedule", "deadlines"):
        raise ValueError("Неизвестный вид сводки")
    now = now or datetime.now(MSK)
    now = now.astimezone(MSK) if now.tzinfo else now.replace(tzinfo=MSK)
    if kind != "schedule":
        try:
            pending, alert = _tasks(now, deadlines=kind == "deadlines")
        except (OSError, ValueError, TypeError, KeyError, AttributeError):
            pending, alert = ["Список задач недоступен."], False
        if kind == "deadlines":
            fingerprint = hashlib.sha256("\n".join(pending).encode()).hexdigest()
            return {"text": _bounded(pending, 2900), "fingerprint": fingerprint, "alert": alert}
    week = kind == "schedule"
    try:
        rows = _schedule(now, week)
    except (OSError, ValueError, TypeError, KeyError, AttributeError):
        rows = ["Расписание недоступно. Ошибка чтения выгрузки."]
    if week:
        end = now + timedelta(days=6)
        header = f"{now:%d.%m}–{end:%d.%m.%Y} (МСК)"
        text = header + "\n" + _bounded(rows, 2800)
        fingerprint_data = "\n".join(rows)
    else:
        try:
            server = _server(now)
        except (OSError, ValueError, TypeError, KeyError, OverflowError):
            server = "Сервер — показатели недоступны."
        text = "\n\n".join([f"Сводка на {now:%d.%m.%Y} (МСК)", _bounded(rows, 1250),
                            _bounded(pending, 1400), server])
        fingerprint_data = text
    return {"text": text, "fingerprint": hashlib.sha256(fingerprint_data.encode()).hexdigest()}
