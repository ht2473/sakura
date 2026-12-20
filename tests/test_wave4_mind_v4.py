"""tests/test_wave4_mind_v4.py — комплексные тесты Волны 4 (Mind v4).

Покрывает:
  - Решатель квизов на gemma-4-31b-it (цепочка, 1536 токенов, thinking_level, 3-шаговый ретрай)
  - Быстрый поиск (needs_search без ложных стопов/регистра, cache before plan, fast=True)
  - Компактный каталог build_llm_catalog (экономия >= 30% при сохранении всех id и param)
  - Кольцевой стек недавних окон ПК, Theory of Mind и Zero Guessing в системном промпте
  - Адаптивный thinking_level и нативный tool-call цикл (MAX_TOOL_STEPS=3) в ask_gemini / voice
  - Фолбэк моделей при finish_reason (SAFETY / PROHIBITED_CONTENT / BLOCKLIST / OTHER)
  - Стелс-капсула 18+ в Telegram (chat.db стелс, /vault, кнопки только под последним
    сообщением и при >4096 симв., снятие кнопок с предыдущего, автоудаление при hide/стопе/TTL,
    пропуск v3_fast_path, бесшовное продолжение, контекст 3-го лица и отстранённый guest.md).

Run: .venv/Scripts/python.exe -m pytest tests/test_wave4_mind_v4.py -q
"""

from __future__ import annotations

import asyncio
import importlib
from types import SimpleNamespace
from unittest.mock import AsyncMock, MagicMock

import pytest

import config
import personality
from modules import intimacy_mode as im
from modules import state as st
from modules import web_search as ws
from sakura_core import llm, prompt as P, quiz_solver as qs, registry, send
from sakura_core.search import pipeline


def _run(coro):
    from sakura_core import rate_limiter

    async def isolated():
        try:
            return await coro
        finally:
            await rate_limiter.drain()
            await llm.close_clients()

    return asyncio.run(isolated())


@pytest.fixture(autouse=True)
def _clean_im_state():
    im._reset_state()
    yield
    im._reset_state()


# ── Задача 1: Quiz Solver ──────────────────────────────────────────────

def test_quiz_defaults_31b_and_1536():
    assert config.QUIZ_MODEL_CHAIN == ("gemma-4-31b-it", "gemma-4-26b-a4b-it")
    assert config.QUIZ_MAX_TOKENS == 3072
    assert "исключением неверных вариантов" in qs.STYLE_FULL


def test_quiz_three_attempt_escalation(monkeypatch):
    calls = []
    bad = SimpleNamespace(text='{"reasoning": "вода...', candidates=[])
    good = SimpleNamespace(text='{"answer": {"text": "42"}}', candidates=[])

    async def fake_gen_agent(parts, **kw):
        calls.append((parts[-1].text, kw))
        return SimpleNamespace(model="gemma-4-31b-it", tokens=10, response=bad if len(calls) < 3 else good)

    monkeypatch.setattr(llm, "generate_agent", fake_gen_agent)
    res = _run(qs.solve({"index": 1, "kind": "number", "text": "Ответ?"}))
    assert res["answer"] == {"text": "42"}
    assert len(calls) == 3
    # 1: 31b high reasoning + 3072 (config.QUIZ_MAX_TOKENS)
    assert calls[0][1]["thinking_level"] == "high"
    assert calls[0][1]["max_tokens"] == 3072
    assert qs.STYLE_FULL in calls[0][0]
    # 2: short + minimal + 1024
    assert calls[1][1]["thinking_level"] == "minimal"
    assert calls[1][1]["max_tokens"] == 1024
    assert qs.STYLE_SHORT in calls[1][0]
    # 3: answer_only
    assert calls[2][1]["max_tokens"] == 512
    assert qs.STYLE_ANSWER in calls[2][0]


# ── Задача 2: Thinking, Tool Loop, Recent Windows, ToM ─────────────────

def test_token_budgets_and_thinking_levels():
    assert config.CHAT_MAX_TOKENS == 2048
    assert config.INTIMATE_MAX_TOKENS == 2500

    for lvl in ("minimal", "low", "medium", "high"):
        tc = llm._thinking("gemini-3.5-flash-lite", lvl)
        assert tc is not None
        assert str(tc.thinking_level).lower().endswith(lvl)
    assert llm._thinking("gemma-4-31b-it", "high") is None


def test_is_complex_or_knowledge_query():
    assert llm.is_complex_or_knowledge_query("Напиши Python скрипт для парсинга JSON")
    assert llm.is_complex_or_knowledge_query("Почему небо голубое? Объясни физику")
    assert llm.is_complex_or_knowledge_query("сколько стоит биткоин")
    assert not llm.is_complex_or_knowledge_query("привет")
    assert not llm.is_complex_or_knowledge_query("как дела?")
    assert not llm.is_complex_or_knowledge_query("спокойной ночи")


def test_recent_windows_ring_stack_and_master_prompt():
    st._recent_windows.clear()
    now = 1000.0
    for i in range(7):
        st.record_active_window("laptop", f"Window-{i}", now=now + i * 10)
    wins = st.get_recent_windows("laptop", max_age_s=900, now=now + 70)
    assert [w for w, _ in wins] == ["Window-6", "Window-5", "Window-4", "Window-3", "Window-2"]
    assert all(isinstance(age, int) for _, age in wins)

    # Старые окна > max_age_s отсеиваются
    st.record_active_window("laptop", "OldWin", now=10.0)
    wins2 = st.get_recent_windows("laptop", max_age_s=900, now=2000.0)
    assert all(w != "OldWin" for w, _ in wins2)

    master_sys = personality.get_system_prompt(mode="master")
    guest_sys = personality.get_system_prompt(mode="guest")
    intimate_sys = personality.get_system_prompt(mode="intimate")
    assert "ТЕОРИЯ РАЗУМА" in master_sys and "Нулевое додумывание" in master_sys
    assert "ТЕОРИЯ РАЗУМА" not in guest_sys
    assert "ТЕОРИЯ РАЗУМА" not in intimate_sys


def test_ask_gemini_native_tool_loop_and_compat(monkeypatch):
    # 1. Полный 2-шаговый цикл с реальным generate() через Fake GenAI client
    fc_part = SimpleNamespace(name="get_environment_state", args={})
    resp_tool = SimpleNamespace(
        text="",
        function_calls=[fc_part],
        candidates=[SimpleNamespace(
            finish_reason=SimpleNamespace(name="STOP"),
            content=SimpleNamespace(role="model", parts=[SimpleNamespace(function_call=fc_part)]),
        )],
        usage_metadata=SimpleNamespace(total_token_count=15),
    )
    resp_final = SimpleNamespace(
        text="На ПК открыт редактор VS Code.",
        function_calls=[],
        candidates=[SimpleNamespace(finish_reason=SimpleNamespace(name="STOP"))],
        usage_metadata=SimpleNamespace(total_token_count=20),
    )
    seq = [resp_tool, resp_final]
    captured_contents = []

    class FakeAioModels:
        async def generate_content(self, model, contents, config):
            captured_contents.append(contents)
            return seq.pop(0)

    monkeypatch.setattr(llm, "get_client", lambda k: SimpleNamespace(aio=SimpleNamespace(models=FakeAioModels())))
    monkeypatch.setattr(llm, "_initial_key", lambda k=None: "k")
    monkeypatch.setattr("config.get_active_key", lambda: "k")
    monkeypatch.setattr("config.mark_key_used", lambda k: None)
    monkeypatch.setattr(llm, "_build_system", AsyncMock(return_value="SYS"))
    monkeypatch.setattr(llm, "_build_contents", lambda msg, **kw: [msg])
    monkeypatch.setattr(llm, "maybe_read_url", AsyncMock(return_value=""))
    monkeypatch.setattr(ws, "needs_search", lambda t: False)

    st._recent_windows.clear()
    st.record_active_window("laptop", "VS Code")
    out = _run(llm.ask_gemini("что я сейчас открывал?", save_history=False))
    assert "VS Code" in out
    assert len(captured_contents) == 2
    assert len(captured_contents[1]) == 3  # user + model(fc) + user(function_response)

    # 2. Обратная совместимость со старым моком generate(), возвращающим str
    monkeypatch.setattr(llm, "generate", AsyncMock(return_value="Простой ответ"))
    out2 = _run(llm.ask_gemini("привет", save_history=False))
    assert out2 == "Простой ответ"


def test_ask_gemini_voice_adaptive_thinking(monkeypatch):
    seen = []

    async def fake_stream(contents, **kw):
        seen.append(kw)
        return ("Длинный разбор алгоритма.", "neutral")

    import adapters.voice as av
    monkeypatch.setattr(av, "stream_llm_to_tts", fake_stream)
    monkeypatch.setattr(llm, "_build_system", AsyncMock(return_value="SYS"))
    monkeypatch.setattr(llm, "_build_contents", lambda msg, **kw: [msg])
    monkeypatch.setattr("config.get_active_key", lambda: "k")
    monkeypatch.setattr(ws, "needs_search", lambda t: False)
    monkeypatch.setattr("memory.memory.add_to_history", lambda *a, **k: None)

    _run(llm.ask_gemini_voice("Объясни подробно как работает сортировка слиянием?", websocket=object()))
    assert seen[-1]["thinking_level"] == "medium"
    assert seen[-1]["max_tokens"] >= 1536

    _run(llm.ask_gemini_voice("привет", websocket=object()))
    assert seen[-1]["thinking_level"] == "minimal"
    assert seen[-1]["max_tokens"] == 120


# ── Задача 3: Веб-поиск и компактный каталог ───────────────────────────

def test_needs_search_lowercase_conversational_and_no_mne_block():
    for q in (
        "когда выйдет гта 6",
        "сколько стоит айфон 16",
        "привет, сколько стоит биткоин?",
        "подскажи, какая погода в казани",
        "объясни мне что такое квантовая физика",
        "найди мне рецепт пиццы",
        "покажи мне цену эфира сегодня?",
        "проверь курс доллара",
        "назови столицу бразилии",
        "расскажи про черные дыры",
    ):
        assert ws.needs_search(q), f"должно искать: {q!r}"

    for s in (
        "привет",
        "как дела",
        "что у меня играет",
        "погода сейчас хорошая",
        "переведи на английский",
        "объясни мне",
        "открой браузер",
    ):
        assert not ws.needs_search(s), f"не должно искать: {s!r}"


def test_search_pipeline_cache_before_plan_and_fast_mode(monkeypatch):
    pipeline.reset_cache()
    from sakura_core.search import plan, rank, providers

    plan_calls = 0
    judge_calls = 0
    fetch_calls = 0

    async def fake_plan(q, **kw):
        nonlocal plan_calls
        plan_calls += 1
        return plan.Plan(entity="Bitcoin", queries=["курс биткоина"], source="model")

    async def fake_judge(items, q, entity, **kw):
        nonlocal judge_calls
        judge_calls += 1
        return items

    async def fake_fetch(queries, obj, timeout=8.0):
        nonlocal fetch_calls
        fetch_calls += 1
        return [{"title": "BTC", "url": "https://ex.com", "text": "100k"}]

    monkeypatch.setattr(plan, "make", fake_plan)
    monkeypatch.setattr(rank, "judge", fake_judge)
    monkeypatch.setattr(providers, "fetch_all", fake_fetch)

    ev1 = _run(pipeline.run("сколько стоит биткоин", channel="voice", subject="Bitcoin"))
    assert ev1.ok and plan_calls == 1 and judge_calls == 1 and fetch_calls == 1

    # Повторный запрос: кэш ДО plan.make -> 0 новых вызовов!
    ev2 = _run(pipeline.run("сколько стоит биткоин", channel="voice", subject="Bitcoin"))
    assert ev2.ok and plan_calls == 1 and judge_calls == 1 and fetch_calls == 1

    # fast=True: пропускает и plan.make, и rank.judge
    ev3 = _run(pipeline.run("курс эфира", channel="voice", subject="", fast=True))
    assert ev3.ok and plan_calls == 1 and judge_calls == 1 and fetch_calls == 2


def test_compact_catalog_reduction_preserving_ids_and_params():
    import sakura_core.bridge  # noqa: F401
    decls = registry.load()
    old_len = sum(
        len(f"- {d.id} (param: {d.param.name}): {d.desc}" if d.param else f"- {d.id}: {d.desc}") + 1
        for d in decls
    ) - 1
    cat = registry.build_llm_catalog(decls)
    reduction = 1.0 - (len(cat) / old_len)
    assert 0.30 <= reduction <= 0.45, f"ожидали 30-45% сжатия, получили {reduction:.1%}"
    for d in decls:
        assert d.id in cat
        if d.param is not None:
            assert d.param.name in cat


# ── Задача 4: finish_reason фолбэк, 18+ стелс-капсула, гости, 3-е лицо ─

def test_generate_and_stream_failover_on_blocked_finish_reason(monkeypatch):
    tried = []

    class FakeAioModels:
        async def generate_content(self, model, contents, config):
            tried.append(("gen", model))
            if model == "gemini-3.5-flash-lite":
                return SimpleNamespace(
                    text="",
                    candidates=[SimpleNamespace(finish_reason=SimpleNamespace(name="SAFETY"))],
                )
            return SimpleNamespace(
                text="Чувственный ответ Gemma",
                candidates=[SimpleNamespace(finish_reason=SimpleNamespace(name="STOP"))],
            )

        async def generate_content_stream(self, model, contents, config):
            tried.append(("stream", model))
            if model == "gemini-3.5-flash-lite":
                async def _bad():
                    yield SimpleNamespace(
                        text="",
                        candidates=[SimpleNamespace(finish_reason=SimpleNamespace(name="PROHIBITED_CONTENT"))],
                    )
                return _bad()

            async def _ok():
                yield SimpleNamespace(
                    text="Поток от Gemma",
                    candidates=[SimpleNamespace(finish_reason=SimpleNamespace(name="STOP"))],
                )
            return _ok()

    monkeypatch.setattr(llm, "get_client", lambda k: SimpleNamespace(aio=SimpleNamespace(models=FakeAioModels())))
    monkeypatch.setattr(llm, "_initial_key", lambda k=None: "k")

    out = _run(llm.generate("тест", chain=("gemini-3.5-flash-lite", "gemma-4-31b-it")))
    assert out == "Чувственный ответ Gemma"
    assert ("gen", "gemini-3.5-flash-lite") in tried and ("gen", "gemma-4-31b-it") in tried

    async def _collect():
        chunks = []
        async for tok in llm.stream_tokens("тест", chain=("gemini-3.5-flash-lite", "gemma-4-31b-it")):
            chunks.append(tok)
        return "".join(chunks)

    assert _run(_collect()) == "Поток от Gemma"


def test_intimate_mode_chain_prompt_blocks_and_no_search(monkeypatch):
    im.mark("режим 18+", "tg_private")
    seen_gen = []
    search_called = False

    async def fake_gen(contents, **kw):
        seen_gen.append(kw)
        return "Я рядом с тобой."

    monkeypatch.setattr(llm, "generate", fake_gen)
    monkeypatch.setattr(llm, "maybe_read_url", AsyncMock(return_value=""))
    monkeypatch.setattr("config.get_active_key", lambda: "k")
    monkeypatch.setattr("config.mark_key_used", lambda k: None)

    def _boom_search(_t):
        nonlocal search_called
        search_called = True
        return True

    monkeypatch.setattr(ws, "needs_search", _boom_search)
    reply = _run(llm.ask_gemini("сколько ты готова дать мне прямо сейчас?", channel="tg_private", save_history=True))
    assert reply == "Я рядом с тобой."
    assert not search_called
    assert seen_gen[0]["chain"][0] == "gemma-4-31b-it"
    assert seen_gen[0]["max_tokens"] == config.INTIMATE_MAX_TOKENS
    assert seen_gen[0]["temperature"] == config.INTIMATE_TEMPERATURE == 0.62
    assert seen_gen[0]["top_p"] == config.INTIMATE_TOP_P == 0.82
    assert seen_gen[0]["thinking"] is False
    assert seen_gen[0]["tools"] is None

    # Обычный чат и сложный запрос в ask_gemini: разные temperature / top_p
    im.deactivate("tg_private")
    seen_gen.clear()
    monkeypatch.setattr(ws, "needs_search", lambda _t: False)
    _run(llm.ask_gemini("привет", save_history=False))
    assert seen_gen[-1]["temperature"] == config.CHAT_TEMPERATURE == 0.65
    assert seen_gen[-1]["top_p"] == config.CHAT_TOP_P == 0.90
    _run(llm.ask_gemini("Объясни подробно как работает сортировка слиянием?", save_history=False, search=False))
    assert seen_gen[-1]["temperature"] == config.SMART_TEMPERATURE == 0.35
    assert seen_gen[-1]["top_p"] == config.SMART_TOP_P == 0.85

    # Проверка filter_params для Gemma (сохраняет temperature/top_p) и NO_SAMPLING (отрезает)
    gemma_cfg = llm.filter_params("gemma-4-31b-it", {"temperature": 0.62, "top_p": 0.82})
    assert gemma_cfg == {"temperature": 0.62, "top_p": 0.82}
    assert llm.filter_params("gemini-3.5-flash-lite", {"temperature": 0.65, "top_p": 0.90}) == {}

    # Проверка INTIMATE_INVARIANTS (грамотность, 1 Мастер, без самоповторов, фантазии, темп, внутренняя логика)
    assert "существующими грамотными русскими словами" in personality.INTIMATE_INVARIANTS
    assert "Мастер — один человек" in personality.INTIMATE_INVARIANTS
    assert "Без самоповторов" in personality.INTIMATE_INVARIANTS
    assert "Фантазии Мастера — абсолютный закон" in personality.INTIMATE_INVARIANTS
    assert "Смачный темп (без спидрана)" in personality.INTIMATE_INVARIANTS
    assert "Внутренняя логика сцены и чистый русский язык" in personality.INTIMATE_INVARIANTS

    # Системный промпт в 18+ выкидывает caps/tasks/summary/coding/apps/fortune/ctx_block
    im.mark("режим 18+", "tg_private")
    sys_im = _run(P._build_system(query="открой код", channel="tg_private"))
    assert "КОДИНГ:" not in sys_im
    assert "АКТИВНОСТЬ:" not in sys_im


def test_send_chunking_4096_markup_only_on_last_and_stealth_tg_vault(monkeypatch):
    im.mark("режим 18+", "tg_private")
    sent_calls = []
    edited_calls = []
    deleted_calls = []
    next_mid = [100]

    class FakeBot:
        async def send_message(self, chat_id, text, **kw):
            next_mid[0] += 1
            sent_calls.append((chat_id, text, kw))
            return SimpleNamespace(message_id=next_mid[0], chat=SimpleNamespace(id=chat_id))

        async def send_chat_action(self, chat_id, action):
            pass

        async def edit_message_reply_markup(self, chat_id, message_id, reply_markup=None):
            edited_calls.append((chat_id, message_id, reply_markup))

        async def delete_message(self, chat_id, message_id):
            deleted_calls.append((chat_id, message_id))

    import adapters.telegram as tg
    fake_bot = FakeBot()
    monkeypatch.setattr(tg, "bot", fake_bot)
    monkeypatch.setattr(tg, "MASTER_ID", 777)

    # 1. Сообщение > 4096 символов: НЕ дробится на абзацы, а режется по 4096; кнопки ТОЛЬКО на последнем!
    long_text = ("А" * 4090) + "\n\n" + ("Б" * 500) + "\n\n" + ("В" * 500) + ". Раз! Два! Три!"
    sent1 = _run(tg._send_im_reply(777, long_text))
    assert len(sent_calls) == 2
    assert sent_calls[0][2].get("reply_markup") is None
    assert sent_calls[1][2].get("reply_markup") is not None
    assert im.get_last_markup_msg(777) == sent1[-1].message_id

    # 2. Новое сообщение автоматически снимает кнопки со старого последнего!
    sent2 = _run(tg._send_im_reply(777, "Второй ответ"))
    assert (777, sent1[-1].message_id, None) in edited_calls
    assert im.get_last_markup_msg(777) == sent2[-1].message_id

    # 3. Выключение скрывает и удаляет все отслеженные сообщения
    im.deactivate("tg_private")
    mids = im.pop_tg_messages(777)
    _run(tg._delete_tg_messages(777, mids))
    assert len(deleted_calls) == 3  # 2 чанка первого + 1 второй


def test_vault_command_and_ttl_expiry(monkeypatch):
    import adapters.telegram as tg

    calls = {"sent": [], "deleted": [], "markup_cleared": []}

    class FakeBot:
        async def send_message(self, chat_id, text, **kw):
            mid = 500 + len(calls["sent"])
            calls["sent"].append((chat_id, text, kw))
            return SimpleNamespace(message_id=mid)

        async def delete_message(self, chat_id, message_id):
            calls["deleted"].append((chat_id, message_id))

        async def edit_message_reply_markup(self, chat_id, message_id, reply_markup=None):
            calls["markup_cleared"].append((chat_id, message_id))

    monkeypatch.setattr(tg, "bot", FakeBot())
    monkeypatch.setattr(tg, "MASTER_ID", 777)

    deleted_cmd = []

    class FakeMsg:
        def __init__(self, mid):
            self.message_id = mid
            self.chat = SimpleNamespace(id=777)
            self.from_user = SimpleNamespace(id=777)

        async def delete(self):
            deleted_cmd.append(self.message_id)

    # Включить /vault
    _run(tg.cmd_vault_impl(FakeMsg(11)))
    assert im.is_active("tg_private")
    assert 11 in deleted_cmd
    assert len(calls["sent"]) == 1 and calls["sent"][0][2].get("reply_markup") is not None

    # Протухание TTL отдает накопленные сообщения на автоудаление
    im._state["tg_private"] = (0.0, 0.0)
    _run(tg._cleanup_expired_im_vault())
    assert not im.is_active("tg_private")
    assert (777, 500) in calls["deleted"]


def test_stealth_logging_guest_allegiance_and_third_party(monkeypatch):
    from sakura_core import chat_hooks

    db_records = []
    monkeypatch.setattr(chat_hooks, "record", AsyncMock(side_effect=lambda *a, **k: db_records.append((a, k)) or ({"id": 1}, None)))
    monkeypatch.setattr(chat_hooks, "apply_privacy", AsyncMock(return_value=None))
    monkeypatch.setattr("modules.users.is_master", lambda uid: uid == 777)
    monkeypatch.setattr("config.MASTER_ID", 777)

    im.mark("режим 18+", "tg_private")
    msg = SimpleNamespace(
        text="поцелуй меня",
        chat=SimpleNamespace(type="private", id=777),
        from_user=SimpleNamespace(id=777),
    )
    called = []
    _run(chat_hooks.tg_incoming_middleware(AsyncMock(side_effect=lambda e, d: called.append(True)), msg, {}))
    assert called == [True]
    # Исходящее сообщение от бота в 18+ также НЕ пишется в chat.db
    _run(chat_hooks.on_tg_sent(SimpleNamespace(chat_id=777, text="Интимный ответ")))
    assert db_records == []  # ничего не попало в chat.db

    # Гость: преданность только Мастеру
    guest_txt = personality.get_system_prompt(mode="guest")
    assert "принадлежишь только своему Мастеру" in guest_txt

    # 3-е лицо / пересланное сообщение не попадает в память
    remembered = []
    seen_contents = []

    async def fake_gen_3p(contents, **kw):
        seen_contents.append(str(contents))
        return "Скажи ей спокойно."

    monkeypatch.setattr(llm, "generate", fake_gen_3p)
    monkeypatch.setattr(llm, "_build_system", AsyncMock(return_value="SYS"))
    monkeypatch.setattr(llm, "_build_contents", lambda m, extra_system="", **kw: [f"{extra_system}\n{m}"])
    monkeypatch.setattr(llm, "maybe_read_url", AsyncMock(return_value=""))
    monkeypatch.setattr(ws, "needs_search", lambda t: False)
    monkeypatch.setattr("config.get_active_key", lambda: "k")
    monkeypatch.setattr("memory.memory.add_to_history", lambda *a, **k: None)
    monkeypatch.setattr("sakura_core.memory_tasks.extract_and_remember", lambda *a, **k: remembered.append(a))

    im.deactivate("tg_private")
    _run(llm.ask_gemini("Что ей ответить на сообщение?", is_forwarded=True, save_history=True))
    assert remembered == []
    assert "КОНТЕКСТ 3-ГО ЛИЦА" in seen_contents[-1]


def test_intimate_seamless_continuation_and_v3_skip_in_tg(monkeypatch):
    import adapters.telegram as tg

    # 1. Бесшовное продолжение использует хвост прошлого ответа (~100 симв.)
    im.mark("режим 18+", "tg_private")
    prev = "Начало длинной сцены. " + ("X" * 90) + "КОНЕЦ_ХВОСТА"
    im.set_last_reply("tg_private", prev)
    seen_c = []

    async def fake_gen(contents, **kw):
        seen_c.append(str(contents))
        return "И продолжение прямо оттуда."

    monkeypatch.setattr(llm, "generate", fake_gen)
    monkeypatch.setattr(llm, "_build_system", AsyncMock(return_value="SYS"))
    monkeypatch.setattr(llm, "_build_contents", lambda m, extra_system="", **kw: [f"{extra_system}\n{m}"])
    monkeypatch.setattr(llm, "maybe_read_url", AsyncMock(return_value=""))
    monkeypatch.setattr(ws, "needs_search", lambda t: False)
    monkeypatch.setattr("config.get_active_key", lambda: "k")

    _run(llm.ask_gemini("продолжай", channel="tg_private", save_history=True))
    assert "КОНЕЦ_ХВОСТА" in seen_c[-1]

    # 2. v3_fast_path пропускается в активном 18+, но разрешается с «сакура, ...»
    v3_calls = []

    async def fake_v3(text, **kw):
        v3_calls.append(text)
        return True

    sent = []

    class FakeBot:
        async def send_message(self, chat_id, text, **kw):
            mid = 900 + len(sent)
            sent.append((chat_id, text, kw))
            return SimpleNamespace(message_id=mid)

        async def send_chat_action(self, *a):
            pass

        async def edit_message_reply_markup(self, *a, **k):
            pass

        async def delete_message(self, *a, **k):
            pass

    monkeypatch.setattr(tg, "bot", FakeBot())
    monkeypatch.setattr(tg, "MASTER_ID", 777)
    monkeypatch.setattr("sakura_core.bridge.v3_fast_path", fake_v3)
    monkeypatch.setattr(tg, "is_master", lambda uid: True)
    monkeypatch.setattr(tg, "get_role", lambda uid: "master")
    monkeypatch.setattr(tg, "update_master_status", lambda t: None)
    monkeypatch.setattr("adapters.group_chat.handle_group_message", AsyncMock(return_value=False))
    monkeypatch.setattr("adapters.group_chat.handle_reply_to_notification", AsyncMock(return_value=False))
    monkeypatch.setattr("adapters.group_chat.handle_device_command", AsyncMock(return_value=False))
    monkeypatch.setattr("adapters.persona_commands.pending_input_impl", AsyncMock(return_value=False))
    monkeypatch.setattr("sakura_core.power_confirm.handle_answer", AsyncMock(return_value=False))
    monkeypatch.setattr("sakura_core.bridge.handle_v3_confirm", AsyncMock(return_value=False))
    monkeypatch.setattr(tg, "ask_gemini", AsyncMock(return_value="Ответ без v3"))

    async def _noop(*a, **k):
        return False

    msg_18 = SimpleNamespace(
        text="сделай громче мой пульс",
        chat=SimpleNamespace(type="private", id=777),
        from_user=SimpleNamespace(id=777),
        message_id=41,
        reply_to_message=None,
        answer=AsyncMock(),
    )
    _run(tg.handle_message(msg_18))
    assert v3_calls == []  # v3 не перехватил реплику!

    msg_cmd = SimpleNamespace(
        text="сакура, сделай громче",
        chat=SimpleNamespace(type="private", id=777),
        from_user=SimpleNamespace(id=777),
        message_id=42,
        reply_to_message=None,
        answer=AsyncMock(),
    )
    _run(tg.handle_message(msg_cmd))
    assert v3_calls == ["сакура, сделай громче"]


def test_media_photo_intimate_mode_gemma_and_stealth_delete(monkeypatch):
    import adapters.media as am
    import adapters.telegram as tg

    # conftest.py переопределяет config.VISION_MODEL_CHAIN на 2 модели для изоляции тестов;
    # проверяем реальный дефолт парсера из config.py без env-переменной.
    monkeypatch.delenv("VISION_MODEL_CHAIN", raising=False)
    default_vision = config._parse_model_chain(
        "VISION_MODEL_CHAIN",
        ("gemini-3.5-flash-lite", "gemini-3.1-flash-lite", "gemma-4-31b-it"),
    )
    assert default_vision == ("gemini-3.5-flash-lite", "gemini-3.1-flash-lite", "gemma-4-31b-it")
    # И в конфиге файл объявляет тот же дефолт с gemma-4-31b-it
    from pathlib import Path as _P
    assert "gemma-4-31b-it" in _P("config.py").read_text(encoding="utf-8").split("VISION_MODEL_CHAIN", 1)[1][:180]
    monkeypatch.setattr(config, "VISION_MODEL_CHAIN", default_vision)

    sent_msgs = []
    deleted = []
    edited_markup = []
    history_writes = []

    class FakeBot:
        async def send_chat_action(self, *a):
            pass

        async def get_file(self, file_id):
            return SimpleNamespace(file_path=f"{file_id}.jpg")

        async def download_file(self, file_path, dst):
            with open(dst, "wb") as fp:
                fp.write(b"\xff\xd8\xff\xe0FAKEJPEG")

        async def send_message(self, chat_id, text, **kw):
            mid = 700 + len(sent_msgs)
            msg_obj = SimpleNamespace(message_id=mid, chat=SimpleNamespace(id=chat_id))
            sent_msgs.append((chat_id, text, kw, msg_obj))
            return msg_obj

        async def delete_message(self, chat_id, message_id):
            deleted.append((chat_id, message_id))

        async def edit_message_reply_markup(self, chat_id, message_id, reply_markup=None):
            edited_markup.append((chat_id, message_id, reply_markup))

    fake_bot = FakeBot()
    monkeypatch.setattr(tg, "bot", fake_bot)
    monkeypatch.setattr(tg, "MASTER_ID", 777)

    # 1. Явно активен 18+ режим -> mode="intimate", chain starts with gemma-4-31b-it, thinking=False, track photo + delete on hide
    im.mark("режим 18+", "tg_private")
    seen_prompt_modes = []
    seen_gen_calls = []

    def fake_sys_prompt(*, mode=None, **_kw):
        seen_prompt_modes.append(mode)
        return "INTIMATE_SYS" if mode == "intimate" else "MASTER_SYS"

    async def fake_gen(contents, **kw):
        seen_gen_calls.append(kw)
        return "Горячий ответ по фото."

    monkeypatch.setattr(llm, "generate", fake_gen)
    monkeypatch.setattr("config.get_active_key", lambda: "k")
    monkeypatch.setattr("config.mark_key_used", lambda k: None)

    photo_msg = SimpleNamespace(
        from_user=SimpleNamespace(id=777),
        chat=SimpleNamespace(id=777),
        message_id=555,
        caption="оцени в приватном режиме",
        photo=[SimpleNamespace(file_id="f_hot")],
        reply_to_message=None,
        answer=AsyncMock(),
    )

    _run(am.handle_photo_impl(
        photo_msg,
        bot=fake_bot,
        is_master=lambda uid: uid == 777,
        get_active_key=lambda: "k",
        get_client=lambda k: None,
        mark_key_used=lambda k: None,
        send_as_conversation=tg.send_as_conversation,
        _get_reply_context=lambda m: "",
        get_system_prompt=fake_sys_prompt,
        clean_reply=lambda t: t,
        add_to_history=lambda *a: history_writes.append(a),
        log=tg.log,
    ))

    assert seen_prompt_modes == ["intimate"]
    assert seen_gen_calls[0]["chain"][0] == "gemma-4-31b-it"
    assert seen_gen_calls[0]["max_tokens"] == config.INTIMATE_MAX_TOKENS
    assert seen_gen_calls[0]["temperature"] == 0.62
    assert seen_gen_calls[0]["top_p"] == 0.82
    assert seen_gen_calls[0]["thinking"] is False
    assert history_writes == []  # в history.json не пишется
    kb = sent_msgs[0][2].get("reply_markup")
    assert kb is not None
    btn_texts = [b.text for row in kb.inline_keyboard for b in row]
    assert btn_texts == ["🔥 Дальше", "🔒 Спрятать"]
    assert im.get_last_markup_msg(777) == 700

    # Имитируем нажатие 🔒 Спрятать (Обычный режим) -> удаляются И фото (555), И ответ бота (700)
    im.deactivate("tg_private")
    mids = im.pop_tg_messages(777)
    _run(tg._delete_tg_messages(777, mids))
    assert (777, 555) in deleted and (777, 700) in deleted

    # 2. Обычный режим + цензура gemini-3.x (PROHIBITED_CONTENT) -> фолбэк gemma-4-31b-it и авто-активация 18+!
    seen_models = []

    class FakeAioModels:
        async def generate_content(self, model, contents, config):
            seen_models.append(model)
            if model.startswith("gemini-"):
                return SimpleNamespace(
                    text="",
                    candidates=[SimpleNamespace(finish_reason=SimpleNamespace(name="PROHIBITED_CONTENT"))],
                )
            return SimpleNamespace(
                text="Ответ через Gemma 31B без цензуры.",
                candidates=[SimpleNamespace(finish_reason=SimpleNamespace(name="STOP"))],
            )

    monkeypatch.setattr(llm, "generate", llm._ORIG_GENERATE)
    monkeypatch.setattr(llm, "get_client", lambda k: SimpleNamespace(aio=SimpleNamespace(models=FakeAioModels())))
    monkeypatch.setattr(llm, "_initial_key", lambda k=None: "k")

    photo_msg2 = SimpleNamespace(
        from_user=SimpleNamespace(id=777),
        chat=SimpleNamespace(id=777),
        message_id=556,
        caption=None,
        photo=[SimpleNamespace(file_id="f_spicy")],
        reply_to_message=None,
        answer=AsyncMock(),
    )
    _run(am.handle_photo_impl(
        photo_msg2,
        bot=fake_bot,
        is_master=lambda uid: uid == 777,
        get_active_key=lambda: "k",
        get_client=lambda k: None,
        mark_key_used=lambda k: None,
        send_as_conversation=tg.send_as_conversation,
        _get_reply_context=lambda m: "",
        get_system_prompt=fake_sys_prompt,
        clean_reply=lambda t: t,
        add_to_history=lambda *a: history_writes.append(a),
        log=tg.log,
    ))
    assert seen_models == ["gemini-3.5-flash-lite", "gemini-3.1-flash-lite", "gemma-4-31b-it"]
    assert im.is_active("tg_private")
    assert history_writes == []
    assert 556 in im.pop_tg_messages(777)


def test_master_and_intimate_addressing_rules():
    master_prompt = personality.get_system_prompt(mode="master")
    intimate_prompt = personality.get_system_prompt(mode="intimate")
    from pathlib import Path as _P
    master_md = _P("persona/master.md").read_text(encoding="utf-8")
    intimate_md = _P("persona/intimate.md").read_text(encoding="utf-8")

    # В обычном режиме: чёткое требование называть «Мастер» (на «ты») без конфликта с прислугой
    assert "ОБЯЗАТЕЛЬНО называй пользователя вслух «Мастер» (на «ты»)" in master_prompt
    assert "ОБЯЗАТЕЛЬНО называй пользователя вслух «Мастер» (на «ты»)" in master_md
    assert "чопорная викторианская прислуга" not in master_md

    # В 18+ режиме: живой микс «Мастер» / «милый» / «любимый» / «мой хороший»
    assert "Называй его вслух и «Мастер», и нежными/страстными обращениями" in intimate_prompt
    assert "Называй его вслух и «Мастер», и нежными/страстными обращениями" in personality.INTIMATE_INVARIANTS
    assert "Называй его вслух и «Мастер», и нежными/страстными обращениями" in intimate_md


def test_intimate_preserves_memory_rules_persona_docs_and_caps_dialogue_16(monkeypatch):
    # 1. Окно RAM-диалога 18+ ограничено 16 репликами (8 пар)
    assert im.DIALOGUE_LIMIT == 16
    im.mark("режим 18+", "tg_private")
    for i in range(12):
        im.remember_turn("tg_private", f"u{i}", f"m{i}")
    dlg = im.dialogue("tg_private")
    assert len(dlg) == 16
    assert dlg[0] == ("user", "u4") and dlg[-1] == ("model", "m11")

    # 2. _build_system при intimate СОХРАНЯЕТ rules, memory, intimate_figure, intimate_kb и INTIMATE_INVARIANTS,
    #    но вырезает caps/tasks/summary/coding/apps/fortune/ctx_block/graph
    called = []
    monkeypatch.setattr("memory.db.get_memory_context", lambda q="": called.append("memory") or "MEM_FACT_18")
    monkeypatch.setattr("modules.graph.get_graph_context", lambda q="": called.append("graph") or "GRAPH_NO")
    monkeypatch.setattr("modules.rules.get_rules_context", lambda: called.append("rules") or "USER_RULE_18")
    monkeypatch.setattr("sakura_core.persona.get", lambda name: f"DOC_{name}")

    out = _run(P._build_system(query="помнишь что я люблю и мои правила?", channel="tg_private"))
    assert "memory" in called and "rules" in called
    assert "graph" not in called
    assert "MEM_FACT_18" in out and "USER_RULE_18" in out
    assert "DOC_intimate" in out and "DOC_intimate_figure" in out and "DOC_intimate_kb" in out
    assert "ГРАНИЦЫ" in out
    assert "GRAPH_NO" not in out and "КОДИНГ:" not in out


def test_tts_gemini4_live_cascade_fallback_and_dedicated_api_key(monkeypatch):
    from modules import tts_server as tts

    assert tts.TTS_MODEL == "gemini-4-live"
    assert tts.TTS_FALLBACK_MODELS == ("gemini-3.8-live", "gemini-2.5-flash-native-audio-latest")

    # 1. Каскадный откат моделей: 4-live -> 3.8-live -> 2.5-native
    monkeypatch.setattr(tts, "_primary_down_until", 0.0)
    tried_models = []

    class _CM:
        def __init__(self, m):
            self.m = m

        async def __aenter__(self):
            tried_models.append(self.m)
            if self.m in ("gemini-4-live", "gemini-3.8-live"):
                raise RuntimeError("connect failed")
            return f"sess:{self.m}"

        async def __aexit__(self, *a):
            return False

    fake_client = SimpleNamespace(aio=SimpleNamespace(live=SimpleNamespace(connect=lambda model, config: _CM(model))))

    async def _run_open():
        async with tts._open_session(fake_client) as (sess, m):
            return sess, m

    assert _run(_run_open()) == ("sess:gemini-2.5-flash-native-audio-latest", "gemini-2.5-flash-native-audio-latest")
    assert tried_models == ["gemini-4-live", "gemini-3.8-live", "gemini-2.5-flash-native-audio-latest"]

    # 2. Приоритет TTS_API_KEY + откат на get_active_key() при ошибке
    monkeypatch.setattr(tts, "_primary_down_until", 0.0)
    monkeypatch.setattr(tts, "TTS_MODEL", "gemini-4-live")
    monkeypatch.setenv("TTS_API_KEY", "free-tts-key")
    monkeypatch.setattr(tts, "get_active_key", lambda: "tier1-key")
    used_marks = []
    monkeypatch.setattr(tts, "mark_key_used", lambda k: used_marks.append(k))
    monkeypatch.setattr(tts, "_drop_client", lambda k=None: None)

    assert tts._get_tts_key() == "free-tts-key"
    assert tts._tts_keys_to_try() == ["free-tts-key", "tier1-key"]

    clients_requested = []

    class _OkSession:
        async def send_client_content(self, **kw):
            pass

        async def receive(self):
            yield SimpleNamespace(data=b"\x01\x02", server_content=SimpleNamespace(turn_complete=True))

    class _SessionCM:
        def __init__(self, fail_connect):
            self.fail = fail_connect

        async def __aenter__(self):
            if self.fail:
                raise RuntimeError("tts_api_key quota exceeded")
            return _OkSession()

        async def __aexit__(self, *a):
            return False

    async def fake_get_client(api_key=None):
        eff = api_key or tts._get_tts_key()
        clients_requested.append(eff)
        fail = (eff == "free-tts-key" and clients_requested.count("free-tts-key") >= 2)
        return SimpleNamespace(aio=SimpleNamespace(live=SimpleNamespace(
            connect=lambda model, config: _SessionCM(fail)
        )))

    monkeypatch.setattr(tts, "_get_client", fake_get_client)

    # 2a. Успех на бесплатном ключе: Tier 1 mark_key_used НЕ вызывается
    pkts1 = _run(tts._synthesize("Привет"))
    assert pkts1 == [b"\x01\x02"]
    assert used_marks == []

    # 2b. Сбой на бесплатном ключе -> автоматический откат на tier1-key + mark_key_used('tier1-key')
    pkts2 = _run(tts._synthesize("Привет снова"))
    assert pkts2 == [b"\x01\x02"]
    assert used_marks == ["tier1-key"]


def test_tts_zero_packets_falls_back_to_38_live_and_pins_ws(monkeypatch):
    from modules import tts_server as tts
    from adapters import ws as wh
    from modules import state as st

    monkeypatch.setattr(tts, "_primary_down_until", 0.0)
    monkeypatch.setattr(tts, "TTS_MODEL", "gemini-4-live")
    monkeypatch.setattr(tts, "TTS_FALLBACK_MODEL", "gemini-3.8-live")
    monkeypatch.setenv("TTS_API_KEY", "free-tts-key")
    monkeypatch.setattr(tts, "get_active_key", lambda: "tier1-key")
    monkeypatch.setattr(tts, "mark_key_used", lambda k: None)
    monkeypatch.setattr(tts, "_drop_client", lambda k=None: None)

    opened_models = []

    class _EmptyOrAudioSession:
        def __init__(self, model):
            self.model = model

        async def send_client_content(self, **kw):
            pass

        async def receive(self):
            if self.model == "gemini-4-live":
                yield SimpleNamespace(data=b"", server_content=SimpleNamespace(turn_complete=True))
            else:
                yield SimpleNamespace(data=b"PCM38", server_content=SimpleNamespace(turn_complete=True))

    class _CM:
        def __init__(self, model):
            self.model = model

        async def __aenter__(self):
            opened_models.append(self.model)
            return _EmptyOrAudioSession(self.model)

        async def __aexit__(self, *a):
            return False

    fake_client = SimpleNamespace(aio=SimpleNamespace(live=SimpleNamespace(
        connect=lambda model, config: _CM(model)
    )))
    monkeypatch.setattr(tts, "_get_client", AsyncMock(return_value=fake_client))

    got = []

    async def _collect(pkt):
        got.append(pkt)

    n = _run(tts._live_synthesize("Проверка звука", "спокойная", _collect))
    assert n == 1 and got == [b"PCM38"]
    assert opened_models == ["gemini-4-live", "gemini-3.8-live"]

    # Преконнект с 0 аудио-пакетов также откатывается на обычный синтез
    monkeypatch.setattr(tts, "_primary_down_until", 0.0)
    monkeypatch.setattr(tts, "_claim_preconnected", AsyncMock(return_value=tts._Preconnected(
        _EmptyOrAudioSession("gemini-4-live"), "free-tts-key", asyncio.Event(), None, model="gemini-4-live"
    )))
    got_pref = []

    async def _collect_pref(pkt):
        got_pref.append(pkt)

    n_pref = _run(tts._live_synthesize_preferred("Проверка предконнекта", "спокойная", _collect_pref))
    assert n_pref == 1 and got_pref == [b"PCM38"]

    # Прямой websocket запроса voice_command имеет приоритет над presence_sync/_get_active_ws
    ws_pc = MagicMock()
    ws_pc.send = AsyncMock()
    ws_watch_phone = MagicMock()
    ws_watch_phone.send = AsyncMock()
    monkeypatch.setitem(st.connected_devices, "pc", ws_watch_phone)
    monkeypatch.setitem(st.connected_devices, "phone", ws_watch_phone)
    spoken = []

    async def _fake_stream(phrase, websocket, device_id, **kw):
        spoken.append((phrase, websocket, device_id))

    monkeypatch.setattr(wh, "stream_tts_to_device", _fake_stream)
    monkeypatch.setattr(wh, "tts_preconnect", AsyncMock(return_value=False))
    monkeypatch.setattr(wh, "tts_release_preconnect", AsyncMock())
    monkeypatch.setattr(wh, "tts_ensure_turn_end", AsyncMock())
    monkeypatch.setattr(wh, "pending_forget_active", lambda: False)
    monkeypatch.setattr(wh, "match_voice_trigger", lambda t: None)
    monkeypatch.setattr(wh, "list_cmds", lambda: {"чай": "kettle.boil"})

    ctx = {
        "ask_gemini": AsyncMock(return_value="Твоя команда: чай."),
        "ask_gemini_voice": AsyncMock(),
        "send_safe": AsyncMock(),
        "_find_vip_by_name": lambda *a, **k: None,
        "_translate_en": AsyncMock(),
        "_clean_slate": AsyncMock(),
        "_execute_plan": AsyncMock(return_value=(False, "")),
        "_register_command": lambda *a: "id1",
        "_get_active_ws": lambda: (ws_watch_phone, "phone"),
        "bot": MagicMock(),
    }
    try:
        _run(wh.handle_voice_command(ws_pc, {"device_id": "pc", "text": "покажи команды"}, ctx))
    finally:
        st.connected_devices.pop("pc", None)
        st.connected_devices.pop("phone", None)
    assert spoken and spoken[0][1] is ws_pc and spoken[0][2] == "pc"


def test_dialog_context_and_intent_block_include_recent_windows(monkeypatch):
    import time
    from sakura_core import bridge

    now = time.monotonic()
    st._recent_windows.clear()
    st.record_active_window("pc", "YouTube — Lo-Fi Mix", now=now - 30.0)
    st.record_active_window("pc", "Telegram", now=now - 10.0)
    st.record_active_window("pc", "VS Code", now=now)
    monkeypatch.setattr(bridge, "_router", None)
    ctx = bridge._dialog_context({"active_window": "VS Code"}, "pc", source="pc")
    wins = [t for t, _ in ctx.get("recent_windows", [])]
    assert wins[:2] == ["Telegram", "YouTube — Lo-Fi Mix"]
    block = llm._intent_context_block(ctx)
    assert "недавние окна ПК:" in block and "Telegram" in block and "YouTube — Lo-Fi Mix" in block
    assert "тут слишком громко" in llm.INTENT_SYSTEM and "убери это окно" in llm.INTENT_SYSTEM


# ── Живая речь: нормализатор дат/сокращений и очеловечивание расписания ──

def test_humanize_dates_and_abbrevs():
    from sakura_core.speech_format import humanize_dates_and_abbrevs

    assert humanize_dates_and_abbrevs("Вторник, 08.12 в 18:40, ауд. 525.", current_year=2026) == (
        "Вторник, 8 декабря в 18:40, аудитория 525."
    )
    assert humanize_dates_and_abbrevs("04.12.2026 и 08.12.2027", current_year=2026) == (
        "4 декабря и 8 декабря 2027 года"
    )
    assert humanize_dates_and_abbrevs("ул. Ленина, д. 15, корп. 2, ауд.505") == (
        "улица Ленина, дом 15, корпус 2, аудитория 505"
    )
    assert humanize_dates_and_abbrevs("Сейчас -5.4°C, ветер 9.4 м/с.") == (
        "Сейчас -5.4 градусов, ветер 9.4 метров в секунду."
    )
    # Версии, IP и «и т. д.» не ломаются
    assert humanize_dates_and_abbrevs("Sakura v1.0.0 на 127.0.0.1 и т.д.") == (
        "Sakura v1.0.0 на 127.0.0.1 и т.д."
    )


def test_tts_clean_text_humanizes_dates_and_abbrevs():
    from modules.tts_server import _clean_tts_text, _prepare_tts_speech

    out = _clean_tts_text("Вторник, 08.12 в 18:40: ветер 5 м/с, -3°C, ауд. 525.")
    # В чате остаётся компактное «8 декабря»
    assert "8 декабря" in out and "аудитория 525" in out
    assert "метров в секунду" in out and "-3 градусов" in out
    assert "08.12" not in out and "ауд." not in out

    # Перед отправкой в TTS числа 1..31 перед месяцами переводятся в порядковые слова
    spoken = _prepare_tts_speech(out)
    assert "восьмого декабря" in spoken
    assert "8 декабря" not in spoken
    assert _prepare_tts_speech("1 января, 8 декабря, 23 февраля и 31 декабря") == (
        "первого января, восьмого декабря, двадцать третьего февраля и тридцать первого декабря"
    )
    assert _prepare_tts_speech("Вторник, 08.12 в 18:40, ауд. 525.") == (
        "Вторник, восьмого декабря в 18:40, аудитория 525."
    )


def test_schedule_reply_humanized_via_fast_llm_with_clean_fallback():
    from sakura_core.stylize import SCHEDULE_HUMANIZE_PROMPT, humanize_command_reply

    raw = "Вторник, 08.12 в 18:40 Разработка приложений для мобильных платформ, ауд. 525."
    live = "Мастер, ближайшая пара во вторник, 8 декабря, в 18:40 — разработка мобильных приложений в 525-й аудитории."
    ok_gen = AsyncMock(return_value=live)
    got = _run(humanize_command_reply(raw, action="schedule.next", llm_generator=ok_gen))
    assert got == live
    _, kw = ok_gen.call_args
    assert kw["system"] == SCHEDULE_HUMANIZE_PROMPT
    assert kw["thinking"] is False

    err_gen = AsyncMock(side_effect=TimeoutError("llm timeout"))
    fb = _run(humanize_command_reply(raw, action="schedule.next", llm_generator=err_gen))
    assert fb == "Вторник, 8 декабря в 18:40 Разработка приложений для мобильных платформ, аудитория 525."


def test_master_capitalization_prompt_and_clean_reply():
    # 1. Явное правило про заглавную «М» в обоих режимах (master и intimate)
    rule_fragment = "Слово «Мастер» — это имя собственное, ВСЕГДА пиши его строго с заглавной буквы «М»"
    assert rule_fragment in personality.get_system_prompt(mode="master")
    assert rule_fragment in personality.get_system_prompt(mode="intimate")

    # 2. Нормализация обращения «мастер» -> «Мастер» в clean_reply
    assert llm.clean_reply("мастер, я буквально задыхаюсь от нагрузки.") == (
        "Мастер, я буквально задыхаюсь от нагрузки."
    )
    assert llm.clean_reply("Хорошо, мастер, сделаю прямо сейчас!") == (
        "Хорошо, Мастер, сделаю прямо сейчас!"
    )
    assert llm.clean_reply("Не нашла ничего по этому запросу, мастер.") == (
        "Не нашла ничего по этому запросу, Мастер."
    )
    assert llm.clean_reply("Привет, мастер") == "Привет, Мастер"
    assert llm.clean_reply("Опять не спишь, мастер?") == "Опять не спишь, Мастер?"
    assert llm.clean_reply("Спокойной ночи, мой мастер…") == "Спокойной ночи, мой Мастер…"
    assert llm.clean_reply("Дорогой мастер, пора передохнуть.") == "Дорогой Мастер, пора передохнуть."
    assert llm.clean_reply("Любимый мастер и милый мастер для моего мастера.") == (
        "Любимый Мастер и милый Мастер для моего Мастера."
    )

    # 3. Составные термины, обычные словосочетания и блоки кода не затрагиваются
    assert llm.clean_reply("Сегодня будет классный мастер-класс по Python.") == (
        "Сегодня будет классный мастер-класс по Python."
    )
    assert llm.clean_reply("У него талант мастер поиска уязвимостей.") == (
        "У него талант мастер поиска уязвимостей."
    )
    assert llm.clean_reply("Опытный гроссмастер, конечно, выиграл партию.") == (
        "Опытный гроссмастер, конечно, выиграл партию."
    )
    code_sample = "Привет, мастер!\n```\nмастер, это код\n```"
    assert llm.clean_reply(code_sample) == "Привет, Мастер!\n```\nмастер, это код\n```"






