"""Переплетённые диалоги. Внешние модели и устройства не вызываются."""
import asyncio
import json
from unittest.mock import AsyncMock, Mock

import pytest

from modules import state
from sakura_core import bridge, llm
from sakura_core.dialog_context import DialogTurn, MAX_TOPICS
from sakura_core.nlu import IntentParse, LlmUnavailable
from sakura_core.registry import Declaration, Param
from sakura_core.router import Router


def ask(router, text, source="pc", **kwargs):
    return asyncio.run(router.route(text, source=source, **kwargs))


@pytest.fixture
def router():
    def lookup(name, trigger):
        return Declaration(id=f"demo.{name}", desc=name, triggers=(trigger,),
                           executor="agent", reversible=True, confirm=False,
                           param=Param(name="query", pattern=trigger + r"\s+(.+)",
                                       required="ask", ask=f"{trigger} — какой?"))
    return Router([lookup("file", "найди файл"), lookup("print", "напечатай файл"),
                   lookup("sheet", "открой таблицу"), lookup("atlas", "покажи карту")],
                  llm_parse=AsyncMock(side_effect=LlmUnavailable("offline")))


@pytest.mark.parametrize("resume", ["Вернись к таблице", "А теперь насчёт таблицы",
                                     "Давай вернёмся к таблице", "Продолжим про таблицу"])
def test_three_unfinished_goals_and_return_out_of_order(router, resume):
    for request in ("открой таблицу", "найди файл", "покажи карту"):
        assert ask(router, request).pending_kind == "clarify"
    assert "таблицу" in ask(router, resume).reply
    result = ask(router, "Бюджет")
    assert (result.action, result.param) == ("demo.sheet", "Бюджет")
    assert router.session.pending is None
    assert not ask(router, "отмени карту").actions
    result = ask(router, "по поводу файла — договор.pdf")
    assert (result.action, result.param) == ("demo.file", "договор.pdf")
    assert not router.session.dialog.topics("pc")
    router._parse.assert_not_awaited()


def test_ambiguous_reference_does_not_replace_or_run_anything(router):
    ask(router, "напечатай файл")
    ask(router, "найди файл")
    for text in ("Вернёмся к файлу", "отмени файл", "насчёт файла — 123.txt"):
        d = ask(router, text)
        assert not d.action and "найди" in d.reply and "напечатай" in d.reply
    assert len(router.session.dialog.topics("pc")) == 2
    result = ask(router, "второй")
    assert "напечатай" in result.reply and not result.actions
    assert ask(router, "пример.pdf").action == "demo.print"


def test_cancel_by_number_does_not_cancel_other_pending_tasks(router):
    ask(router, "напечатай файл")
    ask(router, "найди файл")
    assert "отменить" in ask(router, "отмени файл").reply
    assert not ask(router, "первый").actions
    remaining, = router.session.dialog.topics("pc")
    assert remaining.question.action == "demo.print"


def test_full_reissue_closes_only_the_matching_target(router):
    for target in ("pc", "phone"):
        ask(router, "найди файл", dialog={"_device_id": target})
    result = ask(router, "найди файл report.md", dialog={"_device_id": "pc"})
    assert (result.action, result.param) == ("demo.file", "report.md")
    remaining, = router.session.dialog.topics("pc")
    assert remaining.question.payload["device_id"] == "phone"


@pytest.mark.parametrize("clarification", ["второй вариант", "2", "я про велосипед"])
def test_offline_pronoun_needs_referent_and_keeps_original_question(router, clarification):
    ask(router, "Присматриваю велосипед")
    ask(router, "Мне ещё нужен самокат")
    result = ask(router, "А сколько он весит?")
    assert "велосипед" in result.reply and "самокат" in result.reply
    turn = DialogTurn()
    answer = ask(router, clarification, turn=turn)
    assert not answer.actions
    assert "велосипед" in turn.hint and "сколько он весит" in turn.hint
    assert "самокат" not in turn.hint


def test_expiring_choice_cannot_renumber_other_topics(router):
    ask(router, "напечатай файл")
    ask(router, "найди файл")
    first = router.session.pending_for("pc")
    ask(router, "вернись к файлу")
    first.until = 0
    assert "недоступен" in ask(router, "1").reply
    assert not ask(router, "каталог").actions


def test_private_turn_is_not_reused(router):
    ask(router, "найди файл")
    turn = DialogTurn(private=True)
    assert not ask(router, "личное", turn=turn).actions
    turn.remember("закрытый ответ")
    assert not turn.hint
    assert "личное" not in str(router.session.dialog.candidates("pc"))
    assert "закрытый" not in str(router.session.dialog.candidates("pc"))


@pytest.mark.parametrize("aside", ["Почему так?", "А сколько осталось", "Ты проверяла отчёт",
                                   "Я пока думаю", "Мы обсуждали летний отпуск", "спасибо",
                                   "хорошо", "давай", "ага", "привет"])
def test_utterance_cannot_be_consumed_as_arbitrary_argument(router, aside):
    ask(router, "покажи карту")
    assert not ask(router, aside).actions
    assert not ask(router, "Москва").actions  # приостановленный вопрос не крадёт реплику
    assert ask(router, "вернись к карте").reply
    assert ask(router, "Казань").action == "demo.atlas"


def test_return_does_not_extend_deadline_or_restore_permissions(router):
    ask(router, "найди файл")
    pending = router.session.pending_for("pc")
    original = pending.until
    router.session.expect("confirm", action="demo.print", device="pc")
    ask(router, "какие новости?")
    assert not ask(router, "да").actions
    assert ask(router, "вернись к файлу").reply
    assert pending.until == original
    ask(router, "покажи карту")
    pending.until = 0
    assert not ask(router, "насчёт файла — test.txt").actions
    router.session.cancel()
    assert not router.session.dialog.topics("pc")


def test_local_chat_keeps_answers_in_their_topic(router):
    first = DialogTurn()
    ask(router, "Какой грузовик выбрать для болота?", turn=first)
    first.remember("Попробуй Azov.")
    second = DialogTurn()
    ask(router, "Приняты ли тесты в ЛК?", turn=second)
    second.remember("Один результат неизвестен.")
    followup = DialogTurn()
    ask(router, "А почему?", turn=followup)
    assert "неизвестен" in followup.hint and "Azov" not in followup.hint
    ask(router, "Что приготовить на ужин?")
    back = DialogTurn()
    assert not ask(router, "А у Azov какой расход?", turn=back).actions
    assert "грузовик" in back.hint and "тесты" not in back.hint
    assert len(router.session.dialog.topics("pc")) == 3


def test_semantic_return_without_shared_keywords(monkeypatch):
    # Контракт реального JSON-парсера, не оценка качества самой модели.
    generate = AsyncMock(side_effect=[json.dumps({"actions": [], "topic": topic,
                                                 "chat": True, "confidence": .96})
                                      for topic in ("new", "new", "new", "t1")])
    monkeypatch.setattr(llm, "generate", generate)
    router = Router([], llm_parse=llm.make_llm_parse())
    first = DialogTurn()
    ask(router, "На чём проехать через болото?", turn=first)
    first.remember("Подойдёт Azov 64131.")
    ask(router, "Что там с зачётами в личном кабинете?")
    ask(router, "Кто написал эту песню?")
    back = DialogTurn()
    prefetch = Mock()
    decision = ask(router, "И сколько он жрёт?", turn=back, on_llm=prefetch)
    assert decision.kind == "conversation" and generate.await_count == 4
    opts = generate.await_args.kwargs
    assert "Azov" in opts["system"] and "песню" in opts["system"]
    assert "topic" in opts["response_schema"].properties
    assert "Azov" in back.hint and "зачётами" not in back.hint
    prefetch.assert_not_called()


@pytest.mark.parametrize("topic, confidence", [("t1", .3), ("t531", 1), ("ambiguous", 1)])
def test_uncertain_or_invented_topic_never_dispatches(router, topic, confidence):
    ask(router, "найди файл")
    router._parse = AsyncMock(return_value=IntentParse(topic=topic, confidence=confidence, answer=True))
    result = ask(router, "раздел номер один")
    assert result.reply and not result.actions


def test_classified_answer_is_only_for_active_question(router):
    ask(router, "найди файл")
    router._parse = AsyncMock(return_value=IntentParse(topic="t1", answer=True))
    ask(router, "открой таблицу")
    d = ask(router, "Второй квартал")
    assert d.reply and not d.actions  # t1 был в фоне
    d = ask(router, "Первый квартал")
    assert (d.action, d.param) == ("demo.file", "Первый квартал")
    assert d.verdict is None


def test_stale_classifier_cannot_restore_an_old_focus(router):
    async def delayed(*args):
        await router.route("открой таблицу", source="pc")
        return IntentParse(topic="t1", answer=True)
    ask(router, "найди файл")
    router._parse = delayed
    assert not ask(router, "Второй квартал").actions
    assert router.session.pending_for("pc").action == "demo.sheet"


@pytest.mark.parametrize("confidence", [None, "error", True, 2.0, float("nan")])
def test_bad_answer_confidence_is_not_permission(confidence):
    result = llm._parse_intent_response(json.dumps(
        {"actions": [], "answer": True, "topic": "t1", "confidence": confidence}))
    assert result.confidence == 0


@pytest.mark.parametrize("request_text,value", [
    ("громкость", "90 градусов"), ("нагрей воду", "25 процентов")
])
def test_incompatible_units_never_execute(request_text, value):
    router = Router(bridge._declarations)
    assert ask(router, request_text).pending_kind == "clarify"
    assert not ask(router, value).actions


def test_other_source_has_no_topic_and_cannot_replay_id(router):
    ask(router, "найди файл", "phone")
    router._parse = AsyncMock(return_value=IntentParse(topic="t1", answer=True))
    assert not ask(router, "личный отчёт", "pc").actions
    assert not router._parse.await_args.args[2].get("topics")
    assert ask(router, "report.txt", "phone").action == "demo.file"


def test_dialog_bound_and_late_answer(router):
    first = DialogTurn()
    ask(router, "Выбираю велосипед", turn=first)
    next_turn = DialogTurn()
    ask(router, "Какой велосипед легче?", turn=next_turn)
    next_turn.remember("Алюминиевый")
    first.remember("Стальной")
    assert router.session.dialog.current("pc").reply == "Алюминиевый"
    router._parse = AsyncMock(return_value=IntentParse(topic="new"))
    for i in range(12):
        ask(router, f"Новая тема {i}" + "!" * 300)
    topics = router.session.dialog.topics("pc")
    assert len(topics) == MAX_TOPICS and all(len(t.title) <= 120 for t in topics)
    topics[0].until = 0
    assert router.session.dialog.current("pc") is None


def test_bridge_restores_target_and_disambiguates_units(monkeypatch):
    monkeypatch.setattr(bridge, "_router", None)
    monkeypatch.setattr(state, "connected_devices", {"phone": Mock(), "pc": Mock()})
    monkeypatch.setattr(llm, "generate", AsyncMock(return_value=""))
    executor = AsyncMock(return_value=(True, None))
    monkeypatch.setattr(bridge, "execute_decision", executor)

    def say(text):
        return asyncio.run(bridge.v3_fast_path(
            text, source="phone", data={}, device_ws=state.connected_devices["phone"],
            device_id="phone", register_command=None, turn=DialogTurn()))

    say("запусти игру на компьютере")
    say("нагрей воду")
    say("громкость")
    say("восемьдесят градусов")
    say("вернёмся к игре")
    say("шахматы")
    assert [(call.args[0].action, call.args[0].param, call.kwargs["device_id"])
            for call in executor.await_args_list] == [
                ("kettle.heat", "80", "phone"), ("app.launch", "шахматы", "pc")]
    llm.generate.assert_not_awaited()


def test_voice_adapter_binds_previous_answer_to_original_topic(monkeypatch, router):
    import adapters.ws as ws
    from sakura_core import reactions
    monkeypatch.setattr(bridge, "_router", router)
    monkeypatch.setattr(ws, "should_prank", lambda _: False)
    monkeypatch.setattr(ws, "match_voice_trigger", lambda _: None)
    monkeypatch.setattr(ws, "parse_teaching", lambda _: None)
    monkeypatch.setattr(ws, "_im_mark", lambda *_: None)
    monkeypatch.setattr(reactions, "get_mood_reaction", lambda _: None)
    socket = AsyncMock()
    monkeypatch.setattr(state, "connected_devices", {"pc": socket})
    voice = AsyncMock(side_effect=[("Бери Астру.", "neutral"), ("Вечером.", "neutral"),
                                   ("Уточню.", "neutral")])
    ctx = dict(ask_gemini=AsyncMock(), ask_gemini_voice=voice, send_safe=AsyncMock(),
               _find_vip_by_name=Mock(), _translate_en=AsyncMock(), _clean_slate=AsyncMock(),
               _execute_plan=AsyncMock(), _register_command=Mock(), bot=Mock(),
               _get_active_ws=lambda: (socket, "pc"))

    async def dialog():
        for text in ("Какую модель выбрать?", "Когда начало концерта?", "А где купить Астру?"):
            await ws.handle_voice_command(socket, {"device_id": "pc", "text": text,
                                                   "active_window": "", "context": []}, ctx)
    asyncio.run(dialog())
    assert voice.await_count == 3
    hint = voice.await_args.kwargs["dialog_hint"]
    assert "Астру" in hint and "модель" in hint and "концерта" not in hint


def test_telegram_adapter_uses_one_selected_topic(monkeypatch, router):
    from adapters import group_chat, telegram
    from modules import intimacy_mode
    from sakura_core import reactions

    monkeypatch.setattr(bridge, "_router", router)
    monkeypatch.setattr(telegram, "get_role", lambda _: "master")
    monkeypatch.setattr(telegram, "_get_active_ws", lambda: (None, None))
    monkeypatch.setattr(telegram, "send_as_conversation", AsyncMock())
    monkeypatch.setattr(telegram, "update_master_status", Mock())
    monkeypatch.setattr(reactions, "get_mood_reaction", lambda _: None)
    monkeypatch.setattr(intimacy_mode, "is_active", lambda *_: False)
    for fn in ("handle_group_message", "handle_device_command", "handle_reply_to_notification"):
        monkeypatch.setattr(group_chat, fn, AsyncMock(return_value=False))
    chat = AsyncMock(side_effect=["Выбирай Меркурий.", "Начало завтра.", "Проверю."])
    monkeypatch.setattr(telegram, "ask_gemini", chat)
    msg = Mock(reply_to_message=None, answer=AsyncMock(), message_id=1)
    msg.from_user.id = 123456789
    msg.chat.id = 123456789
    for text in ("Какой телескоп взять?", "Когда старт марафона?", "А Меркурий дорогой?"):
        msg.text = text
        asyncio.run(telegram.handle_message(msg))
    assert chat.await_count == 3
    hint = chat.await_args.kwargs["extra_system"]
    assert "телескоп" in hint and "Меркурий" in hint and "марафона" not in hint
