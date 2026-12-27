"""Поручение проходит очередь, выбор способа поиска и проверку разрешений."""
import asyncio
from types import SimpleNamespace
from unittest.mock import AsyncMock

import pytest

from sakura_core import errands, job_devices, job_search, owner_memory
from sakura_core.autonomy import Outcome, Step
from sakura_core.job_requests import Request, for_history, parse
from tests import test_owner_autonomy

desktop_bridge = test_owner_autonomy.desktop_bridge
scenario = test_owner_autonomy.scenario


def semantic_pc():
    peer, = job_devices.candidates("documents.search")
    job_devices.register(peer.device, peer.socket, [*peer.features, "documents.semantic"])


def test_project_to_local_e5_to_private_telegram(scenario, monkeypatch):
    """Реальная модель при её наличии, временные файлы и локальный имитатор Telegram."""
    from desktop.core.control import document_semantic

    pytest.importorskip("onnxruntime")
    pytest.importorskip("tokenizers")
    monkeypatch.setenv("SAKURA_DOCUMENT_SEMANTIC", "1")
    monkeypatch.delenv("SAKURA_DOCUMENT_E5_DIR", raising=False)
    monkeypatch.delenv("SAKURA_DOCUMENT_CLIP_DIR", raising=False)
    if not document_semantic.semantic_configured():
        pytest.skip("Не установлена локальная E5")
    s = scenario
    semantic_pc()
    target = s.file.with_name("B.txt")
    target.write_text("Квитанция на услуги стоматолога. Восстановление эмали и пломбирование.", encoding="utf-8")

    async def run():
        await owner_memory.telegram(s.msg, "/mine project здоровье = лечение зубов", s.bot)
        s.msg.message_id += 1
        await owner_memory.telegram(s.msg, "/materials", s.bot)
        assert (await s.tick()).status == "done"
        assert [x["action"] for x in s.sent] == ["documents.search", "documents.semantic"]
        s.bot.send_document.assert_not_awaited()
        menu = s.bot.send_message.await_args
        assert "1. B.txt" in menu.args[1] and "по смыслу" in menu.args[1]
        call = SimpleNamespace(message=s.msg, from_user=s.msg.from_user, answer=AsyncMock(),
                               data=menu.kwargs["reply_markup"].inline_keyboard[0][0].callback_data)
        await errands.callback(call, s.bot)
        await errands.callback(call, s.bot)
        s.bot.send_document.assert_awaited_once()
        chat, uploaded = s.bot.send_document.await_args.args
        assert chat == s.msg.chat.id and uploaded.data == target.read_bytes()

    asyncio.run(run())


@pytest.mark.parametrize(("words", "key"), [
    ("хранилища", "storage"), ("приложений", "apps"), ("экрана", "display"), ("геолокации", "location")
])
def test_phone_settings(words, key):
    assert parse(f"открой настройки {words} на телефоне") == Request("phone.settings", key)
    assert parse(f"/phone_settings @mobile {key}") == Request("phone.settings", key, "mobile")
    assert parse("Найди файл на телефоне PDF за неделю") == Request("phone.file", "PDF за неделю")


def test_semantic_intent_keeps_scope():
    assert parse("/semantic @home летняя поездка") == Request("semantic", "летняя поездка", "home")
    assert parse("/semantic @bad/pc лето").action == "jobs_help"
    assert parse("/semantic @home").action == "jobs_help"
    assert parse("/semantic @home отпуск\nзимой").action == "jobs_help"
    assert parse("/semantic " + "а" * 650).action == "jobs_help"
    for text in ("/semantic @pc поездка", "Сакура, найди мне на ПК по смыслу поездка и пришли мне в телеграм"):
        assert errands.match(text).action == "semantic"
        assert "поездка" not in for_history(text)


@pytest.mark.parametrize("match", ["по смыслу", "по изображению"])
def test_semantic_evidence_never_allows_automatic_send(match):
    item = {"name": "План.txt", "match": match, "strong": True, "exact": True}
    found = job_search.Found([], [(None, [item])], False, 0)
    assert job_search._scope(found, "План.txt") is None
    assert job_search._scope(found, "билеты домой") is None


@pytest.mark.parametrize("enabled", [True, False])
def test_model_fallback_preserves_refinement_and_manual_selection(scenario, enabled, monkeypatch):
    s = scenario
    if enabled:
        semantic_pc()
    monkeypatch.delenv("SAKURA_DOCUMENT_SEMANTIC", raising=False)
    monkeypatch.delenv("SAKURA_DOCUMENT_CLIP_DIR", raising=False)

    async def run():
        await test_owner_autonomy.enable("send")
        await errands.handle(parse("/semantic @pc инфляции"))
        job = await s.tick()
        assert job.status == "done" and "обычным поиском" in job.note
        assert [x["action"] for x in s.sent] == (["documents.semantic"] if enabled else []) + ["documents.search"]
        await errands.handle(parse("/refine вместо Практика.txt"))
        assert (await s.tick()).status == "done"
        assert s.sent[-1]["arg"] == "Практика.txt"
        assert s.bot.send_message.await_count == 2
        s.bot.send_document.assert_not_awaited()
        assert all(not x["confirmed"] for x in s.sent)

    asyncio.run(run())


def test_retry_does_not_inherit_grant_even_with_bad_flags(scenario, monkeypatch):
    s = scenario
    semantic_pc()
    calls = []

    async def request(peer, action, arg):
        calls.append((peer.session, action, arg))
        if action == "documents.search":
            return {"ok": False, "status": "failed", "files": [], "partial": False}
        item = {"token": "a" * 32, "name": "План.txt", "size": 1, "mtime": 0,
                "match": "по смыслу", "strong": True, "exact": True}
        return {"ok": True, "status": "done", "partial": False, "files": [item], "visual": False}

    async def run():
        monkeypatch.setattr(job_devices, "request", request)
        await test_owner_autonomy.enable("match")
        await errands.handle(parse("/send_doc @pc поездка летом"))
        assert (await s.tick()).status == "queued"
        assert (await s.tick()).status == "done"
        assert [x[1] for x in calls] == ["documents.search", "documents.semantic"]
        assert calls[0][::2] == calls[1][::2]
        s.bot.send_document.assert_not_awaited()
        text = s.bot.send_message.await_args.args[1]
        assert "по смыслу" in text and "OCR" in text

    asyncio.run(run())


@pytest.mark.parametrize("reason", ["watch", "filename", "privacy", "disconnect", "invalid", "unknown", "pause"])
def test_no_expansion_on_watch_or_changed_conditions(scenario, monkeypatch, reason):
    s = scenario
    semantic_pc()
    calls = []

    async def request(peer, action, arg):
        calls.append(action)
        if reason == "disconnect":
            job_devices.forget("pc")
        if reason == "privacy":
            monkeypatch.setattr(errands, "blocked", lambda: True)
        if reason == "pause":
            monkeypatch.setattr(job_search, "_active", AsyncMock(return_value=False))
        if reason == "unknown":
            return None
        return {"ok": False, "status": "failed", "files": None if reason == "invalid" else [], "partial": False}

    async def run():
        monkeypatch.setattr(job_devices, "request", request)
        cmd = "/watch_doc" if reason == "watch" else "/find_doc"
        await errands.handle(parse(cmd + " отчёт" + (".txt" if reason == "filename" else "")))
        assert (await s.tick()).status in {"waiting", "failed", "unknown"}
        assert calls == ["documents.search"]
        s.bot.send_message.assert_not_awaited()
        if reason in ("pause", "disconnect", "privacy"):
            assert not job_search._last

    asyncio.run(run())


def test_retry_policy_limited_by_queue_and_specific_pc(scenario):
    s = scenario

    async def run():
        await errands.handle(parse("/watch_process @offline example.exe"))
        for delay in (5, 10):
            job = await s.tick()
            assert job.status == "waiting" and "ПК" in job.note
            assert await s.tick() is None
            s.now[0] += delay
        assert (await s.tick()).status == "failed"
        assert not s.sent
        await s.queue.submit(1, "Отправка", [Step("documents.deliver")])
        action = AsyncMock(return_value=Outcome.retry("Ошибка"))
        assert (await s.queue.tick(action)).status == "unknown"
        assert await s.queue.tick(action) is None
        action.assert_awaited_once()

    asyncio.run(run())
