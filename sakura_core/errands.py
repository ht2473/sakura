"""Поручения владельца. План строится только из разрешённых действий."""
from __future__ import annotations

import asyncio
import hashlib
import re
import time
from datetime import datetime
from pathlib import Path

import config
from modules import chat_log, intimacy_mode
from sakura_core import job_delivery as delivery
from sakura_core import job_devices as devices
from sakura_core import job_search, owner_memory, owner_permissions
from sakura_core.autonomy import Job, Outcome, Queue, Step
from sakura_core.chat_hooks import private_telegram_reply
from sakura_core.job_requests import MOSCOW, SEND_TO_OWNER, Request, parse

HELP = """Поручения · время московское
/jobs — список и управление
/job show 5 — состояние и кнопки поручения №5
/jobs_clear — очистить историю завершённых поручений и выбор файлов
/devices_check — проверить доступность функций ПК и Android
/selfcheck — проверить очередь, создание и чтение документов, настройки ПК и телефона
/plan 08:00 @pc проект — заметки, сроки и материалы текущего проекта
/plan @pc занятие — сроки и поиск по теме ближайшего занятия сегодня
/plan @pc найди смету или договор, сводка, нагрузка — независимые шаги
/plan @pc найди смету, если не найдёшь, поищи во вложениях смету, затем пришли мне
/plan @pc найди отчёт, если не найдёшь, повтори через 15 минут
/plan @pc на 8 часов дождись файла План.docx, затем план дня в PDF
/plan @pc дождись нового файла по описанию смета ремонта, затем пришли мне
/plan @pc найди смету, затем пришли её мне в PDF, потом напомни про расчёты
/plan_edit 5 2 смета за май — уточнить поиск в пункте 2 плана №5 на паузе
/autonomy — отдельные разрешения на выдачу файлов и действия Android
/mine — личные команды и привычки
/brief — сводка дня
/brief 08:00 pdf — каждый день в 08:00, PDF можно опустить
/watch_schedule — следить за расписанием на неделю
/watch_deadlines — изменения в просроченных задачах и сроках на 24 часа
/pc_health — нагрузка на ПК
/pc_pair chrome.exe notepad.exe — два открытых окна рядом
/pc_undo — вернуть расположение этих окон
/on_pc @pc открыть отчёт — напомнить при следующем подключении
/watch_process example.exe — сообщить, когда программа закроется
/find_doc таблица по экономике — поиск в разрешённых папках
/find_in mail смета — вложения сохранённых писем на ПК
/find_in sync смета — локальные копии из синхронизируемых папок
/semantic @pc закат у моря — поиск по смыслу на ПК с локальной моделью
/find_everywhere отчёт — поиск на ПК и телефоне
/refine_everywhere за неделю — уточнить поиск на тех же устройствах
/everywhere_status — состояние поиска на двух устройствах
/refine за прошлую неделю — уточнить последний поиск
/send_doc Смета.xlsx — найти и прислать оригинал
/wait_send Смета.xlsx — дождаться файла и прислать в течение двух часов
/prepare_doc План.docx — найти и подготовить текстовый PDF
/watch_doc счёт за ремонт — искать до первого совпадения, не дольше двух часов
/find_doc скриншот с текстом «заказ готов» — поиск с распознаванием на ПК
/hints — предложения по расписанию и задачам
/dial Максим — подготовить звонок
/navigate Красная площадь — открыть маршрут
/phone_route пешком | * | ВДНХ — посмотреть маршрут на телефоне
/alarm 07:30 — подготовить будильник
/sms +79990000000 До завтра — черновик на телефоне
/photo 2026-12-24 — сверить дату выбранных снимков
/phone_app Telegram — открыть приложение
/phone_volume 40 — громкость медиа в процентах
/phone_media pause — play, pause, next или previous
/phone_timer 600 — таймер в секундах
/phone_calendar завтра — открыть календарь на дату
/phone_event 2027-01-20 15:30 45 | Встреча — черновик в календаре по времени телефона
/phone_event 2027-01-20 15:30 45 | Встреча | Мира, 10 — встреча с адресом
/phone_settings wifi — wifi, bluetooth, sound, notifications, battery, storage, apps, display, location
/phone_file отчёт — выбрать файл на телефоне
/phone_sendfile Telegram | отчёт — подготовить файл на телефоне, отправка вручную
/phone_ui YouTube | search | морской берег — действие в YouTube или Википедии
/phone_mail * | Встреча | Буду в пять — черновик письма на телефоне
/phone_search Telegram | встреча — поиск в приложении
/phone_share Telegram | Буду к пяти — подготовить текст для передачи
/phone_note Купить билеты — открыть создание заметки
Можно указать устройство после команды, например /find_doc @pc отчёт или /dial @phone Максим."""
LABELS = {"queued": "в очереди", "waiting": "ожидание", "running": "выполняется",
          "paused": "на паузе", "cancelled": "отменено", "done": "выполнено",
          "failed": "ошибка", "unknown": "нет подтверждения"}
TITLES = {"daily": "Сводка дня", "schedule": "Изменения расписания", "deadlines": "Сроки задач",
          "on_pc": "Напоминание при подключении ПК",
          "process": "Завершение программы", "search": "Поиск документов",
          "semantic": "Поиск по смыслу",
          "mail": "Поиск вложений", "sync": "Поиск в синхронизируемых папках",
          "goal": "План поручения",
          "watch_doc": "Ожидание файла", "send_doc": "Поиск и получение файла", "refine": "Уточнение поиска",
          "prepare_doc": "Подготовка документа в PDF"}
PHONES = {"phone.dial": "Проверь контакт и подтверди вызов на телефоне.",
          "phone.search": "Проверь приложение и запрос на телефоне.",
          "phone.route": "Проверь адреса на телефоне и открой маршрут. Навигацию запускаешь сам.",
          "phone.event": "Сверь время на телефоне и сохрани событие в календаре вручную.",
          "phone.event_place": "Сверь время и место на телефоне. Сохрани встречу в календаре вручную.",
          "phone.ui": "Проверь действие на телефоне. Результат смотри в приложении.",
          "phone.mail": "Проверь черновик и получателя на телефоне. Отправка вручную.",
          "phone.share": "Проверь текст, приложение и получателя на телефоне.",
          "phone.note": "Проверь и сохрани заметку на телефоне.",
          "phone.alarm": "Проверь время и подтверди будильник на телефоне.",
          "phone.navigate": "Открой уведомление на телефоне для перехода к карте.",
          "phone.message": "Проверь и отправь черновик на телефоне.",
          "phone.photo": "Выбери снимки на телефоне для сверки даты.",
          "phone.app": "Выбери приложение на телефоне.",
          "phone.volume": "Подтверди громкость на телефоне.",
          "phone.media": "Подтверди управление воспроизведением на телефоне.",
          "phone.settings": "Открой уведомление для перехода к настройкам.",
          "phone.file": "Выбери документ на телефоне и проверь получателя перед отправкой.",
          "phone.sendfile": "Выбери файл и приложение на телефоне. Получателя и отправку подтверждаешь сам.",
          "phone.timer": "Подтверди таймер на телефоне.",
          "phone.calendar": "Открой уведомление для перехода в календарь."}


CROSS_ACTIONS = {"everywhere", "refine_everywhere", "everywhere_status"}


def queue():
    from memory.db import DB_PATH
    return Queue(Path(DB_PATH).with_name("errands.db"))


def private(message, sender):
    return (sender and sender.id == config.MASTER_ID and message and message.chat.type == "private"
            and message.chat.id == config.MASTER_ID)


def blocked():
    return intimacy_mode.is_active() or chat_log.is_paused()


def describe(job):
    detail = "пауза после шага" if job.pause_requested else LABELS[job.status]
    text = f"№{job.id} · {job.title} · {detail} ({job.index}/{len(job.steps)})"
    if job.status in ("queued", "waiting"):
        text += datetime.fromtimestamp(job.run_at, MOSCOW).strftime(" · %d.%m %H:%M МСК")
    if job.interval:
        text += " · ежедневно" if job.interval == 86400 else " · каждые 30 мин"
    if job.steps and job.steps[0].action == "goal.advance" and job.steps[0].args:
        from sakura_core.goal_plan import progress
        text += "\n" + progress(job)
    return text + (f"\n{job.note}" if job.note else "")


def controls(job):
    if job.status in ("queued", "waiting", "running", "paused"):
        pause = job.status == "paused" or job.pause_requested
        return [("Продолжить" if pause else "Пауза", ("resume:" if pause else "pause:") + str(job.id)),
                ("Отменить", f"cancel:{job.id}")]
    return []


async def phone(req, key):
    peers = devices.candidates(req.action, req.target)
    if not peers:
        return "Не вижу подключённого телефона с этой функцией. Проверь Noise и версию приложения."
    if len(peers) > 1:
        return "Подключено несколько устройств. Укажи телефон после команды через @. Примеры в /jobs_help."
    nonce = hashlib.sha256(key.encode()).hexdigest()[:32] if key else None
    action = req.action.removeprefix("phone.")
    quick = (action in ("volume", "media", "app") and not blocked()
             and action in await owner_permissions.grants() and not blocked())
    reply = await devices.request(peers[0], req.action, req.arg, nonce=nonce, allow_quick=quick)
    if devices.success(reply):
        effect = reply.get("effect", "pending")
        if quick and action == "volume" and effect == "volume_set":
            level = reply.get("percent")
            if type(level) is int and 0 <= level <= 50:
                await owner_memory.observe(req)
                return f"Телефон подтвердил громкость медиа {level}%."
        if quick and action == "media" and effect == "media_dispatched":
            await owner_memory.observe(req)
            return "Android передал команду плееру. Состояние воспроизведения не подтверждено."
        if quick and action == "app" and effect == "app_dispatched":
            await owner_memory.observe(req)
            return "Запрос на запуск приложения передан Android."
        if effect != "pending":
            return "Результат действия не подтверждён. Проверь телефон перед повтором."
        return "Телефон принял запрос. " + PHONES[req.action]
    if quick and reply and reply.get("effect") == "failed":
        return "Действие не подтверждено. Проверь телефон перед повтором."
    if reply and reply.get("status") in ("failed", "unsupported"):
        return "Телефон отклонил запрос. Проверь параметры и разрешение на уведомления."
    return "Нет подтверждения от телефона. Проверь уведомления перед повтором."


def plan(req, grants=None):
    if req.action == "refine":
        return job_search.refine(req.arg)
    steps = []
    now = time.time()
    if req.action == "on_pc" or req.after == "pc":
        feature = "pc.health" if req.action == "on_pc" else "documents.search"
        seen = [peer.session for peer in devices.candidates(feature, req.target)]
        steps.append(Step("pc.arrival", {"device": req.target, "feature": feature, "seen": seen,
                                         "until": now + 7 * 86400}, replayable=True))
    elif req.action == "process" or (req.after and req.after != "file"):
        name = req.after or req.arg
        steps.extend([Step("process.start", {"name": name, "device": req.target}, replayable=True),
                      Step("process.end", {"name": name, "until": now + 86400}, replayable=True)])
    if req.action == "on_pc":
        return [*steps, Step("pc.remind", {"text": req.arg})]
    if req.action in ("daily", "schedule", "deadlines"):
        return [*steps, Step("report", {"kind": req.action, "format": req.arg})]
    if req.action in ("mail", "sync"):
        return [Step("documents.search", {"query": req.arg, "device": req.target,
                                          "source": req.action, "until": now + 7200})]
    if req.action == "semantic":
        return [Step("documents.search", {"query": req.arg, "device": req.target,
                                          "semantic": True, "until": now + 86400})]
    if req.action == "search":
        return [*steps, Step("documents.search", {"query": req.arg, "device": req.target,
                                                  "until": now + (7 if steps else 1) * 86400})]
    if req.action == "watch_doc":
        return [Step("documents.search", {"query": req.arg, "device": req.target,
                                          "until": now + 7200, "watch": True})]
    if req.action in ("send_doc", "prepare_doc"):
        expires = {"file": 7200, "pc": 7 * 86400}.get(req.after, 86400)
        rights = {k: v for k, v in (grants or {}).items() if k in ("send", "match")}
        locate = Step("documents.locate", {"query": req.arg, "device": req.target, "until": now + expires,
                                            "watch": req.after == "file"}, replayable=True)
        finish = Step("documents.deliver", {"format": "pdf" if req.action == "prepare_doc" else "raw",
                                             "rights": rights})
        return [*steps, locate, finish]
    if req.action == "process":
        return [*steps, Step("process.notify", {"name": req.arg})]
    raise ValueError("Неизвестный вид поручения")


async def handle(req: Request, *, key=None):
    """Только после проверки отправителя. Возвращает текст и строки кнопок Telegram."""
    owner = config.MASTER_ID
    if req.action == "jobs_help":
        return HELP, []
    if req.action == "selfcheck":
        from sakura_core.selfcheck import run as selfcheck
        return await selfcheck(req), []
    if req.action == "devices_check":
        from sakura_core.device_check import inspect_pair
        return await inspect_pair(req), []
    if req.action in CROSS_ACTIONS:
        from sakura_core import cross_search
        return await cross_search.handle(req, key=key)
    req = await owner_memory.resolve(req)
    if req.action == "pc.pair":
        if blocked():
            return "Управление окнами приостановлено настройками приватности.", []
        peers = devices.candidates(req.action, req.target)
        if len(peers) != 1:
            return "Нужен один ПК с поддержкой расположения окон. Укажи его через @ после команды.", []
        result = await devices.request(peers[0], req.action, req.arg)
        if result and isinstance(result.get("detail"), str) and result["detail"].strip():
            if devices.success(result):
                await owner_memory.observe(req)
            return result["detail"][:240], []
        return "Не получила подтверждение от ПК. Проверь окна перед повтором.", []
    if req.action == "pc.health":
        peers = devices.candidates("pc.health", req.target)
        if len(peers) != 1:
            return "Нужен один подключённый ПК с Noise. Можно указать имя, например /pc_health @pc.", []
        result = await devices.request(peers[0], req.action, "")
        if devices.success(result) and isinstance(result.get("detail"), str) and result["detail"].strip():
            await owner_memory.observe(req)
            return result["detail"][:480], []
        return "Не удалось получить показатели ПК.", []
    if req.action in PHONES:
        if intimacy_mode.is_active():
            return "В приватном режиме команды телефону отключены.", []
        return await phone(req, key), []
    q = queue()
    if req.action == "jobs_clear":
        from sakura_core import cross_search
        cross_search.clear()
        delivery.expire(clear=True)
        job_search.clear()
        return f"Удалено завершённых поручений: {await q.purge(owner)}.", []
    if req.action == "list":
        page = int(req.arg or "1")
        jobs = await q.list(owner, limit=150)
        if not jobs:
            return "Поручений пока нет. Примеры в /jobs_help.", []
        pages = (len(jobs) + 7) // 8
        page = min(page, pages)
        chunk = jobs[(page - 1) * 8:page * 8]
        rows = [[(f"№{j.id} · {j.title}", f"show:{j.id}")] for j in chunk]
        nav = []
        if page > 1:
            nav.append(("Назад", f"list:{page - 1}"))
        if page < pages:
            nav.append(("Далее", f"list:{page + 1}"))
        if nav:
            rows.append(nav)
        return "\n".join(describe(j) for j in chunk) + f"\n{page}/{pages} · /jobs_help", rows
    if req.action in ("show", "pause", "resume", "cancel"):
        number = int(req.arg)
        if req.action != "show":
            await getattr(q, req.action)(owner, number)
        job = await q.get(owner, number)
        if not job:
            return "Такого поручения нет.", []
        row = controls(job)
        return describe(job), [row] if row else []
    if blocked():
        return "Для нового поручения выйди из приватного режима и включи журнал.", []
    try:
        if req.action == "goal_edit":
            from sakura_core.goal_plan import revise
            return await revise(q, owner, req.arg), []
        grants = await owner_permissions.grants() if req.action in ("send_doc", "prepare_doc") else None
        if req.action == "goal":
            from sakura_core.goal_plan import build
            steps = await build(req)
            if owner != config.MASTER_ID or blocked():
                return "План остановлен из-за изменения настроек.", []
        else:
            steps = plan(req, grants)
        job = await q.submit(owner, TITLES[req.action], steps, interval=req.interval,
                             run_at=req.run_at, key=key)
    except ValueError as exc:
        return str(exc), []
    row = controls(job)
    return describe(job), [row] if row else []


def match(text):
    req = parse(text)
    if req and req.action == "search" and SEND_TO_OWNER.search(text.strip()) and not re.match(
        r"^(?:сакура[ ,:]+)?/", text.strip(), re.IGNORECASE
    ) and not re.search(r"\b(?:не (?:отправляй|посылай|надо|скидывай|пришли)|отмени|отмена|передумал[а]?)\b",
                        text, re.IGNORECASE):
        return Request("send_doc", SEND_TO_OWNER.sub("", req.arg), req.target, after=req.after)
    # У старых клиентов остаётся поиск по имени. Явное поручение может дождаться ПК.
    if (req and req.action == "search" and not req.after and not devices.candidates("documents.search")
            and not re.search(r"/find_doc|на (?:пк|компьютере)|по содержимому|скриншот с текстом", text, re.IGNORECASE)):
        return None
    return req


async def voice(socket, data, speak, *, bot=None):
    req = match(data.get("text"))
    if not req:
        return False
    device = data.get("device_id")
    origin = data.get("_errand_source", (device, socket))
    if (not devices.trusted(device, socket) or not isinstance(origin, tuple)
            or len(origin) != 2 or not devices.trusted(*origin)):
        await speak("Для поручений нужно защищённое подключение владельца.")
        return True
    mid = data.get("_chat_msg_id")
    key = f"chat:{origin[0]}:{mid}" if mid else None
    if req.action in CROSS_ACTIONS:
        from sakura_core import cross_search
        reply = await cross_search.voice(req, bot, key=key)
    else:
        reply, _ = await handle(req, key=key)
    if req.action == "jobs_help" and data.get("channel") != "text":
        reply = "Список команд доступен в личном чате по команде /jobs_help."
    await speak(reply)
    return True


async def telegram(message, text, bot):
    req = match(text)
    if not req or not private(message, message.from_user):
        return False
    if any(getattr(message, attr, None) for attr in ("forward_origin", "forward_date", "forward_from",
                                                     "forward_from_chat", "via_bot")):
        return True
    key = f"tg:{message.chat.id}:{message.message_id}"
    if req.action in CROSS_ACTIONS or req.action in ("devices_check", "selfcheck", "goal_edit"):
        with private_telegram_reply():
            reply, rows = await handle(req, key=key)
            await message.answer(reply, parse_mode=None, reply_markup=delivery.keyboard(rows) if rows else None)
        return True
    reply, rows = await handle(req, key=key)
    await message.answer(reply, parse_mode=None, reply_markup=delivery.keyboard(rows) if rows else None)
    return True


async def callback(call, bot):
    if not private(call.message, call.from_user):
        await call.answer()
        return
    await call.answer()
    command = call.data.removeprefix("errand:")
    if command.startswith("cross:"):
        from sakura_core import cross_search
        with private_telegram_reply():
            reply, rows = await cross_search.callback(command, bot)
            if reply:
                await bot.send_message(config.MASTER_ID, reply, parse_mode=None,
                                       reply_markup=delivery.keyboard(rows) if rows else None)
        return
    rows = []
    if command.startswith("pick:"):
        from sakura_core import goal_files
        reply = await goal_files.accept(queue(), command[5:], call.message.message_id)
    elif m := re.fullmatch(r"file:([0-9a-f]{24}):(raw|pdf|compare|merge|ocr)", command):
        if blocked():
            reply = "Передача файлов приостановлена."
        else:
            reply = await delivery.deliver(bot, m[1], m[2])
    elif m := re.fullmatch(r"(pause|resume|cancel|show|list):([1-9]\d{0,11})", command):
        reply, rows = await handle(Request(m[1], m[2]))
    else:
        return
    if reply:
        await bot.send_message(config.MASTER_ID, reply, parse_mode=None,
                               reply_markup=delivery.keyboard(rows) if rows else None)


async def _send(bot, text, *, buttons=None, pdf=False):
    if blocked():
        return Outcome.wait("Передача приостановлена", delay=60)
    if pdf:
        from aiogram.types import BufferedInputFile
        try:
            data = await asyncio.to_thread(delivery.as_pdf, "Сводка дня", {"body": text})
        except Exception:  # noqa: BLE001 — сторонние библиотеки чтения и отрисовки PDF
            return Outcome.fail("Не удалось проверить PDF")
        if blocked():
            return Outcome.wait("Передача приостановлена", delay=60)
        message = await bot.send_document(config.MASTER_ID, BufferedInputFile(data, filename="day.pdf"))
    else:
        message = await bot.send_message(config.MASTER_ID, text, parse_mode=None, reply_markup=buttons)
    if not delivery.receipt(message):
        return Outcome.unknown("Нет подтверждения доставки в Telegram")
    return Outcome.done({"message_id": message.message_id}, "Доставлено в Telegram")


async def _report(job, args, bot):
    from sakura_core.autonomy.reports import snapshot
    report = await asyncio.to_thread(snapshot, args["kind"])
    fingerprint = report["fingerprint"]
    if args["kind"] == "deadlines" and not report["alert"]:
        return Outcome.done({"fingerprint": fingerprint}, "Нет новых сроков для уведомления")
    if (args["kind"] in ("schedule", "deadlines") and job.previous
            and job.previous[0].get("fingerprint") == fingerprint):
        return Outcome.done({"fingerprint": fingerprint}, "Без изменений")
    result = await _send(bot, report["text"], pdf=args["format"] == "pdf")
    if result.status == "done":
        if args["kind"] == "daily" and not job.interval:
            await owner_memory.observe(Request("daily"))
        return Outcome.done({**result.data, "fingerprint": fingerprint}, result.note)
    return result


async def _search(args, bot, job=None):
    found = await job_search.scan(args, job=job)
    if isinstance(found, Outcome):
        return found
    result = await job_search.present(args, found, bot, job=job)
    if result.status == "done" and not args.get("watch") and not args.get("sessions") and not (job and job.index):
        await owner_memory.observe(Request("search"))
    return result


async def _process(job, step, bot):
    args = step.args
    if step.action == "process.notify":
        return await _send(bot, f"На выбранном ПК больше не вижу процесс {args['name']}.")
    initial = step.action == "process.start"
    target = args["device"] if initial else job.results[0]["device"]
    peers = devices.candidates("process.check", target)
    if not initial and time.time() >= args["until"]:
        return Outcome.fail("Наблюдение остановлено через сутки")
    if not initial and not peers:
        return Outcome.wait("Жду повторного подключения ПК")
    if initial and target and not peers:
        return Outcome.retry("Выбранный ПК пока не подключён")
    if len(peers) != 1:
        return Outcome.fail("Нужен один подключённый ПК. Пример команды /watch_process @pc example.exe")
    reply = await devices.request(peers[0], "process.check", args["name"])
    if not initial and reply is None:
        return Outcome.wait("Нет ответа от ПК", delay=60)
    if initial and reply is None and target:
        return Outcome.retry("Выбранный ПК не ответил на проверку программы")
    if not devices.success(reply) or type(reply.get("running")) is not bool:
        return Outcome.fail("ПК не подтвердил состояние программы")
    if initial:
        if not reply["running"]:
            return Outcome.fail("Программа сейчас не запущена")
        return Outcome.done({"device": peers[0].device})
    if reply["running"]:
        return Outcome.wait("Программа ещё работает", delay=30)
    return Outcome.done({"running": False})


async def execute(job, step, bot):
    if job.owner != str(config.MASTER_ID):
        return Outcome.fail("Изменился владелец")
    if blocked():
        return Outcome.wait("Поручения приостановлены настройками приватности", delay=60)
    if step.action == "report":
        return await _report(job, step.args, bot)
    if step.action == "goal.focus":
        from sakura_core.owner_habits import remind
        return await remind(job, step.args, bot)
    if step.action == "goal.advance":
        from sakura_core.goal_plan import advance
        with private_telegram_reply():
            return await advance(job, bot)
    if step.action in ("documents.locate", "documents.deliver"):
        locate = step if step.action == "documents.locate" else job.steps[job.index - 1]
        args = locate.args
        if job.steps[0].action in ("pc.arrival", "process.start"):
            args = {**args, "device": job.results[0]["device"]}
        if step.action == "documents.locate":
            return await job_search.locate(job, args)
        return await job_search.finish(job, args, step.args, bot)
    if step.action == "documents.search":
        args = {**step.args, "device": job.results[0]["device"]} if job.results else step.args
        return await _search(args, bot, job if isinstance(job, Job) else None)
    if step.action == "pc.arrival":
        if time.time() >= step.args["until"]:
            return Outcome.fail("За неделю не увидела подключения ПК")
        for peer in devices.candidates(step.args["feature"], step.args["device"]):
            if peer.session not in step.args["seen"]:
                return Outcome.done({"device": peer.device})
        return Outcome.wait("Жду нового подключения ПК", delay=15)
    if step.action == "pc.remind":
        return await _send(bot, "При подключении ПК ты просил напомнить\n" + step.args["text"])
    if step.action in ("process.start", "process.end", "process.notify"):
        return await _process(job, step, bot)
    return Outcome.fail("Действие недоступно")


async def run(bot):
    async def notify(job):
        if job.status in ("failed", "unknown") and not blocked():
            await bot.send_message(config.MASTER_ID, describe(job), parse_mode=None)
    await queue().run(lambda job, step: execute(job, step, bot), notify, owner=config.MASTER_ID)
