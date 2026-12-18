"""Evidence, dialogue resolution and routing without remote calls."""
import asyncio
import json
from unittest.mock import AsyncMock, Mock

import pytest

from memory import db
from modules.memory_honesty import _detect_contradictions
from sakura_core import bridge, llm
from sakura_core.dialog_context import DialogTurn
from sakura_core.nlu import IntentParse
from sakura_core.object_memory import ObjectMemory
from sakura_core.reasoning import Claim, review, scalar
from sakura_core.router import Router
from sakura_core.situation import Situation


def ask(r, text, *, reply="", source="pc", private=False, **kwargs):
    turn = DialogTurn(private=private)
    d = asyncio.run(r.route(text, turn=turn, source=source, **kwargs))
    assert not d.actions
    turn.remember(reply)
    return d.reply, turn.hint


def data(hint):
    return json.JSONDecoder().raw_decode(hint[hint.index("{"):])[0]


def contested(r):
    ask(r, "У Nexo масса 5 кг.")
    ask(r, "У Nexo масса 8 кг.")


@pytest.mark.parametrize("answer,value", [("второй вариант", "8 кг"), ("5 кг", "5 кг"), ("8000 г", "8 кг")])
def test_conflict_refine_and_resume(answer, value):
    r = Router([])
    contested(r)
    question = "Какая масса у Nexo?"
    clarification, hint = ask(r, question)
    assert all(v in clarification.lower() for v in ("nexo", "масса", "5 кг", "8 кг"))
    assert not hint
    response, resumed = ask(r, answer, reply="У Nexo масса 12 кг.")
    assert not response and question in resumed
    response, hint = ask(r, question)
    assert not response
    assert data(hint)["checked"]["facts"][0]["value"] == value
    assert data(hint)["objects"][0]["reported"]["масса"] == {"source": "user", "value": value}


@pytest.mark.parametrize("text", [
    "Поправка, у Nexo масса 7 кг.", "Теперь у Nexo масса 7 кг.",
    "У Nexo масса теперь 7 кг.", "У Nexo масса не 8 кг, а 7 кг.",
])
def test_explicit_correction_replaces_alternatives(text):
    r = Router([])
    contested(r)
    ask(r, text)
    response, hint = ask(r, "Масса у Nexo?")
    assert not response and data(hint)["checked"]["facts"][0]["value"] == "7 кг"


@pytest.mark.parametrize("text", ["У Nexo масса была 7 кг.", "У Nexo масса 7 кг?",
                                   "У Nexo масса, возможно, 7 кг.", "У Nexo масса 7 кг завтра."])
def test_non_current_does_not_replace(text):
    r = Router([])
    ask(r, "У Nexo масса 5 кг.")
    ask(r, text)
    response, hint = ask(r, "Какая масса у Nexo?")
    assert not response and data(hint)["checked"]["facts"][0]["value"] == "5 кг"


def test_scope_and_expiry():
    r = Router([])
    contested(r)
    assert not ask(r, "Какая у Nexo стоимость?")[0]
    assert not ask(r, "Как менялась масса у Nexo?")[0]
    assert ask(r, "Какая масса у Nexo?")[0]
    assert not ask(r, "второй", source="watch")[1]
    assert not ask(r, "второй", private=True)[1]
    assert r.session.dialog.unresolved("pc")
    r.session.dialog.topics("pc")[0].until = 0
    assert "недоступен" in ask(r, "второй")[0]


def test_unrelated_command_not_taken_as_choice():
    r = Router(bridge._declarations)
    contested(r)
    ask(r, "Какая масса у Nexo?")
    decision = asyncio.run(r.route("следующий трек", source="pc"))
    assert decision.action == "music.next"
    assert ask(r, "Какая масса у Nexo?")[0]


@pytest.mark.parametrize("a,b", [("1,5 кг", "1500 г"), ("1.5 ч", "90 мин"), ("10%", "10 процентов"),
                                  ("  Голубой", "голубой"), ("0,5 л", "500 мл")])
def test_equivalence(a, b):
    assert scalar(a) == scalar(b)


def test_comparison_across_topics():
    r = Router([])
    ask(r, "У Nexo масса 1,5 кг.")
    ask(r, "У Argo масса 950 г.")
    answer, hint = ask(r, "Сравни Nexo и Argo по массе")
    assert not answer
    checked = data(hint)["checked"]
    assert {f["name"] for f in checked["facts"]} == {"Nexo", "Argo"}
    assert checked["comparison"] in ("масса: Nexo > Argo", "масса: Argo < Nexo")


def test_no_comparison_of_incompatible_units_or_invented_values():
    claims = [Claim("A", "размер", "25 мм", "user"), Claim("B", "размер", "2 кг", "user")]
    assert not review("Сравни A и B", claims).comparison
    assert not review("Какая длина у A?", claims).facts
    assert not review("Какой размер у C?", claims).facts


def test_missing_comparison_dimension_is_not_guessed():
    claims = [Claim("Nexo", "масса", "5 кг", "user"), Claim("Argo", "масса", "8 кг", "user")]
    assert review("Сравни Nexo и Argo", claims).comparison
    assert not review("Сравни Nexo и Argo по цене", claims).facts
    assert not review("Кто выше, Nexo или Argo?", claims).comparison


def test_freeform_uses_existing_classifier_once(monkeypatch):
    def parsed(value=None, key=None):
        obj = {"name": "Алькор", "category": "макет", "traits": []}
        if value:
            obj.update(relation="масса", value=value)
        if key:
            obj.update(asked=key)
        return json.dumps({"chat": True, "actions": [], "confidence": .96, "objects": [obj],
                           "topic": "t1" if key or value == "5 кг" else "new"})

    fake = AsyncMock(side_effect=[parsed("4 кг"), parsed("5 кг"), parsed(key="цвет"), parsed(key="масса")])
    monkeypatch.setattr(llm, "generate", fake)
    r = Router([], llm_parse=llm.make_llm_parse())
    ask(r, "Алькор весит 4 кг.")
    ask(r, "Взвесил Алькор и получил 5 кг.")
    assert not ask(r, "Какого цвета Алькор?")[0]
    response, _ = ask(r, "Сколько показали весы для Алькор?")
    assert "4 кг" in response and "5 кг" in response
    assert fake.await_count == 4
    ask(r, "первый")
    assert fake.await_count == 4


def test_db_conflict_blocks_early_voice_and_resolution_stays_local(monkeypatch, tmp_path):
    db.close()
    monkeypatch.setattr(db, "DB_PATH", str(tmp_path / "test.db"))
    monkeypatch.setattr(db, "_embed_remote", Mock(return_value=None))
    from sakura_core import situation
    monkeypatch.setattr(situation, "LOCAL_BUDGET", .5)
    monkeypatch.setattr("modules.timeline.get_recent_events", lambda **kw: [])
    monkeypatch.setattr("modules.chat_log.history", lambda **kw: ([], None))
    r = Router([], llm_parse=AsyncMock(return_value=IntentParse(chat=True, topic="new")))
    early = Mock()

    def route(text):
        turn = DialogTurn(situation=Situation.capture({}, "pc", "pc"))
        result = asyncio.run(r.route(text, source="pc", turn=turn, dialog=turn.situation.dialogue(), on_llm=early))
        return result.reply, turn.hint
    try:
        for value in ("12", "25"):
            db.add_to_category("facts", f"У Прона глубина {value} м.")
        q = "Какая глубина у Прона?"
        response, _ = route(q)
        early.assert_not_called()
        assert "12 м" in response and "25 м" in response
        route("12 м")
        response, hint = route(q)
        assert not response and data(hint)["checked"]["facts"][0]["value"] == "12 м"
        assert db._embed_remote.call_count == 2
        assert len(db.local_matches(q)) == 2
    finally:
        db.close()


def test_archive_equivalent_and_unrelated_not_flagged(monkeypatch):
    import numpy as np
    def row(text, day):
        return dict(text=text, category="facts", created_at=day, vector=np.array([1.]))
    rows = [row("У A масса 1 кг.", "2024-01-01"), row("У A масса 1000 г.", "2025-01-01"),
            row("У B масса 5 кг.", "2025-02-01"), row("У A высота 2 м.", "2025-02-01")]
    monkeypatch.setattr(db, "_semantic_search", lambda *a, **kw: rows)
    assert not _detect_contradictions([1])
    rows.append(row("У A высота 4 м.", "2025-02-01"))
    pair, = _detect_contradictions([1])
    assert pair["explicit"] and pair["delta_days"] == 0


def test_bounded_alternatives_and_eviction():
    memory = ObjectMemory()
    for i in range(10):
        memory.observe(f"У Orion масса {i} кг.", "user")
    entity = memory.entities["orion"]
    assert len(entity.alternatives["масса"]) == 3
    for key in ("цвет", "уклон", "длина", "тираж", "размер"):
        memory.observe(f"У Orion {key} 23.", "user")
    assert not entity.alternatives


@pytest.mark.parametrize("phrase", ["У Argo нагрузка 70% в пятницу.", "У Argo нагрузка 30% 15 декабря.",
                                    "У Argo нагрузка 50% при работе.", "У Argo нагрузка 75% 01.05.2024."])
def test_scoped_reports_are_not_current(phrase):
    r = Router([])
    ask(r, "У Argo нагрузка 40%.")
    ask(r, phrase)
    response, hint = ask(r, "Какая нагрузка у Argo?")
    assert not response and data(hint)["checked"]["facts"][0]["value"] == "40%"


def test_implicit_subject_and_correction_after_semantic_question():
    from sakura_core.object_memory import Description
    r = Router([])
    contested(r)
    r._parse = AsyncMock(return_value=IntentParse(chat=True, topic="t1", confidence=.99,
                                                  objects=(Description("Nexo", "макет", (), asked="масса"),)))
    prefetch = Mock()
    response, _ = ask(r, "А сколько он весит?", on_llm=prefetch)
    prefetch.assert_not_called()
    assert "5 кг" in response and "8 кг" in response
    _, hint = ask(r, "второй")
    assert data(hint)["checked"]["facts"][0]["value"] == "8 кг"
    r._parse.assert_awaited_once()


def test_choose_subject_then_value():
    r = Router([])
    contested(r)
    ask(r, "У Argo масса 4 кг.")
    assert "Argo" in ask(r, "Какая масса?")[0]
    reply, _ = ask(r, "про Nexo")
    assert "5 кг" in reply and "8 кг" in reply
    _, hint = ask(r, "второй")
    assert "Какая масса?" in hint and "4 кг" not in hint


def test_source_priority_and_irrelevant_conflict():
    claims = [Claim("A", "цена", "200", "memory"), Claim("A", "цена", "100", "memory"),
              Claim("A", "цена", "99", "assistant"), Claim("A", "цвет", "синий", "user")]
    assert review("Какая цена у A?", claims).conflict.values == ("200", "100")
    assert not review("Какая цена у A в пятницу?", claims).conflict
    assert not review("Какой цвет у A?", claims).conflict
    claims.append(Claim("A", "цена", "50", "user"))
    assert review("Какая цена у A?", claims).facts == (claims[-1],)

@pytest.mark.parametrize("spoken,written", [
    ("2 часа", "120 мин"), ("1,5 литра", "1500 мл"), ("3 километра", "3000 м"),
    ("500 граммов", "0.5 кг"), ("2 метра", "200 сантиметров"),
])
def test_dictation_and_abbreviation_are_one_fact(spoken, written):
    facts = [Claim("Nexo", "параметр", v, "user") for v in (spoken, written)]
    result = review("Какой параметр у Nexo?", facts)
    assert not result.conflict and len(result.facts) == 1
