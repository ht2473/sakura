"""Turn-level evidence and integration, without live models or device actions."""
import asyncio
import time
from unittest.mock import AsyncMock, Mock

import pytest

from memory import db
from modules import chat_log, game_sessions, state, timeline
from sakura_core import bridge, llm, prompt, situation
from sakura_core.dialog_context import DialogTurn
from sakura_core.nlu import IntentParse, LlmUnavailable
from sakura_core.router import Router
from sakura_core.situation import Situation


@pytest.fixture(autouse=True)
def isolated(monkeypatch, tmp_path):
    db.close()
    monkeypatch.setattr(db, "DB_PATH", str(tmp_path / "memory.db"))
    monkeypatch.setattr(db, "_embed_remote", Mock(return_value=None))
    monkeypatch.setattr(db, "_embed_cache", {})
    monkeypatch.setattr(state, "_recent_windows", {})
    monkeypatch.setattr(state, "device_tracks", {})
    monkeypatch.setattr(state, "connected_devices", {"phone": object(), "pc": object()})
    monkeypatch.setattr(game_sessions, "_current_game_state", {})
    monkeypatch.setattr(game_sessions, "_received_at", {})
    monkeypatch.setattr(timeline, "TIMELINE_FILE", str(tmp_path / "timeline.json"))
    monkeypatch.setattr(chat_log, "history", Mock(return_value=([], None)))
    monkeypatch.setattr(bridge, "execute_decision", AsyncMock(return_value=(False, None)))
    monkeypatch.setattr(bridge, "_router", Router([], llm_parse=AsyncMock(
        return_value=IntentParse(chat=True, confidence=.99, topic="new"))))
    # Deterministic allowance in functional tests, explicit timeout test below.
    monkeypatch.setattr(situation, "LOCAL_BUDGET", .5)
    yield
    db.close()


def say(text, data=None, source="pc", private=False, **kwargs):
    turn = DialogTurn(private=private)
    asyncio.run(bridge.v3_fast_path(text, device_ws=None, device_id="pc", data=data or {},
                                   source=source, turn=turn, register_command=None, **kwargs))
    return turn


def background():
    state.set_device_track("pc", {"artist": "Zeta", "title": "Signal", "status": "playing"})
    state.record_active_window("pc", "YouTube — урок")
    game_sessions.set_game_state("pc", {"game_name": "SnowRunner", "summary": "Путь через перевал"})
    return {"active_window": "SnowRunner", "context": ["Открыто видео"],
            "context_envelope": {"input": {"origin_device": "watch", "text_or_audio": "SECRET AUDIO"},
                                 "user_state": {"activity_state": "walking"},
                                 "environment": {"watch_battery": 72}}}


@pytest.mark.parametrize("source,profile", [("pc", "light"), ("telegram", "full")])
def test_consistent_snapshot_and_independent_subject(monkeypatch, source, profile):
    data = background()
    if source == "telegram":
        data.pop("context_envelope")
    db.add_to_category("facts", "Мой телескоп называется Сириус")
    db.add_to_category("notes", "Урок видеомонтажа")
    timeline.add_event("Вчера настроил телескоп", "moment")
    timeline.add_event("Вчера ездил на рыбалку", "moment")
    query = "Как называется мой телескоп?"
    turn = say(query, data, source)
    ctx = bridge._router._parse.await_args.args[2]
    first = llm._intent_context_block(ctx)
    assert ctx["situation"] is turn.situation
    assert "Сириус" in first and "рыбалку" not in first
    assert "SECRET AUDIO" not in first and "видеомонтажа" not in first
    assert ctx["context"] == "playing:music"
    if source == "pc":
        assert "watch" in first and "walking" in first and "72" in first
    state.set_device_track("pc", {"title": "NewSong"})
    state.record_active_window("pc", "OtherWindow")
    game_sessions.clear_game_state("pc")
    monkeypatch.setattr(state, "prompt_track", Mock(side_effect=AssertionError))
    answer = asyncio.run(prompt._build_system(query=query, situation=turn.situation, profile=profile))
    for label in ("Signal", "SnowRunner", "перевал", "YouTube", "Открыто видео", "настроил телескоп", "Сириус"):
        assert label in first and label in answer
    assert "NewSong" not in answer and "OtherWindow" not in answer
    assert db._embed_remote.call_count == 2  # two original writes, no API for gathering evidence


def test_history_is_fresh_and_scoped():
    now = time.time()
    chat_log.history.return_value = ([
        {"device": dev, "role": "user", "text": text, "ts": now-age}
        for dev, text, age in [("pc", "Вчерашнее", 1600), ("phone", "Чужая задача", 10),
                               ("pc", "Последнее сообщение", 3), ("pc", "Новый вопрос", 0)]], False)
    turn = say("Новый вопрос", {"_chat_msg_id": 44})
    assert turn.situation.recent == (("user", "Последнее сообщение"),)
    assert chat_log.history.call_args.kwargs["before_id"] == 44


def test_no_stale_or_other_device_data():
    old = time.monotonic() - 1500
    state.set_device_track("pc", {"title": "old"}, now=old)
    state.set_device_track("phone", {"title": "elsewhere"})
    state.record_active_window("pc", "старое окно", now=old)
    state.record_active_window("phone", "чужое окно")
    game_sessions.set_game_state("pc", {"summary": "Старая игра"})
    game_sessions._received_at["pc"] = old
    snapshot = say("Что происходит?").situation
    assert not snapshot.track and not snapshot.game and not snapshot.recent_windows
    assert bridge._router._parse.await_args.args[2]["context"] is None


def test_paused_music_does_not_override_active_video():
    state.set_device_track("pc", {"title": "Signal", "status": "paused"})
    say("Какой сейчас плеер?", {"active_window": "YouTube"})
    ctx = bridge._router._parse.await_args.args[2]
    assert ctx["context"] == "window:youtube"
    assert "paused" in llm._intent_context_block(ctx)


def test_fast_commands_skip_facts_history_and_classifier(monkeypatch):
    router = Router(bridge._declarations, llm_parse=AsyncMock())
    monkeypatch.setattr(bridge, "_router", router)
    say("следующий трек", background())
    chat_log.history.assert_not_called()
    db._embed_remote.assert_not_called()
    router._parse.assert_not_awaited()
    assert bridge.execute_decision.await_args.args[0].action == "music.next"


def test_private_turn_does_not_send_evidence():
    turn = say("Вопрос", background(), private=True)
    ctx = bridge._router._parse.await_args.args[2]
    assert "situation" not in ctx and turn.situation is None
    assert not bridge._router.session.dialog.topics("pc")
    chat_log.history.assert_not_called()


def test_timeout_keeps_fast_sources(monkeypatch):
    monkeypatch.setattr(situation, "LOCAL_BUDGET", .001)
    def slow(*args):
        time.sleep(.04)
        return None
    monkeypatch.setattr(Situation, "_local", slow)
    turn = say("Напомни, что обсуждали?", background())
    assert turn.situation.window == "SnowRunner" and not turn.situation.facts
    assert bridge._router._parse.await_count == 1


def test_ambiguous_request_is_not_decided_by_background_audio(monkeypatch):
    router = Router([], llm_parse=AsyncMock(side_effect=LlmUnavailable("offline")))
    monkeypatch.setattr(bridge, "_router", router)
    say("У Orion нагрузка 60 процентов.", {"active_window": "Simulator"})
    say("У Atlas нагрузка 15 процентов.", {"active_window": "VS Code"})
    ack = AsyncMock()
    say("Какая у него нагрузка?", background(), ack=ack)
    assert "Atlas" in ack.await_args.args[0] and "Orion" in ack.await_args.args[0]
    clarified = say("Про Atlas", background())
    assert "нагрузка" in clarified.hint and clarified.situation.anchor == "Atlas"
    assert "60 процентов" not in clarified.hint


def test_known_subject_wins_over_game_vision_and_guides_recall(monkeypatch):
    monkeypatch.setattr(bridge, "_router", Router([], llm_parse=AsyncMock(side_effect=LlmUnavailable("offline"))))
    from sakura_core.vision import intent
    monkeypatch.setattr(intent, "game_on", lambda *a, **k: True)
    say("Orion — телескоп.")
    say("У Orion апертура 120 мм.")
    say("Что интересного в музыке?")
    turn = say("Где купить Orion?", background())
    assert turn.situation.anchor == "Orion"
    assert "телескоп" in turn.hint
    assert not any(c.args[0].action for c in bridge.execute_decision.await_args_list)
    turn = say("А какая у него апертура?", background())
    get_mem = Mock(return_value="")
    monkeypatch.setattr(db, "get_memory_context", get_mem)
    asyncio.run(prompt._build_system(query="А какая у него апертура?", situation=turn.situation))
    lookup = get_mem.call_args.args[0]
    assert "Orion" in lookup and "SnowRunner" not in lookup and "Signal" not in lookup


def test_size_and_untrusted_fields():
    env = background()
    env["context"] = ["x"*10000] * 100
    env["context_envelope"]["user_state"]["activity_state"] = "run\n" + "z"*1000
    snap = Situation.capture(env, "pc", "pc")
    assert len(snap.block()) < 1500
    assert "SECRET AUDIO" not in snap.block() and "run\n" not in snap.block()


def test_watch_signals_do_not_select_another_devices_history():
    data = background()
    data["context_envelope"]["user_state"]["heart_rate_bpm"] = 79
    snap = say("Какие новости?", data).situation
    assert "heart_rate_bpm" not in snap.block(intent=True)
    assert "heart_rate_bpm" in snap.block()
    assert not snap.recent
    chat_log.history.assert_not_called()


def test_parallel_situations_keep_their_own_devices(monkeypatch):
    state.set_device_track("pc", {"title": "North"})
    state.set_device_track("phone", {"title": "South"})
    state.record_active_window("pc", "Личный кабинет")
    state.record_active_window("phone", "Галерея")
    screens = {"pc": "Рабочий стол", "phone": "Сообщения"}
    snapshots = {}

    async def route(device):
        turn = DialogTurn()
        await bridge.v3_fast_path("Что открыто?", data={"active_window": screens[device]},
                                  device_ws=None, device_id=device, source=device, turn=turn,
                                  register_command=None)
        snapshots[device] = turn.situation.block()

    async def run():
        await asyncio.gather(route("phone"), route("pc"))

    asyncio.run(run())
    for own, other in [("pc", "phone"), ("phone", "pc")]:
        assert screens[own] in snapshots[own] and screens[other] not in snapshots[own]
    assert "South" not in snapshots["pc"] and "North" not in snapshots["phone"]
    assert "Галерея" not in snapshots["pc"] and "Личный кабинет" not in snapshots["phone"]


def test_real_local_topic_search_despite_background_game(monkeypatch):
    from sakura_core.topic_search import TopicSearch
    model = TopicSearch.installed()
    if not model:
        pytest.skip("Optional E5 not installed")
    router = Router([], topic_search=model, llm_parse=AsyncMock(side_effect=LlmUnavailable("offline")))
    asyncio.run(router.warmup_topics())
    monkeypatch.setattr(bridge, "_router", router)
    for question, reply in [
        ("Какой грузовик выбрать для болота?", "Попробуй Azov 64131."),
        ("Приняты ли тесты в ЛК?", "Один результат неизвестен."),
        ("Что приготовить на ужин?", "Можно сварить борщ."),
    ]:
        turn = DialogTurn()
        router.session.dialog.chat("pc", question, "new", turn)
        turn.remember(reply)
    turn = say("Есть уже оценки за экзамены?", background())
    assert "тесты" in turn.hint and "Azov" not in turn.hint and "борщ" not in turn.hint
    assert "SnowRunner" in turn.situation.block()
    assert router._parse.await_count == 1


def test_lexical_and_topic_search_start_together(monkeypatch):
    async def exercise():
        searching = asyncio.Event()
        recalling = asyncio.Event()

        async def suggest(text, topics):
            searching.set()
            await recalling.wait()
            return "t1"

        async def enrich(self, text, history):
            recalling.set()
            await searching.wait()
            return self

        monkeypatch.setattr(Situation, "enrich", enrich)
        router = Router([], topic_search=Mock(suggest=suggest), llm_parse=AsyncMock(
            return_value=IntentParse(topic="t2", chat=True, confidence=.95)))
        monkeypatch.setattr(bridge, "_router", router)
        for title in ("Домашние дела", "Работа"):
            router.session.dialog.chat("pc", title, "new", DialogTurn())
        turn = DialogTurn()
        ack = AsyncMock()
        await bridge.v3_fast_path("Как продвигается?", data={}, device_ws=None, device_id="pc",
                                  source="pc", turn=turn, register_command=None, ack=ack)
        assert "Домашние дела" in ack.await_args.args[0] and "Работа" in ack.await_args.args[0]
        assert not turn.hint
        bridge.execute_decision.assert_not_awaited()

    asyncio.run(asyncio.wait_for(exercise(), 2))


def test_screen_and_focus_are_scoped_and_frozen(monkeypatch):
    from modules import context
    from sakura_core.vision import seen

    monkeypatch.setattr(context, "_focus_state", {})
    monkeypatch.setattr(seen, "_last", None)
    context.set_focus_duration("Editor", 900, "pc")
    seen.record("pc", "Editor", "Таблица сметы", "ask")
    data = {"active_window": "Editor"}
    pc = Situation.capture(data, "pc", "pc")
    other = Situation.capture(data, "phone", "phone")
    assert "900" in pc.block(intent=True) and "Таблица сметы" not in pc.block(intent=True)
    assert not other.screen and "focus_seconds" not in other.block()
    seen.record("phone", "Editor", "Другой текст", "ask")
    context.set_focus_duration("Editor", 700, "phone")
    system = asyncio.run(prompt._build_system(query="Что было на экране?", situation=pc))
    assert "Таблица сметы" in system and "Другой текст" not in system
    assert "focus_seconds" not in Situation.capture({"active_window": "Game"}, "pc", "pc").block()
    context._focus_state["pc"]["at"] -= 90
    assert "focus_seconds" not in Situation.capture(data, "pc", "pc").block()


def test_other_screen_and_account_do_not_trigger_capture(monkeypatch):
    from modules import steam_integration
    from sakura_core.vision import seen

    monkeypatch.setattr(steam_integration, "_current_game", {"name": "Scrap Mechanic"})
    monkeypatch.setattr(seen, "_last", None)
    seen.record("other", "Scrap Mechanic", "Мост", "ask", subject="Scrap Mechanic")
    game_sessions.set_game_state("pc", {"game_name": "Scrap Mechanic"})
    say("Где взять материалы?", {"active_window": "Editor"})
    bridge._router._parse.assert_awaited_once()
    assert bridge.execute_decision.await_args.args[0].action is None
    say("Где взять материалы?", {"active_window": "Scrap Mechanic"})
    assert bridge.execute_decision.await_args.args[0].action == "vision.ask"
