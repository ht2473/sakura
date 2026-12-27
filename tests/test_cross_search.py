"""Локальный обработчик ПК, настоящий протокол поручений, подменены только Android и Telegram."""
from __future__ import annotations

import asyncio
import json
from types import SimpleNamespace as NS
from unittest.mock import AsyncMock

import pytest

import config
from sakura_core import cross_search as cross
from sakura_core import errands, job_delivery, job_devices, job_search
from sakura_core.job_requests import Request, for_history, parse
from tests import test_document_bridge

desktop = test_document_bridge.bridge


@pytest.fixture
def pair(desktop, monkeypatch):
    s = desktop
    cross.clear()
    monkeypatch.setattr(job_devices, "is_master_device", lambda device: device != "stranger")
    monkeypatch.setattr(job_search, "_last", {})
    monkeypatch.setattr(errands, "queue", lambda: pytest.fail("команда не должна попасть на диск"))
    monkeypatch.setattr(errands.owner_memory, "resolve", AsyncMock(side_effect=AssertionError))
    monkeypatch.setattr(errands.owner_permissions, "grants", AsyncMock(side_effect=AssertionError))
    s.phone_commands = []
    s.android_answer = {"ok": True, "status": "done", "effect": "pending"}
    s.msg = NS(from_user=NS(id=config.MASTER_ID), chat=s.private, message_id=15, answer=AsyncMock())
    s.pc = job_devices.candidates("documents.search")[0]
    s.call = lambda command: NS(data="errand:" + command, from_user=s.msg.from_user,
                                message=s.msg, answer=AsyncMock())

    def add(device, kind="phone", secure=True):
        async def send(payload):
            cmd = json.loads(payload)
            assert kind == "phone" and cmd["action"] == "phone.file"
            s.phone_commands.append((device, cmd))
            result = dict(type="command_result", action=cmd["action"], id=cmd["id"],
                          device_id=device, **s.android_answer)
            assert job_devices.accept(sock, result)

        sock = NS(secure=secure, send=send)
        monkeypatch.setitem(job_devices.st.connected_devices, device, sock)
        job_devices.register(device, sock, ["phone.file"] if kind == "phone" else ["documents.search"])
        return sock

    s.add = add
    s.phone = add("android")
    yield s
    cross.clear()


def _raw(rows):
    return rows[0][0][1]


def _button(rows, device):
    return next(row[0][1] for row in rows if row[0][0] == "@" + device)


@pytest.mark.parametrize(("text", "action"), [
    ("/find_everywhere отчёт", "everywhere"), ("Сакура, найди везде договор", "everywhere"),
    ("поищи везде отчёт", "everywhere"), ("уточни поиск везде отчёт", "refine_everywhere"),
    ("/refine_everywhere за май", "refine_everywhere"), ("статус поиска везде", "everywhere_status"),
    ("/everywhere_status", "everywhere_status"),
])
def test_recognition_and_history(text, action):
    assert errands.match(text).action == action
    assert for_history(text) == "Поиск на устройствах"


def test_find_choose_receive_and_status(pair):
    async def run():
        s = pair
        command = "/find_everywhere Практика.txt"
        assert await errands.telegram(s.msg, command, s.bot)
        text = s.msg.answer.await_args.args[0]
        assert "Телефон принял запрос" in text and s.file.name in text and str(s.file.parent) not in text
        assert "инфляции" not in text and not job_search._last
        assert s.sent[0]["action"] == "documents.search" and s.sent[0]["arg"] == "Практика.txt"
        (target, cmd), = s.phone_commands
        assert target == "android" and cmd["arg"] == s.sent[0]["arg"]
        assert cmd["confirmed"] is False and "allow_quick" not in cmd
        s.bot.send_document.assert_not_awaited()
        key = s.msg.answer.await_args.kwargs["reply_markup"].inline_keyboard[0][0].callback_data
        assert key.startswith("errand:cross:") and len(key) <= 64
        choice, = job_delivery._choices.values()
        assert "exact" not in choice.item and "strong" not in choice.item
        assert await errands.telegram(s.msg, command, s.bot)
        assert len(s.sent) == len(s.phone_commands) == 1
        status, _ = await errands.handle(parse("/everywhere_status"))
        assert "доставок с ПК — 0" in status
        call = s.call(key.removeprefix("errand:"))
        await errands.callback(call, s.bot)
        s.bot.send_document.assert_awaited_once()
        assert s.bot.send_document.await_args.args[1].data == s.file.read_bytes()
        assert [x["action"] for x in s.sent] == ["documents.search", "documents.fetch"]
        status, _ = await errands.handle(parse("/everywhere_status"))
        assert "доставок с ПК — 1" in status
        await errands.callback(call, s.bot)
        s.bot.send_document.assert_awaited_once()

    asyncio.run(run())


@pytest.mark.parametrize("explicit", [True, False])
def test_only_selected_devices_receive_description(pair, explicit):
    async def run():
        s = pair
        s.add("spare_pc", "pc")
        s.add("alt_phone")
        s.add("stranger")
        s.add("insecure", secure=False)
        if explicit:
            text, rows = await errands.handle(parse("/find_everywhere @pc @android инфляция"))
        else:
            text, rows = await errands.handle(parse("/find_everywhere инфляция"))
            assert "Выбери ПК" in text and len(rows) == 2 and not s.sent and not s.phone_commands
            old = _button(rows, "pc")
            text, rows = await cross.callback(old, s.bot)
            assert "телефон" in text and len(rows) == 2 and not s.sent and not s.phone_commands
            assert not (await cross.callback(old, s.bot))[1]
            text, rows = await cross.callback(_button(rows, "android"), s.bot)
        assert s.file.name in text and _raw(rows)
        assert [c[0] for c in s.phone_commands] == ["android"]
        assert [c["arg"] for c in s.sent] == ["инфляция"]

    asyncio.run(run())


def test_refinement_stays_on_same_sessions_and_revokes_old_choices(pair):
    async def run():
        s = pair
        saved = object()
        job_search._last[config.MASTER_ID] = saved
        empty, rows = await errands.handle(parse("найди везде ничегоинтересного"))
        assert not rows and "/refine_everywhere" in empty and "/refine " not in empty
        assert job_search._last[config.MASTER_ID] is saved
        s.add("other", "pc")
        s.add("alternate")
        _, rows = await errands.handle(parse("/refine_everywhere вместо данные"))
        key = _raw(rows)
        _, rows = await errands.handle(parse("уточни поиск везде инфляции"))
        assert _raw(rows) != key
        assert "устарел" in (await cross.callback(key, s.bot))[0]
        assert len(job_delivery._choices) == 1
        assert [cmd["arg"] for target, cmd in s.phone_commands if target == "android"] == [
            "ничегоинтересного", "данные", "данные инфляции"]
        assert [cmd["arg"] for cmd in s.sent] == [cmd["arg"] for _, cmd in s.phone_commands]
        assert job_search._last[config.MASTER_ID] is saved
        s.bot.send_document.assert_not_awaited()

    asyncio.run(run())


@pytest.mark.parametrize("arg", ["@pc отчёт", "@pc @android @third отчёт", "@bad @android отчёт",
                                 "@pc @stranger отчёт", "a" * 181, "a" + "🙂" * 90, "*", "в\nотчёте"])
def test_ambiguous_or_invalid_target_never_fans_out(pair, arg):
    async def run():
        reply, rows = await cross.handle(Request("everywhere", arg))
        assert reply and not rows and not pair.sent and not pair.phone_commands

    asyncio.run(run())


@pytest.mark.parametrize("condition", ["lost_pc", "replaced_phone", "expired", "owner", "paused", "clear"])
def test_stale_pair_neither_sends_nor_refines(pair, monkeypatch, condition):
    async def run():
        s = pair
        _, rows = await errands.handle(parse("найди везде Практика.txt"))
        if condition == "lost_pc":
            job_devices.forget("pc")
        elif condition == "replaced_phone":
            s.add("android")
        elif condition == "expired":
            cross._latest.expires = 0
        elif condition == "owner":
            monkeypatch.setattr(config, "MASTER_ID", config.MASTER_ID + 1)
        elif condition == "paused":
            monkeypatch.setattr(errands, "blocked", lambda: True)
        else:
            cross.clear()
        await cross.callback(_raw(rows), s.bot)
        _, rows = await errands.handle(parse("/refine_everywhere вместо отчёт"))
        assert not rows and len(s.sent) == len(s.phone_commands) == 1
        s.bot.send_document.assert_not_awaited()

    asyncio.run(run())


def test_disconnect_during_download(pair, monkeypatch):
    original = job_devices.download

    async def download(*args, **kwargs):
        raw = await original(*args, **kwargs)
        job_devices.forget("android")
        return raw

    async def run():
        monkeypatch.setattr(job_devices, "download", download)
        _, rows = await errands.handle(parse("найди везде Практика.txt"))
        problem, _ = await cross.callback(_raw(rows), pair.bot)
        assert problem and len(pair.sent) == 2
        pair.bot.send_document.assert_not_awaited()

    asyncio.run(run())


def test_semantic_fallback_uses_original_pc_and_never_phones_twice(pair, monkeypatch):
    s = pair
    job_devices.register("pc", s.pc.socket, ["documents.search", "documents.fetch", "documents.semantic"])
    original = job_devices.request

    async def request(peer, action, arg, **kwargs):
        if action == "documents.semantic":
            assert peer.device == "pc"
            return {"ok": True, "status": "done", "files": [{
                "name": "A.txt", "size": 2, "token": "a" * 32, "mtime": 1, "match": "по смыслу",
                "exact": True, "strong": True, "content": "private words",
            }], "partial": False}
        return await original(peer, action, arg, **kwargs)

    async def run():
        monkeypatch.setattr(job_devices, "request", request)
        result, rows = await errands.handle(parse("/find_everywhere обслуживание машины"))
        assert "по смыслу" in result and "A.txt" in result and rows
        assert len(s.phone_commands) == len(s.sent) == 1
        assert "private words" not in repr(job_delivery._choices) and "private words" not in result
        s.bot.send_document.assert_not_awaited()

    asyncio.run(run())


@pytest.mark.parametrize("condition", ["refused", "unknown", "bad_receipt"])
def test_phone_failure_independent_of_pc_receipt(pair, condition):
    async def run():
        s = pair
        if condition == "refused":
            s.android_answer = {"status": "failed", "ok": False}
        elif condition == "unknown":
            s.android_answer["effect"] = "sent"
        else:
            s.bot.send_document.return_value = None
        text, rows = await errands.handle(parse("найди везде инфляция"))
        if condition != "bad_receipt":
            assert "Телефон принял запрос" not in text and rows
        await cross.callback(_raw(rows), s.bot)
        status, _ = await errands.handle(parse("/everywhere_status"))
        assert ("доставок с ПК — 0" if condition == "bad_receipt" else "доставок с ПК — 1") in status
        s.bot.send_document.assert_awaited_once()

    asyncio.run(run())


def test_voice_secure_source_telegram_only(pair):
    async def run():
        s = pair
        speak = AsyncMock()
        data = {"text": "найди везде Практика.txt", "device_id": "android"}
        await errands.voice(s.pc.socket, data, speak, bot=s.bot)
        await errands.voice(s.phone, data, speak, bot=None)
        assert not s.sent and not s.phone_commands
        await errands.voice(s.phone, data, speak, bot=s.bot)
        assert len(s.sent) == len(s.phone_commands) == 1
        assert s.file.name in s.bot.send_message.await_args.args[1]
        assert s.file.name not in repr(speak.await_args_list)
        assert s.bot.send_message.await_args.kwargs["reply_markup"].inline_keyboard

    asyncio.run(run())


@pytest.mark.parametrize("error", [None, TimeoutError("данные транспорта")])
def test_voice_failed_notification_no_retries(pair, error):
    async def run():
        s = pair
        s.bot.send_message.return_value = None
        s.bot.send_message.side_effect = error
        result = await cross.voice(parse("найди везде Практика.txt"), s.bot)
        assert "Проверь Telegram" in result and "данные транспорта" not in result and "Практика.txt" not in result
        assert len(s.sent) == len(s.phone_commands) == 1
        s.bot.send_message.assert_awaited_once()
        s.bot.send_document.assert_not_awaited()

    asyncio.run(run())


@pytest.mark.parametrize("reason", ["stranger", "forward", "group"])
def test_private_owner_only(pair, reason):
    async def run():
        s = pair
        if reason == "stranger":
            s.msg.from_user.id += 1
        elif reason == "forward":
            s.msg.forward_origin = True
        else:
            s.msg.chat.type = "group"
        await errands.telegram(s.msg, "/find_everywhere Практика.txt", s.bot)
        assert not s.sent and not s.phone_commands
        s.msg.answer.assert_not_awaited()

    asyncio.run(run())


def test_no_accidental_refine_after_failed_target_change(pair):
    async def run():
        _, rows = await errands.handle(parse("/find_everywhere инфляция"))
        await errands.handle(parse("/find_everywhere @pc @other сумма по счету"))
        await errands.handle(parse("/refine_everywhere личные данные"))
        await cross.callback(_raw(rows), pair.bot)
        assert len(pair.sent) == len(pair.phone_commands) == 1
        assert not job_delivery._choices and cross._latest is None

    asyncio.run(run())


def test_no_switch_between_pair_selection_and_execution(pair):
    async def run():
        pair.add("spare")
        _, rows = await errands.handle(parse("найди везде инфляция"))
        pair.add("android")
        reply, _ = await cross.callback(_button(rows, "android"), pair.bot)
        assert "устарел" in reply and not pair.sent and not pair.phone_commands

    asyncio.run(run())


def test_unknown_android_reply_does_not_repeat_or_reveal_body(pair, monkeypatch):
    original = job_devices.request

    async def request(peer, action, arg, **kwargs):
        if action == "phone.file":
            pair.phone_commands.append((peer.device, action))
            return None
        return await original(peer, action, arg, **kwargs)

    async def run():
        monkeypatch.setattr(job_devices, "request", request)
        result, rows = await errands.handle(parse("найди везде инфляция"))
        assert "Нет подтверждения приёма" in result and rows
        assert "инфляция" not in repr(cross._latest)
        assert len(pair.phone_commands) == len(pair.sent) == 1

    asyncio.run(run())


def test_blocked_after_empty_pc_reply_stops_semantic_fallback(pair, monkeypatch):
    job_devices.register("pc", pair.pc.socket, ["documents.search", "documents.fetch", "documents.semantic"])
    original = job_devices.request

    async def request(peer, action, arg, **kwargs):
        result = await original(peer, action, arg, **kwargs)
        if action == "documents.search":
            job_devices.forget("android")
        return result

    async def run():
        monkeypatch.setattr(job_devices, "request", request)
        _, rows = await errands.handle(parse("найди везде зубной врач"))
        assert not rows and [cmd["action"] for cmd in pair.sent] == ["documents.search"]
        assert not job_delivery._choices

    asyncio.run(run())


def test_in_flight_status_replay_and_clear(pair, monkeypatch):
    original = job_devices.request

    async def run():
        received, resume = asyncio.Event(), asyncio.Event()

        async def request(peer, action, arg, **kwargs):
            result = await original(peer, action, arg, **kwargs)
            if action == "documents.search":
                received.set()
                await resume.wait()
            return result

        monkeypatch.setattr(job_devices, "request", request)
        query = parse("найди везде Практика.txt")
        task = asyncio.create_task(errands.handle(query, key="message"))
        await asyncio.wait_for(received.wait(), timeout=5)
        status, _ = await errands.handle(parse("/everywhere_status"))
        assert "Ищу документы" in status and "Телефон принял запрос" in status
        assert "Дождись" in (await errands.handle(query, key="message"))[0]
        cross._latest.android_until = 1
        assert "истёк" in (await errands.handle(parse("/everywhere_status")))[0]
        cross.clear()
        resume.set()
        assert not (await task)[1]
        assert len(pair.sent) == len(pair.phone_commands) == 1
        assert not job_delivery._choices

    asyncio.run(run())
