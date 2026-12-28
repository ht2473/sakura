"""Планы с независимыми заданиями внутри этапа и проверяемыми условиями перехода."""
from __future__ import annotations

import asyncio
import re
import time
from datetime import datetime

import config
from sakura_core import (
    day_brief,
    goal_files,
    job_delivery,
    job_devices,
    job_search,
    owner_memory,
    owner_permissions,
    preparation,
)
from sakura_core.autonomy import Outcome, Step
from sakura_core.autonomy.reports import snapshot
from sakura_core.job_requests import MOSCOW, SOURCES
from sakura_core.owner_profile import DEVICE, safe
from sakura_core.ru_numbers import digits_in

_LABEL = {"daily": "сводка", "schedule": "расписание", "deadlines": "сроки", "health": "нагрузка",
          "wait_file": "ожидание файла", "pause": "таймер", "remind": "напоминание",
          "agenda": "план дня", "dossier": "отчёт проекта",
          "lesson": "ближайшее занятие",
          "project": "заметки", "materials": "материалы", "search": "поиск", "alternate": "запасной поиск"}
_NEEDS = {"health": "pc.health", "materials": "documents.search", "search": "documents.search",
          "wait_file": "documents.search",
          "lesson": "documents.search",
          "alternate": "documents.search"}
_KINDS = {"сводка": "daily", "сводка дня": "daily", "сроки": "deadlines", "проверь сроки": "deadlines",
          "расписание": "schedule", "нагрузка": "health", "проверь нагрузку": "health",
          "заметки проекта": "project", "материалы проекта": "materials"}
_HELP = "Пример — /plan @pc найди смету или договор, затем сводка в PDF. До 8 заданий и 16 шагов."
_THEN = re.compile(r"\s*[,;]?\s+(?:(?:а|и)\s+)?(?:затем|потом|после этого)\s+", re.IGNORECASE)
_TIMER = re.compile(r"(?:подожди|через) (\d{1,3}|[а-яё]+(?: [а-яё]+){0,2}) минут[уы]?(?:[,;]?\s+(.+))?", re.IGNORECASE)
_FILE = re.compile(r'[^\\/:*?"<>|@\n]{1,140}\.([a-z0-9]{2,5})', re.IGNORECASE)
_DELIVER = re.compile(
    r"(?:пришли|скинь|отправь) (?:мне(?: (?:его|её|ее|файл|документ))?|(?:его|её|ее|файл|документ) мне)"
    r"(?: в (?:telegram|телеграм|телегу))?( в (?:pdf|пдф))?[.!]?", re.IGNORECASE,
)
_AND_SEND = re.compile(r"((?:найди|дождись) .+?)(?:,? и |, )((?:пришли|скинь|отправь) .+)", re.IGNORECASE)


def _lookup(text, default=""):
    source = default
    for prefix, value in SOURCES.items():
        if text.casefold().startswith(prefix + " ") or text.casefold() == prefix:
            source, text = value, text[len(prefix):].strip()
            break
    if not text or len(text) > 180 or text.startswith(("@", "/")):
        raise ValueError(_HELP)
    return {"query": text, **({"source": source} if source else {})}


def _stage(text):
    """Запятые разрешают сменить порядок, внутри одного этапа повторные отчёты объединяем."""
    tasks = []
    for part in re.split(r"[,;]|\s+и ещё\s+", text, flags=re.IGNORECASE):
        part = part.strip().rstrip(".!")
        label = part.casefold()
        pdf = label.endswith((" в pdf", " в пдф"))
        base = label[:-6].strip() if pdf else label
        base = re.sub(r"^(?:подготовь|покажи|пришли|сделай)(?: мне)? ", "", base)
        if base in ("сводку", "сводку дня"):
            base = "сводка"
        if base in ("отчёт проекта", "отчет проекта"):
            task = {"kind": "dossier", "pdf": pdf}
        elif base == "план дня":
            task = {"kind": "agenda", "pdf": pdf}
        elif kind := _KINDS.get(base):
            if pdf and kind not in {"daily", "schedule", "deadlines", "project"}:
                raise ValueError(_HELP)
            task = {"kind": kind, "pdf": pdf}
        elif m := re.fullmatch(r"напомни(?: мне)? (.{1,180})", part, re.IGNORECASE):
            task = {"kind": "remind", "text": m[1]}
        elif m := re.fullmatch(r"дождись нового (?:файла|документа) по описанию (.+)", part, re.IGNORECASE):
            query = m[1].strip()
            if not 2 <= len(query) <= 180 or query.startswith(("@", "/")) or not any(c.isalpha() for c in query):
                raise ValueError("Укажи короткое описание нового файла.")
            task = {"kind": "wait_file", "query": query, "recent": True, "description": True}
        elif m := re.fullmatch(r"дождись (обновления |нового )?(?:файла|документа) (.+)", part, re.IGNORECASE):
            name = m[2].strip(" «»")
            match = _FILE.fullmatch(name)
            if not match or match[1].lower() not in job_devices.EXTENSIONS or name.startswith("."):
                raise ValueError("Для ожидания нужно точное имя с расширением, например План.docx.")
            task = {"kind": "wait_file", "query": name}
            if m[1]:
                task["recent"] = True
        elif m := re.fullmatch(r"найди (.+)", part, re.IGNORECASE):
            variants = [v.strip() for v in re.split(r"\s+или\s+", m[1], flags=re.IGNORECASE)]
            if len(variants) > 2 or any(not v or len(v) > 180 or v.startswith(("@", "/")) for v in variants):
                raise ValueError(_HELP)
            tasks.append({"kind": "search", **_lookup(variants[0])})
            if len(variants) == 2:
                other = _lookup(variants[1], tasks[-1].get("source", ""))
                tasks.append({"kind": "alternate", **other, "after": len(tasks) - 1})
            continue
        else:
            raise ValueError(_HELP)
        if task not in tasks:
            tasks.append(task)
    return tasks


def _group(text):
    if re.match(r"найди ", text, re.IGNORECASE) and re.search(r"\bесли не найд[её]шь\b", text, re.IGNORECASE):
        pair = re.fullmatch(r"(найди [^,;]+?),? если не найд[её]шь,? (.+)", text, re.IGNORECASE)
        if not pair or len(primary := _stage(pair[1])) != 1:
            raise ValueError(_HELP)
        first = primary[0]
        action = pair[2]
        if m := re.fullmatch(r"повтори через (\d{1,3}|[а-яё ]{2,32}) минут[уы]?", action, re.IGNORECASE):
            minutes = digits_in(m[1])
            if not re.fullmatch(r"[1-9]\d{0,2}", minutes):
                raise ValueError(_HELP)
            fallback = {**first, "kind": "alternate", "delay": int(minutes) * 60}
        elif m := re.fullmatch(r"(?:поищи|найди) ([^,;]+)", action, re.IGNORECASE):
            fallback = {"kind": "alternate", **_lookup(m[1], first.get("source", ""))}
        elif m := re.fullmatch(r"напомни(?: мне)? ([^,;]{1,180})", action, re.IGNORECASE):
            fallback = {"kind": "remind", "text": m[1]}
        else:
            raise ValueError("После пустого поиска можно повторить его через несколько минут, поискать ещё или напомнить.")
        return [first, {**fallback, "after": 0, "conditional": True}]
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
    return _stage(text)


def _tasks(text):
    tasks = []
    stage = 0
    # Выдача всегда относится к единственному поиску предыдущего этапа.
    # Не превращаем текст напоминания или имя файла в новое действие.
    groups = []
    for group in _THEN.split(text):
        if pair := _AND_SEND.fullmatch(group):
            if not _DELIVER.fullmatch(pair[2]):
                raise ValueError("Можно отправить файл только в твой личный Telegram.")
            groups.extend(pair.groups())
        else:
            groups.append(group)
    for group in groups:
        if send := _DELIVER.fullmatch(group):
            previous = [task for task in tasks if task["stage"] == stage - 1]
            if (not previous or any(t["kind"] not in ("search", "alternate", "wait_file") or "deliver" in t
                                    for t in previous) or sum("after" not in t for t in previous) != 1):
                raise ValueError("Перед выдачей укажи один поиск или ожидание файла.")
            for task in previous:
                task["deliver"] = "pdf" if send[1] else "raw"
            continue
        if timer := _TIMER.fullmatch(group):
            minutes = digits_in(timer[1])
            if not re.fullmatch(r"[1-9]\d{0,2}", minutes):
                raise ValueError("Укажи время ожидания в минутах.")
            tasks.append({"kind": "pause", "seconds": int(minutes) * 60, "stage": stage})
            stage += 1
            if not timer[2]:
                continue
            group = timer[2]
        offset = len(tasks)
        for task in _group(group):
            if "after" in task:
                task["after"] += offset
            task["stage"] = stage
            tasks.append(task)
        stage += 1
    if tasks and tasks[-1]["kind"] == "pause":
        raise ValueError("Укажи действие после ожидания, например «через 10 минут напомни про расчёты».")
    if not 1 <= sum("after" not in t for t in tasks) <= 8 or len(tasks) > 16:
        raise ValueError(_HELP)
    return tasks


async def build(req):
    span = re.fullmatch(r"на ([1-9]|1\d|2[0-4]) (?:час|часа|часов) (.+)", req.arg, re.IGNORECASE)
    duration = int(span[1]) * 3600 if span else 7200
    tasks = _tasks(span[2] if span else req.arg)
    if sum(t.get("seconds", 0) + t.get("delay", 0) for t in tasks) >= duration:
        raise ValueError("Ожидание дольше срока плана. Увеличь срок, например /plan на 8 часов …")
    profile = await owner_memory.read()
    revision = ""
    if any(t["kind"] in {"project", "materials", "dossier"} for t in tasks):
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
    start = req.run_at or time.time()
    args = {"tasks": tasks, "device": target, "start": start, "until": start + duration,
            "revision": revision}
    if any("deliver" in t for t in tasks):
        args["rights"] = {k: v for k, v in (await owner_permissions.grants()).items() if k in {"send", "match"}}
    return [Step("goal.advance", args if i == 0 else {}) for i in range(len(tasks))]


def progress(job):
    tasks = job.steps[0].args["tasks"]
    done = {r["task"] for r in job.results}
    parts = {}
    for i, task in enumerate(tasks):
        if i not in done:
            label = f"{i + 1}. " + _LABEL[task["kind"]] + (" PDF" if task.get("pdf") else "")
            if task.get("source"):
                label += " во вложениях" if task["source"] == "mail" else " в синхронизируемых папках"
            if task.get("conditional"):
                label += " при пустой выдаче"
            if task.get("delay"):
                label += f" через {task['delay'] // 60} мин"
            if task.get("recent"):
                label += " по описанию с начала плана" if task.get("description") else " с новой датой изменения"
            if "deliver" in task:
                label += " и выдача " + ("PDF" if task["deliver"] == "pdf" else "файла")
            parts.setdefault(task.get("stage", 0), []).append(label)
    return "Осталось — " + " → ".join(", ".join(labels) for labels in parts.values())


async def revise(queue, owner, command):
    from sakura_core import errands

    number, position, query = command.split(" ", 2)
    index = int(position) - 1

    def update(job):
        if owner != config.MASTER_ID or errands.blocked() or job.steps[0].action != "goal.advance":
            return False
        args = job.steps[0].args
        if time.time() >= args["until"] or any(r["task"] == index for r in job.results):
            return False
        if not 0 <= index < len(args["tasks"]):
            return False
        task = args["tasks"][index]
        if task["kind"] not in {"search", "alternate", "wait_file"}:
            return False
        prefix = "дождись файла " if task["kind"] == "wait_file" else "найди "
        if task.get("description"):
            prefix = "дождись нового файла по описанию "
        parsed = _stage(prefix + query.strip())
        if len(parsed) != 1 or (parsed[0].get("source") and parsed[0]["source"] != task.get("source")):
            return False
        task["query"] = parsed[0]["query"]
        for later in args["tasks"]:
            if later.get("after") == index and later.get("delay"):
                later["query"] = task["query"]
                later["edited"] = True
        if "deliver" in task:
            task.pop("picked", None)
            task["edited"] = True
        return True

    if await queue.revise(owner, int(number), update):
        return f"Изменила поиск в пункте {position}. Для продолжения — /job resume {number}."
    return "Проверь номер плана и пункт поиска. Изменить можно только незавершённый поиск на паузе."


def _pick(tasks, results, device):
    ready, pending = [], []
    stage = min(task.get("stage", 0) for i, task in enumerate(tasks) if i not in results)
    for i, task in enumerate(tasks):
        if i in results or task.get("stage", 0) != stage:
            continue
        if "after" in task:
            if task["after"] not in results:
                continue
            if results[task["after"]] != "empty":
                return i, "skip"
        feature = _NEEDS.get(task["kind"])
        if task["kind"] in {"pause", "wait_file"}:
            pending.append(i)
        elif not feature:
            return i, "ready"
        elif job_devices.candidates(feature, device):
            ready.append(i)
        else:
            pending.append(i)
    if ready:
        return ready[0], "ready"
    for i in pending:
        if tasks[i]["kind"] == "pause":
            return i, "ready"
    for i in pending:
        if job_devices.candidates(_NEEDS[tasks[i]["kind"]], device):
            return i, "ready"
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
    if kind == "remind":
        return "Напоминаю по твоей просьбе\n" + task["text"]
    if kind == "agenda":
        return (await asyncio.to_thread(day_brief.collect, datetime.now(MOSCOW))).text
    if kind in {"project", "materials", "dossier"}:
        profile = await _profile(args["revision"])
        if not profile:
            return Outcome.fail("Проект или настройки изменились. Составь новый план.")
        if kind == "project":
            return owner_memory.checkpoint(profile)
        if kind == "dossier":
            day = await asyncio.to_thread(day_brief.collect, datetime.now(MOSCOW), profile)
            return owner_memory.checkpoint(profile) + "\n\n" + day.project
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
    scan = goal_files.search_args(args, task, query, until)
    if "session" in args:
        scan["sessions"] = [args["session"]]
    found = await job_search.scan(scan, job=job, guard=lambda: time.time() < until)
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
        if all(n in results or t.get("stage", 0) > task.get("stage", 0) for n, t in enumerate(tasks)):
            missing = [k for k, result in results.items() if result == "empty"
                       and not any(t.get("after") == k for t in tasks)]
            if missing:
                return Outcome.fail(f"Не нашла материалы по запросам — {len(missing)}. Дальнейшие шаги остановлены.")
        if len(results) == len(tasks):
            note = f"План выполнен. Результатов в Telegram — {list(results.values()).count('sent')}."
        data = {"task": i, "result": status}
        if any(t["kind"] == "pause" or t.get("delay") for t in tasks):
            data["at"] = time.time()
        return Outcome.done(data, note)

    if mode == "skip":
        return complete("skip", "Основной поиск дал результат, запасной не нужен.")
    if task.get("delay"):
        start = next(r["at"] for r in job.results if r["task"] == task["after"])
        remain = min(args["until"], start + task["delay"]) - time.time()
        if remain > 0:
            return Outcome.wait("Совпадений пока нет. Жду времени повторной проверки.", delay=max(1, int(remain)))
    if kind == "pause":
        start = max((r["at"] for r in job.results if tasks[r["task"]]["stage"] < task["stage"]),
                    default=args["start"])
        remain = min(args["until"], start + task["seconds"]) - time.time()
        if remain > 0:
            return Outcome.wait("Жду назначенного времени следующего шага.", delay=max(1, int(remain)))
        return complete("timer", "Таймер завершён.")
    chosen = goal_files.selected(job, i) if task.get("picked") else None
    value = chosen or await _read(job, task, args)
    if isinstance(value, Outcome):
        if value.data.get("empty"):
            if value.data.get("partial") and any(t.get("after") == i and t.get("conditional") for t in tasks):
                return await goal_files.pause(job, i, bot, "Проверены не все папки. Проверь доступ и продолжи план.")
            if "deliver" in task and not any(t.get("after") == i for t in tasks):
                return await goal_files.pause(job, i, bot, "Файл не найден. Следующие пункты пока не запускала.")
            return complete("empty", "Совпадений нет. Проверяю оставшиеся варианты.")
        if value.status == "unknown":
            # Команду на доставку ещё не отправляли. Неподтверждённое чтение можно повторить.
            return Outcome.wait(value.note + " Повторю проверку через минуту.", delay=60)
        return value
    label = _LABEL[kind]
    pdf = None
    if task.get("pdf"):
        from aiogram.types import BufferedInputFile
        try:
            data = await asyncio.to_thread(job_delivery.as_pdf, label.capitalize(), {"body": value})
            pdf = BufferedInputFile(data, filename=f"plan-{job.id}-{i + 1}.pdf")
        except Exception:  # noqa: BLE001 — отказ стороннего генератора до первой попытки отправки
            return Outcome.fail("Не удалось создать или проверить PDF. Отправки не было.")
    if kind in {"project", "materials", "dossier"} and not await _profile(args["revision"]):
        return Outcome.fail("Личная память изменилась. Поручение остановлено.")
    if not await job_search._active(job) or errands.blocked():
        return Outcome.wait("План приостановлен до отправки.", delay=5)
    if time.time() >= args["until"]:
        return Outcome.fail("Срок плана истёк до отправки. " + progress(job))
    if pdf is not None:
        sent = await bot.send_document(config.MASTER_ID, pdf)
        if not job_delivery.receipt(sent):
            return Outcome.unknown("Доставка PDF не подтверждена. Проверь личный чат.")
        return complete("sent", f"Готово — {label} в PDF.")
    buttons = None
    if isinstance(value, job_search.Found):
        if any(not job_devices.current(p) for p in value.peers):
            return Outcome.wait("Изменилось подключение ПК, обновлю список.")
        if "deliver" in task:
            result = await goal_files.deliver(job, i, bot, value, picked=chosen is not None)
            if result.status == "done":
                return complete("sent", "Файл доставлен в личный Telegram. Продолжаю план.")
            return result
        text, buttons = job_delivery.options(value.groups, value.partial)
        if value.diagnosis:
            text = value.diagnosis + "\n" + text
    else:
        text = value
    sent = await errands._send(bot, f"План №{job.id} · {label}\n{text}", buttons=buttons)
    if sent.status != "done":
        return sent
    return complete("sent", f"Готово — {label}. Продолжаю план.")
