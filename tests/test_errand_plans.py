"""Исполнение плана от команды владельца до квитанции Telegram, без внешней сети."""

import asyncio
import json
from datetime import datetime
from types import SimpleNamespace
from unittest.mock import AsyncMock

import pytest

import config
from sakura_core import errands, job_devices
from sakura_core.autonomy import Queue, reports
from sakura_core.job_requests import MOSCOW, parse

OWNER = 784
NOW = datetime(2026, 12, 31, 8, 1, tzinfo=MOSCOW)


@pytest.fixture
def env(tmp_path, monkeypatch):
    setup = SimpleNamespace(now=NOW.timestamp(), path=tmp_path / "errands.db")
    receipt = SimpleNamespace(message_id=7, chat=SimpleNamespace(id=OWNER))
    setup.bot = SimpleNamespace(send_message=AsyncMock(return_value=receipt),
                                send_document=AsyncMock(return_value=receipt))
    setup.msg = SimpleNamespace(message_id=123, answer=AsyncMock(),
                                from_user=SimpleNamespace(id=OWNER),
                                chat=SimpleNamespace(id=OWNER, type="private"))
    monkeypatch.setattr(config, "MASTER_ID", OWNER)
    monkeypatch.setattr(errands, "queue", lambda: Queue(setup.path, clock=lambda: setup.now))
    monkeypatch.setattr(errands, "time", SimpleNamespace(time=lambda: setup.now))
    monkeypatch.setattr(errands.chat_log, "is_paused", lambda: False)
    monkeypatch.setattr(errands.intimacy_mode, "is_active", lambda: False)
    monkeypatch.setattr(job_devices, "_peers", {})
    monkeypatch.setattr(job_devices, "_pending", {})
    monkeypatch.setattr(job_devices, "is_master_device", lambda device: device.startswith("pc"))
    setup.report = {"text": "Материалы <A&B>", "fingerprint": "abc"}
    monkeypatch.setattr(reports, "snapshot", lambda kind: setup.report)
    return setup


async def tick(env):
    # Каждый раз открываем новую очередь, как при перезапуске приложения.
    return await errands.queue().tick(
        lambda job, step: errands.execute(job, step, env.bot), owner=OWNER
    )


def test_daily_pdf_delayed_pause_resume_and_next_run(env, monkeypatch):
    monkeypatch.setattr(errands.delivery, "as_pdf", lambda title, content: b"mock pdf")

    async def case():
        req = parse("/brief 08:00 pdf", now=NOW)
        assert req.run_at == datetime(2027, 1, 1, 8, tzinfo=MOSCOW).timestamp()
        await errands.handle(req, key="brief:1")
        assert await tick(env) is None
        job, = await errands.queue().list(OWNER)
        await errands.handle(parse(f"/job pause {job.id}"))
        env.now = req.run_at + 20
        assert await tick(env) is None
        env.bot.send_document.assert_not_awaited()
        await errands.handle(parse(f"/job resume {job.id}"))
        completed = await tick(env)
        assert completed.status == "done" and completed.results[0]["message_id"] == 7
        chat, file = env.bot.send_document.await_args.args
        assert chat == OWNER and file.filename.endswith(".pdf") and file.data == b"mock pdf"
        pending = await errands.queue().get(OWNER, job.id)
        assert pending.status == "queued" and pending.run_at == req.run_at + 86400
        await errands.handle(parse(f"/job cancel {job.id}"))
        env.now += 86400
        assert await tick(env) is None
        env.bot.send_document.assert_awaited_once()

    asyncio.run(case())


def test_digest_after_restart_skips_unchanged_schedule_and_waits_in_private_mode(env, monkeypatch):
    async def case():
        await errands.handle(parse("/watch_schedule"))
        first = await tick(env)
        assert first.status == "done"
        assert env.bot.send_message.await_args.args == (OWNER, env.report["text"])
        assert env.bot.send_message.await_args.kwargs["parse_mode"] is None
        env.now += 1799
        assert await tick(env) is None
        env.now += 1
        same = await tick(env)
        assert same.status == "done" and same.results[0]["fingerprint"] == "abc"
        env.bot.send_message.assert_awaited_once()
        env.now += 1800
        env.report.update(fingerprint="def", text="Новая аудитория")
        monkeypatch.setattr(errands.chat_log, "is_paused", lambda: True)
        assert (await tick(env)).status == "waiting"
        env.bot.send_message.assert_awaited_once()
        monkeypatch.setattr(errands.chat_log, "is_paused", lambda: False)
        env.now += 60
        assert (await tick(env)).status == "done"
        assert env.bot.send_message.await_count == 2
        assert env.bot.send_message.await_args.args == (OWNER, "Новая аудитория")

    asyncio.run(case())


@pytest.mark.parametrize("kind", ["wrong_chat", "no_id", "timeout"])
def test_no_repeat_when_telegram_receipt_is_uncertain(env, kind):
    async def case():
        if kind == "timeout":
            env.bot.send_message.side_effect = TimeoutError
        elif kind == "no_id":
            env.bot.send_message.return_value.message_id = 0
        else:
            env.bot.send_message.return_value.chat.id = OWNER + 1
        await errands.handle(parse("/watch_schedule"))
        job = await tick(env)
        assert job.status == "unknown"
        env.now += 86400
        assert await tick(env) is None
        env.bot.send_message.assert_awaited_once()

    asyncio.run(case())


def test_private_owner_only_no_forwarded_command_and_duplicate(env):
    async def case():
        msg = env.msg
        msg.chat.type = "group"
        await errands.telegram(msg, "/brief", env.bot)
        msg.chat.type = "private"
        msg.from_user.id = OWNER + 1
        await errands.telegram(msg, "/brief", env.bot)
        msg.from_user.id = OWNER
        msg.forward_origin = object()
        await errands.telegram(msg, "/brief", env.bot)
        assert await errands.queue().list(OWNER) == []
        msg.forward_origin = None
        assert await errands.telegram(msg, "/brief", env.bot)
        assert await errands.telegram(msg, "/brief", env.bot)
        assert len(await errands.queue().list(OWNER)) == 1
        assert (await tick(env)).status == "done"
        assert await tick(env) is None
        env.bot.send_message.assert_awaited_once()

    asyncio.run(case())


def test_privacy_changed_while_pdf_was_being_rendered(env, monkeypatch):
    private = False

    def render(title, content):
        nonlocal private
        private = True
        return b"mock pdf"

    monkeypatch.setattr(errands.delivery, "as_pdf", render)
    monkeypatch.setattr(errands.intimacy_mode, "is_active", lambda: private)

    async def case():
        req = parse("/brief 08:00 pdf", now=NOW)
        await errands.handle(req)
        env.now = req.run_at
        assert (await tick(env)).status == "waiting"
        env.bot.send_document.assert_not_awaited()

    asyncio.run(case())


def connect(device, response):
    peer = SimpleNamespace(secure=True)

    async def send(payload):
        request = json.loads(payload)
        assert request["action"] == "process.check" and request["arg"] == "example.exe"
        packet = {**request, "running": response, "device_id": device, "ok": True, "status": "done"}
        assert job_devices.accept(peer, packet)

    peer.send = AsyncMock(side_effect=send)
    job_devices.st.connected_devices[device] = peer
    job_devices.register(device, peer, ["process.check"])
    return peer


def test_process_waits_for_same_pc_and_verifies_end_then_notifies(env):
    async def case():
        pc = connect("pc1", True)
        other = connect("pc2", False)
        await errands.handle(parse("/watch_process @pc1 example.exe"))
        started = await tick(env)
        assert started.index == 1 and started.results[0]["device"] == "pc1"
        assert (await tick(env)).status == "waiting"
        assert pc.send.await_count == 2
        job_devices.forget("pc1")
        env.now += 30
        assert (await tick(env)).status == "waiting"
        other.send.assert_not_awaited()
        env.bot.send_message.assert_not_awaited()
        connect("pc1", False)
        env.now += 30
        ended = await tick(env)
        assert ended.index == 2 and ended.results[1]["running"] is False
        env.bot.send_message.assert_not_awaited()
        assert (await tick(env)).status == "done"
        assert "example.exe" in env.bot.send_message.await_args.args[1]
        assert await tick(env) is None
        env.bot.send_message.assert_awaited_once()

    asyncio.run(case())


def test_process_expires_after_day_without_pc(env):
    async def case():
        connect("pc1", True)
        await errands.handle(parse("/watch_process example.exe"))
        assert (await tick(env)).status == "queued"
        job_devices.forget("pc1")
        env.now += 86401
        assert (await tick(env)).status == "failed"
        assert await tick(env) is None
        env.bot.send_message.assert_not_awaited()

    asyncio.run(case())


def test_voice_needs_current_owner_connection_at_both_ends(env):
    async def case():
        speak = AsyncMock()
        replaced = connect("pc1", False)
        current = connect("pc1", False)
        data = {"text": "пришли сводку дня", "device_id": "pc1"}
        assert await errands.voice(replaced, data, speak)
        assert await errands.voice(current, {**data, "_errand_source": ("pc1", replaced)}, speak)
        assert not await errands.queue().list(OWNER)
        assert await errands.voice(current, data, speak)
        assert len(await errands.queue().list(OWNER)) == 1

    asyncio.run(case())
