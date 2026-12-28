import asyncio
from unittest.mock import AsyncMock

import pytest

from sakura_core import device_check, errands, job_devices, owner_memory, selfcheck
from sakura_core.job_requests import Request, for_history, parse
from tests import test_owner_autonomy

desktop_bridge = test_owner_autonomy.desktop_bridge
scenario = test_owner_autonomy.scenario


def test_private_probe_runs_real_queue_and_roundtrips_all_formats(scenario):
    s = scenario
    assert parse("Сакура, запусти самодиагностику") == Request("selfcheck")
    assert parse("/selfcheck @pc @ph") == Request("selfcheck", "ph", "pc")
    assert parse("/selfcheck @pc").action == "jobs_help"
    assert for_history("/selfcheck @pc @ph") == "Проверка устройств"
    pc, = job_devices.candidates("documents.search")
    job_devices.register(pc.device, pc.socket, [*pc.features, "pc.check", "documents.source"])
    reply, _ = asyncio.run(errands.handle(parse("/selfcheck")))
    assert "оба шага" in reply and "DOCX, XLSX, PPTX, PDF" in reply
    assert "нет подключения" in reply and "/find_in" in reply
    assert [entry["action"] for entry in s.sent] == ["pc.check"]
    assert not list(s.queue.path.parent.glob(".sakura-probe-*"))
    assert not s.queue.path.exists()
    s.bot.send_document.assert_not_awaited()


@pytest.mark.parametrize("event", ["ok", "missing", "malformed"])
def test_phone_results_are_strict_and_do_not_leak(monkeypatch, event):
    peer = job_devices.Peer("ph", object(), frozenset({"phone.check", "phone.sendfile"}))
    payload = dict.fromkeys(device_check._CHECKS["phone.check"], True)
    payload["calendar"] = False
    if event != "missing":
        payload["voice"] = True if event == "ok" else "confidential"
    monkeypatch.setattr(job_devices, "current", lambda _: True)
    monkeypatch.setattr(job_devices, "candidates", lambda *_: [peer])
    monkeypatch.setattr(job_devices, "request", AsyncMock(return_value={
        "ok": True, "status": "done", "diagnostics": payload}))
    _, text = asyncio.run(device_check._check("phone.check", "ph", detailed=True))
    assert "Приложение календаря — нет" in text and "confidential" not in text
    assert ("подтверждения — да" in text) == (event == "ok")
    assert "/phone_sendfile" in text


def test_probe_isolates_failures_and_checks_privacy(scenario, monkeypatch):
    def probe(ext):
        if ext == "pptx":
            raise ValueError("private path")
        return ext != "xlsx"

    monkeypatch.setattr(selfcheck, "_document", probe)
    monkeypatch.setattr(selfcheck, "_queue", AsyncMock(side_effect=OSError("private path")))
    reply = asyncio.run(selfcheck.run(parse("/selfcheck")))
    assert "private" not in reply and "Сбой пробной" in reply and "DOCX, PDF" in reply and "XLSX, PPTX" in reply
    monkeypatch.setattr(owner_memory, "blocked", lambda: True)
    assert "приватности" in asyncio.run(selfcheck.run(parse("/selfcheck")))
    selfcheck._queue.assert_awaited_once()
    assert not selfcheck._busy


def test_probe_refuses_forwarded_or_overlapping_request(scenario, monkeypatch):
    s = scenario
    s.msg.forward_date = 1
    assert asyncio.run(errands.telegram(s.msg, "/selfcheck", s.bot))
    s.msg.answer.assert_not_awaited()
    monkeypatch.setattr(selfcheck, "_busy", True)
    assert "уже идёт" in asyncio.run(selfcheck.run(parse("/selfcheck")))
