"""Owner-only work flows. The voice path calls this only after a local intent match."""

from __future__ import annotations

import asyncio
import logging
import re
import threading
import time
from dataclasses import dataclass

from aiogram.exceptions import TelegramAPIError
from aiohttp import ClientError

import config
from memory import worklog
from sakura_core import documents as docs
from sakura_core import work_reports as reports
from sakura_core.work_requests import Request, parse

log = logging.getLogger("sakura.work")
HELP = (
    "Пришли документ в личный чат или укажи данные после двоеточия.\n"
    "«Сделай Excel с суммой: Имя;Часы\\nИра;4\\nЛев;5»\n"
    "«Сделай Word на тему планирования» — черновик с помощью модели.\n"
    "«Список задач в Excel», «Отчёт МУИВ в PDF», «Теперь в Word», "
    "«Покажи файл №5», «Пришли файл №5», «Обнови отчёт №5».\n"
    "/work — история, /muiv — сохранённые результаты, /muiv_sync — сверка через ПК.\n"
    "Вложения до 4 МиБ. Выдача до 30 дней и 32 МиБ. /work_erase_confirm удалит журнал "
    "работы, оценки и вложения на сервере."
)
_LOCK = threading.Lock()


@dataclass
class Reply:
    message: str
    document: dict | None = None


def _save(owner, device, kind, title, ext, data, parent=None, *, source=None):
    name = source or f"sakura-{kind.split('/')[0]}.{ext}"
    job = worklog.record(
        owner,
        kind,
        device,
        title,
        "Сохранён файл",
        parent=parent,
        name=name,
        content=data,
    )
    return {"id": job, "name": name, "content": data}


def _prior(owner, req):
    ref = req.number
    if not ref and "отчет" in req.text:
        ref = next(
            (
                j["id"]
                for j in worklog.history(owner, 1000)
                if j["kind"].startswith("report/")
            ),
            None,
        )
        if not ref:
            raise ValueError("Не нашла сохранённого отчёта. Назови источник данных.")
    if not ref and "предыдущ" in req.text:
        latest = worklog.artifact(owner)
        ref = next(
            (
                j["parent"]
                for j in worklog.history(owner, 1000)
                if latest and j["id"] == latest["id"]
            ),
            None,
        )
        if not ref:
            raise ValueError("Не нашла предыдущей версии. Уточни номер файла.")
    saved = worklog.artifact(owner, ref)
    if not saved:
        raise ValueError(
            "Файл не найден или срок хранения истёк. Пришли его в личный чат заново."
        )
    return saved


def _table(text):
    lines = text.replace("\\n", "\n").splitlines()
    if not lines:
        return []
    delim = next((x for x in (";", "\t", "|", ",") if x in lines[0]), None)
    if not delim:
        return [[line] for line in lines]
    import csv

    rows = [
        [x.strip() for x in row]
        for row in csv.reader(lines, delimiter=delim, strict=True)
        if row
    ]
    if not rows or any(len(row) != len(rows[0]) for row in rows):
        raise ValueError("У строк разное число столбцов.")
    return [rows[0]] + [[docs.number(x) for x in row] for row in rows[1:]]


def _edit(req, data):
    rows = data["rows"]
    cell = re.search(r"ячейк\w*\s+([a-z]{1,2})([1-9]\d*)", req.text)
    if cell and req.body:
        index = 0
        for char in cell[1]:
            index = index * 26 + ord(char) - 96
        i = int(cell[2]) - 1
        if i >= len(rows) or index > len(rows[i]):
            raise ValueError("Ячейка вне таблицы.")
        rows[i][index - 1] = docs.number(req.body)
    elif "замени" in req.text and "->" in req.body:
        old, new = (v.strip() for v in req.body.split("->", 1))
        if not old or old not in data["body"]:
            raise ValueError("Исходный текст не найден.")
        data["body"] = data["body"].replace(old, new)
    elif "добавь строк" in req.text and rows and req.body:
        new = _table(req.body)
        if any(len(r) != len(rows[0]) for r in new):
            raise ValueError("Число столбцов не совпадает.")
        rows.extend([[docs.number(x) for x in row] for row in new])
    elif "дополни" in req.text and req.body:
        data["body"] += "\n" + req.body
    else:
        raise ValueError(
            "Например «Измени ячейку B2: 5» или «Замени в документе: март -> апрель»."
        )


def _stats(data):
    rows = data["rows"]
    summary = [
        f"Строк с заголовком: {len(rows)}, символов текста: {len(data['body'])}."
    ]
    if rows:
        for i, col in enumerate(rows[0]):
            values = [docs.number(r[i]) for r in rows[1:] if i < len(r)]
            nums = [x for x in values if type(x) in (float, int)]
            if nums:
                summary.append(
                    f"{col} — сумма {sum(nums):g}, среднее {sum(nums) / len(nums):g}."
                )
    return " ".join(summary)[:750]


def _process(owner, device, req, upload=None):
    if req.op == "erase":
        worklog.forget(owner)
        return Reply(
            "Журнал работы и его копии файлов удалены. Сообщения и исходники у тебя сохранены."
        )
    if not worklog.enabled():
        return Reply("Запись на паузе. Возобнови её для работы с журналом и файлами.")
    parent = None
    ext = req.ext
    refresh = req.op == "refresh"
    if (
        req.op == "convert"
        and not req.number
        and re.fullmatch(r"(?:а )?(?:теперь )?в [а-яa-z0-9]+", req.text)
    ):
        recent = next(
            (
                j
                for j in worklog.history(owner, 20)
                if j["name"] or j["kind"].startswith("preview/")
            ),
            None,
        )
        if recent and recent["kind"].startswith("preview/"):
            if time.time() - recent["stamp"] > 900:
                raise ValueError("Уточни, какой отчёт нужно выгрузить.")
            req = Request(recent["kind"].split("/", 1)[1], recent["title"], ext)
    kind = "file"
    title = "Документ"
    if req.op == "register":
        rows = (
            docs.read(*upload)["rows"]
            if upload
            else docs.file_reader.check_table(_table(req.body))
        )
        if len(rows) < 2:
            raise ValueError("Нужны заголовки и хотя бы одна строка данных.")
        cols = [str(x).strip() for x in rows[0]]
        if (
            not all(cols)
            or len(set(cols)) != len(cols)
            or any(len(r) != len(cols) for r in rows)
        ):
            raise ValueError("Проверь заголовки и ширину таблицы.")
        entries = {}
        for r in rows[1:]:
            key = str(r[0]).strip()
            if not key or key in entries:
                raise ValueError("В первом столбце нужны уникальные идентификаторы.")
            entries[key] = {
                "values": dict(zip(cols, (docs.number(x) for x in r))),
                "key": cols[0],
                "columns": cols,
            }
        current = worklog.records(owner, "table", req.text)
        if current and set(current[0]["values"]) != set(cols):
            raise ValueError("Заголовки изменились. Уточни название журнала.")
        if current and current[0]["key"] != cols[0]:
            raise ValueError("Изменился ключевой столбец.")
        worklog.update(owner, "table", req.text, entries.items())
        worklog.record(
            owner, "dataset", device, req.text, f"Сверено строк {len(entries)}"
        )
        return Reply(
            f"Журнал «{req.text}». Сверено строк {len(entries)} по столбцу «{cols[0]}»."
        )
    if req.op == "upload":
        name, raw = upload
        data = docs.read(name, raw)
        source = _save(
            owner, device, "upload", name, name.rsplit(".", 1)[-1], raw, source=name
        )
        parent = source["id"]
        if not ext:
            return Reply(
                f"Сохранила файл №{parent}. {_stats(data)} Скажи «Теперь в PDF» или «Покажи файл №{parent}»."
            )
    elif req.op in ("resend", "inspect", "edit", "convert", "refresh"):
        saved = _prior(owner, req)
        parent = saved["id"]
        if req.op == "resend":
            return Reply(f"Файл №{parent}.", saved)
        if req.op == "refresh":
            if not saved["kind"].startswith("report/"):
                raise ValueError(
                    "Это обычный файл. Пришли изменения или уточни источник нового отчёта."
                )
            ext = ext or saved["name"].rsplit(".", 1)[-1]
            req = Request(saved["kind"].split("/", 1)[1], saved["title"], ext)
        else:
            data = docs.read(saved["name"], saved["content"])
            if req.op == "inspect":
                return Reply(
                    f"№{parent}. {_stats(data)}\n"
                    + "\n".join(docs.lines(**data))[:1800]
                )
            if req.op == "edit":
                ext = ext or saved["name"].rsplit(".", 1)[-1]
                _edit(req, data)
            elif saved["kind"].startswith("report/"):
                kind = saved["kind"]
    elif req.op == "new":
        data = {"rows": [], "body": req.body}
        if ext in ("xlsx", "csv") or (";" in req.body and "\n" in req.body):
            data = {"rows": _table(req.body), "body": ""}
    if req.op in reports.BUILDERS:
        title, rows = reports.BUILDERS[req.op](owner, req.text)
        if not ext:
            scope = (
                f"профиль {rows[1][10]} "
                if req.op == "study" and "профил" not in req.text
                else ""
            )
            worklog.record(
                owner, "preview/" + req.op, device, scope + req.text, "Просмотр"
            )
            return Reply(reports.preview(title, rows))
        data = {"body": "", "rows": rows}
        kind = "report/" + req.op
    highlight = None
    if ext == "xlsx":
        threshold = re.search(r"больше\s+(\d+)", req.text)
        if threshold and data["rows"]:
            cols = [
                i
                for i, x in enumerate(data["rows"][0], 1)
                if str(x).lower() in req.text
                or ("пропус" in str(x).lower() and "пропус" in req.text)
            ]
            if not cols and len(data["rows"][0]) == 2:
                cols = [2]
            if len(cols) != 1:
                raise ValueError("Укажи название столбца для выделения.")
            highlight = (cols[0], int(threshold[1]))
    blob = docs.render(
        ext,
        title,
        **data,
        total="сумм" in req.text or "итогом" in req.text,
        chart="график" in req.text or "диаграмм" in req.text,
        highlight=highlight,
    )
    recipe = req.text
    if kind.startswith("report/"):
        if req.op == "convert":
            recipe = saved["title"]
        elif req.op == "study" and "профил" not in recipe:
            recipe = f"профиль {rows[1][10]} " + recipe
    doc = _save(owner, device, kind, recipe, ext, blob, parent)
    note = (
        " Это новая версия по содержимому. Оформление и формулы исходника не переносятся."
        if parent and not refresh
        else ""
    )
    return Reply(f"Подготовила файл №{doc['id']}.{note}", doc)


async def _sync():
    from sakura_core import browser_step, proto_mobile, proto_v2

    if not await asyncio.to_thread(worklog.enabled):
        return Reply("Запись на паузе.")
    try:
        device, ws = proto_mobile._pick_target_pc("auto")
    except proto_v2.V2Error:
        return Reply(
            "Для сверки нужен подключённый ПК. Сохранённые оценки доступны по /muiv."
        )
    text, ok = await browser_step.start("Сверка МУИВ", ws, device, inventory=True)
    return Reply(
        "Сверяю доступные карточки МУИВ без начала попыток. Итог пришлю в Telegram."
        if ok
        else text
    )


def _process_locked(owner, device, req, upload):
    # Cancelling a voice turn cannot cancel an already-running worker thread.
    with _LOCK:
        return _process(owner, device, req, upload)


async def handle(req, device, bot, upload=None):
    owner = str(config.MASTER_ID)
    try:
        if req.op == "help":
            return HELP
        if req.op == "private":
            return "Документы выдаю только владельцу в личном чате."
        if req.op == "erase" and device != "telegram":
            return "Удалить журнал можно только в личном чате владельца."
        if req.op == "sync":
            return (await _sync()).message
        if req.op == "draft":
            if not await asyncio.to_thread(worklog.enabled):
                return "Запись на паузе."
            from sakura_core.llm import generate

            prose = await generate(
                req.text,
                system="Напиши текст документа по запросу, без команд и разметки. "
                "Не выдумывай личные данные или факты о пользователе.",
                max_tokens=1500,
                timeout=12,
            )
            if not prose:
                return "Не удалось получить черновик. Можно передать готовый текст после двоеточия."
            req = Request("new", req.text, req.ext, prose)
        reply = await asyncio.to_thread(_process_locked, owner, device, req, upload)
        if not reply.document:
            return reply.message
        from aiogram.types import BufferedInputFile

        doc = reply.document
        try:
            await asyncio.wait_for(
                bot.send_document(
                    config.MASTER_ID,
                    BufferedInputFile(doc["content"], filename=doc["name"]),
                ),
                25,
            )
        except (TelegramAPIError, ClientError, OSError) as exc:
            log.warning("Document delivery failed: %s", type(exc).__name__)
            await asyncio.to_thread(worklog.delivered, owner, doc["id"], False)
            return (
                f"Не удалось подтвердить доставку. Повтори «Пришли файл №{doc['id']}»."
            )
        await asyncio.to_thread(worklog.delivered, owner, doc["id"], True)
        return reply.message + " Отправила в личный Telegram."
    except ValueError as exc:
        return str(exc)[:300]
    except Exception as exc:  # noqa: BLE001 - shield the voice loop from third-party renderers
        log.warning("Work request failed: %s", type(exc).__name__)
        return "Не удалось завершить операцию. Проверь формат, размер файла и доступность журнала."


async def receive(message, bot):
    import io

    doc = message.document
    if message.chat.type != "private" or message.chat.id != config.MASTER_ID:
        return
    name = re.split(r"[/\\]", doc.file_name or "")[-1]
    if (
        not name
        or len(name) > 150
        or "." not in name
        or name.rsplit(".", 1)[-1].lower() not in docs.file_reader.READABLE
        or not doc.file_size
        or doc.file_size > worklog.MAX_FILE
        or re.search(r"[\x00-\x1f\u202a-\u202e]", name)
    ):
        await message.answer(
            "Поддерживаю TXT, MD, JSON, CSV, XLSX, DOCX, PDF и PPTX до 4 МиБ."
        )
        return
    target = io.BytesIO()
    try:
        await bot.download(doc, destination=target, timeout=15)
    except (TelegramAPIError, ClientError, OSError) as exc:
        log.warning("Attachment download failed: %s", type(exc).__name__)
        await message.answer("Не удалось скачать вложение.")
        return
    req = parse(message.caption or "", upload=True) or Request("upload", "")
    if req.op not in ("upload", "register"):
        req = Request("upload", "")
    answer = await handle(req, "telegram", bot, (name, target.getvalue()))
    await message.answer(answer, parse_mode=None)
