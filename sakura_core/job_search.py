"""Поиск, уточнение и выдача владельцу. Пути, файлы и токены ПК не сохраняются в очереди."""
from __future__ import annotations

import asyncio
import re
import time
from dataclasses import dataclass

import config
from sakura_core import job_delivery as delivery
from sakura_core import job_devices as devices
from sakura_core import owner_permissions
from sakura_core.autonomy import Outcome, Step


@dataclass
class Found:
    peers: list
    groups: list
    partial: bool
    expires: float
    diagnosis: str = ""
    manual: bool = False


@dataclass
class Context:
    query: str
    device: str
    sessions: list
    expires: float
    semantic: bool = False
    source: str = ""


_last: dict[int, Context] = {}
_prepared: dict[tuple[str, int], Found] = {}


def clear():
    from sakura_core import goal_files
    goal_files.clear()
    _last.clear()
    _prepared.clear()


def _expire():
    for table in (_last, _prepared):
        for key, entry in list(table.items()):
            if entry.expires <= time.monotonic():
                table.pop(key, None)


def _remember(args, peers):
    _expire()
    _last[config.MASTER_ID] = Context(args["query"], args["device"], [p.session for p in peers],
                                      time.monotonic() + 600, bool(args.get("semantic")), args.get("source", ""))


def refine(text):
    """Уточнение ограничено исходными подключениями и никогда не означает согласие на отправку."""
    _expire()
    ctx = _last.get(config.MASTER_ID)
    if not ctx:
        raise ValueError("Нет недавнего поиска. Начни с /find_doc и уточни результат в течение 10 минут.")
    if text.casefold().startswith("вместо "):
        query = text[7:].strip()
    elif text.casefold().startswith("без "):
        query = ctx.query + " -«" + text[4:].strip(" «»") + "»"
    else:
        query = ctx.query + " " + text
    if not 1 <= len(query) <= 360 or not query.isprintable():
        raise ValueError("Сократи запрос или начни новый поиск через /find_doc.")
    return [Step("documents.search", {"query": query, "device": ctx.device, "sessions": ctx.sessions,
                                      "semantic": ctx.semantic, **({"source": ctx.source} if ctx.source else {}),
                                      "until": time.time() + ctx.expires - time.monotonic()})]


def _peers(args):
    peers = devices.candidates("documents.search", args["device"])
    if "sessions" in args:
        peers = [p for p in peers if p.session in args["sessions"]]
    return peers


_RECOVERY = {
    "model_unavailable": "Модель недоступна",
    "invalid_query": "Для модели нужно описание",
    "busy": "Модель занята",
    "no_results": "По смыслу совпадений нет",
}


async def _search_peer(peer, query, semantic, allowed, after=None, source=""):
    """Смена способа чтения только на исходном подключении. Не повторять неизвестные ошибки."""
    if not await allowed(peer):
        return None, ""
    if source:
        return await devices.request(peer, "documents.source", source + " " + query), ""
    if after is not None:
        return await devices.request(peer, "documents.recent", f"{after} {query}"), ""
    if not semantic:
        return await devices.request(peer, "documents.search", query), ""
    if "documents.semantic" not in peer.features:
        reason = "На ПК поиск по смыслу выключен"
    else:
        reply = await devices.request(peer, "documents.semantic", query)
        if not reply:
            return None, ""
        key = reply.get("reason")
        if devices.success(reply) or not isinstance(key, str) or key not in _RECOVERY:
            return reply, _coverage(reply)
        reason = _RECOVERY[key]
    if not await allowed(peer):
        return None, ""
    return await devices.request(peer, "documents.search", query), reason + ". Проверила обычным поиском."


def _coverage(reply):
    if reply.get("visual") is False:
        return "На ПК поиск только по тексту, подписям и OCR."
    if reply.get("text") is False:
        return "На ПК подключён только поиск по изображению."
    return ""


async def scan(args, *, replayable=False, job=None, guard=None):
    from sakura_core import errands
    peers = _peers(args)
    if guard is not None and not guard():
        return Outcome.fail("Условия поиска изменились. Повтори запрос.")
    watch = args.get("watch")
    if "sessions" in args and (len(peers) != len(args["sessions"]) or time.time() >= args["until"]):
        return Outcome.fail("Подключение для уточнения изменилось или истёк срок. Повтори /find_doc.")
    if time.time() >= args["until"]:
        return Outcome.fail("За два часа не нашла файл" if watch else "Истекло время ожидания ПК")
    if not peers:
        return Outcome.wait("Жду ПК с разрешёнными папками и подключением Noise")
    if len(peers) > 4:
        return Outcome.fail("Подключено больше четырёх ПК. Укажи нужный, например /find_doc @pc экономика")
    if errands.blocked():
        return Outcome.wait("Поиск приостановлен настройками приватности", delay=60)
    owner = config.MASTER_ID
    expires = time.monotonic() + 540
    semantic = bool(args.get("semantic"))

    async def allowed(peer):
        return ((job is None or await _active(job)) and not errands.blocked() and owner == config.MASTER_ID
                and (guard is None or guard())
                and time.time() < args["until"] and devices.current(peer))

    async def additional(peer):
        if await allowed(peer):
            return await devices.request(peer, "documents.semantic", args["query"])
        return None

    after = args.get("modified_after")
    if after is not None and any("documents.recent" not in p.features for p in peers):
        return Outcome.fail("Обнови клиент ПК для поиска новых версий файлов.")
    source = args.get("source", "")
    if source and (source not in ("mail", "sync") or any("documents.source" not in p.features for p in peers)):
        return Outcome.fail("Выбери ПК с настроенными источниками поиска через /find_in @pc.")
    results = await asyncio.gather(*(_search_peer(p, args["query"], semantic, allowed, after, source) for p in peers))
    notes = list(dict.fromkeys(note for _, note in results if note))
    replies = [reply for reply, _ in results]
    partial = any(reply and reply.get("partial") is not False for reply in replies)
    # Не подменять ожидание конкретного файла и поиск по полному имени похожим результатом.
    manual = semantic or bool(source)
    if (not source and after is None and not semantic and not watch and not re.search(r'\.\w{1,8}[»"]?$', args["query"])
            and all(r and not devices.success(r) and r.get("files") == [] for r in replies)):
        retry = [i for i, p in enumerate(peers) if "documents.semantic" in p.features]
        if retry and await allowed(peers[retry[0]]) and all(devices.current(p) for p in peers):
            manual = True
            notes.append("Обычный поиск ничего не нашёл. Проверила по смыслу.")
            extra = await asyncio.gather(*(additional(peers[i]) for i in retry))
            for i, reply in zip(retry, extra, strict=True):
                if reply and devices.success(reply):
                    replies[i] = reply
                elif reply and reply.get("reason") in ("model_unavailable", "busy", "invalid_query"):
                    notes.append(_RECOVERY[reply["reason"]] + ".")
                else:
                    replies[i] = reply
                if reply and (note := _coverage(reply)):
                    notes.append(note)
    diagnosis = " ".join(dict.fromkeys(notes))
    if source:
        diagnosis = ("Вложения сохранённых писем. Дата относится к файлу письма."
                     if source == "mail" else "Локальные копии в синхронизируемых папках.")
    if job is not None and not await _active(job):
        return Outcome.wait("Поиск приостановлен до выдачи результатов", delay=5)
    if errands.blocked() or owner != config.MASTER_ID or (guard is not None and not guard()):
        return Outcome.fail("Поиск остановлен из-за изменения настроек приватности")
    groups = []
    error = None
    for peer, reply in zip(peers, replies, strict=True):
        if not reply or not devices.current(peer):
            error = Outcome.unknown("ПК не подтвердил поиск")
            continue
        items = reply.get("files")
        partial |= reply.get("partial") is not False
        if not devices.success(reply):
            if items != []:
                error = Outcome.fail("ПК отклонил поиск. Проверь папки и описание")
            continue
        if (not isinstance(items, list) or not 1 <= len(items) <= 3
                or not all(devices.valid_offer(item) for item in items)
                or any(("documents.fetch_part" if item["size"] > devices.CHUNK_SIZE else "documents.fetch")
                       not in peer.features for item in items)):
            error = Outcome.fail("Не удалось проверить список файлов")
            continue
        original_count = len(items)
        if after is not None:
            items = [item for item in items if after < item["mtime"] <= int(time.time())]
        if args.get("exact_name"):
            items = [item for item in items if item.get("exact") is True
                     and item["name"].casefold() == args["query"].casefold()]
        partial |= len(items) != original_count
        if items:
            groups.append((peer, items))
    if not groups:
        if watch and (error is None or error.status == "unknown"):
            return Outcome.wait("Совпадений пока нет, проверю ещё раз" if not error else "Жду ответа от ПК",
                                delay=min(180, max(1, int(args["until"] - time.time()))))
        if error:
            if replayable and error.status == "unknown":
                # Повторяет только шаг чтения, с лимитом и задержкой в Queue.
                return Outcome.retry("ПК не подтвердил поиск")
            return error
        if guard is None:
            _remember(args, peers)
        reason = "Совпадений нет в проверенной части папок" if partial else "Подходящих документов нет"
        note = (diagnosis + " " + reason + ".").strip()
        if guard is None:
            note += " Уточни через /refine вместо отчёт за май."
        return Outcome("failed", {"empty": True, **({"partial": True} if partial else {})}, note)
    return Found(peers, groups, partial or error is not None, expires, diagnosis, manual)


async def present(args, found, bot, reason="", *, job=None):
    from sakura_core.errands import _send
    if job is not None and not await _active(job):
        return Outcome.wait("Передача остановлена до выдачи результатов", delay=5)
    _remember(args, found.peers)
    text, buttons = delivery.options(found.groups, found.partial)
    hint = "\nУточнить в течение 10 минут — /refine за май, /refine без черновика или /refine вместо смета."
    if reason:
        text = reason + "\n" + text
    if found.diagnosis:
        text = found.diagnosis + "\n" + text
    result = await _send(bot, text + hint, buttons=buttons)
    if result.status == "done":
        return Outcome.done(result.data, (found.diagnosis + " Варианты в Telegram. Нажми кнопку под списком").strip())
    return result


async def locate(job, args):
    _expire()
    found = await scan(args, replayable=True, job=job)
    if isinstance(found, Outcome):
        return found
    if job.owner != str(config.MASTER_ID):
        return Outcome.fail("Владелец изменился")
    _prepared[job.owner, job.id] = found
    total = sum(len(items) for _, items in found.groups)
    return Outcome.done({"count": total}, f"Найдено вариантов — {total}. Проверяю условия выдачи")


def _scope(found, query):
    if found.manual or found.partial or len(found.groups) != 1 or len(found.groups[0][1]) != 1:
        return None
    item = found.groups[0][1][0]
    if item.get("match") in ("по смыслу", "по изображению"):
        return None
    name = item["name"].lower()
    value = query.strip().lower()
    if item.get("exact") is True and any(
        value == prefix + variant for prefix in ("", "файл ", "документ ")
        for variant in (name, f"«{name}»", f'"{name}"')
    ):
        return "send"
    if (item.get("strong") is True and name.rsplit(".", 1)[-1] not in devices.IMAGES
            and len(set(re.findall(r"[а-яёa-z]{4,}", value))) >= 2):
        return "match"
    return None


async def _active(job):
    from sakura_core.errands import queue
    current = await queue().get(job.owner, job.id)
    return (current is not None and current.index == job.index and current.status == "running"
            and not current.pause_requested
            and current.steps == job.steps and job.owner == str(config.MASTER_ID))


async def finish(job, args, settings, bot):
    _expire()
    found = _prepared.pop((job.owner, job.id), None)
    if not found or any(not devices.current(p) for p in found.peers):
        # При потере списка, смене подключения или рестарте выбор всегда остаётся владельцу.
        fresh = await scan(args, job=job)
        if isinstance(fresh, Outcome):
            return fresh
        return await present(args, fresh, bot, "Обновила список после перерыва. Проверь, какой файл нужен.", job=job)
    scope = _scope(found, args["query"])
    grant = settings["rights"].get(scope)
    if not scope or not grant:
        if found.manual:
            reason = "Результат поиска по смыслу нужно выбрать вручную."
        elif not scope:
            reason = "Для автоотправки нужен один проверенный результат по полному поиску."
        else:
            reason = "Для этой выдачи требуется выбор владельца."
        return await present(args, found, bot, reason, job=job)
    pdf = settings["format"] == "pdf"

    async def review(result, reason):
        return await present(args, result, bot, reason, job=job)

    return await transfer(job, args, found, scope, grant, pdf, bot, review)


async def transfer(job, args, found, scope, grant, pdf, bot, review, *, selected=False):
    """Единая проверка чтения, разрешения и квитанции для одиночной выдачи и плана."""
    from aiogram.types import BufferedInputFile

    from sakura_core import errands

    peer, (item,) = found.groups[0]
    if pdf and not delivery.convertible(item):
        return await review(found, "Текстовый PDF для этого формата или размера недоступен.")

    def valid():
        return (not errands.blocked() and job.owner == str(config.MASTER_ID)
                and time.monotonic() < found.expires and time.time() < args["until"]
                and {p.session for p in _peers(args)} == {p.session for p in found.peers})

    async def permitted():
        return (valid() and await _active(job)
                and (selected or (grant and (await owner_permissions.grants()).get(scope) == grant))
                and valid())

    if not await permitted():
        if not valid():
            return Outcome.fail("Изменились условия поиска. Повтори запрос.")
        return await review(found, "Разрешение изменилось. Нужен ручной выбор.")
    name = item["name"]
    try:
        async with asyncio.timeout(65):
            raw = await devices.download(peer, item, allowed=valid)
            if pdf:
                raw = await asyncio.to_thread(delivery.convert, name, raw)
                name = name.rsplit(".", 1)[0] + ".pdf"
    except Exception:  # noqa: BLE001 — сбой чтения или конвертации, отправки ещё не было
        if not valid() or not await _active(job):
            return Outcome.wait("Передача остановлена до отправки файла.", delay=5)
        fresh = await scan(args, job=job)
        if isinstance(fresh, Outcome):
            if args.get("watch") and fresh.status == "waiting":
                return fresh
            return Outcome.fail("Не удалось повторно проверить файл. Повтори поиск.")
        return await review(fresh, "Не удалось проверить или обработать файл. Обновила список.")
    if not await permitted():
        if not await _active(job):
            return Outcome.wait("Передача приостановлена до отправки файла.", delay=5)
        return Outcome.fail("Права, настройки или подключение изменились. Файл не отправлен.")
    try:
        sent = await bot.send_document(config.MASTER_ID, BufferedInputFile(raw, filename=name))
        if delivery.receipt(sent):
            return Outcome.done({"message_id": sent.message_id}, "Отправила проверенный файл в личный Telegram")
    except Exception:  # noqa: BLE001 — при неоднозначной доставке никогда не повторяем
        return Outcome.unknown("Доставка прервалась без подтверждения. Проверь Telegram перед повтором.")
    return Outcome.unknown("Нет подтверждения доставки. Проверь Telegram перед повтором.")
