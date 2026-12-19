"""Тесты маршрутизации голоса, strict work_requests и параллельного multi-intent tool loop."""

from __future__ import annotations

import asyncio
import base64
from types import SimpleNamespace
from unittest.mock import AsyncMock

import pytest

from sakura_core import bridge, llm
from sakura_core.work_requests import parse, wants_llm_orchestration


@pytest.mark.parametrize(
    "text,expected_op",
    [
        ("/work", "history"),
        ("/work_help", "help"),
        ("/work_erase_confirm", "erase"),
        ("/muiv", "study"),
        ("/muiv_sync", "sync"),
        ("Покажи журнал «Практика»", "dataset"),
        ("Запиши в журнал «Практика»: ID;Имя\n1;Ира", "register"),
        ("Пришли файл №5", "resend"),
        ("Покажи отчёт №12", "inspect"),
        ("Переведи файл №5 в PDF", "convert"),
        ("Сверь МУИВ", "sync"),
    ],
)
def test_work_requests_strict_keeps_explicit_commands(text, expected_op):
    req = parse(text, strict=True)
    assert req is not None and req.op == expected_op


@pytest.mark.parametrize(
    "text",
    [
        "Сделай отчёт в PDF",
        "Составь таблицу расходов в Excel",
        "Подготовь презентацию на тему ИИ",
        "Переделай последний файл в Word",
        "Скинь мне этот документ на ПК",
        "Сделай Word, ой нет, лучше PDF и отправь в телеграм",
        "Напиши скрипт на Python для парсинга CSV",
    ],
)
def test_work_requests_strict_releases_natural_speech(text):
    assert parse(text, strict=True) is None
    assert wants_llm_orchestration(text) is True


def test_wants_llm_orchestration_leaves_simple_commands_fast():
    for simple in (
        "включи музыку",
        "громче",
        "поставь таймер на 5 минут",
        "привет как дела",
        "выключи компьютер",
    ):
        assert wants_llm_orchestration(simple) is False, simple


def test_wants_llm_orchestration_catches_self_correction_and_multi():
    assert wants_llm_orchestration("включи музыку хотя нет лучше тишину") is True
    assert wants_llm_orchestration("найди курс доллара и ещё поставь таймер и как дела") is True
    assert wants_llm_orchestration("сделай заметку ой нет, лучше напоминание") is True


def test_v3_fast_path_bypasses_router_for_orchestration(monkeypatch):
    called = []

    class _FakeRouter:
        async def route(self, *args, **kwargs):
            called.append(True)
            raise AssertionError("router.route должен пропускаться для orchestration-запросов")

    monkeypatch.setattr(bridge, "get_router", lambda: _FakeRouter())
    res = asyncio.run(bridge.v3_fast_path(
        "Сделай отчёт в PDF и скинь на ПК",
        data={}, device_ws=None, device_id="phone", register_command=lambda *a: "c1",
    ))
    assert res is False
    assert called == []


def test_max_tool_steps_is_8():
    assert llm.MAX_TOOL_STEPS == 8


def test_ask_gemini_parallel_tools_and_error_isolation(monkeypatch):
    # Два вызова в одном ответе: один падает, второй должен успешно выполниться параллельно.
    from google.genai import types as _t

    fc_ok = _t.FunctionCall(name="ok_tool", args={"x": 1})
    fc_err = _t.FunctionCall(name="bad_tool", args={"x": 2})
    resp_tools = SimpleNamespace(
        function_calls=[fc_ok, fc_err],
        candidates=[SimpleNamespace(content=None)],
    )
    resp_final = SimpleNamespace(function_calls=[], candidates=[])
    seq = [resp_tools, resp_final]
    seen_contents = []
    started = []

    async def fake_generate(contents, _raw_out=None, **kwargs):
        seen_contents.append(list(contents))
        item = seq.pop(0)
        if _raw_out is not None:
            _raw_out.append(item)
        return "Готово, Мастер!" if not seq else ""

    async def fake_run_tool(name, args):
        started.append(name)
        await asyncio.sleep(0.02)
        if name == "bad_tool":
            raise RuntimeError("network timeout")
        return "generated:file.pdf"

    async def fake_build_system(*args, **kwargs):
        return "SYSTEM"

    monkeypatch.setattr(llm, "generate", fake_generate)
    monkeypatch.setattr(llm, "_run_mind_tool", fake_run_tool)
    monkeypatch.setattr(llm, "_build_system", fake_build_system)
    monkeypatch.setattr(llm, "_build_contents", lambda msg, **kw: [msg])
    monkeypatch.setattr(llm, "_web_search", AsyncMock(return_value=SimpleNamespace(ok=False, facts="", sources=[])))
    monkeypatch.setattr("config.get_active_key", lambda: "test-key")
    monkeypatch.setattr("modules.web_search.needs_search", lambda _m: False)

    reply = asyncio.run(llm.ask_gemini(
        "Сделай PDF и найди инфу",
        save_history=False,
        search=True,
        channel="tg_private",
        chat_id=42,
        device_id="pc",
    ))
    assert "Готово" in reply
    assert started == ["ok_tool", "bad_tool"]
    # Второй вызов generate получил ОБА function_response в одном user-контенте
    tool_msg = seen_contents[1][-1]
    assert len(tool_msg.parts) == 2
    r0 = tool_msg.parts[0].function_response
    r1 = tool_msg.parts[1].function_response
    assert r0.name == "ok_tool" and r0.response == {"result": "generated:file.pdf"}
    assert r1.name == "bad_tool" and "RuntimeError" in r1.response["error"]


def test_tg_voice_delegates_to_process_master_text(monkeypatch):
    from adapters import media, telegram

    captured = {}

    async def fake_process(msg, text, *, is_voice=False):
        captured["text"] = text
        captured["is_voice"] = is_voice
        captured["chat_id"] = msg.chat.id

    async def fake_llm_generate(*args, **kwargs):
        return "Сделай отчёт в PDF про архитектуру и скинь на ПК"

    class _FakeAudio:
        def export(self, path, format="wav"):
            with open(path, "wb") as f:
                f.write(b"RIFFWAVE")

    class _FakeSeg:
        @staticmethod
        def from_ogg(_p):
            return _FakeAudio()

    fake_bot = AsyncMock()
    fake_bot.get_file = AsyncMock(return_value=SimpleNamespace(file_path="voice.ogg"))

    async def fake_dl(_fp, dest):
        with open(dest, "wb") as f:
            f.write(b"OGG")

    fake_bot.download_file = fake_dl
    fake_msg = SimpleNamespace(
        from_user=SimpleNamespace(id=123),
        chat=SimpleNamespace(id=123, type="private"),
        voice=SimpleNamespace(file_id="v1"),
        answer=AsyncMock(),
    )

    monkeypatch.setattr(telegram, "_process_master_text", fake_process)
    monkeypatch.setattr(llm, "generate", fake_llm_generate)
    monkeypatch.setitem(__import__("sys").modules, "pydub", SimpleNamespace(AudioSegment=_FakeSeg))

    asyncio.run(media.handle_voice_impl(
        fake_msg,
        bot=fake_bot,
        is_master=lambda _u: True,
        get_active_key=lambda: "k",
        get_client=lambda _k: None,
        mark_key_used=lambda _k: None,
        ask_gemini=AsyncMock(),
        send_as_conversation=AsyncMock(),
    ))
    assert captured == {
        "text": "Сделай отчёт в PDF про архитектуру и скинь на ПК",
        "is_voice": True,
        "chat_id": 123,
    }
    fake_msg.answer.assert_not_awaited()


def test_ws_routes_file_and_tg_request_to_ask_gemini_with_tts_hint(monkeypatch):
    from adapters import ws
    from modules import ws_auth
    from sakura_core import voice_turns

    monkeypatch.setattr(ws_auth, "_MASTER_DEVICES", {"pc"})
    monkeypatch.setattr(ws, "_has_tg_trigger", lambda _t: (_ for _ in ()).throw(AssertionError("tg_share не должен перехватывать")))
    monkeypatch.setattr(ws, "stream_tts_to_device", AsyncMock())
    monkeypatch.setattr(voice_turns, "send_reply", AsyncMock())
    monkeypatch.setattr(ws, "tts_preconnect", AsyncMock())
    monkeypatch.setattr(ws, "tts_release_preconnect", AsyncMock())

    captured = {}

    async def fake_ask_gemini(text, **kwargs):
        captured["text"] = text
        captured.update(kwargs)
        return "Сделала отчёт и отправила в Telegram."

    ctx = {
        "ask_gemini": fake_ask_gemini,
        "ask_gemini_voice": AsyncMock(side_effect=AssertionError("ask_gemini_voice не должен вызываться")),
        "send_safe": AsyncMock(),
        "_find_vip_by_name": lambda *a: None,
        "_translate_en": AsyncMock(),
        "_clean_slate": AsyncMock(),
        "_execute_plan": AsyncMock(),
        "_register_command": lambda *a: "c1",
        "_get_active_ws": lambda: (None, None),
        "bot": AsyncMock(),
    }
    asyncio.run(ws._handle_voice_command_inner(
        AsyncMock(),
        {"device_id": "pc", "channel": "voice", "text": "Сделай PDF и скинь в телеграм"},
        ctx,
        0.0,
    ))
    assert captured["text"] == "Сделай PDF и скинь в телеграм"
    assert captured["channel"] == "voice"
    assert captured["device_id"] == "pc"
    assert "НЕ зачитывай вслух" in captured.get("extra_system", "")
    ws.stream_tts_to_device.assert_awaited_once()

