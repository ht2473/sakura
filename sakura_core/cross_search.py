"""Поиск в одной паре подключений владельца. Без очереди, автоотправки и записи на диск."""
from __future__ import annotations

import asyncio
import contextvars
import hashlib
import re
import secrets
import time
from dataclasses import dataclass, field

import config
from sakura_core import job_delivery as delivery
from sakura_core import job_devices as devices
from sakura_core import job_search
from sakura_core.autonomy import Outcome
from sakura_core.job_requests import DEVICE

_TTL = 600
_USAGE = "Добавь описание до 180 знаков, например /find_everywhere @pc @phone квитанция за ремонт."
_STALE = "Выбор устарел или изменилось подключение. Начни заново через /find_everywhere."
_BLOCKED = "Поиск на двух устройствах приостановлен настройками приватности."
_HINT = "Для этой же пары — /refine_everywhere за май или /refine_everywhere вместо смета. Статус — /everywhere_status."
_seen = {}


@dataclass(repr=False)
class _Search:
    owner: int
    query: str
    pcs: tuple[devices.Peer, ...]
    phones: tuple[devices.Peer, ...]
    nonce: str
    expires: float = field(default_factory=lambda: time.monotonic() + _TTL)
    buttons: dict = field(default_factory=dict)
    choices: set = field(default_factory=set)
    busy: bool = False
    desktop: str = "Ожидаю выбор устройств."
    android: str = "Запрос ещё не отправлен."
    android_until: float = 0
    sent: int = 0
    last_delivery: str = ""

    def valid(self):
        from sakura_core.errands import blocked
        return (self is _latest and self.owner == config.MASTER_ID and time.monotonic() < self.expires
                and not blocked())

    def paired(self):
        if not self.valid() or len(self.pcs) != 1 or len(self.phones) != 1:
            return False
        pc, phone = self.pcs[0], self.phones[0]
        return (pc.device != phone.device and pc.socket is not phone.socket
                and devices.current(pc) and devices.current(phone))

    def button(self, label, action, value, fmt=""):
        key = "cross:" + secrets.token_hex(12)
        self.buttons[key] = (action, value, fmt)
        return label, key

    def status(self):
        pc = " @" + self.pcs[0].device if len(self.pcs) == 1 else ""
        phone = " @" + self.phones[0].device if len(self.phones) == 1 else ""
        android = self.android
        if self.android_until and time.monotonic() >= self.android_until:
            android = "Телефон принял запрос. Срок открытия уведомления истёк. Результат на телефоне неизвестен."
        return (f"ПК{pc} · {self.desktop}\nAndroid{phone} · {android}\n"
                f"Telegram · подтверждённых доставок с ПК — {self.sent}. " + self.last_delivery).strip()


_latest: _Search | None = None
_timer: asyncio.TimerHandle | None = None


def _forget():
    global _latest, _timer
    if _timer:
        _timer.cancel()
        _timer = None
    if _latest:
        delivery.discard(_latest.choices)
        _latest.buttons.clear()
        _latest.query = ""
        _latest = None


def clear():
    _forget()
    _seen.clear()


def _expire():
    # Таймер не замыкает объект поиска и не продлевает жизнь описания после очистки.
    now = time.monotonic()
    if _latest and (_latest.owner != config.MASTER_ID or _latest.expires <= now):
        _forget()
    for key in list(_seen):
        if _seen[key] <= now:
            _seen.pop(key)


def _valid_query(text):
    return (0 < len(text) <= 180 and text.isprintable() and len(text.encode("utf-16-le")) <= 360
            and not text.startswith(("@", "/")) and any(ch.isalpha() or ch in "0123456789" for ch in text))


def _targets(value):
    pc = phone = ""
    if value.startswith("@"):
        m = re.fullmatch("@" + DEVICE + " +@" + DEVICE + " +(.+)", value)
        if not m:
            return None
        pc, phone, value = m.groups()
    if not _valid_query(value):
        return None
    return (value, tuple(devices.candidates("documents.search", pc)), tuple(devices.candidates("phone.file", phone)))


async def handle(req, *, key=None):
    """Вызывается только после проверки владельца в Telegram или доверенного источника голоса."""
    global _latest, _timer
    from sakura_core.errands import blocked

    _expire()
    if blocked():
        _forget()
        return _BLOCKED, []
    previous = _latest
    if req.action == "everywhere_status":
        if not previous:
            return "Нет недавнего поиска через /find_everywhere.", []
        if len(previous.pcs) == len(previous.phones) == 1 and not previous.paired():
            return _STALE, []
        return previous.status(), []
    if previous and previous.busy:
        return "Дождись завершения текущего действия. Состояние — /everywhere_status.", []
    if not isinstance(req.arg, str) or req.target:
        return _USAGE, []
    value = req.arg.strip()
    # Повтор того же обновления Telegram не создаёт второе уведомление Android.
    owner = config.MASTER_ID
    nonce = hashlib.sha256(f"{owner}:{key}".encode()).hexdigest()[:32] if key else secrets.token_hex(16)
    if nonce in _seen:
        return "Этот запрос уже обработан. Проверить состояние — /everywhere_status.", []
    if req.action == "refine_everywhere":
        if not previous or not previous.paired():
            return _STALE, []
        if not _valid_query(value):
            return _USAGE, []
        query = value[7:].strip() if value.casefold().startswith("вместо ") else previous.query + " " + value
        if not _valid_query(query):
            return _USAGE, []
        pcs, phones = previous.pcs, previous.phones
        _forget()
    elif req.action == "everywhere":
        # После попытки смены адресатов уточнения не должны уйти предыдущей паре.
        _forget()
        targets = _targets(value)
        if not targets:
            return _USAGE, []
        query, pcs, phones = targets
        if not pcs or not phones:
            return ("Нужны одновременно ПК с разрешёнными папками и Android с поиском файлов. "
                    "Проверь защищённые подключения и имена устройств. Запрос не отправлен."), []
        if max(len(pcs), len(phones)) > 8 or any(not re.fullmatch(DEVICE, p.device) for p in (*pcs, *phones)):
            return "Укажи оба устройства по имени. " + _USAGE, []
    else:
        return _USAGE, []

    while len(_seen) >= 128:
        _seen.pop(next(iter(_seen)))
    _seen[nonce] = time.monotonic() + _TTL
    _latest = _Search(owner, query, pcs, phones, nonce)
    _timer = asyncio.get_running_loop().call_later(_TTL + 1, _expire, context=contextvars.Context())
    return await _choose(_latest)


async def _choose(ctx):
    ctx.buttons.clear()
    for action, peers, label in (("pc", ctx.pcs, "ПК"), ("phone", ctx.phones, "телефон")):
        if len(peers) > 1:
            rows = [[ctx.button("@" + peer.device, action, peer.session)] for peer in peers if devices.current(peer)]
            if not rows:
                return _STALE, []
            return f"Выбери {label}. Описание уйдёт только выбранной паре устройств.", rows
    if not ctx.paired():
        return _STALE, []
    ctx.busy = True
    ctx.desktop = "Ищу документы."
    ctx.android = "Жду подтверждения."
    try:
        return await _run(ctx)
    finally:
        ctx.busy = False


async def _notify(ctx):
    if not ctx.paired():
        return
    started = time.monotonic()
    reply = await devices.request(ctx.phones[0], "phone.file", ctx.query, nonce=ctx.nonce)
    if devices.success(reply) and reply.get("effect", "pending") == "pending":
        ctx.android_until = started + 120
        ctx.android = ("Телефон принял запрос. Открой уведомление в течение двух минут и выбери файл. "
                       "Поиск и отправку с телефона сервер не видит.")
    elif reply and reply.get("status") in ("failed", "unsupported"):
        ctx.android = "Телефон отклонил запрос. Проверь разрешение на уведомления."
    else:
        ctx.android = "Нет подтверждения приёма. Проверь телефон перед повтором."


async def _scan(ctx):
    if not ctx.paired():
        return None
    pc = ctx.pcs[0]
    args = {"device": pc.device, "sessions": [pc.session], "query": ctx.query,
            "until": time.time() + ctx.expires - time.monotonic()}
    return await job_search.scan(args, guard=ctx.paired)


async def _run(ctx):
    result, phone = await asyncio.gather(_scan(ctx), _notify(ctx), return_exceptions=True)
    if not ctx.paired():
        return _STALE, []
    if isinstance(phone, BaseException):
        ctx.android = "Нет подтверждения приёма. Проверь телефон перед повтором."
    if isinstance(result, Outcome):
        ctx.desktop = result.note
    elif not isinstance(result, job_search.Found) or len(result.groups) != 1 or result.groups[0][0] is not ctx.pcs[0]:
        ctx.desktop = "Не удалось подтвердить результаты поиска."
    else:
        pc, items = result.groups[0]
        # Текст документа, неизвестные поля и признаки автоотправки никогда не попадают в выбор.
        records = []
        for item in items:
            record = {k: item[k] for k in ("name", "token", "size", "mtime", "taken") if k in item}
            if item.get("ocr") is True:
                record["ocr"] = True
            if isinstance(item.get("match"), str) and len(item["match"]) <= 32:
                record["match"] = item["match"]
            records.append(record)
        text, keyboard = delivery.options([(pc, records)], result.partial)
        rows = []
        for row in keyboard.inline_keyboard:
            buttons = []
            for button in row:
                _, _, key, fmt = button.callback_data.split(":")
                ctx.choices.add(key)
                buttons.append(ctx.button(button.text, "file", key, fmt))
            rows.append(buttons)
        ctx.desktop = (f"Найдено вариантов — {len(items)}. " + result.diagnosis).strip()
        return ctx.status() + "\n\n" + text + "\n" + _HINT, rows
    return ctx.status() + "\n" + _HINT, []


async def callback(command, bot):
    """Одноразовый выбор после проверки владельца и личного чата."""
    _expire()
    ctx = _latest
    if not ctx or not ctx.valid():
        _forget()
        return _STALE, []
    if ctx.busy or command not in ctx.buttons:
        return _STALE, []
    action, value, fmt = ctx.buttons.pop(command)
    if action in ("pc", "phone"):
        peers = ctx.pcs if action == "pc" else ctx.phones
        selected = next((p for p in peers if p.session == value and devices.current(p)), None)
        if not selected:
            return _STALE, []
        if action == "pc":
            ctx.pcs = (selected,)
        else:
            ctx.phones = (selected,)
        return await _choose(ctx)
    if not ctx.paired() or value not in ctx.choices:
        return _STALE, []
    ctx.busy = True
    try:
        from sakura_core.chat_hooks import private_telegram_reply
        with private_telegram_reply():
            problem = await delivery.deliver(bot, value, fmt, guard=ctx.paired)
        if problem:
            ctx.last_delivery = problem
            return problem, []
        ctx.sent += 1
        ctx.last_delivery = ""
        return "", []
    finally:
        ctx.busy = False


async def voice(req, bot, *, key=None):
    """Названия файлов и устройств доступны только в личном Telegram."""
    from aiogram.exceptions import TelegramAPIError

    from sakura_core import errands
    from sakura_core.chat_hooks import private_telegram_reply

    if bot is None:
        return "Для выбора файлов нужен личный чат Telegram. Повтори команду там."
    owner = config.MASTER_ID
    reply, rows = await handle(req, key=key)
    if errands.blocked() or owner != config.MASTER_ID:
        return _BLOCKED
    try:
        with private_telegram_reply():
            outcome = await errands._send(bot, reply, buttons=delivery.keyboard(rows) if rows else None)
    except (TelegramAPIError, OSError, RuntimeError, ValueError):
        return "Проверь Telegram и уведомления на телефоне. Доставку ответа подтвердить не удалось."
    if outcome.status == "done":
        return "Подробности поиска отправила в личный Telegram."
    return "Проверь Telegram. Я не получила подтверждения доставки ответа."
