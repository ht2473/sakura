import asyncio
from types import SimpleNamespace
from unittest.mock import AsyncMock

import pytest

from sakura_core import llm, reply_checks as checks
from sakura_core.work_requests import parse


def test_discussion_precedes_actions():
    assert not parse("Пока только объясни, как отправить файл №7", strict=True)
    assert checks.discussion("Не надо ничего отправлять, покажи черновик.")
    assert checks.discussion("Никому отправлять не нужно.")
    assert not checks.discussion("Отправь документ по почте.")
    assert checks.discussion("Если я скажу «включи свет», что произойдёт?")
    assert checks.ambiguous("Останови это.")
    assert not checks.ambiguous("Останови музыку")
    assert checks.guidance("Разве я неправ?")


@pytest.mark.parametrize("reply", ["Я отправила файл.", "Мастер, уже переключила трек."])
def test_claim_requires_evidence(reply):
    assert "Подтвердить" in checks.check(reply, read_only=True)
    assert "пока нет" in checks.check(reply, pending=True)
    assert checks.check(reply) == reply
    assert checks.check("Я не отправила файл.", read_only=True) == "Я не отправила файл."


def test_advisory_cannot_use_mutating_tools_even_if_model_calls_them(monkeypatch):
    from google.genai import types
    run = AsyncMock()
    seen = []

    async def generate(contents, _raw_out, tools, **kwargs):
        assert not {f.name for t in tools for f in t.function_declarations} & checks.EFFECTS
        if not seen:
            _raw_out.append(SimpleNamespace(function_calls=[
                types.FunctionCall(name=n, args={}) for n in checks.EFFECTS
            ], candidates=[]))
        seen.append(1)
        return "Я отправила файл."

    monkeypatch.setattr(llm, "_run_mind_tool", run)
    monkeypatch.setattr(llm, "generate", generate)
    monkeypatch.setattr(llm, "_build_system", AsyncMock(return_value="OK"))
    monkeypatch.setattr(llm, "_build_contents", lambda msg, **kwargs: [msg])
    monkeypatch.setattr("config.get_active_key", lambda: "test")
    monkeypatch.setattr("modules.web_search.needs_search", lambda _: False)
    reply = asyncio.run(llm.ask_gemini("Только объясни, как это отправить", save_history=False))
    run.assert_not_called()
    assert len(seen) == 2 and "Подтвердить" in reply
