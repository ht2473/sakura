"""Build reports from structured facts, never from model guesses."""

from __future__ import annotations

import re
import time
from datetime import datetime, timedelta
from zoneinfo import ZoneInfo

from memory import worklog

ZONE = ZoneInfo("Europe/Moscow")
STATUS = {
    "done": "выполнено",
    "failed": "ошибка",
    "fail": "ошибка",
    "cancelled": "отменено",
    "unknown": "нет подтверждения",
    "noop": "без изменений",
    "unsupported": "не поддерживается",
}


def when(t):
    return datetime.fromtimestamp(t, ZONE).strftime("%d.%m.%Y %H:%M")


def interval(text):
    now = datetime.now(ZONE)
    start = now.replace(hour=0, minute=0, second=0, microsecond=0)
    if "вчера" in text:
        return (start - timedelta(days=1)).timestamp(), start.timestamp()
    if "сегодня" in text:
        return start.timestamp(), float("inf")
    if "недел" in text or "измен" in text or "улучш" in text:
        return (now - timedelta(days=7)).timestamp(), float("inf")
    if "месяц" in text:
        return (now - timedelta(days=30)).timestamp(), float("inf")
    return None, float("inf")


def jobs(owner, text):
    start, end = interval(text)
    items = [
        j
        for j in worklog.history(owner, 1000)
        if (start or 0) <= j["stamp"] < end and not j["kind"].startswith("preview/")
    ]
    if "не получ" in text or "ошиб" in text:
        items = [
            j
            for j in items
            if j["state"] not in ("done", "noop") or j["delivery"] == "failed"
        ]
    if not items:
        raise ValueError("За этот период записей о работе нет.")
    rows = [
        [
            "Номер",
            "Время МСК",
            "Устройство",
            "Задача",
            "Статус",
            "Итог",
            "Файл",
            "Доставка",
        ]
    ]
    for j in items:
        rows.append(
            [
                j["id"],
                when(j["stamp"]),
                j["device"],
                j["title"],
                STATUS.get(j["state"], j["state"]),
                j["result"] if j["kind"] != "action" else "",
                j["name"] or "",
                {"sent": "отправлено", "failed": "не доставлено"}.get(
                    j["delivery"], ""
                ),
            ]
        )
    return "История работы", rows


def tasks(owner, text):
    from modules.tasks import load_tasks

    items = load_tasks()
    if not items:
        raise ValueError("Список задач пуст.")
    rows = [["Задача", "Срок", "Статус"]]
    events = []
    for item in items:
        row = [
            item["text"],
            item.get("due_date") or "—",
            "Готово" if item.get("done") else "Открыто",
        ]
        events.append((item["id"], {"title": row[0], "due": row[1], "status": row[2]}))
        if not (item.get("done") and "остал" in text):
            rows.append(row)
    worklog.update(owner, "tasks", "personal", events)
    return "Мои задачи", rows


def muiv(owner, text):
    match = re.search(r"профил[ьяею]*\s*№?\s*(\d+)", text)
    account = match[1] if match else None
    start, end = interval(text)
    changed = "измен" in text or "улучш" in text
    items = worklog.grades(owner, account, 0 if changed else None)
    if not items:
        raise ValueError(
            "В журнале нет данных. Скажи «Сверь МУИВ», когда ПК с открытым профилем будет в сети."
        )
    account = items[0]["account"]
    rows = [
        [
            "Курс",
            "Тест",
            "Статус",
            "Лучший %",
            "Завершено",
            "Лимит",
            "Осталось",
            "Попытка Сакуры",
            "Балл Сакуры %",
            "Проверка МСК",
            "Профиль",
            "Карточка",
        ]
    ]
    previous = {}
    for item in items:
        score = item.get("score")
        agent = item.get("agent_attempt")
        if changed:
            prev = previous.get(item["quiz"])
            previous[item["quiz"]] = score
            if prev is None or not start <= item["stamp"] < end:
                continue
            if "улучш" in text and (score is None or score <= prev):
                continue
        if "последн" in text and "попыт" in text and item["remaining"] != 1:
            continue
        if "не нач" in text and (item["used"] != 0 or item["status"] != "Доступен"):
            continue
        if "осталось сдать" in text and score is not None:
            continue
        if (
            re.search(r"ты (?:сама )?(?:сделала|прошла|сдала|отправила)", text)
            and not agent
        ):
            continue
        if (
            not changed
            and start
            and not start <= (item.get("agent_stamp") if agent else item["stamp"]) < end
        ):
            continue
        state = item["status"]
        if item["stamp"] < time.time() - 86400:
            state += " (сверить)"
        if changed:
            state += f" (было {prev}%)"
        rows.append(
            [
                item["course"],
                item["title"],
                state,
                score,
                item["used"],
                item["maximum"],
                item["remaining"],
                agent,
                item.get("agent_score"),
                when(item["stamp"]),
                account,
                item["quiz"],
            ]
        )
    if len(rows) == 1:
        raise ValueError(
            "Подходящих записей в журнале нет. Данные можно обновить командой «Сверь МУИВ»."
        )
    return f"МУИВ · профиль {account}", rows


def dataset(owner, text):
    match = re.search(r"\bжурнал[ае]?\s+[«\"]([^»\"]{1,60})[»\"]", text)
    if not match:
        raise ValueError("Уточни название журнала в кавычках.")
    topic = match[1]
    start, end = interval(text)
    records = worklog.records(owner, "table", topic, start)
    entries = [item["values"] for item in records if item["stamp"] < end]
    if not entries:
        raise ValueError(
            "Нет записей. Пришли таблицу с подписью «Журнал» и названием в кавычках."
        )
    columns = records[0]["columns"]
    first = records[0]["key"]
    columns = [first] + [c for c in columns if c != first]
    rows = [columns] + [[row.get(col, "") for col in columns] for row in entries]
    return f"Журнал «{topic}»", rows


BUILDERS = {"study": muiv, "history": jobs, "tasks": tasks, "dataset": dataset}


def preview(title, rows):
    result = [f"{title}. Записей: {len(rows) - 1}."]
    for row in rows[1:6]:
        if title.startswith("МУИВ"):
            value = "нет оценки" if row[3] is None else f"{row[3]}%"
            left = "неизвестно" if row[6] is None else row[6]
            extra = f", отправляла Сакура (№{row[7]})" if row[7] else ""
            if row[8] is not None:
                extra += f", за эту попытку {row[8]}%"
            result.append(
                f"{row[0]}, {row[1]} — {row[2]}, {value}, осталось попыток: {left}{extra}. На {row[9]} МСК."
            )
        else:
            result.append(" · ".join(str(x) for x in row if x not in (None, "")))
    if len(rows) > 6:
        result.append("Показаны первые пять. Для полного списка запроси Excel.")
    return "\n".join(result)[:2800]
