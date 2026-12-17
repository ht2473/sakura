"""Agreement, disagreement and optional-index failures."""
import asyncio
from unittest.mock import Mock

import pytest

from sakura_core.topic_associations import refine
from sakura_core.topic_search import TopicSearch, _rank


@pytest.mark.parametrize("winner,semantic,nouns,context,expected", [
    (None, (.80, .795), (.05, .28), {}, "b"),
    (None, (.80, .795), (.25, .28), {}, None),
    (None, (.80, .795), (.25, .25), {}, None),
    (None, (.80, .795), (.25, float("nan")), {}, None),
    (None, (.80, .77), (.05, .25), {}, None),
    ("a", (.82, .76), (.09, .36), {"a": .15, "b": .36}, "b"),
    ("a", (.82, .76), (.09, .36), {"a": .26, "b": .36}, "a"),
    ("a", (.82, .76), (.09, .36), {"b": .36}, "a"),
    ("a", (.82, .74), (.09, .36), {"a": .15, "b": .36}, "a"),
    ("a", (.90, .76), (.09, .36), {"a": .15, "b": .36}, "a"),
])
def test_evidence_is_order_independent(winner, semantic, nouns, context, expected):
    for order in ["ab", "ba"]:
        scores = {key: semantic["ab".index(key)] for key in order}
        titles = {key: nouns["ab".index(key)] for key in order}
        assert refine(winner, scores, titles, lambda: context) == expected


def test_missing_title_is_not_a_zero_vote():
    scores = {"a": .80, "b": .797}
    assert refine(None, scores, {"a": .28}, lambda: {"a": .32}) is None
    assert refine(None, scores, {"a": .28}, lambda: {"a": .32, "b": .27}) is None
    assert refine(None, scores, {"a": .28}, lambda: {"a": .32, "b": .05}) is None
    assert refine(None, scores, {"a": .32}, lambda: {"a": .32, "b": .05}) == "a"
    assert refine(None, scores, {"a": .01}, lambda: {"a": .01, "b": .45}) is None


def test_uniform_evidence_needs_every_view():
    np = pytest.importorskip("numpy")
    query = np.eye(2)
    a = np.full((2, 2), .795)
    b = np.full((2, 2), .777)
    assert _rank(query, {"a": a, "b": b}) == "a"
    b[0, 1] = .796
    assert _rank(query, {"a": a, "b": b}) is None
    b[0, 1] = np.nan
    assert _rank(query, {"a": a, "b": b}, refine=lambda *args: "a") is None


@pytest.mark.parametrize("text", ["Это Москва", "Почему это происходит зимой на улице?", "Что это за город?"])
def test_demonstrative_alone_does_not_force_clarification(text):
    from sakura_core.dialog_context import vague_reference
    assert not vague_reference(text)


def test_corrupt_file_does_not_disable_e5(tmp_path):
    (tmp_path / "nouns-v1.npz").write_bytes(b"bad")
    search = TopicSearch(tmp_path)
    search._model = object()
    asyncio.run(search.warmup())
    assert search._nouns is None and not search._disabled


def test_broken_lookup_falls_back_without_repeating_inference():
    np = pytest.importorskip("numpy")
    search = TopicSearch()
    search._model = object()
    search._nouns = Mock()
    search._nouns.scores.side_effect = ValueError()
    v = np.eye(2)
    search._encode = Mock(side_effect=[np.full_like(v, .9), np.full_like(v, .7), v])
    docs = {"a": "первая", "b": "вторая"}
    assert search._score("пример", docs, docs) == "a"
    assert search._encode.call_count == 3
    assert search._nouns is None and not search._disabled


def test_loaded_index_and_ambiguous_request():
    search = TopicSearch.installed()
    if not search or not (search.directory / "nouns-v1.npz").exists():
        pytest.skip("Optional E5 and noun index required")
    asyncio.run(search.warmup())
    assert search._nouns is not None
    topics = [{"id": "a", "topic": "Хочу открыть пекарню", "reply": "Сначала найди помещение."},
              {"id": "b", "topic": "Собираюсь в круиз", "reply": "Каюта забронирована на двоих."},
              {"id": "c", "topic": "Занимаюсь боксом", "reply": "Тренировки проходят в клубе."}]
    assert asyncio.run(search.suggest("Какие перчатки выбрать для спарринга?", topics)) == "c"
    assert asyncio.run(search.suggest("Он дорогой?", topics)) is None
    assert search._nouns.nouns("xyzxyzxyz") is None
    assert search._nouns.scores("загранпаспорт", {"a": "фотоаппарат"}) == {}
