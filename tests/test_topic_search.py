"""Контракты смыслового поиска и выбор темы в реальном роутере."""
import asyncio
from unittest.mock import AsyncMock, Mock

import pytest

from sakura_core import llm
from sakura_core.dialog_context import DialogTurn
from sakura_core.nlu import IntentParse, LlmUnavailable
from sakura_core.router import Router
from sakura_core.topic_search import TopicSearch, choose


def ask(router, text, **kwargs):
    return asyncio.run(router.route(text, source="pc", **kwargs))


def seeded(search, parse=None):
    router = Router([], topic_search=search, llm_parse=parse)
    for text, reply in [
        ("Какой грузовик выбрать для болота?", "Попробуй Azov 64131."),
        ("Приняты ли тесты в ЛК?", "Один результат неизвестен."),
        ("Что приготовить на ужин?", "Можно сварить борщ."),
    ]:
        turn = DialogTurn()
        router.session.dialog.chat("pc", text, "new", turn)
        turn.remember(reply)
    return router


@pytest.mark.parametrize("scores, expected", [
    ({}, None), ({"a": 1}, None), ({"a": .77, "b": .62}, None),
    ({"a": .90, "b": .89}, None), ({"a": float("nan"), "b": .85}, None),
    ({"a": .77, "b": .88}, "b"),
])
def test_search_can_abstain(scores, expected):
    assert choose(scores) == expected


def test_topic_recalled_after_intermediate_replies():
    router = seeded(None)
    for _ in range(6):
        question = DialogTurn()
        ask(router, "А почему?", turn=question)
        question.remember("Это займёт час.")
    ask(router, "Ещё вопрос про отпуск")
    turn = DialogTurn()
    ask(router, "А борщ можно заморозить?", turn=turn)
    assert "ужин" in turn.hint and "отпуск" not in turn.hint
    assert len(router.session.dialog.current("pc").history) == 2


def test_scorer_fallback_and_private_scope():
    search = Mock(suggest=AsyncMock(return_value="t1"))
    router = seeded(search, AsyncMock(side_effect=LlmUnavailable("offline")))
    turn = DialogTurn()
    result = ask(router, "Сколько солярки влезет в бак?", turn=turn)
    assert not result.actions and "Azov" in turn.hint and "борщ" not in turn.hint
    ask(router, "А почему?")
    ask(router, "Личное сообщение", turn=DialogTurn(private=True))
    asyncio.run(router.route("Что там?", source="phone"))
    search.suggest.assert_awaited_once()


def test_llm_and_embedding_disagree_then_paraphrased_clarification():
    search = Mock(suggest=AsyncMock(side_effect=["t1", "t2"]))
    parse = AsyncMock(side_effect=[IntentParse(topic="t2"), IntentParse(topic="t2")])
    router = seeded(search, parse)
    result = ask(router, "А это уже готово?")
    assert not result.actions and result.reply
    turn = DialogTurn()
    result = ask(router, "Имею в виду учёбу в университете", turn=turn)
    assert not result.actions and "тесты" in turn.hint and "уже готово" in turn.hint
    assert "Azov" not in turn.hint


def test_new_topic_decision_wins_and_no_extra_model_call(monkeypatch):
    generate = AsyncMock(return_value='{"actions":[],"topic":"new","chat":true,"confidence":1,"answer":false}')
    monkeypatch.setattr(llm, "generate", generate)
    router = seeded(Mock(suggest=AsyncMock(return_value="t1")), llm.make_llm_parse())
    turn = DialogTurn()
    assert not ask(router, "Какие фильмы выходят в мае?", turn=turn).actions
    assert not turn.hint
    generate.assert_awaited_once()
    schema = generate.await_args.kwargs["response_schema"]
    assert set(schema.properties["topic"].enum) == {"new", "ambiguous", "t1", "t2", "t3"}
    assert "topic" in schema.required


def test_pending_questions_not_ranked(monkeypatch):
    search = TopicSearch()
    score = Mock(return_value=None)
    monkeypatch.setattr(search, "_score", score)
    topics = [{"id": "p", "topic": "удали", "waiting": "что?"},
              {"id": "a", "topic": "работа"}, {"id": "b", "topic": "планы"}]
    asyncio.run(search.suggest("В какой день встреча?", topics))
    assert set(score.call_args.args[1]) == {"a", "b"}


def test_broken_model_falls_back_once(monkeypatch):
    search = TopicSearch()
    load = Mock(side_effect=RuntimeError("unavailable"))
    monkeypatch.setattr(search, "_load", load)
    router = seeded(search)
    for _ in range(2):
        assert not ask(router, "Кто придумал борщ?").actions
    load.assert_called_once()


def test_real_local_encoder():
    search = TopicSearch.installed()
    if not search:
        pytest.skip("Optional model absent. Run python tools/install_dialog_model.py")
    router = seeded(search)
    asyncio.run(router.warmup_topics())
    turn = DialogTurn()
    result = ask(router, "Есть уже оценки за экзамены?", turn=turn)
    assert result.topic == "t2" and not result.actions
    assert "тесты" in turn.hint and "грузовик" not in turn.hint


@pytest.mark.parametrize("text, expected", [
    ("А струны лучше нейлоновые?", False),
    ("Что будет, если поменять материал?", False),
    ("На какой день назначили встречу?", False),
    ("Погадай мне", True), ("Что меня ждёт?", True), ("Вытяни руны!", True),
])
def test_conversation_trigger_cannot_steal_a_followup(text, expected):
    from modules.fortune_cookie import is_fortune_request
    assert is_fortune_request(text) is expected


@pytest.mark.parametrize("text", [
    "А что с ним?", "А с ним что?", "Она дорогая?", "Он надёжный?",
    "А как насчёт неё?", "Что о нём?", "А что с ними?",
    "А сколько это стоит?", "А с этим как?",
])
def test_unresolved_pronoun_asks_without_running_encoder(text, monkeypatch):
    search = TopicSearch()
    score = Mock(return_value="t1")
    monkeypatch.setattr(search, "_score", score)
    router = seeded(search)
    reply = ask(router, text)
    assert reply.reply and reply.source == "session" and not reply.actions
    assert router.session.dialog.unresolved("pc").query == text
    score.assert_not_called()


def test_clarification_keeps_original_question_and_resumes_only_selected_topic():
    router = seeded(None)
    assert ask(router, "А что с ним?").reply
    turn = DialogTurn()
    result = ask(router, "Про грузовик", turn=turn)
    assert not result.actions and "Azov" in turn.hint and "что с ним" in turn.hint
    assert "борщ" not in turn.hint
    assert router.session.dialog.unresolved("pc") is None


def test_pronoun_with_one_topic_can_continue():
    router = Router([])
    router.session.dialog.chat("pc", "Выбираю шлем", "new", DialogTurn())
    turn = DialogTurn()
    assert not ask(router, "Он лёгкий?", turn=turn).reply
    assert "шлем" in turn.hint


def test_topic_summary_prioritizes_latest_and_avoids_repeating_extracted_goal():
    from sakura_core.topic_search import _document

    doc = _document({"topic": "Хочу научиться рисовать!", "last": "С чего начать?",
                     "reply": "Попробуй уголь.", "earlier": ["первая встреча", "вторая встреча"],
                     "purpose": {"goal": "научиться рисовать", "constraints": ["за неделю"]},
                     "objects": [{"name": "Уголь", "reported": {"цена": "900"}}]})
    assert doc.casefold().count("рисовать") == doc.casefold().count("уголь") == 1
    assert "за неделю" in doc and "цена" in doc and "900" not in doc
    assert doc.index("Попробуй") < doc.index("вторая") < doc.index("первая")


def test_topic_cache_follows_text_and_never_introduces_candidates(monkeypatch):
    import sakura_core.topic_search as module

    search = TopicSearch()
    search._model = object()
    encode = Mock(side_effect=lambda text: object())
    rank = Mock(return_value=None)
    monkeypatch.setattr(search, "_encode", encode)
    monkeypatch.setattr(module, "_rank", rank)
    docs = {"a": "старый текст", "b": "другая тема"}
    search._score("первый запрос", docs)
    first = rank.call_args.args[1]
    search._score("второй запрос", {"new_id": docs["b"], "a": "новый текст"})
    second = rank.call_args.args[1]
    assert set(second) == {"a", "new_id"}
    assert second["new_id"] is first["b"] and second["a"] is not first["a"]
    assert encode.call_count == 5
    assert len(search._previous) == 2 and all(isinstance(k, bytes) for k in search._previous)
    assert first["a"] not in search._previous.values()


def test_busy_encoder_does_not_queue_another_turn():
    search = TopicSearch()
    with search._lock:
        assert search._score("вопрос", {"a": "первая", "b": "вторая"}) is None
    assert not search._disabled


def test_expired_turn_does_not_continue_encoding_or_hold_the_lock(monkeypatch):
    import sakura_core.topic_search as module
    clock = Mock(monotonic=Mock(side_effect=[0., .1, .4]))
    monkeypatch.setattr(module, "time", clock)
    search = TopicSearch()
    search._model = object()
    search._encode = Mock(return_value=object())
    docs = {"a": "контекст", "b": "другая тема"}
    assert search._score("запрос", docs, deadline=.35) is None
    search._encode.assert_called_once_with("контекст")
    assert not search._lock.locked() and not search._disabled


def test_slow_worker_timeout_does_not_poison_next_turn(monkeypatch):
    import threading
    import sakura_core.topic_search as module
    search = TopicSearch()
    search._model = object()
    topics = [{"id": "a", "topic": "спорт"}, {"id": "b", "topic": "музыка"}]
    release = threading.Event()
    started = threading.Event()

    def slow(*args, **kwargs):
        started.set()
        release.wait(5)
        return "a"

    async def scenario():
        monkeypatch.setattr(module, "SEARCH_TIMEOUT", .1)
        monkeypatch.setattr(search, "_score", slow)
        try:
            assert await search.suggest("Как тренироваться?", topics) is None
            assert started.is_set() and not search._disabled
        finally:
            release.set()
        monkeypatch.setattr(search, "_score", Mock(return_value="b"))
        assert await search.suggest("Какие ноты?", topics) == "b"

    asyncio.run(scenario())


def test_full_index_recovers_omitted_subject_and_rare_terms_without_extra_inference(monkeypatch):
    from tools.eval_dialog_topics import CASES, TRANSFER

    search = TopicSearch.installed()
    if not search or not (search.directory / "concepts-v1.npz").is_file():
        pytest.skip("Optional full dialogue index required")
    asyncio.run(search.warmup())
    assert search._concepts and not search._disabled
    encode = Mock(wraps=search._encode)
    monkeypatch.setattr(search, "_encode", encode)
    for (group, questions), probe, shortcut in [
        (CASES[0], 0, True), (CASES[0], 1, False), (CASES[1], 4, False),
        (CASES[2], 3, False), (TRANSFER[-1], 0, True),
    ]:
        question, expected = questions[probe]
        titles = {str(i): title for i, (title, _) in enumerate(group)}
        docs = {str(i): f"{title} {reply}" for i, (title, reply) in enumerate(group)}
        for order in (docs, dict(reversed(list(docs.items())))):
            encode.reset_mock()
            assert search._score(question, order, titles) == str(expected)
            assert encode.call_count <= (0 if shortcut else len(docs) + 1)
    assert not search._disabled


def test_two_views_must_support_same_topic_regardless_of_order():
    np = pytest.importorskip("numpy")
    from sakura_core.topic_search import _rank

    query = np.array([[1., 0.], [1., 0.]])

    def row(full, terms):
        values = np.array([full, terms])
        return np.column_stack((values, np.sqrt(1 - values ** 2)))

    for a, b, expected in [
        (row(.9, .88), row(.8, .83), "a"),
        (row(.84, .98), row(.87, .78), None),
        (row(.85, .98), row(.85, .78), None),
        (row(.85, .98), row(.846, .78), None),
        (row(.77, .98), row(.74, .82), None),
    ]:
        assert _rank(query, {"a": a, "b": b}) == expected
        assert _rank(query, {"b": b, "a": a}) == expected

async def _delayed_parse(router, source, topic):
    router.session.dialog.chat(source, "Новое ограничение бюджета", topic, DialogTurn())
    return IntentParse(topic="t3")


@pytest.mark.parametrize("source", ["pc", "phone"])
def test_concurrent_update_of_same_topic_is_detected_only_on_its_source(source):
    router = seeded(None)
    async def parse(*args):
        return await _delayed_parse(router, source, "t3")
    router._parse = parse
    result = ask(router, "Какие варианты остались?", turn=DialogTurn())
    assert not result.actions
    assert bool(result.reply) == (source == "pc")
    if source == "pc":
        assert router.session.dialog.current("pc").last == "Новое ограничение бюджета"


def test_original_question_can_rescue_a_borderline_score():
    np = pytest.importorskip("numpy")
    from sakura_core.topic_search import _rank

    query = np.array([[1., 0.], [1., 0.]])
    def row(full, terms):
        values = np.array([full, terms])
        return np.column_stack((values, np.sqrt(1 - values ** 2)))
    assert _rank(query, {"a": row(.82, .77), "b": row(.78, .78)}) is None
    assert _rank(query, {"a": row(.82, .77), "b": row(.78, .75)}) == "a"

def test_warmup_does_not_block_voice_or_repeat_load(monkeypatch):
    import threading
    search = TopicSearch()
    started, release = threading.Event(), threading.Event()

    def load():
        started.set()
        release.wait(5)
        search._model = object()

    loader = Mock(side_effect=load)
    monkeypatch.setattr(search, "_load", loader)
    async def scenario():
        task = asyncio.create_task(search.warmup())
        try:
            assert await asyncio.to_thread(started.wait, 2)
            topics = [{"id": "a", "topic": "спорт"}, {"id": "b", "topic": "музыка"}]
            assert await asyncio.wait_for(search.suggest("Как тренироваться?", topics), 1) is None
        finally:
            release.set()
            await task
        await search.warmup()
    asyncio.run(scenario())
    loader.assert_called_once()
