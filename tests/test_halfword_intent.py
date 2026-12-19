"""Тесты понимания реплик с полуслова (single-topic auto-continue, disambiguation, anaphoric app.launch)."""
import asyncio
from datetime import datetime
from unittest.mock import AsyncMock

import pytest

from sakura_core.dialog_context import DialogTurn
from sakura_core.nlu import IntentParse
from sakura_core.registry import Declaration, Param
from sakura_core.router import Router


def ask(router, text, source="pc", **kwargs):
    return asyncio.run(router.route(text, source=source, **kwargs))


@pytest.fixture
def router():
    return Router(
        [
            Declaration(
                id="app.launch",
                desc="Запустить приложение или игру",
                triggers=("запусти игру", "запусти приложение", "открой игру"),
                executor="agent",
                reversible=True,
                confirm=False,
                param=Param(
                    name="name",
                    pattern=r"(?:запусти|открой)\s+(?:игру|приложение)\s+(.+)",
                    required="ask",
                    ask="Какую игру запустить?",
                ),
            ),
            Declaration(
                id="music.pause",
                desc="Пауза",
                triggers=("поставь на паузу",),
                executor="agent",
                reversible=True,
                confirm=False,
            ),
        ],
        llm_parse=AsyncMock(return_value=IntentParse((), chat=True, topic="new")),
    )


def test_single_topic_ambiguous_continues_instead_of_absurd_clarify(router):
    """Регресс кейса 23:41:37: единственная активная тема не должна спрашивать «Уточни, о чём речь — «<она же>»?»."""
    first = "По поводу зекрю вот ты говорила что там на каких то гонках можно фармить, объясни подробнее."
    t1 = DialogTurn()
    ask(router, first, turn=t1)
    t1.remember("В моторфесте лучше всего фармить в «Больших гонках» (Grand Race).")

    assert len(router.session.dialog.topics("pc")) == 1

    router._parse = AsyncMock(return_value=IntentParse((), chat=True, topic="ambiguous"))
    decision = ask(router, "Ну запусти тогда давай проверим что там можно сделать.", turn=DialogTurn())

    assert decision.reply is None or "Уточни, о чём речь" not in decision.reply
    assert decision.kind == "conversation"
    assert decision.topic == router.session.dialog.topics("pc")[0].id


def test_single_topic_nonmatching_id_also_continues_in_llm(router):
    """Если классификатор вернул несуществующий id при 1 активной теме (не вопросе), продолжаем её."""
    t1 = DialogTurn()
    ask(router, "Расскажи про настройки машины в Motorfest", turn=t1)
    t1.remember("В настройках машины важна прижимная сила и давление в шинах.")

    router._parse = AsyncMock(return_value=IntentParse((), chat=True, topic="stale-id-999"))
    decision = ask(router, "А что там по резине лучше поставить?", turn=DialogTurn())

    assert decision.reply is None or "Уточни, о чём речь" not in decision.reply
    assert decision.kind == "conversation"
    assert decision.topic == router.session.dialog.topics("pc")[0].id


def test_two_topics_ambiguous_still_asks_to_choose(router):
    """При двух разных активных темах ambiguous по-прежнему должен уточнять выбор."""
    t1 = DialogTurn()
    ask(router, "Присматриваю велосипед для города", turn=t1)
    t1.remember("Для города подойдёт гибрид или складной велосипед.")

    t2 = DialogTurn()
    ask(router, "Ещё думаю про новый монитор 27 дюймов", turn=t2)
    t2.remember("27 дюймов 1440p — хороший баланс.")

    assert len(router.session.dialog.topics("pc")) == 2

    router._parse = AsyncMock(return_value=IntentParse((), chat=True, topic="ambiguous"))
    decision = ask(router, "Давай всё же возьмём второй вариант подешевле", turn=DialogTurn())

    assert decision.kind == "reply"
    assert decision.source == "session"
    assert decision.reply and "Уточни" in decision.reply


def test_single_pending_question_topic_is_not_swallowed(router):
    """Единственная тема с незавершённым уточняющим вопросом не должна тихо проваливаться в chat."""
    d1 = ask(router, "запусти игру")
    assert d1.pending_kind == "clarify"

    topics = router.session.dialog.topics("pc")
    assert len(topics) == 1 and topics[0].question is not None

    router._parse = AsyncMock(return_value=IntentParse((), chat=True, topic="ambiguous"))
    decision = ask(router, "ну давай проверим", turn=DialogTurn())

    assert decision.kind == "reply"
    assert decision.source == "session"
    assert decision.reply


def test_anaphoric_game_launch_from_active_topic_dispatches(router):
    """Регресс 00:06:54: «Запускай игру, пошли фармить.» с Моторфест в активной теме запускает app.launch."""
    t1 = DialogTurn()
    ask(router, "По поводу зекрю вот ты говорила что там на каких то гонках можно фармить", turn=t1)
    t1.remember("В моторфесте лучше всего фармить в «Больших гонках» (Grand Race).")
    tid = router.session.dialog.topics("pc")[0].id

    router._parse = AsyncMock(
        return_value=IntentParse((("app.launch", "Моторфест"),), chat=False, confidence=0.90, topic=tid)
    )
    decision = ask(router, "Запускай игру, пошли фармить.", turn=DialogTurn())

    assert decision.action == "app.launch"
    assert decision.param == "Моторфест"
    assert decision.reply is None


def test_prompt_and_capabilities_allow_game_launch(monkeypatch):
    """Системные промпты NLU и возможностей не запрещают запуск игр из активного контекста."""
    from sakura_core import llm
    from modules import capabilities

    assert "app.launch" in llm.INTENT_SYSTEM
    assert "запускай игру" in llm.INTENT_SYSTEM.lower()

    monkeypatch.setattr(
        capabilities,
        "load_devices",
        lambda: {"devices": {"pc": {"online": True, "last_seen": datetime.now().strftime("%Y-%m-%d %H:%M:%S")}}},
    )
    monkeypatch.setattr(capabilities, "get_online_devices", lambda snap=None: ["pc"])
    monkeypatch.setattr("modules.presence_sync.get_active_device", lambda: "pc")
    block = capabilities.get_capabilities_block()
    assert "запускать игры" in block
    assert "нет команды на запуск игр" in block
