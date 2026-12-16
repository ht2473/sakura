"""Автоматические связи в кратковременной памяти. Без внешнего API."""
import asyncio
import json
from unittest.mock import AsyncMock, Mock

import pytest

from sakura_core import llm
from sakura_core.dialog_context import DialogTurn
from sakura_core.nlu import LlmUnavailable
from sakura_core.object_memory import MAX_OBJECTS, MAX_PROPERTIES, ObjectMemory
from sakura_core.router import Router
from sakura_core.topic_search import TopicSearch


def ask(router, text, window="", source="pc", private=False, reply=None):
    turn = DialogTurn(private=private)
    decision = asyncio.run(router.route(text, turn=turn, source=source, dialog={"window": window}))
    assert not decision.actions
    if reply:
        turn.remember(reply)
    return decision, turn.hint


def details(hint):
    return json.JSONDecoder().raw_decode(hint[hint.index("{"):])[0]


@pytest.mark.parametrize("name,kind,key,value", [
    ("Azov 64131", "грузовик", "расход", "24 литра"),
    ("Helios", "телескоп", "апертура", "130 мм"),
    ("Quartz", "проект", "куратор", "Алиса"),
    ("Tengu", "персонаж", "выносливость", "63"),
    ("Кедр", "коттедж", "вместимость", "8 гостей"),
    ("Nori", "синтезатор", "полифония", "48 голосов"),
])
def test_unseen_properties_outlive_raw_exchange(name, kind, key, value):
    r = Router([])
    ask(r, f"{name} — {kind}.")
    ask(r, f"У {name} {key} — {value}.")
    for _ in range(4):
        ask(r, "А почему?", reply="По разным причинам.")
    before = r.session.dialog.current("pc")
    assert key not in str(before.history)
    ask(r, "Посоветуй сериал на выходные")
    _, hint = ask(r, f"А {key} у него какая?")
    context = details(hint)
    assert context["referent"] == name
    assert context["objects"][0]["reported"][key] == {"value": value, "source": "user"}
    assert "сериал" not in hint


def competing():
    r = Router([])
    ask(r, "Orion — симулятор. У Orion нагрузка 60 процентов.", "SnowRunner")
    ask(r, "Atlas — компилятор. У Atlas нагрузка 15 процентов.", "VS Code")
    return r


@pytest.mark.parametrize("window,name", [("SnowRunner", "Orion"), ("VS Code", "Atlas")])
def test_same_words_different_situations(window, name):
    r = competing()
    _, hint = ask(r, "Какая у него нагрузка?", window)
    assert details(hint)["referent"] == name
    assert window not in hint


def test_explicit_name_beats_window():
    _, hint = ask(competing(), "Сколько у Orion?", "VS Code")
    assert details(hint)["referent"] == "Orion"
    assert "Atlas" not in hint


@pytest.mark.parametrize("answer", ["второй", "про Orion"])
def test_ambiguous_without_window_preserves_original_question(answer):
    r = competing()
    result, _ = ask(r, "А нагрузка какая?", "Telegram")
    assert "Atlas" in result.reply and "Orion" in result.reply
    _, hint = ask(r, answer)
    assert details(hint)["referent"] == "Orion"
    assert "А нагрузка какая?" in hint


def test_two_objects_in_one_topic_can_be_disambiguated():
    r = Router([])
    ask(r, "У Nexo масса 5 кг. У Argo масса 11 кг.")
    result, _ = ask(r, "А масса какая?")
    assert "Nexo" in result.reply and "Argo" in result.reply
    _, hint = ask(r, "второй")
    assert details(hint)["referent"] == "Argo"


def test_same_type_transfers_only_attribute_names():
    r = Router([])
    ask(r, "Argus — проектор. У Argus яркость 1200 люмен.")
    ask(r, "Nova — проектор.")
    result, _ = ask(r, "А яркость какая?")
    assert "Nova" in result.reply and "Argus" in result.reply
    _, hint = ask(r, "Nova")
    assert "1200" not in hint
    assert "reported" not in details(hint)["objects"][0]


def test_correction_overrides_assistant_and_survives_stale_answer():
    r = Router([])
    ask(r, "Подыскиваю мастерскую", reply="У Sirius аренда 15000 рублей.")
    _, hint = ask(r, "А аренда какая?")
    assert details(hint)["objects"][0]["reported"]["аренда"]["source"] == "assistant"
    ask(r, "Поправка, у Sirius аренда 17000 рублей.", reply="У Sirius аренда 15000 рублей.")
    _, hint = ask(r, "Сколько у Sirius?")
    assert details(hint)["objects"][0]["reported"]["аренда"] == {
        "value": "17000 рублей", "source": "user"}


@pytest.mark.parametrize("text", ["У Nova пробег 90 км?", "Возможно, у Nova пробег 90 км.",
                                  "У Nova пробег не 90 км.", "Если у Nova пробег 90 км, то что?"])
def test_do_not_turn_speculation_into_values(text):
    m = ObjectMemory()
    m.observe(text, "user")
    assert not m.entities


def test_llm_suggests_unknown_properties_without_fabricating_values(monkeypatch):
    # Имитация ответа существующего классификатора, без дополнительного запроса.
    fake = AsyncMock(side_effect=[json.dumps({
        "actions": [], "chat": True, "confidence": .95,
        "objects": [
            {"name": "Алькор", "category": "излучатель",
             "traits": ["длина волны", "спектр", "123 метра"]},
            {"name": "Фантом", "category": "транспорт", "traits": ["скорость"]},
        ],
    }), LlmUnavailable("offline"), LlmUnavailable("offline")])
    monkeypatch.setattr(llm, "generate", fake)
    r = Router([], llm_parse=llm.make_llm_parse())
    ask(r, "Посмотри на Алькор")
    ask(r, "Кто написал эту песню?")
    _, hint = ask(r, "Какой у него спектр?")
    assert fake.await_count == 3
    obj, = details(hint)["objects"]
    assert obj["possible_traits"] == ["длина волны", "спектр"]
    assert obj["name"] == "Алькор" and "reported" not in obj
    assert "Фантом" not in hint
    assert "objects" in fake.await_args.kwargs["response_schema"].properties


def test_memory_is_local_bounded_and_expires():
    r = Router([])
    ask(r, "У Nadir глубина 330 м.")
    ask(r, "У Nadir глубина 99 м.", private=True)
    _, other = ask(r, "А глубина?", source="phone")
    assert not other
    topic = r.session.dialog.current("pc")
    assert "99" not in str(topic.summary())
    topic.until = 0
    assert not ask(r, "А глубина?")[1]
    m = ObjectMemory()
    for name in "ABCDEFGHIJ":
        for key in ("цвет", "уклон", "масса", "возраст", "пробег", "тираж", "размер"):
            m.observe(f"У Obj{name} {key} 23.", "user")
    assert len(m.entities) == MAX_OBJECTS
    assert all(len(item.properties) == MAX_PROPERTIES for item in m.entities.values())


def test_search_receives_object_terms_not_stored_values(monkeypatch):
    search = TopicSearch()
    score = Mock(return_value=None)
    monkeypatch.setattr(search, "_score", score)
    asyncio.run(search.suggest("На сколько хватит?", [
        {"id": "t1", "topic": "техника", "objects": [
            {"name": "Lynx", "possible_traits": ["автономность"], "reported": {"заряд": "88"}}]},
        {"id": "t2", "topic": "ремонт"},
    ]))
    docs = score.call_args.args[1]
    assert "автономность" in docs["t1"] and "заряд" in docs["t1"] and "88" not in docs["t1"]


@pytest.mark.parametrize("statement, value, accepted", [
    ("Прототип Orion собрали в Перми.", "Перми", True),
    ("Прототип Orion собрали в Перми?", "Перми", False),
    ("Прототип Orion собрали в Перми.", "Москве", False),
    ("Прототип Orion не собирали в Перми.", "Перми", False),
    ("Возможно, прототип Orion собрали в Перми.", "Перми", False),
    ("Мы обсуждали Orion. Сборку Atlas начали в Перми.", "Перми", False),
])
def test_inferred_relation_needs_grounding(statement, value, accepted):
    hint = {"name": "Orion", "category": "прототип", "traits": [],
            "relation": "место сборки", "value": value}
    parsed = llm._parse_intent_response(json.dumps({
        "actions": [], "chat": True, "confidence": .96, "objects": [hint],
    }))
    r = Router([], llm_parse=AsyncMock(side_effect=[parsed, LlmUnavailable("offline")]))
    ask(r, statement)
    obj = r.session.dialog.current("pc").objects.summary()[0]
    assert ("reported" in obj) is accepted
    if accepted:
        _, context = ask(r, "А место сборки какое?")
        fact = details(context)["objects"][0]["reported"]["место сборки"]
        assert fact == {"value": value, "source": "user", "evidence": statement.rstrip(".")}


@pytest.mark.parametrize("statement,expected", [
    ("Поправка, Orion теперь весит 14 кг.", "14 кг"),
    ("У Orion масса 16 кг. Раньше Orion весил 14 кг.", "16 кг"),
    ("Orion легче Atlas, который весит 14 кг.", "10 кг"),
])
def test_freeform_correction_respects_current_explicit_value_and_other_objects(statement, expected):
    hint = {"name": "Orion", "category": "макет", "traits": [],
            "relation": "масса", "value": "14 кг"}
    parsed = llm._parse_intent_response(json.dumps({
        "actions": [], "chat": True, "confidence": .96, "objects": [hint], "topic": "t1",
    }))
    r = Router([], llm_parse=AsyncMock(side_effect=[LlmUnavailable("offline"), parsed]))
    ask(r, "У Orion масса 10 кг. Atlas — макет.")
    ask(r, statement)
    obj = r.session.dialog.current("pc").objects.entities["orion"]
    assert obj.properties["масса"] == (expected, "user")


def test_ambiguous_measurements_do_not_override_explicit_current_command():
    from sakura_core import bridge
    r = Router(bridge._declarations)
    ask(r, "У Polaris громкость 23 процента.")
    decision = asyncio.run(r.route("громкость на 40", source="pc"))
    assert decision.actions == ("system.volume",) and decision.param == "40"


def test_lowercase_transcript_and_new_subject_with_same_property():
    search = Mock(suggest=AsyncMock(return_value="t1"))
    r = Router([], topic_search=search)
    ask(r, "у кедра высота 17 метров")
    ask(r, "у тополя высота 23 метра")
    assert len(r.session.dialog.topics("pc")) == 2
    _, hint = ask(r, "какая высота у кедра")
    assert "17 метров" in hint and "23 метра" not in hint
    search.suggest.assert_not_awaited()
