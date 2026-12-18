"""Local-only protocol, privacy and shutdown scenarios."""
import asyncio
import json
import sqlite3
import time
from types import SimpleNamespace
from unittest.mock import AsyncMock, Mock

import pytest

import config
from adapters import commands
from memory import db
from modules import state, tts_server
from sakura_core import (
    bridge, diagnostics, llm, plan_results, proactive, proto_devices, proto_mobile,
    rate_limiter, spending, turn_timing, voice_turns, ws_protocol,
)


@pytest.mark.parametrize("master,kind", [(True, "group"), (False, "private"), (True, "private")])
def test_diagnostics_access(monkeypatch, master, kind):
    message = SimpleNamespace(chat=SimpleNamespace(type=kind), answer=AsyncMock())
    monkeypatch.setattr(commands, "_is_master", lambda _: master)
    reader = AsyncMock(return_value="local")
    monkeypatch.setattr(diagnostics, "report", reader)
    asyncio.run(commands.cmd_diagnostics_impl(message))
    if master and kind == "private":
        message.answer.assert_awaited_once_with("local", parse_mode=None)
    else:
        reader.assert_not_awaited()
        message.answer.assert_not_awaited()


def test_diagnostics_no_secrets_and_no_model_start(tmp_path, monkeypatch):
    monkeypatch.setattr(bridge, "_router", None)
    monkeypatch.setattr(config, "MAIN_MODEL", "secret-model")
    monkeypatch.setattr(state, "connected_devices", {"watch-secret": object()})
    monkeypatch.setattr(proto_devices, "_bye", lambda *_: False)
    monkeypatch.setattr(state, "_pending_commands", {
        "secret": {"ts": time.monotonic(), "status": "sent", "detail": "secret"},
    })
    path = tmp_path / "secret.db"
    monkeypatch.setattr(db, "DB_PATH", path)
    con = sqlite3.connect(path)
    con.executescript("""
        CREATE TABLE master_memory (text, embedding_blob, expires_at);
        INSERT INTO master_memory VALUES ('secret',NULL,NULL), ('secret',1,NULL), ('secret',1,'2020-01-01');
    """)
    con.close()
    ledger = spending.Ledger(tmp_path / "ledger")
    monkeypatch.setattr(spending, "ledger", ledger)
    try:
        ticket = ledger.reserve("gemini-3.5-flash-lite", "chat", "secret", 100)
        assert ledger.totals()[2:] == (1, 1)
        monkeypatch.setattr(turn_timing, "recent_audio", [(False, 50), (True, 12345), (False, None)])
        report = asyncio.run(diagnostics.report())
        assert "secret" not in report and "12345" not in report
        assert "активных записей 2" in report and "вектором 1" in report and "часы 1" in report
        assert "ожидают 1" in report and "p50 50" in report and "без сверки 1" in report
        assert bridge._router is None
        ticket.settle()
        assert ledger.totals()[2:] == (1, 1)  # No provider usage yet.
        ticket.observe(SimpleNamespace(usage_metadata=SimpleNamespace(prompt_token_count=12,
                                                                     candidates_token_count=4)))
        ticket.settle()
        assert ledger.totals()[2:] == (1, 0)
        monkeypatch.setattr(diagnostics, "_memory", Mock(side_effect=RuntimeError("secret")))
        report = asyncio.run(diagnostics.report())
        assert "secret" not in report and "данные недоступны" in report
    finally:
        ledger.db.close()


@pytest.mark.parametrize("payload,status", [
    ({"status": "done", "ok": False}, "failed"), ({"ok": "true"}, "unknown"),
    ({"status": ["done"]}, "unknown"), ({"status": "done", "ok": 1}, "unknown"),
    ({"ok": True}, "done"), ({"status": "noop", "ok": True}, "noop"),
    ({"status": "done"}, "done"), ({}, "unknown"),
])
def test_evidence(payload, status):
    assert plan_results.outcome(payload) == status


def test_transport_one_receipt_even_on_replay(monkeypatch):
    async def run():
        pc = AsyncMock()
        entries = {}
        monkeypatch.setattr(state, "connected_devices", {"pc": pc})
        monkeypatch.setattr(state, "_pending_commands", entries)
        monkeypatch.setattr(proto_devices, "_bye", lambda *_: False)
        monkeypatch.setattr(state, "_last_command_ts", 0)
        def register(action, device):
            entries["registered"] = {"status": "sent", "device": device, "action": action}
            return "registered"
        ctx = {"_register_command": register, "ask_gemini": AsyncMock(), "bot": AsyncMock(),
               "_resolve_command_status": Mock()}
        result = await proto_mobile._remote_command(None, {"action": "music.next", "target": "pc"}, ctx)
        sent = json.loads(pc.send.await_args.args[0])
        assert sent["id"] == result["id"] == "registered"
        msg = dict(id=result["id"], status="done", device_id="pc")
        await ws_protocol.handle_command_result(pc, dict(msg, id=[]), ctx)
        await ws_protocol.handle_command_result(AsyncMock(), msg, ctx)
        item = entries["registered"]
        assert item["status"] == "sent"
        await ws_protocol.handle_command_result(pc, msg, ctx)
        await ws_protocol.handle_command_result(pc, msg, ctx)
        assert item["plan_outcome"] == "done"
        await ws_protocol.handle_command_result(pc, dict(msg, ok=False), ctx)
        assert item["plan_outcome"] == item["status"] == "unknown"
        pc.send.assert_awaited_once()
        ctx["ask_gemini"].assert_not_awaited()
        await asyncio.sleep(0)
    asyncio.run(run())


def test_no_auto_dispatch_to_watch_phone_or_sleeping_pc(monkeypatch):
    from modules import presence_sync
    monkeypatch.setattr(state, "connected_devices", {"watch4": 1, "pc": 2, "phone": 3, "a34": 4})
    monkeypatch.setattr(proto_devices, "_devices", {"a34": {"kind": "phone"}})
    monkeypatch.setattr(proto_devices, "_bye", lambda key: key == "pc")
    assert not presence_sync.is_pc("watch4")
    assert not presence_sync.is_pc("a34")
    with pytest.raises(proto_mobile.V2Error):
        proto_mobile._pick_target_pc("auto")
    with pytest.raises(proto_mobile.V2Error):
        proto_mobile._pick_target_pc("pc")
    state.connected_devices["laptop"] = 5
    assert proto_mobile._pick_target_pc("auto") == ("laptop", 5)


def test_phone_waits_for_consistent_mic_result():
    async def run():
        socket = AsyncMock()
        ack = asyncio.get_running_loop().create_future()
        ack.set_result({"status": "done", "ok": False})
        await proto_mobile._finish_mic_request(socket, "r", "c", "pc", ack)
        assert json.loads(socket.send.await_args.args[0])["code"] == "mic_rejected"
    asyncio.run(run())


def test_audio_clock_and_reconnect(monkeypatch):
    async def run():
        old, new = AsyncMock(), AsyncMock()
        monkeypatch.setattr(state, "connected_devices", {"pc": old})
        turn = voice_turns.Turn("id", "pc", old, t_recv=time.monotonic() - .1)
        token = voice_turns.use(turn)
        try:
            send = tts_server._make_audio_sender(old, "pc")
            old.send.side_effect = ConnectionError()
            with pytest.raises(ConnectionError):
                await send(b"first")
            assert "first_audio" not in turn.marks
            old.send.side_effect = None
            await send(b"second")
            first = turn.marks["first_audio"]
            assert first >= 90
            state.connected_devices["pc"] = new
            await send(b"late")
            await tts_server._make_audio_sender(new, "pc")(b"late")
            assert not await voice_turns.send_reply_delta(old, "pc", "late")
            assert not await voice_turns.send_reply(new, "pc", "late")
            assert turn.marks["first_audio"] == first and old.send.await_count == 2
            new.send.assert_not_awaited()
        finally:
            voice_turns.reset(token)
    asyncio.run(run())


def test_budget_uses_local_text(monkeypatch):
    monkeypatch.setattr(spending, "room", AsyncMock(return_value=False))
    monkeypatch.setattr(llm, "generate", AsyncMock())
    event = proactive.Event("capsule", "key", "local", prompt="draft")
    assert asyncio.run(proactive._render(event)) == "local"
    llm.generate.assert_not_awaited()


def test_concurrent_urgent_ticks_share_delivery(monkeypatch):
    async def run():
        monkeypatch.setattr(proactive, "available", AsyncMock(return_value=True))
        monkeypatch.setattr(proactive, "_choose", lambda: proactive.Event("task", "id", "text", True))
        ready = asyncio.Event()
        release = asyncio.Event()
        async def deliver(*args):
            ready.set()
            await release.wait()
            return "sent"
        monkeypatch.setattr(proactive, "_deliver", deliver)
        task = asyncio.create_task(proactive.tick(None))
        await asyncio.wait_for(ready.wait(), 1)
        assert await proactive.tick(None) == "deferred"
        release.set()
        assert await task == "sent"
    asyncio.run(run())


def test_quota_shutdown_drain(tmp_path, monkeypatch):
    async def run():
        path = tmp_path / "quota.json"
        limiter = rate_limiter.RateLimiter(path=path)
        monkeypatch.setattr(rate_limiter, "_limiter", limiter)
        limiter.take("test")
        await rate_limiter.drain()
        assert limiter._save_task.done()
        assert json.loads(path.read_text(encoding="utf-8"))["used"]["test"] == 1
    asyncio.run(run())
