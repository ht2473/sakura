"""Advisory tasks, execution receipts, concurrent turns. No live agent or API."""
import asyncio
import json
from unittest.mock import AsyncMock, Mock

import pytest

from modules import state
from sakura_core import action_note, bridge, llm, planning, plan_results
from sakura_core.dialog_context import DialogTurn
from sakura_core.router import Router


DRAFT = "1. Собрать данные\n2. Сверить цифры\n3. Отправить отчёт"


def say(r, text, reply="", source="pc", private=False, **kw):
    turn = DialogTurn(private=private)
    d = asyncio.run(r.route(text, turn=turn, source=source, **kw))
    assert not d.actions
    if reply:
        turn.remember(reply)
    return d.reply, turn


def current(r, source="pc"):
    return r.session.dialog.current(source).plan


def start(r):
    say(r, "Составь план подготовки отчёта", DRAFT)


@pytest.mark.parametrize("outline", [
    "1. Первый пункт\n2. Второй пункт", "1) Первый пункт. 2) Второй пункт.",
    "- Первый пункт\n- Второй пункт", "Шаг 1: Первый пункт\nШаг 2: Второй пункт",
])
def test_draft_is_a_proposal_and_does_not_run_tools(outline):
    r = Router(bridge._declarations, llm_parse=AsyncMock())
    _, turn = say(r, "Составь план, чтобы открыть браузер и включить музыку", outline)
    assert "draft" in turn.hint
    assert current(r).origin == "assistant_proposal"
    assert [i.state for i in current(r).items] == ["todo", "todo"]
    r._parse.assert_not_awaited()


@pytest.mark.parametrize("reply", ["Готово.", "1. Первый\n3. Третий", "1. Тест\n2. Тест",
                                   "\n".join(f"{i}. Шаг {i}" for i in range(1, 8))])
def test_incomplete_or_duplicate_reply_not_stored(reply):
    r = Router([])
    say(r, "Составь план поездки", reply)
    assert current(r) is None


def test_local_status_blockage_correction_and_final_check():
    r = Router(bridge._declarations, llm_parse=AsyncMock())
    start(r)
    response, _ = say(r, "Первый шаг готов")
    assert "1 из 3" in response and "Сверить цифры" in response
    response, _ = say(r, "Шаг 2 не удался: нет доступа")
    assert "препятствие" in response and "нет доступа" in response
    _, turn = say(r, "Что дальше?")
    assert "resolve_blocker" in turn.hint
    say(r, "Шаг 2 готов")
    response, _ = say(r, "Шаг 3 выполнен")
    assert "достичь цели" in response
    response, _ = say(r, "Поправка, первый шаг не готов")
    assert "0 из 3" in response
    assert current(r).items[1].state == "recheck"
    response, _ = say(r, "Шаг 1 завершён")
    assert "повторная проверка" in response
    r._parse.assert_not_awaited()


def test_explicit_outline_status_and_replacement_not_commands():
    r = Router(bridge._declarations)
    answer, _ = say(r, "План: открыть браузер; включить музыку; сверить список")
    assert "0 из 3" in answer
    say(r, "Замени второй шаг на Открыть калькулятор")
    assert current(r).items[1].label == "Открыть калькулятор"
    assert "в плане — 3" in say(r, "Шаг 9 готов")[0]
    assert "0 из 3" in say(r, "Что уже сделано?")[0]


def test_pause_show_resume_cancel_user_list():
    r = Router(bridge._declarations)
    assert "Не нашла" in say(r, "Замени первый шаг на открыть браузер")[0]
    say(r, "План: открыть браузер; включить музыку")
    say(r, "Первый шаг готов")
    assert "на паузе" in say(r, "Отложи план")[0]
    assert "2. включить музыку" in say(r, "Покажи план")[0]
    assert current(r).snapshot()["next"] == "paused"
    assert "шаг 2" in say(r, "Продолжи план")[0]
    say(r, "Отмени план")
    assert current(r) is None


def test_similar_titles_and_preserved_blocker():
    r = Router([])
    start(r)
    say(r, "Шаг 1 не удался: нет доступа")
    say(r, "Обнови план", DRAFT)
    old = r.session.dialog.current("pc")
    assert old.plan.items[0].note == "нет доступа"
    say(r, "Составь план подготовки семинара", "1. Выбрать дату\n2. Найти зал")
    assert old is not r.session.dialog.current("pc")
    assert old.plan.snapshot()["next"] == "resolve_blocker"


def test_status_does_not_invalidate_pending_reply():
    r = Router([])
    _, turn = say(r, "Составь план подготовки отчёта")
    assert "составляется" in say(r, "Статус плана")[0]
    turn.remember(DRAFT)
    assert len(current(r).items) == 3


def test_distinct_goals_and_ambiguous_choice():
    r = Router([])
    start(r)
    say(r, "Составь план ремонта", "1. Купить краску\n2. Подготовить стены")
    say(r, "Шаг 1 готов")
    r.session.dialog.pause("pc")
    response, _ = say(r, "Что осталось по плану?")
    assert "ремонт" in response and "отчёт" in response
    assert "0 из 3" in say(r, "второй")[0]
    assert "Собрать данные" in say(r, "Статус плана")[0]


def test_replan_preserves_completed_work_and_changes_constraints():
    r = Router([])
    start(r)
    say(r, "Первый шаг готов")
    say(r, "Без персональных данных.")
    assert current(r).review
    _, turn = say(r, "Пересмотри план", "1. Собрать данные\n2. Обезличить данные\n3. Проверить итог")
    assert "Без персональных данных" in turn.hint
    assert current(r).items[0].state == "reported_done"
    assert not current(r).review
    say(r, "Перестрой план", "1. Забыть всё\n2. Пропустить проверку")
    assert current(r).review and current(r).items[0].state == "reported_done"


def test_replay_of_old_reply_cannot_replace_new_steps():
    r = Router([])
    _, old = say(r, "Составь план подготовки отчёта")
    say(r, "План: проверить даты; сравнить версии")
    old.remember(DRAFT)
    assert current(r).items[0].label == "проверить даты"
    assert current(r).origin == "user"


def test_private_turn_other_device_expiry_and_cancel():
    r = Router([])
    start(r)
    say(r, "Шаг 1 готов", private=True)
    say(r, "Шаг 1 готов", source="watch")
    assert current(r).items[0].state == "todo"
    say(r, "Передумал.")
    assert current(r) is None
    start(r)
    r.session.dialog.current("pc").until = 0
    assert not any(t.plan for t in r.session.dialog.topics("pc"))


def test_missing_goal_and_next_user_input():
    r = Router([])
    assert "цели" in say(r, "Составь план")[0]
    _, turn = say(r, "Подготовить мастерскую", "1. Принести материалы\n2. Разложить образцы")
    assert "мастерскую" in turn.hint and len(current(r).items) == 2


def test_semantic_goal_grounding_no_second_classifier(monkeypatch):
    fake = AsyncMock(return_value=json.dumps({"chat": True, "confidence": .95, "actions": [],
                                               "purpose": {"plan_for": "поездку к морю"}}))
    monkeypatch.setattr(llm, "generate", fake)
    r = Router([], llm_parse=llm.make_llm_parse())
    _, turn = say(r, "Как бы мне продумать поездку к морю?", "1. Уточнить даты\n2. Выбрать маршрут")
    assert "possible_goal" in turn.hint and current(r).origin == "assistant_proposal"
    assert "0 из 2" in say(r, "Что осталось?")[0]
    fake.assert_awaited_once()
    another = Router([], llm_parse=llm.make_llm_parse())
    say(another, "Как растут кристаллы?", DRAFT)
    assert current(another) is None


@pytest.mark.parametrize("text", ["Первый шаг готов?", "Если шаг 1 готов", "Кажется, шаг 2 готов",
                                  "Шаг 1 готов или нет?", "Второй шаг вроде сделан"])
def test_hypotheses_do_not_advance(text):
    assert planning.interpret(text) is None


def test_multi_command_receipts_from_ws_are_scoped(monkeypatch):
    from sakura_core import ws_protocol
    r = Router(bridge._declarations)
    monkeypatch.setattr(bridge, "_router", r)
    entries = {}
    monkeypatch.setattr(state, "_pending_commands", entries)
    monkeypatch.setattr(state, "connected_devices", {})
    fake = AsyncMock(side_effect=[(True, "first"), (True, "last")])
    monkeypatch.setattr(bridge, "execute_decision", fake)
    for identifier in ("first", "last"):
        entries[identifier] = {"device": "pc", "action": "music.next", "status": "sent", "ts": 0}
    ack = AsyncMock()
    ctx = {"ask_gemini": AsyncMock(), "bot": AsyncMock(), "_resolve_command_status": Mock()}

    async def perform():
        await bridge.v3_fast_path("включи музыку и сделай погромче", data={}, device_ws=None,
                                  device_id="pc", register_command=None, source="telegram", ack=ack)
        assert ack.await_args.args[0].count("жду ответ") == 2
        for device, identifier, status in (("phone", "first", "done"), ("pc", "last", "done")):
            await ws_protocol.handle_command_result(None, dict(device_id=device, id=identifier, status=status), ctx)
        result = await r.route("Какие команды выполнены?", source="telegram")
        assert "жду ответ" in result.reply and "выполнено" in result.reply
        await ws_protocol.handle_command_result(None, dict(device_id="pc", id="first", status="failed"), ctx)
        await asyncio.sleep(0)
    asyncio.run(perform())
    assert "ошибка" in say(r, "Статус команд", source="telegram")[0]
    assert "Нет подтверждённых" in say(r, "Статус команд", source="watch")[0]
    assert fake.await_count == 2


@pytest.mark.parametrize("data,expected", [
    ({"status": "done"}, "done"), ({"ok": True}, "done"), ({"status": "noop", "ok": True}, "noop"),
    ({"status": "failed", "ok": True}, "failed"), ({"status": "unsupported"}, "unsupported"),
    ({"result": "ok"}, "unknown"), ({"ok": "yes"}, "unknown"), ({"status": "other", "ok": True}, "unknown"),
])
def test_receipt_must_be_explicit_and_for_right_device(monkeypatch, data, expected):
    step = plan_results.Receipt("test")
    run = plan_results.Run([step])
    entry = {"device": "pc"}
    monkeypatch.setattr(state, "_pending_commands", {"id": entry})
    plan_results.check_result(entry, {"device_id": "pc", **data})
    run.attach(step, "id", "pc")
    assert step.status == expected
    assert ("подтвердило" in run.summary()) == (expected == "done")
    plan_results.check_result(entry, {"device_id": "pc", "status": "failed"})
    assert step.status != "done"
    run.until = 0
    assert "истёк" in run.summary()


@pytest.mark.parametrize("outcome", [RuntimeError(), (False, None), (True, None)])
def test_send_failure_stops_remaining_steps(monkeypatch, outcome):
    r = Router(bridge._declarations)
    monkeypatch.setattr(bridge, "_router", r)
    fake = AsyncMock(side_effect=[outcome, (True, "never")])
    monkeypatch.setattr(bridge, "execute_decision", fake)
    ack = AsyncMock()
    asyncio.run(bridge.v3_fast_path("включи музыку и сделай погромче", data={}, device_ws=None,
                                    device_id="pc", source="pc", register_command=None, ack=ack))
    fake.assert_awaited_once()
    assert "не запускала" in ack.await_args.args[0]


def test_concurrent_hybrid_notes_do_not_cross():
    async def check(text):
        action_note.set_note(text)
        await asyncio.sleep(0)
        assert action_note.current() == text
        action_note.clear()
    async def run():
        await asyncio.gather(check("watch"), check("pc"))
    asyncio.run(run())


def test_text_model_cannot_execute_an_action_while_drafting(monkeypatch):
    from types import SimpleNamespace
    from modules import web_search

    invoked = AsyncMock()
    monkeypatch.setattr(llm, "_run_mind_tool", invoked)
    monkeypatch.setattr(llm, "_build_system", AsyncMock(return_value="SYS"))
    monkeypatch.setattr(llm, "_build_contents", lambda msg, **kw: [msg])
    monkeypatch.setattr(llm, "maybe_read_url", AsyncMock(return_value=""))
    monkeypatch.setattr("config.get_active_key", lambda: "k")
    monkeypatch.setattr(web_search, "needs_search", lambda t: False)
    calls = []

    async def generate(contents, _raw_out, tools):
        declarations = tools[0].function_declarations
        calls.append([f.name for f in declarations])
        if len(calls) == 1:
            fc = SimpleNamespace(name="execute_action", args={"phrase": "переключить музыку"})
            _raw_out.append(SimpleNamespace(
                function_calls=[fc], candidates=[SimpleNamespace(content="tool proposal")]))
            return ""
        return "План готов."

    monkeypatch.setattr(llm, "generate", generate)
    answer = asyncio.run(llm.ask_gemini("Составь план поездки", save_history=False, advisory=True))
    assert answer and len(calls) == 2 and all("execute_action" not in tools for tools in calls)
    invoked.assert_not_awaited()


def test_telegram_draft_skips_device_commands(monkeypatch):
    from adapters import group_chat, telegram
    from modules import intimacy_mode
    from sakura_core import reactions

    r = Router(bridge._declarations)
    monkeypatch.setattr(bridge, "_router", r)
    monkeypatch.setattr(telegram, "get_role", lambda _: "master")
    monkeypatch.setattr(telegram, "_get_active_ws", lambda: (None, None))
    monkeypatch.setattr(telegram, "send_as_conversation", AsyncMock())
    monkeypatch.setattr(telegram, "update_master_status", Mock())
    monkeypatch.setattr(reactions, "get_mood_reaction", lambda _: None)
    monkeypatch.setattr(intimacy_mode, "is_active", lambda *_: False)
    for fn in ("handle_group_message", "handle_device_command", "handle_reply_to_notification"):
        monkeypatch.setattr(group_chat, fn, AsyncMock(return_value=False))
    chat = AsyncMock(return_value=DRAFT)
    monkeypatch.setattr(telegram, "ask_gemini", chat)
    msg = Mock(reply_to_message=None, answer=AsyncMock(), message_id=1,
               forward_date=None, forward_from=None, forward_from_chat=None, forward_origin=None)
    msg.from_user.id = msg.chat.id = 123456789
    msg.text = "Составь план, чтобы открыть браузер и включить музыку"
    asyncio.run(telegram.handle_message(msg))
    group_chat.handle_device_command.assert_not_awaited()
    assert chat.await_args.kwargs["advisory"]
    assert len(current(r, "telegram").items) == 3


def test_voice_handler_does_not_match_triggers_in_plan(monkeypatch):
    from adapters import ws
    from sakura_core import reactions

    r = Router(bridge._declarations)
    monkeypatch.setattr(bridge, "_router", r)
    monkeypatch.setattr(ws, "should_prank", lambda _: False)
    monkeypatch.setattr(ws, "match_voice_trigger", Mock(return_value=None))
    monkeypatch.setattr(ws, "parse_teaching", Mock(return_value=None))
    monkeypatch.setattr(ws, "_im_mark", lambda *_: None)
    monkeypatch.setattr(reactions, "get_mood_reaction", lambda _: None)
    socket = AsyncMock()
    monkeypatch.setattr(state, "connected_devices", {"pc": socket})
    voice = AsyncMock(return_value=(DRAFT, "neutral"))
    ctx = dict(ask_gemini=AsyncMock(), ask_gemini_voice=voice, send_safe=AsyncMock(),
               _find_vip_by_name=Mock(), _translate_en=AsyncMock(), _clean_slate=AsyncMock(),
               _execute_plan=AsyncMock(), _register_command=Mock(), bot=Mock(),
               _get_active_ws=lambda: (socket, "pc"))
    asyncio.run(ws.handle_voice_command(socket, {
        "device_id": "pc", "text": "Составь план, чтобы открыть браузер и включить музыку",
        "active_window": "", "context": []}, ctx))
    assert "draft" in voice.await_args.kwargs["dialog_hint"]
    assert len(current(r).items) == 3
    ws.match_voice_trigger.assert_not_called()
    ctx["_register_command"].assert_not_called()
