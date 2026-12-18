"""Goals, grounded evidence and short followups. No network or device actions."""
import asyncio
import json
from unittest.mock import AsyncMock, Mock

import pytest

from sakura_core import bridge, llm
from sakura_core.causality import MAX_DEPTH, MAX_LINKS, Purpose, proposal
from sakura_core.dialog_context import DialogTurn
from sakura_core.nlu import IntentParse, LlmUnavailable
from sakura_core.router import Router


def say(router, text, source="pc", private=False, **kwargs):
    turn = DialogTurn(private=private)
    d = asyncio.run(router.route(text, turn=turn, source=source, **kwargs))
    assert not d.actions
    return d.reply, turn


def context(turn):
    return json.JSONDecoder().raw_decode(turn.hint[turn.hint.index("{"):])[0]["purpose"]


@pytest.mark.parametrize("text, start, end, kind", [
    ("Сервер остановился, потому что закончилось место.", "закончилось место", "Сервер остановился", "reported"),
    ("Закончилась бумага, поэтому принтер встал.", "Закончилась бумага", "принтер встал", "reported"),
    ("Поезд задержался, так как путь закрыли.", "путь закрыли", "Поезд задержался", "reported"),
    ("После того как я сменил тариф, вырос расход.", "я сменил тариф", "вырос расход", "sequence"),
    ("После обновления пропал звук.", "обновления", "пропал звук", "sequence"),
    ("Я обновил драйвер, затем пропал звук.", "Я обновил драйвер", "пропал звук", "sequence"),
    ("Если пойдёт дождь, то матч перенесут.", "пойдёт дождь", "матч перенесут", "condition"),
    ("Возможно, сбой вызвал перегрев.", "Возможно, сбой", "перегрев", "hypothesis"),
])
def test_direction_and_strength(text, start, end, kind):
    p = Purpose().observe(text)
    answer = p.explain("Почему?")
    assert answer["links"] == [[start, kind, end]]
    if kind == "reported":
        assert answer["reported_path"] == answer["links"]
    else:
        assert answer["uncertainty"] == "unverified" and "reported_path" not in answer


@pytest.mark.parametrize("text", [
    "Моя цель — сократить расходы?", "Возможно, я хочу продать велосипед.",
    "Я не хочу менять настройки.", "Он сказал «Хочу отпуск».", "Если я хочу отпуск, что делать?",
    "Звук пропал не потому что я обновил драйвер.", "Ошибка вызвала сбой?", "Он хочет купить билет.",
])
def test_no_claim_from_hypothesis_denial_question_or_quote(text):
    assert not Purpose().observe(text).brief()


def test_link_chain_across_turns_and_targeted_reverse_lookup():
    r = Router([])
    say(r, "Платёж задержался, потому что банк закрыт.")
    say(r, "Доставка остановилась, потому что платёж задержался.")
    _, turn = say(r, "Почему доставка остановилась?")
    path = context(turn)["reported_path"]
    assert path[0][0] == "банк закрыт" and path[-1][-1] == "Доставка остановилась"
    assert len(path) == 2
    forward = r.session.dialog.current("pc").purpose.explain("К чему привело то, что банк закрыт?")
    assert forward["reported_path"] == path


def test_temporal_edge_cannot_be_a_causal_step():
    p = Purpose().observe("Сменился тариф, затем вырос расход. Вырос расход, поэтому закончился лимит.")
    result = p.explain("Почему закончился лимит?")
    assert len(result["reported_path"]) == 1
    assert result["uncertainty"] == "unverified"
    assert "тариф" not in str(result["reported_path"])


def test_multiple_causes_and_repair():
    p = Purpose().observe("Рейс отменили, потому что туман. Рейс отменили, потому что забастовка.")
    result = p.explain("Почему?")
    assert result["uncertainty"] == "multiple" and len(result["alternatives"]) == 2
    p = p.observe("Поправка, рейс отменили, потому что поломка.")
    assert p.explain("Почему?")["reported_path"] == [["поломка", "reported", "рейс отменили"]]


@pytest.mark.parametrize("reverse", [True, False])
def test_two_effects_never_pick_the_most_recent_by_accident(reverse):
    phrases = ["Задержали рейс, потому что туман.", "Отменили поезд, потому что авария."]
    p = Purpose().observe(" ".join(phrases[::-1] if reverse else phrases))
    result = p.explain("Почему задержали рейс и отменили поезд?")
    assert result["uncertainty"] == "multiple_targets"
    assert set(result["targets"]) == {"задержали рейс", "отменили поезд"}
    assert "reported_path" not in result
    assert p.explain("Почему отменили поезд?")["reported_path"][0][0] == "авария"


def test_full_subject_outranks_substring():
    p = Purpose().observe("Сбой питания, потому что гроза. Сбой, потому что перегрев.")
    assert p.explain("Почему сбой питания?")["reported_path"][0][0] == "гроза"


def test_bounded_cycle_and_path():
    p = Purpose().observe("простой вызвал сбой. сбой вызвал простой.")
    assert p.explain("Почему?")["uncertainty"] == "cycle"
    assert "reported_path" not in p.explain("Почему?")
    for i in range(10):
        p = p.observe(f"этап {i}, поэтому этап {i+1}")
    assert len(p.links) == MAX_LINKS
    assert len(p.explain("Почему?")["reported_path"]) == MAX_DEPTH
    assert p.explain("Почему?")["uncertainty"] == "depth_limit"


def test_goal_constraint_and_shortcut_do_not_call_classifier_twice():
    r = Router([], llm_parse=AsyncMock(side_effect=LlmUnavailable("offline")))
    say(r, "Мне нужно собрать отчёт, но без персональных данных.")
    say(r, "Срок до пятницы.")
    calls = r._parse.await_count
    _, turn = say(r, "Что делать дальше?")
    p = context(turn)
    assert p["goal"] == "собрать отчёт"
    assert p["constraints"] == ["но без персональных данных", "Срок до пятницы"]
    assert p["focus"] == "suggest_next_step"
    assert r._parse.await_count == calls


def test_multiple_goals_and_return_to_original_request():
    r = Router([])
    say(r, "Хочу подготовить выставку, но только бесплатно.")
    say(r, "Хочу спланировать поход, но без машины.")
    _, turn = say(r, "С чего начать?")
    assert "поход" in context(turn)["goal"] and "выставку" not in turn.hint
    r.session.dialog.pause("pc")
    question, _ = say(r, "Как быть?")
    assert "поход" in question and "выставку" in question
    _, turn = say(r, "второй")
    assert "выставку" in context(turn)["goal"] and "Как быть?" in turn.hint
    assert "машины" not in turn.hint


@pytest.mark.parametrize("message,status", [("Передумал.", "cancelled"), ("Цель достигнута!", "completed_by_user")])
def test_closed_goal_not_offered(message, status):
    r = Router([])
    say(r, "Собираюсь построить беседку.")
    _, turn = say(r, message)
    assert context(turn) == {"status": status}
    assert not r.session.dialog.continuations("pc", "Что дальше?")


def test_private_other_device_expiry_and_assistant_are_isolated():
    r = Router([])
    _, t = say(r, "Хочу изучить оптику.")
    t.remember("Хочу отдохнуть. Книги закончились, поэтому пора уходить.")
    _, t = say(r, "Что дальше?")
    assert context(t) == {"goal": "изучить оптику", "focus": "suggest_next_step"}
    assert not say(r, "Что дальше?", source="watch")[1].hint
    assert not say(r, "Планирую отпуск.", private=True)[1].hint
    r.session.dialog.current("pc").until = 0
    assert not say(r, "Что дальше?")[1].hint


def test_classifier_grounds_freeform_and_only_suggests(monkeypatch):
    answer = {"actions": [], "chat": True, "confidence": .96,
              "purpose": {"goal": "завершить реставрацию", "constraint": "до мая",
                          "cause": "нехватка материалов", "effect": "задержке"}}
    fake = AsyncMock(return_value=json.dumps(answer))
    monkeypatch.setattr(llm, "generate", fake)
    r = Router([], llm_parse=llm.make_llm_parse())
    _, t = say(r, "Мечтаю завершить реставрацию до мая. К задержке привела нехватка материалов.")
    assert context(t)["possible_goal"] == "завершить реставрацию"
    assert context(t)["constraints"] == ["до мая"]
    assert "purpose" in fake.await_args.kwargs["response_schema"].properties
    _, t = say(r, "Что посоветуешь?")
    assert context(t)["focus"] == "suggest_next_step"
    fake.assert_awaited_once()


@pytest.mark.parametrize("confidence,actions", [(.2, []), (.95, [{"id": "music.next"}]), (True, [])])
def test_untrusted_or_command_proposal_is_discarded(confidence, actions):
    parsed = llm._parse_intent_response(json.dumps({
        "confidence": confidence, "actions": actions, "purpose": {"goal": "запустить сервис"}}))
    assert parsed.purpose is None


def test_unanchored_or_mismatched_cause_is_discarded():
    hint = proposal({"goal": "испортить отчёт", "cause": "гроза", "effect": "перебои"})
    assert not Purpose().observe("Началась гроза. Вчера были перебои.", hint).brief()
    assert not Purpose().observe("Обсуждал статьи.", hint).brief()
    p = Purpose().observe("Сначала гроза, потом перебои.", hint)
    assert p.links[0].kind == "sequence"


def test_current_goal_beats_game_for_generic_advice(monkeypatch):
    r = Router([])
    monkeypatch.setattr(bridge, "_router", r)
    say(r, "Хочу собраться в горы.")
    from sakura_core.vision import intent
    monkeypatch.setattr(intent, "game_on", lambda *a, **k: True)
    assert bridge._vision_intent("Что делать дальше?", "Game", source="pc") is None
    assert bridge._vision_intent("Как пройти квест в игре?", "Game", source="pc").action == "vision.ask"


def test_goal_and_old_text_are_never_actions():
    r = Router(bridge._declarations)
    r.session.dialog.chat("pc", "Моя цель — переключить трек.", "new", DialogTurn())
    r._parse = AsyncMock(return_value=IntentParse(actions=(("music.next", None),), confidence=.99))
    prefetch = Mock()
    _, turn = say(r, "Что дальше?", on_llm=prefetch)
    assert context(turn)["goal"] == "переключить трек"
    r._parse.assert_not_awaited()
    prefetch.assert_not_called()
    actual = asyncio.run(r.route("следующий трек", source="pc"))
    assert actual.action == "music.next" and r._parse.await_count == 0


def test_background_event_change_withdrawal_and_duplicate():
    p = Purpose().observe("Проектор погас из-за перегрева. проектор погас из-за перегрева.")
    assert len(p.links) == 1
    assert not p.observe("Проектор погас не из-за перегрева.").links
    assert p.observe("Проектор погас не из-за сети.").links == p.links


def test_event_connectors_across_turns_and_after_question():
    r = Router([])
    say(r, "Путь закрыли.")
    say(r, "Поэтому поезд задержался.")
    say(r, "Из-за этого мы опоздали.")
    _, turn = say(r, "Почему?")
    assert context(turn)["reported_path"] == [
        ["Путь закрыли", "reported", "поезд задержался"],
        ["поезд задержался", "reported", "мы опоздали"],
    ]
    assert not Purpose().observe("Поэтому мы опоздали.", previous="Поезд задержался?").links


def test_new_topic_verdict_cannot_reopen_cancelled_goal():
    r = Router([], llm_parse=AsyncMock(return_value=IntentParse(topic="new", chat=True)))
    say(r, "Хочу закончить курс.")
    say(r, "Без ночных занятий.")
    _, turn = say(r, "Что дальше?")
    assert context(turn)["constraints"] == ["Без ночных занятий"]
    say(r, "Передумал.")
    assert not r.session.dialog.continuations("pc", "Что дальше?")


def test_classifier_does_not_assign_someone_elses_goal():
    hint = proposal({"goal": "построить станцию"})
    assert not Purpose().observe("Друг хочет построить станцию.", hint)


def test_purpose_persists_beyond_raw_history_and_does_not_cross_topics():
    r = Router([])
    say(r, "Подготовка семинара.")
    say(r, "Хочу провести семинар, но без презентации.")
    for _ in range(6):
        say(r, "Что дальше?")
    topic = r.session.dialog.current("pc")
    assert topic.purpose.goal == "провести семинар"
    say(r, "Как приготовить ужин?")
    assert not r.session.dialog.current("pc").purpose
    _, back = say(r, "Вернёмся к семинару.")
    assert context(back)["constraints"] == ["но без презентации"]


def test_specific_question_voice_prefetch_gets_chain_without_waiting():
    r = Router([], llm_parse=AsyncMock(side_effect=LlmUnavailable("offline")))
    say(r, "Отчёт не готов, потому что нет данных.")
    turn = DialogTurn()
    hints = []
    d = asyncio.run(r.route("Почему отчёт не готов?", source="pc", turn=turn,
                            on_llm=lambda: hints.append(context(turn))))
    assert not d.actions and hints[0]["reported_path"] == context(turn)["reported_path"]


def test_new_goal_replaces_boundaries_in_same_topic():
    p = Purpose().observe("Хочу собрать модель, но без клея.")
    assert p.observe("Теперь хочу сделать макет.").brief() == {"goal": "сделать макет"}


@pytest.mark.parametrize("query,related", [
    ("Как подготовить выставку?", True), ("Откуда берутся облака?", False),
])
def test_voice_prefetch_carries_relevant_goal_only(query, related):
    r = Router([], llm_parse=AsyncMock(side_effect=LlmUnavailable("offline")))
    say(r, "Я хочу организовать выставку, но без рекламы.")
    turn, hints = DialogTurn(), []
    asyncio.run(r.route(query, source="pc", turn=turn, on_llm=lambda: hints.append(turn.hint)))
    assert len(hints) == 1 and ("без рекламы" in hints[0]) is related


def test_completed_goal_with_history_no_longer_suggests_steps():
    r = Router([])
    say(r, "Хочу подготовить доклад. Пропал свет, поэтому ноутбук выключился.")
    say(r, "Цель достигнута.")
    assert not r.session.dialog.continuations("pc", "Что дальше?")


def test_real_voice_handler_preserves_goal_without_dispatch(monkeypatch):
    from adapters import ws
    from modules import state
    from sakura_core import reactions

    r = Router(bridge._declarations)
    monkeypatch.setattr(bridge, "_router", r)
    monkeypatch.setattr(ws, "should_prank", lambda _: False)
    monkeypatch.setattr(ws, "match_voice_trigger", lambda _: None)
    monkeypatch.setattr(ws, "parse_teaching", lambda _: None)
    monkeypatch.setattr(ws, "_im_mark", lambda *_: None)
    monkeypatch.setattr(reactions, "get_mood_reaction", lambda _: None)
    socket = AsyncMock()
    monkeypatch.setattr(state, "connected_devices", {"pc": socket})
    voice = AsyncMock(return_value=("Поняла.", "neutral"))
    ctx = dict(ask_gemini=AsyncMock(), ask_gemini_voice=voice, send_safe=AsyncMock(),
               _find_vip_by_name=Mock(), _translate_en=AsyncMock(), _clean_slate=AsyncMock(),
               _execute_plan=AsyncMock(), _register_command=Mock(), bot=Mock(),
               _get_active_ws=lambda: (socket, "pc"))

    async def dialog():
        for text in ("Хочу организовать выставку, но без рекламы.", "Что дальше?"):
            await ws.handle_voice_command(socket, {"device_id": "pc", "text": text,
                                                   "active_window": "", "context": []}, ctx)
    asyncio.run(dialog())
    assert voice.await_count == 2
    hint = voice.await_args.kwargs["dialog_hint"]
    assert "suggest_next_step" in hint and "без рекламы" in hint
    ctx["_register_command"].assert_not_called()


def test_telegram_handler_does_not_convert_sequence_to_cause(monkeypatch):
    from adapters import group_chat, telegram
    from modules import intimacy_mode
    from sakura_core import reactions

    monkeypatch.setattr(bridge, "_router", Router(bridge._declarations))
    monkeypatch.setattr(telegram, "get_role", lambda _: "master")
    monkeypatch.setattr(telegram, "_get_active_ws", lambda: (None, None))
    monkeypatch.setattr(telegram, "send_as_conversation", AsyncMock())
    monkeypatch.setattr(telegram, "update_master_status", Mock())
    monkeypatch.setattr(reactions, "get_mood_reaction", lambda _: None)
    monkeypatch.setattr(intimacy_mode, "is_active", lambda *_: False)
    for fn in ("handle_group_message", "handle_device_command", "handle_reply_to_notification"):
        monkeypatch.setattr(group_chat, fn, AsyncMock(return_value=False))
    chat = AsyncMock(return_value="Уточню.")
    monkeypatch.setattr(telegram, "ask_gemini", chat)
    msg = Mock(reply_to_message=None, answer=AsyncMock(), message_id=1)
    msg.from_user.id = msg.chat.id = 123456789
    for text in ("После обновления пропал звук.", "Почему?"):
        msg.text = text
        asyncio.run(telegram.handle_message(msg))
    assert chat.await_count == 2
    hint = chat.await_args.kwargs["extra_system"]
    assert "unverified" in hint and "reported_path" not in hint
