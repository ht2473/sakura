"""Разрешения и работа цепочек на реальной SQLite и временных папках ПК."""
from __future__ import annotations

import asyncio
import json
from types import SimpleNamespace as NS
from unittest.mock import AsyncMock

import pytest

import config
from memory import db
from sakura_core import errands, job_devices, job_search
from sakura_core import owner_permissions as policy
from sakura_core.autonomy import Queue
from sakura_core.job_requests import Request, for_history, parse
from tests import test_document_bridge

desktop_bridge = test_document_bridge.bridge


@pytest.fixture
def scenario(desktop_bridge, tmp_path, monkeypatch):
    bridge = desktop_bridge
    monkeypatch.setattr(db, "DB_PATH", tmp_path / "test.db")
    monkeypatch.setattr(db, "write_gate_open", lambda: True)
    monkeypatch.setattr(policy, "_pending", {})
    monkeypatch.setattr(job_search, "_last", {})
    monkeypatch.setattr(job_search, "_prepared", {})
    monkeypatch.setattr(errands.intimacy_mode, "is_active", lambda: False)
    now = [1000]
    q = Queue(tmp_path / "jobs.db", clock=lambda: now[0])
    monkeypatch.setattr(errands, "queue", lambda: q)
    bridge.tick = lambda: q.tick(lambda job, step: errands.execute(job, step, bridge.bot))
    bridge.queue = q
    bridge.now = now
    bridge.msg = NS(from_user=NS(id=config.MASTER_ID), chat=bridge.private, message_id=15, answer=AsyncMock())
    return bridge


async def enable(key):
    owner = config.MASTER_ID
    _, buttons = await policy._handle(owner, "show", key)
    command = buttons.inline_keyboard[0][0].callback_data
    await policy._handle(owner, *command.split(":")[1:])
    assert key in await policy.grants()
    return command


def test_private_opt_in_and_revocation(scenario, monkeypatch):
    async def run():
        s = scenario
        assert not await policy.grants() and not policy._file().exists()
        s.msg.forward_date = 1
        await policy.telegram(s.msg, "/autonomy send auto", s.bot)
        s.msg.answer.assert_not_awaited()
        s.msg.forward_date = None
        await policy.telegram(s.msg, "/autonomy send auto", s.bot)
        command = s.msg.answer.await_args.kwargs["reply_markup"].inline_keyboard[0][0].callback_data
        call = NS(data=command, from_user=NS(id=-1), message=s.msg, answer=AsyncMock())
        await policy.callback(call, s.bot)
        assert not await policy.grants()
        call.from_user = s.msg.from_user
        await policy.callback(call, s.bot)
        assert list(await policy.grants()) == ["send"]
        with monkeypatch.context() as patch:
            patch.setattr(config, "MASTER_ID", config.MASTER_ID + 1)
            assert not await policy.grants()
        await policy.telegram(s.msg, "/autonomy off", s.bot)
        await policy.callback(call, s.bot)
        assert not await policy.grants()

    asyncio.run(run())


def test_no_privileged_voice_and_expired_keyboard(scenario, monkeypatch):
    async def run():
        speak = AsyncMock()
        assert await policy.voice(None, {"text": "/autonomy send auto"}, speak)
        owner = config.MASTER_ID
        await policy._handle(owner, "show", "send")
        _, token, _ = policy._pending[owner]
        policy._pending[owner] = ("send", token, 0)
        await policy._handle(owner, "enable", "send", token)
        assert not await policy.grants()
        monkeypatch.setattr(errands, "blocked", lambda: True)
        assert (await policy._handle(owner, "show", "send"))[1] is None

    asyncio.run(run())


def test_permissions_show_stored_state_even_during_pause(scenario, monkeypatch):
    async def run():
        await enable("send")
        monkeypatch.setattr(db, "write_gate_open", lambda: False)
        assert not await policy.grants()
        text, _ = await policy._view()
        assert "пауза" in text and "точному имени файла · авто" in text
        await policy._handle(config.MASTER_ID, "reset")
        monkeypatch.setattr(db, "write_gate_open", lambda: True)
        assert not await policy.grants()
        policy._file().write_bytes(b"not a database")
        assert not await policy.grants()
        assert "неизвестны" in (await policy._view())[0]

    asyncio.run(run())


@pytest.mark.parametrize(("cmd", "scope", "fmt"), [
    ("/send_doc @pc Практика.txt", "send", "txt"),
    ("найди файл «Практика.txt» и скинь его мне в телегу", "send", "txt"),
    ("найди файл Практика.txt и отправь мне в PDF", "send", "pdf"),
    ("/send_doc данные инфляции", "match", "txt"),
])
def test_search_check_deliver_once(scenario, cmd, scope, fmt):
    async def run():
        s = scenario
        await enable(scope)
        assert await errands.telegram(s.msg, cmd, s.bot)
        assert (await s.tick()).status == "queued"
        s.bot.send_document.assert_not_awaited()
        result = await s.tick()
        assert result.status == "done" and result.results[-1].get("message_id") == 100
        assert await errands.telegram(s.msg, cmd, s.bot)
        assert await s.tick() is None
        s.bot.send_document.assert_awaited_once()
        chat, file = s.bot.send_document.await_args.args
        assert chat == config.MASTER_ID and file.filename == "Практика." + fmt
        if fmt == "txt":
            assert file.data == s.file.read_bytes()
        else:
            assert file.data.startswith(b"%PDF-")
        assert [v["action"] for v in s.sent] == ["documents.search", "documents.fetch"]
        saved = await s.queue.get(config.MASTER_ID, result.id)
        assert all(not step.args for step in saved.steps)
        assert "Практика" not in repr(saved.results) and "инфляции" not in repr(saved.results)

    asyncio.run(run())


@pytest.mark.parametrize("reason", [
    "default", "revoked", "regranted", "restart", "extra", "modified", "partial", "wrong_name",
    "wrong_scope", "new_grant", "no_flag", "pdf_failed", "one_word",
])
def test_downgrade_to_buttons(scenario, monkeypatch, reason):
    s = scenario
    original = job_devices.request

    async def reply(peer, action, arg, **kw):
        data = await original(peer, action, arg, **kw)
        if action == "documents.search":
            if reason == "partial":
                data["partial"] = True
            if reason == "wrong_name":
                data["files"][0]["name"] = "другой.txt"
            if reason == "no_flag":
                data["files"][0].pop("exact", None)
        return data

    async def run():
        if reason == "extra":
            extra = s.file.parent / "Архив"
            extra.mkdir()
            (extra / s.file.name).write_bytes(s.file.read_bytes())
        if reason not in ("default", "new_grant"):
            await enable("match" if reason in ("wrong_scope", "one_word") else "send")
        monkeypatch.setattr(job_devices, "request", reply)
        cmd = "/send_doc Практика.txt"
        if reason == "pdf_failed":
            from sakura_core import job_delivery
            monkeypatch.setattr(job_delivery, "convert", lambda *_: (_ for _ in ()).throw(ValueError()))
            cmd = "/prepare_doc Практика.txt"
        if reason == "one_word":
            cmd = "/send_doc инфляции"
        await errands.handle(parse(cmd))
        assert (await s.tick()).status == "queued"
        if reason == "restart":
            job_search.clear()
        if reason == "modified":
            s.file.write_bytes("Другая версия".encode())
        if reason in ("revoked", "regranted"):
            await policy._handle(config.MASTER_ID, "reset")
        if reason in ("new_grant", "regranted"):
            await enable("send")
        assert (await s.tick()).status == "done"
        s.bot.send_message.assert_awaited_once()
        assert s.bot.send_message.await_args.kwargs["reply_markup"].inline_keyboard
        s.bot.send_document.assert_not_awaited()

    asyncio.run(run())


@pytest.mark.parametrize("failure", ["cancel", "permission", "privacy", "receipt", "exception"])
def test_stop_delivery_or_never_repeat(scenario, monkeypatch, failure):
    s = scenario
    original = job_devices.request

    async def reply(peer, action, arg, **kw):
        data = await original(peer, action, arg, **kw)
        if action == "documents.fetch":
            if failure == "cancel":
                await s.queue.cancel(config.MASTER_ID, 1)
            if failure == "permission":
                await policy._handle(config.MASTER_ID, "reset")
            if failure == "privacy":
                monkeypatch.setattr(errands, "blocked", lambda: True)
        return data

    async def run():
        await enable("send")
        monkeypatch.setattr(job_devices, "request", reply)
        await errands.handle(parse("/send_doc Практика.txt"))
        assert (await s.tick()).status == "queued"
        if failure == "receipt":
            s.bot.send_document.return_value = None
        elif failure == "exception":
            s.bot.send_document.side_effect = TimeoutError
        job = await s.tick()
        if failure in ("receipt", "exception"):
            assert job.status == "unknown"
            s.bot.send_document.assert_awaited_once()
        else:
            s.bot.send_document.assert_not_awaited()
        assert await s.tick() is None

    asyncio.run(run())


def test_retry_read_only(scenario, monkeypatch):
    s = scenario
    original = job_devices.request
    calls = []

    async def reply(peer, action, arg, **kw):
        calls.append(action)
        if len(calls) > 1:
            return await original(peer, action, arg, **kw)

    async def run():
        await enable("send")
        monkeypatch.setattr(job_devices, "request", reply)
        await errands.handle(parse("/send_doc Практика.txt"))
        assert (await s.tick()).status == "waiting"
        assert await s.tick() is None
        s.now[0] += 5
        assert (await s.tick()).status == "queued"
        assert (await s.tick()).status == "done"
        s.bot.send_document.assert_awaited_once()
        assert calls == ["documents.search", "documents.search", "documents.fetch"]

    asyncio.run(run())


def test_refine_cannot_send_or_outlive_pc(scenario):
    async def run():
        s = scenario
        await enable("send")
        await errands.handle(parse("/find_doc инфляции"))
        assert (await s.tick()).status == "done"
        await errands.handle(parse("/refine вместо Практика.txt"))
        assert (await s.tick()).status == "done"
        assert s.sent[-1]["arg"] == "Практика.txt"
        s.bot.send_document.assert_not_awaited()
        await errands.handle(parse("Уточни поиск без черновика"))
        job_devices.forget("pc")
        assert (await s.tick()).status == "failed"
        assert len(s.sent) == 2
        await errands.handle(Request("jobs_clear"))
        assert not job_search._last

    asyncio.run(run())


@pytest.mark.parametrize("command", ["/find_doc инфляции", "/watch_doc инфляции"])
def test_cancel_before_results_are_sent(scenario, command, monkeypatch):
    s = scenario
    original = job_devices.request

    async def cancel(*args, **kw):
        data = await original(*args, **kw)
        await s.queue.cancel(config.MASTER_ID, 1)
        return data

    async def run():
        monkeypatch.setattr(job_devices, "request", cancel)
        await errands.handle(parse(command))
        assert await s.tick() is None
        s.bot.send_message.assert_not_awaited()
        assert not job_search._last

    asyncio.run(run())


@pytest.mark.parametrize(("command", "target"), [
    ("когда включу ПК, найди файл Смета.xlsx и пришли мне в Telegram", "pc"),
    ("когда закроется winword.exe, пришли мне файл Смета.docx", "winword.exe"),
    ("когда появится файл Смета.xlsx, скинь его мне в телегу", "file"),
    ("/wait_send @work Смета.xlsx", "file"),
])
def test_delivery_plans(command, target):
    req = errands.match(command)
    assert req.action == "send_doc" and req.after == target
    assert "Смета" not in for_history(command)
    assert [s.action for s in errands.plan(req)][-2:] == ["documents.locate", "documents.deliver"]


@pytest.mark.parametrize(("kind", "value", "effect"), [
    ("media", "pause", "media_dispatched"), ("volume", "40", "volume_set"), ("app", "Карты", "app_dispatched")
])
def test_quick_needs_explicit_grant(scenario, kind, value, effect):
    async def run():
        seen = []

        async def send(payload):
            data = json.loads(payload)
            seen.append(data.get("allow_quick"))
            response = effect if seen[-1] else "pending"
            assert job_devices.accept(ws, dict(data, status="done", ok=True, device_id="pc", effect=response, percent=40))

        ws = NS(secure=True, send=send)
        job_devices.st.connected_devices["pc"] = ws
        job_devices.register("pc", ws, ["phone." + kind, "phone.dial"])
        req = parse("/phone_" + kind + " " + value)
        assert "принял запрос" in (await errands.handle(req))[0]
        await enable(kind)
        assert "принял запрос" not in (await errands.handle(req))[0]
        await errands.handle(parse("/dial Максим"))
        assert seen == [None, True, None]

    asyncio.run(run())


def test_wait_send_and_pdf_normalization(scenario):
    from sakura_core import job_delivery
    s = scenario

    async def run():
        await enable("send")
        await errands.handle(parse("/wait_send @pc Задача.txt"))
        assert (await s.tick()).status == "waiting"
        data = "Версия в старой кодировке".encode("cp1251")
        s.file.with_name("Задача.txt").write_bytes(data)
        s.now[0] += 180
        assert (await s.tick()).status == "queued"
        assert (await s.tick()).status == "done"
        _, file = s.bot.send_document.await_args.args
        assert file.data == data
        assert job_delivery._read_selected(file.filename, data)["body"] == data.decode("cp1251")
        assert job_delivery.convert(file.filename, data).startswith(b"%PDF-")
        with pytest.raises(ValueError):
            job_delivery.convert(file.filename, b"\x00\xff\x00")

    asyncio.run(run())


def test_read_retry_is_bounded(scenario, monkeypatch):
    s = scenario

    async def run():
        transport = AsyncMock(return_value=None)
        monkeypatch.setattr(job_devices, "request", transport)
        await errands.handle(parse("/send_doc Практика.txt"))
        for delay in (5, 10):
            assert (await s.tick()).status == "waiting"
            s.now[0] += delay
        assert (await s.tick()).status == "failed"
        assert await s.tick() is None and transport.await_count == 3
        s.bot.send_document.assert_not_awaited()

    asyncio.run(run())


def test_process_then_document_on_same_computer(scenario, monkeypatch):
    s = scenario
    peer = job_devices.candidates("documents.search")[0]
    job_devices.register("pc", peer.socket, [*peer.features, "process.check"])
    process = iter([True, True, False])
    original = job_devices.request

    async def request(pc, action, arg, **kw):
        assert pc.device == "pc"
        if action == "process.check":
            return {"status": "done", "ok": True, "running": next(process)}
        return await original(pc, action, arg, **kw)

    async def run():
        monkeypatch.setattr(job_devices, "request", request)
        await enable("send")
        await errands.handle(parse("когда закроется notepad.exe, пришли мне файл Практика.txt"))
        assert (await s.tick()).status == "queued"
        assert (await s.tick()).status == "waiting"
        assert not s.sent
        s.now[0] += 30
        assert (await s.tick()).status == "queued"
        assert (await s.tick()).status == "queued"
        assert (await s.tick()).status == "done"
        s.bot.send_document.assert_awaited_once()

    asyncio.run(run())


def test_pause_while_reading_requires_manual_selection_after_resume(scenario, monkeypatch):
    s = scenario
    original = job_devices.request

    async def request(peer, action, arg, **kw):
        result = await original(peer, action, arg, **kw)
        if action in job_devices.FETCH:
            await s.queue.pause(config.MASTER_ID, 1)
        return result

    async def run():
        monkeypatch.setattr(job_devices, "request", request)
        await enable("send")
        await errands.handle(parse("/send_doc Практика.txt"))
        assert (await s.tick()).status == "queued"
        assert (await s.tick()).status == "paused"
        await s.queue.resume(config.MASTER_ID, 1)
        s.now[0] += 5
        assert (await s.tick()).status == "done"
        s.bot.send_message.assert_awaited_once()
        s.bot.send_document.assert_not_awaited()

    asyncio.run(run())


@pytest.mark.parametrize("text", [
    "найди файл заметки.txt", "найди файл заметки.txt и скинь его в телегу",
    "/find_doc Смета.xlsx и отправь мне в Telegram", "можешь найти файл и отправить мне в Telegram?",
    "найди файл и не отправляй мне в Telegram", "/send_doc @work", "/prepare_doc @номер План.txt",
])
def test_no_implicit_authorization(text):
    request = errands.match(text)
    assert not request or request.action not in {"send_doc", "prepare_doc"}
