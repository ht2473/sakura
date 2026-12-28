"""Получение файла в многоэтапном плане. Кнопка выбирает конкретный результат одного шага."""
from __future__ import annotations

import secrets
import time
from dataclasses import dataclass
from datetime import datetime

import config
from sakura_core import job_delivery, job_devices, job_search
from sakura_core.autonomy import Outcome
from sakura_core.job_requests import MOSCOW


@dataclass(frozen=True)
class Option:
    owner: str
    job: int
    position: int
    index: int
    message: int
    result: job_search.Found


_options: dict[str, Option] = {}


def clear():
    _options.clear()


def _expire():
    for key, option in list(_options.items()):
        if (option.result.expires <= time.monotonic() or option.owner != str(config.MASTER_ID)
                or any(not job_devices.current(p) for p in option.result.peers)):
            _options.pop(key, None)


def _note(message):
    return f"Жду выбора файла в сообщении №{message}. Чтобы обновить список, продолжи план."


async def accept(queue, key, message):
    from sakura_core import errands

    _expire()
    choice = _options.get(key)
    owner = config.MASTER_ID
    if not choice or choice.message != message or errands.blocked():
        return "Выбор недоступен. Проверь план в /jobs."

    def select(job):
        if (job.steps[0].action != "goal.advance" or job.index != choice.index or job.note != _note(message)
                or owner != config.MASTER_ID or errands.blocked() or time.monotonic() >= choice.result.expires):
            return False
        args = job.steps[0].args
        if time.time() >= args["until"]:
            return False
        args["tasks"][choice.position]["picked"] = key
        return True

    if not await queue.revise(owner, choice.job, select, resume=True):
        return "План изменился или выбор уже принят. Проверь /jobs."
    return f"Выбор принят. Проверяю файл для плана №{choice.job}."


async def pause(job, position, bot, reason, found=None):
    """Пауза сохраняется в очереди. Сами варианты живут только в текущем сеансе."""
    from sakura_core import errands

    _expire()
    if not await job_search._active(job) or errands.blocked():
        return Outcome.wait("Передача остановлена до выбора.", delay=5)
    pending = {}
    rows = []
    lines = [f"План №{job.id}, пункт {position + 1}. {reason}"]
    if found:
        pdf = job.steps[0].args["tasks"][position].get("deliver") == "pdf"
        task = job.steps[0].args["tasks"][position]
        if task.get("source"):
            lines.append("Вложения сохранённых писем." if task["source"] == "mail" else "Синхронизируемая папка.")
        elif found.manual:
            lines.append("Похожие результаты по смыслу. Проверь, какой файл нужен.")
        if found.partial:
            lines.append("Часть папок или файлов недоступна.")
        for peer, items in found.groups:
            lines.append("ПК · " + peer.device[:64])
            for item in items:
                if pdf and not job_delivery.convertible(item):
                    continue
                key = secrets.token_hex(12)
                index = len(pending) + 1
                pending[key] = job_search.Found([peer], [(peer, [item])], found.partial, found.expires)
                date = datetime.fromtimestamp(item["mtime"], MOSCOW)
                lines.append(f'{index}. {item["name"]} · {date:%d.%m.%Y %H:%M} МСК · {item["size"]} Б')
                label = "Текст в PDF" if pdf else "Получить файл"
                rows.append([(f"{label} №{index} и продолжить", "pick:" + key)])
        if rows:
            lines.append("Нажми одну кнопку в течение 9 минут. После перезапуска обнови выбор через /jobs.")
        elif pdf:
            lines.append("Нет подходящего файла для текстового PDF.")
    lines.append(f"Для уточнения — /plan_edit {job.id} {position + 1} новый запрос и /job resume {job.id}.")
    sent = await errands._send(bot, "\n".join(lines), buttons=job_delivery.keyboard(rows) if rows else None)
    if sent.status != "done":
        return sent
    message = sent.data["message_id"]
    for key, result in pending.items():
        while len(_options) >= 150:
            _options.pop(next(iter(_options)))
        _options[key] = Option(job.owner, job.id, position, job.index, message, result)
    note = _note(message) if rows else "Уточни запрос или продолжи для повторного поиска."
    return Outcome("paused", note=note)


def selected(job, position):
    _expire()
    task = job.steps[0].args["tasks"][position]
    choice = _options.pop(task.get("picked", ""), None)
    if choice and (choice.owner, choice.job, choice.position, choice.index) == (job.owner, job.id, position, job.index):
        return choice.result
    return None


def search_args(args, task, query, until):
    """Сохраняем условия ожидания при повторной проверке перед отправкой."""
    scan = {"device": args["device"], "until": until, "query": query,
            "watch": task["kind"] == "wait_file"}
    if task.get("source"):
        scan["source"] = task["source"]
    if scan["watch"]:
        scan["exact_name"] = not task.get("description")
        if task.get("recent"):
            scan["modified_after"] = int(args["start"])
    return scan


async def deliver(job, position, bot, result, *, picked):
    args = job.steps[0].args
    task = args["tasks"][position]
    scan = search_args(args, task, task["query"], args["until"])

    async def review(fresh, reason):
        return await pause(job, position, bot, reason, fresh)

    scope = job_search._scope(result, task["query"])
    grant = args.get("rights", {}).get(scope)
    if not picked and (not grant or "picked" in task or task.get("edited") or task.get("description")):
        return await review(result, "Проверь найденное перед отправкой.")
    return await job_search.transfer(job, scan, result, scope, grant, task["deliver"] == "pdf",
                                     bot, review, selected=picked)
