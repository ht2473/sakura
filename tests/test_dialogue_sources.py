import asyncio
import json

import pytest

from sakura_core import dialogue_sources as s, verified_dialogue as v


@pytest.mark.parametrize("removed,last", [(False, "друг"), (True, "я")])
def test_container_transfer(removed, last):
    moves = [["ключ", "футляр"], ["футляр", "рюкзак"], ["рюкзак", "шкаф"]]
    if removed:
        moves.append(["футляр", "я"])
    moves.append(["рюкзак", "друг"])
    result = v.resolve("location", json.dumps({"moves": moves, "find": "ключ"}))
    assert f"→ {last}." in result and "шкаф" not in result
    assert ("рюкзак" in result) != removed


def test_rejects_cycles_and_unknowns():
    assert v.select_mode("У кого ключ?", ["Внутри лежит ключ, передал сумку."]) == "location"
    for moves in [[["а", "б"], ["б", "а"]], [["в", "г"]]]:
        with pytest.raises(ValueError):
            v.locate({"moves": moves, "find": "а"})


def test_user_fact_recall_preserves_recent_and_does_not_promote_model():
    rows = [{"role": "user", "text": "Виктор взял камеру."},
            {"role": "model", "text": "Виктор и камера в парке?"}]
    rows += [{"role": "user", "text": str(i)} for i in range(20)]
    window = s.guest_window(rows, "Что у Виктора?", 20)
    assert "камеру" in window[0]["text"] and window[-1] == rows[-1]
    assert len(window) == 20 and all("парк" not in row["text"] for row in window)
    assert s.guest_window(rows, "Что у Виктора?", 4) == rows[-4:]
    rows[2]["text"] = "Поправка. Он её вернул."
    assert s.guest_window(rows, "Что у Виктора?", 20) == rows[-20:]


def test_fiction_scoped_across_clauses():
    from sakura_core.memory_tasks import extract_and_remember
    from sakura_core.object_memory import ObjectMemory
    text = "Представь, что я был в отпуске. Мой ноутбук — Asus."
    assert s.source(text) == "сценарий"
    assert not ObjectMemory().observe(text, "user")
    assert not asyncio.run(extract_and_remember(text, "Хорошо", force=True))
    assert s.source("Кажется, прибор сломан") == "предположение"
    assert s.source("Поправка, прибор цел") == "поправка"
    assert s.source("Раньше работал") == "прошлое"


def test_guest_isolation(monkeypatch):
    from modules import guest_config, users
    from sakura_core.llm import _build_guest_contents
    monkeypatch.setattr(guest_config, "load", lambda: {"history_limit": 20})
    monkeypatch.setattr(users, "get_guest_history", lambda uid: [
        {"role": "user", "text": f"В моей истории герой {uid}"}])
    source, question = _build_guest_contents(42, "Кто герой?")
    assert source.parts[0].text == "[сценарий] В моей истории герой 42"
    assert question.parts[0].text == "Кто герой?"
