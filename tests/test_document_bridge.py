"""Запрос с сервера до обработчика ПК, выбор документа и получение в личном чате."""
from __future__ import annotations

import asyncio
import json
from types import SimpleNamespace as NS
from unittest.mock import AsyncMock

import pytest

import config
from desktop.core.control import owner_jobs, safety
from sakura_core import errands, job_delivery, job_devices
from sakura_core.job_requests import parse


@pytest.fixture
def bridge(tmp_path, monkeypatch):
    folder = tmp_path / "Documents" / "Example"
    folder.mkdir(parents=True)
    file = folder / "Практика.txt"
    file.write_bytes("Данные об инфляции".encode())
    monkeypatch.setenv("USERPROFILE", str(tmp_path))
    monkeypatch.setenv("SAKURA_DOCUMENT_ROOTS", str(folder))
    monkeypatch.delenv("OneDrive", raising=False)
    monkeypatch.setitem(safety.PAUSED, "on", False)
    monkeypatch.setattr(job_devices, "_peers", {})
    monkeypatch.setattr(job_devices, "_pending", {})
    monkeypatch.setattr(job_delivery, "_choices", {})
    monkeypatch.setattr(job_devices, "is_master_device", lambda device: device == "pc")
    monkeypatch.setattr(errands, "blocked", lambda: False)

    sent = []
    client = NS(transport=NS(state={"secure": True, "transport": "noise"}),
                server_link=NS(online=True, master=True))

    async def send(payload):
        cmd = json.loads(payload)
        sent.append(cmd)
        result = await owner_jobs.run(client, client._ws, cmd["action"], cmd["id"], cmd["arg"], cmd["confirmed"])
        reply = dict(type="command_result", action=cmd["action"], id=cmd["id"], device_id="pc", **result)
        assert job_devices.accept(client._ws, json.loads(json.dumps(reply)))

    client._ws = NS(secure=True, send=send)
    monkeypatch.setitem(job_devices.st.connected_devices, "pc", client._ws)
    job_devices.register("pc", client._ws, ["documents.search", "documents.fetch"])
    private_chat = NS(type="private", id=config.MASTER_ID)
    receipt = NS(chat=private_chat, message_id=100)
    bot = NS(send_message=AsyncMock(return_value=receipt), send_document=AsyncMock(return_value=receipt))
    return NS(file=file, bot=bot, sent=sent, private=private_chat)


async def select(bridge, index=0, row=0):
    req = parse("/find_doc @pc инфляция")
    step, = errands.plan(req)
    result = await errands.execute(NS(owner=str(config.MASTER_ID), results=()), step, bridge.bot)
    assert result.status == "done"
    message = bridge.bot.send_message.await_args
    assert message.args[0] == config.MASTER_ID
    assert bridge.file.name in message.args[1] and str(bridge.file.parent) not in message.args[1]
    assert "Данные об инфляции" not in message.args[1] and message.kwargs["parse_mode"] is None
    bridge.bot.send_document.assert_not_awaited()
    key = message.kwargs["reply_markup"].inline_keyboard[row][index].callback_data
    return NS(from_user=NS(id=config.MASTER_ID), message=NS(chat=bridge.private), data=key, answer=AsyncMock())


@pytest.mark.parametrize("fmt", ["raw", "pdf"])
def test_selected_document_only_once(bridge, fmt):
    async def run():
        call = await select(bridge, 0 if fmt == "raw" else 1)
        await errands.callback(call, bridge.bot)
        await errands.callback(call, bridge.bot)
        bridge.bot.send_document.assert_awaited_once()
        chat, uploaded = bridge.bot.send_document.await_args.args
        assert chat == config.MASTER_ID
        if fmt == "raw":
            assert uploaded.filename == bridge.file.name
            assert uploaded.data == bridge.file.read_bytes()
        else:
            assert uploaded.filename == bridge.file.with_suffix(".pdf").name
            assert uploaded.data.startswith(b"%PDF-")
        assert [(cmd["action"], cmd["confirmed"]) for cmd in bridge.sent] == [
            ("documents.search", False), ("documents.fetch", True)]
        assert str(bridge.file) not in str(bridge.sent)

    asyncio.run(run())


@pytest.mark.parametrize("index", [0, 1])
def test_process_pair(bridge, index):
    async def run():
        other = bridge.file.with_name("Черновик.txt")
        other.write_bytes("Индекс инфляции за май".encode())
        call = await select(bridge, index=index, row=2)
        await errands.callback(call, bridge.bot)
        await errands.callback(call, bridge.bot)
        bridge.bot.send_document.assert_awaited_once()
        _, uploaded = bridge.bot.send_document.await_args.args
        if index:
            assert uploaded.filename == "combined.pdf"
            assert uploaded.data.startswith(b"%PDF-")
        else:
            assert uploaded.filename == "changes.txt"
            diff = uploaded.data.decode("utf-8-sig")
            assert "Данные об инфляции" in diff and "Индекс инфляции за май" in diff
        assert len(bridge.sent) == 3

    asyncio.run(run())


@pytest.mark.parametrize("reason", ["stranger", "group", "changed", "lost", "paused"])
def test_no_delivery(bridge, monkeypatch, reason):
    async def run():
        call = await select(bridge)
        if reason == "stranger":
            call.from_user.id += 1
        elif reason == "group":
            call.message.chat = NS(type="group", id=config.MASTER_ID)
        elif reason == "changed":
            bridge.file.write_bytes(b"unexpected content")
        elif reason == "lost":
            job_devices.forget("pc")
        elif reason == "paused":
            monkeypatch.setattr(errands, "blocked", lambda: True)
        await errands.callback(call, bridge.bot)
        bridge.bot.send_document.assert_not_awaited()
        assert len(bridge.sent) == (2 if reason == "changed" else 1)

    asyncio.run(run())
