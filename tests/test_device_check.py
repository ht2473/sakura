"""Полный обмен флагами с тестовым ПК. Отклонение посторонних полей и старых сеансов."""
import asyncio
import json
from types import SimpleNamespace
from unittest.mock import AsyncMock

import pytest

from sakura_core import errands, job_devices
from sakura_core.job_requests import Request, for_history, parse
from tests import test_owner_autonomy

desktop_bridge = test_owner_autonomy.desktop_bridge
scenario = test_owner_autonomy.scenario


def test_address_pair_and_masking():
    assert parse("/devices_check @pc @phone") == Request("devices_check", "phone", "pc")
    assert parse("/devices_check @pc") == Request("jobs_help")
    assert for_history("/devices_check @pc @mobile") == "Проверка устройств"


@pytest.mark.parametrize("event", ["ok", "missing", "malformed", "disconnect", "paused"])
def test_settings_only_no_telegram_or_actions(scenario, monkeypatch, event):
    s = scenario
    pc, = job_devices.candidates("documents.search")
    job_devices.register(pc.device, pc.socket, [*pc.features, "pc.check"])
    monkeypatch.setattr(job_devices, "is_master_device", lambda _: True)
    calls = []

    async def send(payload):
        cmd = json.loads(payload)
        calls.append(cmd)
        assert cmd["arg"] == "" and cmd["confirmed"] is False
        flags = {"folder": True, "calls": False, "notifications": True, "handoff": True}
        if event == "malformed":
            flags["folder"] = 1
        response = {"action": cmd["action"], "device_id": "phone", "id": cmd["id"], "ok": True,
                    "status": "done", "detail": "private name", "diagnostics": flags, "effect": "checked"}
        assert job_devices.accept(sock, response)
        if event == "disconnect":
            job_devices.forget("phone")

    sock = SimpleNamespace(secure=True, send=send)
    monkeypatch.setitem(job_devices.st.connected_devices, "phone", sock)
    if event != "missing":
        job_devices.register("phone", sock, ["phone.check"])
    if event == "paused":
        monkeypatch.setattr(errands, "blocked", lambda: True)
    text, rows = asyncio.run(errands.handle(parse("Проверь готовность устройств")))
    assert not rows and "private name" not in text and str(s.file) not in text
    if event == "paused":
        assert not calls and not s.sent
    else:
        assert len(s.sent) == 1 and s.sent[0]["action"] == "pc.check"
        assert "Разрешённая папка — да" in text
        assert ("Передача в приложения — да" in text) == (event == "ok")
    s.bot.send_document.assert_not_awaited()


def test_no_fanout_to_two_pcs(scenario, monkeypatch):
    peers = [SimpleNamespace(device=f"pc{i}") for i in range(2)]
    monkeypatch.setattr(job_devices, "candidates", lambda a, _: peers if a == "pc.check" else [])
    monkeypatch.setattr(job_devices, "request", AsyncMock())
    reply, _ = asyncio.run(errands.handle(parse("/devices_check")))
    assert "несколько устройств" in reply
    job_devices.request.assert_not_awaited()
