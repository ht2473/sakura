"""Concept evidence must generalize, abstain and fail independently of E5."""
import asyncio
from itertools import permutations

import pytest

from sakura_core.topic_concepts import ConceptIndex, direct_match, select
from sakura_core.topic_search import TopicSearch


def test_direct_match_requires_coverage_and_no_competing_participant():
    strong = (.46, .52, .43, .43, .0)
    other = (.12,) * 5
    for keys in ("ab", "ba"):
        evidence = {k: strong if k == "a" else other for k in keys}
        assert direct_match(evidence, {}) == "a"
        assert direct_match(evidence, {"a": .62, "b": .56}) is None
        assert direct_match({**evidence, "b": strong}, {}) is None
        assert direct_match({**evidence, "a": (.5, .8, .14, .56, .26)}, {}) is None


def test_missing_participant_needs_both_title_and_sentence_support():
    evidence = {"a": (.27, .27, .27, .27, 0), "b": (.38, .38, .38, .38, .18)}
    relevance = {"a": .81, "b": .83}
    roles = {"a": .65, "b": .21}
    for keys in ("ab", "ba"):
        ordered = {k: evidence[k] for k in keys}
        assert select(ordered, relevance, None, recipients=roles, borderline="b") == "a"
        assert select(ordered, relevance, "b", recipients=roles) == "b"
        assert select(ordered, relevance, None, recipients={"a": .65, "b": .61}) is None
        assert select(ordered, {"a": .76, "b": .83}, None, recipients=roles) is None


def test_borderline_match_needs_independent_title_confirmation():
    evidence = {"a": (.18,) * 5, "b": (.13,) * 5}
    relevance = {"a": .81, "b": .79}
    assert select(evidence, relevance, None) is None
    assert select(evidence, relevance, None, borderline="a") == "a"
    assert select(evidence, relevance, None, borderline="b") is None
    assert select({"a": evidence["a"]}, relevance, None, borderline="a") is None


@pytest.mark.parametrize("top,semantic,current,expected", [
    ((.34, .42, .27, .33, .28), .77, None, "a"),
    ((.34, .42, .27, .33, .28), .70, None, None),
    ((.34, .47, .30, .25, .10), .76, None, None),
    ((.34, .47, .19, .36, .29), .76, None, None),
    ((.34, .47, .27, .36, .29), .78, "b", "a"),
    ((.34, .47, .27, .35, .29), .76, "b", "b"),
    ((.26, .32, .25, .21, .29), .80, None, None),
])
def test_score_requires_distinctive_evidence_in_any_order(top, semantic, current, expected):
    evidence = {"a": top, "b": (.20,) * 5, "c": (.12,) * 5}
    for keys in permutations(evidence):
        ordered = {k: evidence[k] for k in keys}
        assert select(ordered, {"a": semantic, "b": .81, "c": .74}, current) == expected
        if current == "b":
            assert select(ordered, {"a": semantic, "b": .90, "c": .74}, current) == "b"


def test_invalid_concepts_do_not_disable_the_encoder(tmp_path):
    (tmp_path / "concepts-v1.npz").write_bytes(b"partial")
    search = TopicSearch(tmp_path)
    search._model = object()
    asyncio.run(search.warmup())
    assert search._concepts is None and not search._disabled


def test_unknown_inflections_and_repeated_words_do_not_inflate_scores(tmp_path):
    np = pytest.importorskip("numpy")
    path = tmp_path / "index.npz"
    np.savez(path, keys=np.array([b"cats", b"dogs", b"puppy"]),
             ids=np.array([0, 1, 1]), tags=np.array([3, 3]),
             vectors=np.ones((2, 300), dtype="int8"))
    index = ConceptIndex(path)
    assert index.encode("catsuffix") is None
    ids, _, _ = index.encode("cats cats dogs puppy")
    assert tuple(ids) == (0, 1)
    assert index.document("cats", "cats dogs")[2] == 1
    assert index.resolve("cats", {"a": None}, {"a": .71}, None) is None


def test_real_model_does_not_depend_on_topic_order():
    search = TopicSearch.installed()
    if not search or not (search.directory / "concepts-v1.npz").is_file():
        pytest.skip("Optional full dialogue index required")
    asyncio.run(search.warmup())
    topics = [{"id": "a", "topic": "Хочу завести аквариум", "reply": "Для начала подойдут гуппи."},
              {"id": "b", "topic": "Планирую отпуск в Японии",
               "reply": "В апреле можно увидеть цветение сакуры."},
              {"id": "c", "topic": "Учусь играть в шахматы", "reply": "Начни с принципов дебюта."}]
    for order in permutations(topics):
        assert asyncio.run(search.suggest("Когда разрешено делать рокировку?", order)) == "c"
    assert len(search._concept_cache) == 3
    assert all(isinstance(k, bytes) for k in search._concept_cache)
    asyncio.run(search.suggest("Что с погодой сегодня?", topics[:2]))
    assert len(search._concept_cache) == 2
