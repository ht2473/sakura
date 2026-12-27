"""Разовые планы владельца. Готовые части выполняются без ожидания недоступного ПК."""
from __future__ import annotations

import asyncio
import re
import time
from datetime import datetime

from sakura_core import job_delivery, job_devices, job_search, owner_memory, preparation
from sakura_core.autonomy import Outcome, Step
from sakura_core.autonomy.reports import snapshot
from sakura_core.job_requests import MOSCOW
from sakura_core.owner_profile import DEVICE, safe

_LABEL = {"daily": "сводка", "schedule": "расписание", "deadlines": "сроки", "health": "нагрузка",
          "lesson": "ближайшее занятие",
          "project": "заметки", "materials": "материалы", "search": "поиск", "alternate": "запасной поиск"}
_NEEDS = {"health": "pc.health", "materials": "documents.search", "search": "documents.search",
          "lesson": "documents.search",
          "alternate": "documents.search"}
_KINDS = {"сводка": "daily", "сводка дня": "daily", "сроки": "deadlines", "проверь сроки": "deadlines",
          "расписание": "schedule", "нагрузка": "health", "проверь нагрузку": "health",
          "заметки проекта": "project", "материалы проекта": "materials"}
_HELP = "Пример — /plan @pc найди смету или договор, сводка, нагрузка. До пяти независимых заданий."


def _tasks(text):
    if text.casefold().rstrip(".!") in ("занятие", "подготовка следующему занятию",
                                      "подготовка ближайшему занятию", "подготовка следующей паре"):
        return [{"kind": "deadlines"}, {"kind": "lesson"}]
    if text.casefold() == "проект":
        return [{"kind": k} for k in ("project", "deadlines", "materials")]
    if text.casefold().startswith("подготовка "):
        topic = text.partition(" ")[2].strip().rstrip(".!")
        if not safe(topic, 100):
            raise ValueError("Для подготовки укажи короткую тему, например «Подготовь меня к защите диплома».")
        return [{"kind": "schedule"}, {"kind": "deadlines"}, {"kind": "search", "query": topic}]
    tasks = []
    parts = re.split(r"[,;]|\s+и ещё\s+", text, flags=re.IGNORECASE)
    if not 1 <= len(parts) <= 5:
        raise ValueError(_HELP)
    for part in parts:
        part = part.strip().rstrip(".!")
        if kind := _KINDS.get(part.casefold()):
            task = {"kind": kind}
            if task not in tasks:
                tasks.append(task)
        elif m := re.fullmatch(r"найди (.+)", part, re.IGNORECASE):
            variants = re.split(r"\s+или\s+", m[1], flags=re.IGNORECASE)
            if len(variants) > 2 or any(not v.strip() or len(v) > 180 or v.startswith(("@", "/"))
                                       for v in variants):
                raise ValueError(_HELP)
            tasks.append({"kind": "search", "query": variants[0].strip()})
            if len(variants) == 2:
                tasks.append({"kind": "alternate", "query": variants[1].strip(), "after": len(tasks) - 1})
        else:
            raise ValueError(_HELP)
    return tasks


async def build(req):
    tasks = _tasks(req.arg)
    profile = await owner_memory.read()
    revision = ""
    if any(t["kind"] in {"project", "materials"} for t in tasks):
        if not profile or profile.paused or not profile.active or not profile.revision:
            raise ValueError("Сначала выбери проект через /mine use и включи личную память.")
        revision = profile.revision
    target = req.target or (profile.pc if profile and not profile.paused else "")
    if any(t["kind"] in _NEEDS for t in tasks):
        if not target:
            options = {p.device for task in tasks if (feature := _NEEDS.get(task["kind"]))
                       for p in job_devices.candidates(feature)}
            if len(options) != 1:
                raise ValueError("Для плана нужен один ПК. Укажи его явно, например /plan @pc проект.")
            target, = options
        if not DEVICE.fullmatch(target):
            raise ValueError("Проверь идентификатор ПК.")
    # Параметры и описание поиска существуют только до завершения поручения.
    # Тему проекта читаем из профиля после сверки версии, копию заметок в очередь не кладём.
    args = {"tasks": tasks, "device": target, "until": (req.run_at or time.time()) + 7200,
            "revision": revision}
    return [Step("goal.advance", args if i == 0 else {}) for i in range(len(tasks))]


def progress(job):
    tasks = job.steps[0].args["tasks"]
    done = {r["task"] for r in job.results}
    return "Осталось — " + ", ".join(_LABEL[t["kind"]] for i, t in enumerate(tasks) if i not in done)


def _pick(tasks, results, device):
    ready, pending = [], []
    for i, task in enumerate(tasks):
        if i in results:
            continue
        if "after" in task:
            if task["after"] not in results:
                continue
            if results[task["after"]] != "empty":
                return i, "skip"
        feature = _NEEDS.get(task["kind"])
        if not feature:
            return i, "ready"
        if job_devices.candidates(feature, device):
            ready.append(i)
        else:
            pending.append(i)
    if ready:
        return ready[0], "ready"
    return pending[0], "offline"


async def _profile(revision):
    profile = await owner_memory.read()
    if profile and not profile.paused and profile.active and profile.revision == revision:
        return profile
    return None


async def _lesson():
    try:
        return await asyncio.to_thread(preparation.next_lesson, datetime.now(MOSCOW))
    except (OSError, ValueError, TypeError, KeyError, AttributeError):
        return None


async def _read(job, task, args):
    kind = task["kind"]
    lesson = None
    if kind in {"project", "materials"}:
        profile = await _profile(args["revision"])
        if not profile:
            return Outcome.fail("Проект или настройки изменились. Составь новый план.")
        if kind == "project":
            return owner_memory.checkpoint(profile)
        query = profile.projects[profile.active]["topic"]
    elif kind == "lesson":
        lesson = await _lesson()
        if not lesson:
            return Outcome.fail("В свежем расписании нет однозначной темы следующего занятия на сегодня.")
        query = lesson[0]
    elif kind == "health":
        peers = job_devices.candidates("pc.health", args["device"])
        if len(peers) == 1:
            reply = await job_devices.request(peers[0], "pc.health", "")
            if (job_devices.current(peers[0]) and job_devices.success(reply)
                    and isinstance(reply.get("detail"), str) and reply["detail"].strip()):
                return reply["detail"][:480]
        return Outcome.unknown("ПК не подтвердил измерение нагрузки.")
    elif kind in {"daily", "schedule", "deadlines"}:
        return (await asyncio.to_thread(snapshot, kind))["text"]
    else:
        query = task["query"]
    until = min(args["until"], lesson[1].timestamp()) if lesson else args["until"]
    found = await job_search.scan({"query": query, "device": args["device"], "until": until},
                                  job=job, guard=lambda: time.time() < until)
    if lesson:
        if lesson != await _lesson():
            return Outcome.fail("Занятие уже началось или расписание изменилось. Повтори запрос.")
        if isinstance(found, job_search.Found):
            found.diagnosis = f"В {lesson[1]:%H:%M} — {query}. " + found.diagnosis
    return found


async def advance(job, bot):
    from sakura_core import errands

    args = job.steps[0].args
    tasks = args["tasks"]
    results = {r["task"]: r["result"] for r in job.results}
    i, mode = _pick(tasks, results, args["device"])
    task = tasks[i]
    kind = task["kind"]
    if time.time() >= args["until"]:
        return Outcome.fail("Срок плана истёк. " + progress(job))
    if mode == "offline":
        return Outcome.wait("Жду выбранный ПК. Доступные части плана уже обработаны.", delay=30)

    def complete(status, note):
        results[i] = status
        if len(results) == len(tasks):
            missing = [k for k, result in results.items() if result == "empty"
                       and not any(t.get("after") == k for t in tasks)]
            if missing:
                return Outcome.fail(f"Не нашла материалы по запросам — {len(missing)}. Другие результаты в чате.")
            note = f"План выполнен. Результатов в Telegram — {list(results.values()).count('sent')}."
        return Outcome.done({"task": i, "result": status}, note)

    if mode == "skip":
        return complete("skip", "Основной поиск дал результат, запасной не нужен.")
    value = await _read(job, task, args)
    if isinstance(value, Outcome):
        if value.data.get("empty"):
            return complete("empty", "Совпадений нет. Проверяю оставшиеся варианты.")
        if value.status == "unknown":
            # Команду на доставку ещё не отправляли. Неподтверждённое чтение можно повторить.
            return Outcome.wait(value.note + " Повторю проверку через минуту.", delay=60)
        return value
    if kind in {"project", "materials"} and not await _profile(args["revision"]):
        return Outcome.fail("Личная память изменилась. Поручение остановлено.")
    if not await job_search._active(job) or errands.blocked():
        return Outcome.wait("План приостановлен до отправки.", delay=5)
    if time.time() >= args["until"]:
        return Outcome.fail("Срок плана истёк до отправки. " + progress(job))
    buttons = None
    if isinstance(value, job_search.Found):
        if any(not job_devices.current(p) for p in value.peers):
            return Outcome.wait("Изменилось подключение ПК, обновлю список.")
        text, buttons = job_delivery.options(value.groups, value.partial)
        if value.diagnosis:
            text = value.diagnosis + "\n" + text
    else:
        text = value
    label = _LABEL[kind]
    sent = await errands._send(bot, f"План №{job.id} · {label}\n{text}", buttons=buttons)
    if sent.status != "done":
        return sent
    return complete("sent", f"Готово — {label}. Продолжаю план.")
