"""Проверка маршрута от владельца до выбранного устройства. Без вызовов Android."""
import asyncio
import json
from types import SimpleNamespace as NS
from unittest.mock import AsyncMock

import pytest

import config
from sakura_core import errands
from sakura_core import job_devices as devices
from sakura_core.autonomy import Queue
from sakura_core.job_requests import Request, parse


@pytest.fixture
def env(tmp_path, monkeypatch):
    monkeypatch.setattr(devices, "_peers", {})
    monkeypatch.setattr(devices, "_pending", {})
    monkeypatch.setattr(devices.st, "connected_devices", {})
    monkeypatch.setattr(devices, "is_master_device", lambda name: name in {"phone", "pc", "work"})
    monkeypatch.setattr(errands.intimacy_mode, "is_active", lambda: False)
    monkeypatch.setattr(errands.chat_log, "is_paused", lambda: False)
    monkeypatch.setattr(errands, "queue", lambda: Queue(tmp_path / "jobs.db"))
    owner = config.MASTER_ID
    return NS(from_user=NS(id=owner), chat=NS(type="private", id=owner), answer=AsyncMock(), message_id=15)


def connect(name, features, secure=True):
    ws = NS(secure=secure, send=AsyncMock())
    devices.st.connected_devices[name] = ws
    devices.register(name, ws, features)
    return ws


@pytest.mark.parametrize(("command", "action", "arg"), [
    ("Сакура, позвони Максиму!", "phone.dial", "Максиму"),
    ("/dial +74951234567", "phone.dial", "+74951234567"),
    ("поставь будильник на 7:15", "phone.alarm", "07:15"),
    ("проложи маршрут до улицы Ленина, 15", "phone.navigate", "улицы Ленина, 15"),
    ("/sms +79112223344 Да!  До завтра.", "phone.message", "+79112223344\nДа!  До завтра."),
    ("проверь фото за 2026-12-24", "phone.photo", "2026-12-24"),
    ("найди на ПК таблицу по экономике и скинь мне в телегу", "search", "таблицу по экономике"),
    ("почему тормозит ПК?", "pc.health", ""),
    ("следи за сроками задач", "deadlines", ""),
])
def test_command(command, action, arg):
    req = parse(command)
    assert (req.action, req.arg) == (action, arg)


@pytest.mark.parametrize("text", ["не звони Максиму", "что будет, если позвони Максиму",
                                  "«позвони Максиму»", "/alarm 28:12", "/sms имя текст",
                                  "/photo 2026-02-29", "/job cancel -1", "позвони ему\nи что дальше?"])
def test_non_action(text):
    assert parse(text) in (None, Request("jobs_help"))


@pytest.mark.parametrize("text", ["/sms +71112223344 первая\nвторая", "/sms " + "x" * 800,
                                  "/dial @phone Алексей", "Сакура, позвони Максиму"])
def test_private_phone_history(text):
    from sakura_core.job_requests import for_history
    assert parse(text) is not None
    assert for_history(text) == "Запрос к телефону"
    assert for_history("расскажи о телефонах") == "расскажи о телефонах"


def test_conditional_plans(env):
    request = errands.match("Когда закроется example.exe, пришли сводку дня в PDF")
    steps = errands.plan(request)
    assert [s.action for s in steps] == ["process.start", "process.end", "report"]
    assert steps[-1].args == {"kind": "daily", "format": "pdf"}
    assert not steps[-1].replayable
    request = errands.match("Когда включу ПК, найди таблицу по экономике")
    arrival, search = errands.plan(request)
    assert arrival.args["feature"] == search.action == "documents.search"
    assert search.args["query"] == "таблицу по экономике"
    assert errands.match("Когда включу ПК, удали отчёт") is None


def test_select_device_and_accept_only_bound_response(env):
    async def run():
        phone = connect("phone", ["phone.dial"])
        other = connect("work", ["phone.dial"])
        for name in ("guest", "pc"):
            connect(name, ["phone.dial"], secure=name != "pc")
        assert len(devices.candidates("phone.dial")) == 2
        await errands.telegram(env, "/dial Максим", None)
        phone.send.assert_not_awaited()
        other.send.assert_not_awaited()

        async def send(payload):
            data = json.loads(payload)
            assert data["arg"] == "Максим" and data["action"] == "phone.dial"
            assert not data["confirmed"]
            reply = dict(data, type="command_result", device_id="phone", ok=True, status="done")
            devices.accept(other, reply)
            devices.accept(phone, {**reply, "device_id": "work"})
            devices.accept(phone, {**reply, "action": "phone.alarm"})
            assert not devices._pending[data["id"]][2].done()
            devices.accept(phone, reply)

        phone.send.side_effect = send
        assert await errands.telegram(env, "/dial @phone Максим", None)
        answer = env.answer.await_args.args[0]
        assert "Телефон принял запрос" in answer and "Максим" not in answer
        assert not devices._pending
        other.send.assert_not_awaited()
        assert not await errands.queue().list(config.MASTER_ID)

    asyncio.run(run())


def test_forwarded_guest_and_group_requests_ignored(env):
    phone = connect("phone", ["phone.dial"])
    for key, value in [("forward_origin", NS()), ("via_bot", NS()), ("from_user", NS(id=0)),
                       ("chat", NS(type="group", id=config.MASTER_ID))]:
        request = NS(**{**vars(env), key: value})
        asyncio.run(errands.telegram(request, "/dial Максим", None))
    phone.send.assert_not_awaited()


def test_replaced_envelope_source(env):
    old = connect("phone", ["phone.dial"])
    peer = connect("pc", ["pc.health"])
    new = connect("phone", ["phone.dial"])
    data = {"text": "позвони Максиму", "device_id": "pc", "_errand_source": ("phone", old)}
    speak = AsyncMock()
    assert asyncio.run(errands.voice(peer, data, speak))
    assert "защищённое подключение" in speak.await_args.args[0]
    new.send.assert_not_awaited()


def test_voice_adapter_phone_receipt_and_redaction(env, monkeypatch):
    from adapters import ws
    from sakura_core import chat_hooks, ws_protocol

    async def run():
        pc = connect("pc", ["pc.health"])
        phone = connect("phone", ["phone.dial"])
        speak = AsyncMock()
        monkeypatch.setattr(ws, "stream_tts_to_device", speak)
        monkeypatch.setattr(ws, "tts_ensure_turn_end", AsyncMock())
        monkeypatch.setattr(chat_hooks, "apply_privacy", AsyncMock(return_value=None))
        record = []

        def append(role, channel, text, **kwargs):
            record.append(text)
            return None, False

        monkeypatch.setattr(chat_hooks.chat_log, "append", append)

        async def send(payload):
            data = json.loads(payload)
            reply = {**data, "device_id": "phone", "type": "command_result",
                     "ok": True, "status": "done", "detail": "Максим"}
            await ws_protocol.handle_command_result(phone, reply, {})

        phone.send.side_effect = send
        await ws.handle_voice_command(pc, {"device_id": "pc", "text": "позвони Максиму"}, {})
        assert record == ["Запрос к телефону"]
        assert "Телефон принял запрос" in speak.await_args.args[0]
        assert "Максим" not in speak.await_args.args[0]

    asyncio.run(run())


def test_jobs_paging_pause_clear_and_cancel(env):
    async def run():
        for i in range(10):
            await errands.handle(parse("/watch_schedule"), key=str(i))
        _, buttons = await errands.handle(parse("/jobs"))
        assert buttons[-1] == [("Далее", "list:2")]
        assert len((await errands.handle(parse("/jobs 2")))[1]) == 3
        await errands.handle(parse("приостанови поручение 10"))
        assert (await errands.queue().get(config.MASTER_ID, 10)).status == "paused"
        await errands.handle(parse("отмени поручение 10"))
        await errands.handle(parse("/jobs_clear"))
        assert len(await errands.queue().list(config.MASTER_ID)) == 9
        assert await errands.queue().get(config.MASTER_ID, 10) is None

    asyncio.run(run())


def test_remind_after_reconnect_only(env, monkeypatch):
    async def run():
        now = [1000]
        q = Queue(tmp_path, clock=lambda: now[0])
        monkeypatch.setattr(errands, "queue", lambda: q)
        bot = NS(send_message=AsyncMock(return_value=NS(chat=env.chat, message_id=1)))

        async def tick():
            return await q.tick(lambda job, step: errands.execute(job, step, bot))

        connect("pc", ["pc.health"])
        await errands.handle(parse("/on_pc @pc закончить отчёт"))
        assert (await tick()).status == "waiting"
        connect("work", ["pc.health"])
        now[0] += 16
        assert (await tick()).status == "waiting"
        connect("pc", ["pc.health"])
        now[0] += 16
        assert (await tick()).status == "queued"
        assert (await tick()).status == "done"
        assert "закончить отчёт" in bot.send_message.await_args.args[1]
        bot.send_message.assert_awaited_once()

    tmp_path = errands.queue().path
    asyncio.run(run())


@pytest.mark.parametrize(("text", "action", "arg"), [
    ("Сакура, открой Telegram на телефоне", "app", "Telegram"),
    ("поставь громкость на телефоне на 40%", "volume", "40"),
    ("поставь музыку на паузу на телефоне", "media", "pause"),
    ("следующий трек на телефоне", "media", "next"),
    ("открой настройки Wi-Fi на телефоне", "settings", "wifi"),
    ("выбери файл на телефоне Договор", "file", "Договор"),
    ("запусти таймер на телефоне на 10 минут", "timer", "600"),
    ("покажи календарь на телефоне на завтра", "calendar", "2027-01-01"),
    ("подготовь смс на номер +79991234567 с текстом Жду. Ты где?", "message", "+79991234567\nЖду. Ты где?"),
    ("/phone_file", "file", "*"),
])
def test_phone_language(text, action, arg):
    from datetime import datetime

    from sakura_core.job_requests import MOSCOW, for_history
    assert parse(text, now=datetime(2026, 12, 31, 23, 55, tzinfo=MOSCOW)) == Request("phone." + action, arg)
    assert for_history(text) == "Запрос к телефону"


@pytest.mark.parametrize(("command", "arg"), [
    ("file", "счёт"), ("timer", "3600"), ("app", "Maps"), ("calendar", "2028-02-29"),
    ("settings", "bluetooth"), ("volume", "0"), ("media", "previous"),
])
def test_phone_capability(env, command, arg):
    async def run():
        action = "phone." + command
        req = parse(f"/phone_{command} @phone {arg}")
        assert req == Request(action, arg, "phone")
        connect("work", [action])
        ws = connect("phone", [action])

        async def send(payload):
            data = json.loads(payload)
            assert data["action"] == action and data["arg"] == arg and data["confirmed"] is False
            assert devices.accept(ws, dict(data, status="done", ok=True, device_id="phone"))

        ws.send = send
        reply, _ = await errands.handle(req, key="test")
        assert "принял запрос" in reply

    asyncio.run(run())


@pytest.mark.parametrize("text", [
    "/phone_app @phone", "/phone_file @bad?", "/phone_timer 86401", "/phone_timer 0",
    "/phone_volume 101", "/phone_media login", "/phone_settings pin", "/phone_calendar 2026-02-29",
    "открой Telegram на телефоне?", "он сказал позвони маме", "найди фото кошки в Google",
    "найди фото из интернета", "/find_doc @pc", "/find_doc @ноутбук оплата", "/watch_doc @bad? заказ",
])
def test_reject_ambiguous_request(text):
    assert parse(text) in (None, Request("jobs_help"))


def test_targets_and_privacy():
    from sakura_core.job_requests import for_history
    assert parse("расположи рядом Хром и Блокнот на ПК") == Request("pc.pair", "chrome.exe notepad.exe")
    assert parse("/pc_undo @office") == Request("pc.pair", "undo", "office")
    assert parse("/pc_pair @pc a.exe b.exe") == Request("pc.pair", "a.exe b.exe", "pc")
    assert parse("/pc_pair a.exe b.exe") == Request("pc.pair", "a.exe b.exe")
    assert parse("/watch_doc договор аренды") == Request("watch_doc", "договор аренды")
    assert parse("сообщи, когда на ПК появится файл смета") == Request("watch_doc", "файл смета")
    assert parse("найди снимок за май и скинь его мне в телегу") == Request("search", "снимок за май")
    assert parse("найди мне тот файл, я не помню как он называется, там была таблица по экономике "
                 "и скинь его мне в телегу") == Request("search", "файл там была таблица по экономике")
    assert parse("найди мою последнюю презентацию про космос") == Request("search", "последнюю презентацию про космос")
    assert for_history("найди скриншот с текстом заказ") == "Поиск файла на ПК"
    assert for_history("/watch_doc договор аренды") == "Поиск файла на ПК"
    assert for_history("/find_doc @ноутбук оплата") == "Поиск файла на ПК"


def test_offer_per_computer(env, monkeypatch):
    from sakura_core import job_delivery
    monkeypatch.setattr(job_delivery, "_choices", {})
    for name in ("work", "pc"):
        connect(name, ["documents.search", "documents.fetch"])

    async def answer(peer, action, arg):
        return {"ok": True, "status": "done", "files": [
            {"name": "договор.txt", "size": 12, "token": "a" * 32, "mtime": 100, "match": "название"}]}

    async def run():
        monkeypatch.setattr(devices, "request", answer)
        bot = NS(send_message=AsyncMock(return_value=NS(chat=env.chat, message_id=1)))
        result = await errands._search({"device": "", "until": 9999999999, "query": "договор"}, bot)
        assert result.status == "done"
        call = bot.send_message.await_args
        assert "work" in call.args[1] and "pc" in call.args[1]
        rows = call.kwargs["reply_markup"].inline_keyboard
        assert len(rows) == 2  # не объединяем файлы разных ПК
        for row, name in zip(rows, ("work", "pc"), strict=False):
            key = row[0].callback_data.split(":")[2]
            assert job_delivery._choices[key].peer.device == name

    asyncio.run(run())
