"""Regression scenarios on a disposable SQLite database, with no live API."""
import asyncio
import json
from concurrent.futures import ThreadPoolExecutor
from threading import Event
from unittest.mock import AsyncMock, Mock

import pytest

from memory import db
from modules.memory_honesty import _detect_contradictions, _get_low_confidence_facts
from modules.memory_validator import validate_fact
from sakura_core import llm, memory_tasks

LONG = "Пользователь предпочитает обсуждать рабочие задачи за компьютером, а короткие напоминания получать на часы."


def vector(*values):
    return [*values, *([0.0] * (db.EMBED_DIMS - len(values)))]


@pytest.fixture(autouse=True)
def isolated(tmp_path, monkeypatch):
    db.close()
    monkeypatch.setattr(db, "DB_PATH", str(tmp_path / "test.db"))
    monkeypatch.setattr(db, "_embed_cache", {})
    monkeypatch.setattr(db, "_WRITE_GATE_OPEN", True)
    monkeypatch.setattr(db, "_embed_remote", lambda *a: None)
    yield
    db.close()


@pytest.mark.parametrize("text,valid", [
    (LONG, True),
    ("У меня проект по автоматизации дома, хочу управлять освещением из приложения на часах.", True),
    ("Я очень люблю чай " * 7, False),
    ("Ж" * 70, False),
    ("пароль для приложения 123456", False),
    ("ок", False),
])
def test_filter(text, valid):
    assert validate_fact(text)[0] is valid


@pytest.mark.parametrize("native", [True, False])
def test_same_cosine_across_engines_and_reopen(monkeypatch, native):
    if not native:
        monkeypatch.setitem(__import__("sys").modules, "sqlite_vec", None)
    monkeypatch.setattr(db, "_embed", lambda text, task: vector(.96, .28) if "Тула" in text else vector(1))
    assert db.add_to_category("facts", "Мой город Тула")
    if native:
        assert db._conn().execute("SELECT count(*) FROM vec_master").fetchone()[0] == 1
    db.close()
    assert db._find_similar_in_category("facts", vector(1), .90)
    assert db.find_similar_candidates("facts", "Мой родной город")[0]["cosine"] == pytest.approx(.96)
    assert "Тула" in db.get_memory_context("Откуда я родом?")
    assert not db.add_to_category("facts", "Мой родной город")
    assert db.list_memories()[1] == 1


def insert(text, vec=None, cat="facts", **extra):
    fields = {"text": text, "category": cat, "embedding_blob": db._vec_to_bytes(vec) if vec else None, **extra}
    conn = db._conn()
    with conn:
        return conn.execute(f"INSERT INTO master_memory({','.join(fields)}) "
                            f"VALUES({','.join('?' for _ in fields)})", list(fields.values())).lastrowid


def test_partial_index_and_unrelated_popular_facts(monkeypatch):
    monkeypatch.setattr(db, "_embed", lambda *args: vector(1))
    for i in range(25):
        insert(f"Совсем другая тема {i}", vector(0, 1), hits=100)
    insert("Мой кот Барсик", vector(12, 0), hits=0)
    insert("Мой врач Антон", vector(0, 1))
    insert("Повреждённая запись", embedding_blob=b"broken")
    insert("Пустой вектор", vector(0))
    insert("Ошибочные данные", vector(float("nan")))
    assert "Барсик" in db.get_memory_context("Как зовут моего питомца?")
    assert "Антон" not in db.get_memory_context("Как зовут моего питомца?")
    assert db.find_similar_candidates("facts", "Кличка питомца")[0]["cosine"] == pytest.approx(1)


def test_old_json_migration_without_extension(tmp_path, monkeypatch):
    monkeypatch.setitem(__import__("sys").modules, "sqlite_vec", None)
    path = tmp_path / "legacy.json"
    path.write_text(json.dumps({"master": {"facts": [{"text": "Родной город Омск", "vec": vector(3)}]}}))
    assert db.migrate_from_json(str(path)) == 1
    assert db.migrate_from_json(str(path)) == 0
    assert db._find_similar_in_category("facts", vector(1), .99)["text"].endswith("Омск")


def test_offline_text_and_edit_delete(monkeypatch):
    for i in range(14):
        insert(f"Пользователь смотрит сериал {i}", hits=80)
    assert db.add_to_category("facts", "Мой телескоп называется Сириус")
    assert not db.add_to_category("facts", "  мой  телескоп называется СИРИУС. ")
    db.close()
    q = "Как называется мой телескоп?"
    context = db.get_memory_context(q)
    assert "Сириус" in context and "сериал" not in context
    row_id = db.find_memories("Сириус")[0]["id"]
    db.update_memory(row_id, "Мой телескоп называется Вега")
    monkeypatch.setattr(db, "_embed", lambda *a: vector(1))
    assert "Вега" in db.get_memory_context(q) and "Сириус" not in db.get_memory_context(q)
    assert db.delete_memory(row_id)
    assert "Вега" not in db.get_memory_context(q)


def test_expiry_and_promotion(monkeypatch):
    monkeypatch.setattr(db, "_embed", lambda *a: vector(1))
    conn = db._conn()
    expired = conn.execute("SELECT strftime('%Y-%m-%dT%H:%M:%S','now','-1 second')").fetchone()[0]
    insert("Устаревшее дело", vector(1), expires_at=expired, layer="working")
    assert "Устаревшее" not in db.get_memory_context("")
    assert not db.find_similar_candidates("facts", "Похожая запись")
    assert db.add_to_category("facts", "Новая запись", "working")
    assert not db.add_to_category("facts", "Новая запись", "long_term")
    row = conn.execute("SELECT * FROM master_memory WHERE text='Новая запись'").fetchone()
    assert row["layer"] == "long_term" and row["expires_at"] is None


def test_read_does_not_confirm_a_fact(monkeypatch):
    monkeypatch.setattr(db, "_embed", lambda *a: vector(1))
    insert("Увлекается шахматами", vector(1), hits=2, last_access="2020-01-01")
    for q in ("", "Расскажи о моих увлечениях", "Что я люблю?"):
        assert "шахматами" in db.get_memory_context(q)
    row = db._conn().execute("SELECT hits, last_access FROM master_memory").fetchone()
    assert tuple(row) == (2, "2020-01-01")
    assert _get_low_confidence_facts(vector(1))


def test_conflicts_compare_facts_and_order_dates():
    insert("Живу в Томске", vector(1), created_at="2025-01-01")
    insert("Жил в Москве", vector(.96, .28), created_at="2021-01-01")
    insert("Другой факт", vector(1), cat="notes", created_at="2020-01-01")
    insert("Истёкший факт", vector(1), created_at="2020-02-01", expires_at="2021-01-01")
    pair, = _detect_contradictions(vector(1))
    assert "Москве" in pair["older"]["text"] and "Томске" in pair["newer"]["text"]


def test_parallel_repeat_without_api():
    db._conn()
    with ThreadPoolExecutor(4) as pool:
        results = list(pool.map(lambda _: db.add_to_category("facts", "Мой любимый цвет бирюзовый"), range(8)))
    assert sum(results) == 1
    assert db.list_memories()[1] == 1


def test_mem0_explicit_add_is_not_silently_merged(monkeypatch):
    monkeypatch.setattr(db, "_embed", lambda *a: vector(1))
    db.add_to_category("facts", "У меня есть кот Марс")
    other = "У меня есть кот Барс"
    monkeypatch.setattr(llm, "generate", AsyncMock(return_value=json.dumps({"ops": [{"op": "ADD", "text": other}]})))
    asyncio.run(memory_tasks._resolve_mem0_fact("facts", other, "long_term"))
    assert db.list_memories()[1] == 2


def test_embedding_request_contract(monkeypatch):
    import config
    client = Mock()
    client.models.embed_content.return_value.embeddings = [Mock(values=vector(4))]
    monkeypatch.setattr(config, "get_active_key", lambda: "offline")
    monkeypatch.setattr(config, "mark_key_used", lambda *a: None)
    monkeypatch.setattr(llm, "get_client", lambda *a: client)
    for task, prefix in [("RETRIEVAL_QUERY", "task: search result | query: "),
                         ("RETRIEVAL_DOCUMENT", "title: none | text: ")]:
        assert REAL_EMBED("тест", task) == vector(1)
        kw = client.models.embed_content.call_args.kwargs
        assert kw["contents"] == prefix + "тест" and kw["config"].task_type is None
        assert kw["config"].output_dimensionality == db.EMBED_DIMS
    client.models.embed_content.return_value.embeddings = [Mock(values=[1, 2])]
    assert REAL_EMBED("тест", "RETRIEVAL_DOCUMENT") is None


REAL_EMBED = db._embed_remote


def test_stalled_query_returns_lexical_match_and_reuses_late_result(monkeypatch):
    from modules.memory_honesty import enrich_memory_context
    released = Event()
    started = Event()
    calls = []

    def stalled(text, task):
        calls.append(task)
        started.set()
        assert released.wait(3)
        return vector(1)

    monkeypatch.setattr(db, "_embed_remote", stalled)
    monkeypatch.setattr(db, "_QUERY_WAIT", .05)
    insert("Мой питомец Барсик", vector(1))
    question = "Что ты помнишь про Барсика?"
    try:
        context = db.get_memory_context(question)
        assert started.is_set() and "Барсик" in context
        assert enrich_memory_context(context, question) == context
        assert db.get_memory_context(question) == context
        future = db._queries[question]
    finally:
        released.set()
    future.result(timeout=2)
    assert "Барсик" in db.get_memory_context(question)
    assert calls == ["RETRIEVAL_QUERY"]


def test_edit_from_other_connection_invalidates_query(monkeypatch):
    monkeypatch.setattr(db, "_embed", lambda *a: vector(1))
    row_id = insert("Мой основной язык Python", vector(1))
    assert "Python" in db.get_memory_context("Какой язык изучаю?")
    with ThreadPoolExecutor(1) as pool:
        pool.submit(db.update_memory, row_id, "Мой основной язык Rust").result()
        context = db.get_memory_context("Какой язык изучаю?")
        assert "Rust" in context and "Python" not in context
        pool.submit(db.delete_memory, row_id).result()
    assert db.get_memory_context("Какой язык изучаю?") == ""


def test_forgotten_fact_leaves_cached_prompt_and_narrative(monkeypatch):
    from modules import sakura_narrative
    from sakura_core import prompt
    monkeypatch.setattr(sakura_narrative, "_narrative_cache", "Моя история.")
    monkeypatch.setattr(prompt, "_build_system_cache", {})
    marker = "Редкий маркер Зета292857"
    assert db.add_to_category("facts", marker)
    assert marker in sakura_narrative.get_narrative_hint()
    assert marker in asyncio.run(prompt._build_system())
    assert db.delete_memory(1)
    assert marker not in sakura_narrative.get_narrative_hint()
    assert marker not in asyncio.run(prompt._build_system())


def test_legacy_index_only_and_filter_before_limit(monkeypatch):
    monkeypatch.setattr(db, "_embed", lambda *a: vector(1))
    conn = db._conn()
    for i in range(25):
        insert(f"Соседняя категория {i}", vector(1), cat="notes")
    row_id = insert("Старая запись", vec_rowid=100)
    conn.execute("INSERT INTO vec_master(rowid,embedding) VALUES(100,?)", (db._vec_to_bytes(vector(5, 1)),))
    conn.commit()
    assert db.find_similar_candidates("facts", "Ищу совпадение")[0]["id"] == row_id


def test_recover_copy_preserves_source_and_never_overwrites(tmp_path, monkeypatch):
    from tools.recover_memory import recover
    conn = db._conn()
    insert("Старая запись", vec_rowid=7)
    insert("Только текст")
    insert("Уже есть вектор", vector(0, 1))
    insert("Испорченный вектор", embedding_blob=b"broken")
    conn.execute("INSERT INTO vec_master(rowid,embedding) VALUES(7,?)", (db._vec_to_bytes(vector(1)),))
    conn.commit()
    db.close()
    source = tmp_path / "test.db"
    output = tmp_path / "восстановленная копия.db"
    before = source.read_bytes()
    assert recover(source)["index_only"] == 1
    assert recover(source, output) == dict(total=4, usable_blob=1, index_only=1, no_vector=1,
                                          invalid_blob=1, copied=1)
    assert source.read_bytes() == before
    with pytest.raises(FileExistsError):
        recover(source, output)
    monkeypatch.setattr(db, "DB_PATH", str(output))
    monkeypatch.setitem(__import__("sys").modules, "sqlite_vec", None)
    assert db._find_similar_in_category("facts", vector(1), .9)["text"] == "Старая запись"
    assert db.list_memories()[1] == 4


def test_near_identical_records_survive_edit_and_restart(monkeypatch):
    # Stress the conflict resolver. Every record has an identical test vector.
    monkeypatch.setattr(db, "_embed_remote", lambda *a: vector(1))
    monkeypatch.setattr(llm, "generate", AsyncMock(return_value='{"ops":[{"op":"ADD"}]}'))
    records = [f"Участник номер {i} был на занятии 16 декабря" for i in range(1, 15)]
    for text in records:
        asyncio.run(memory_tasks._resolve_mem0_fact("events", text, "long_term"))
    db.close()
    items, total, _ = db.list_memories("events")
    assert total == len(records)
    row_id = next(item["id"] for item in items if item["text"] == records[4])
    records[4] = "Участник номер 5 отсутствовал 16 декабря"
    db.update_memory(row_id, records[4])
    db.close()
    assert {r["text"] for r in db.list_memories("events")[0]} == set(records)


def test_end_to_end_remember_restart_correct_forget(monkeypatch):
    from modules import capsules
    mt = memory_tasks
    monkeypatch.setattr(mt, "_extract_buffer", [])
    monkeypatch.setattr(mt, "_idle_flush_timer", None)
    monkeypatch.setattr(mt, "get_active_key", lambda: "offline")
    monkeypatch.setattr(mt, "extract_threads", lambda *a: None)
    monkeypatch.setattr(capsules, "should_create_sakura_capsule", lambda *a: None)
    monkeypatch.setattr(db, "_embed_remote", lambda *a: vector(1))
    new = "Рабочие напоминания теперь получать только на телефоне."
    generate = AsyncMock(side_effect=[
        json.dumps({"preferences": ["[L] " + LONG]}),
        json.dumps({"preferences": ["[L] " + new]}),
        json.dumps({"ops": [{"op": "UPDATE", "target_id": 1, "text": new}]}),
    ])
    monkeypatch.setattr(llm, "generate", generate)
    asyncio.run(mt.extract_and_remember("Запомни, " + LONG, "Поняла"))
    db.close()
    assert LONG in db.get_memory_context("Куда присылать уведомления?")
    asyncio.run(mt.extract_and_remember("Запомни, " + new, "Хорошо"))
    db.close()
    context = db.get_memory_context("Где ждать уведомлений?")
    assert new in context and LONG not in context
    assert db.list_memories()[1] == 1
    assert db.delete_memory(1)
    db.close()
    assert db.get_memory_context("Куда присылать уведомления?") == ""
    assert generate.await_count == 3


def test_idle_timer_flushes_exactly_once(monkeypatch):
    import config
    mt = memory_tasks
    monkeypatch.setattr(mt, "_extract_buffer", [])
    monkeypatch.setattr(mt, "_idle_flush_timer", None)
    monkeypatch.setattr(config, "MEMORY_EXTRACT_IDLE_S", .01)
    monkeypatch.setattr(config, "MEMORY_EXTRACT_BATCH_SIZE", 6)
    process = AsyncMock()
    monkeypatch.setattr(mt, "_process_extract_batch", process)

    async def exercise():
        await mt.extract_and_remember("Я обычно работаю из дома", "Поняла")
        await mt.extract_and_remember("По пятницам езжу в офис", "Хорошо")
        await asyncio.sleep(.08)
        assert not mt._extract_buffer
        await mt.flush_memory_batch()

    asyncio.run(exercise())
    process.assert_awaited_once()
    assert len(process.await_args.args[0]) == 2


@pytest.mark.parametrize("phrase", ["привет", "Что ты помнишь про телескоп?"])
def test_voice_context_does_not_enter_history_or_memory(monkeypatch, phrase):
    import config
    from memory import memory
    from sakura_core.prompt import should_run_semantic_rag
    monkeypatch.setattr(config, "get_active_key", lambda: "offline")
    monkeypatch.setattr(memory, "get_history", lambda: [])
    history = Mock()
    monkeypatch.setattr(memory, "add_to_history", history)
    insert("Мой телескоп называется Сириус")
    insert("В SnowRunner я езжу на грузовике")
    insert("На YouTube смотрю видео про музыку")
    background = " Пассивный контекст: SnowRunner, видео на YouTube, играет музыка"

    async def prompt(query, **kwargs):
        return db.get_memory_context(query) if should_run_semantic_rag(query) else ""

    build = AsyncMock(side_effect=prompt)
    monkeypatch.setattr(llm, "_build_system", build)
    generate = AsyncMock(return_value="Здравствуй")
    monkeypatch.setattr(llm, "generate", generate)
    monkeypatch.setattr(llm, "_vision_followup", lambda *a: (None, ""))
    remember = AsyncMock()
    monkeypatch.setattr(memory_tasks, "extract_and_remember", remember)
    monkeypatch.setattr("modules.mood_broadcast.broadcast_mood_after_reply", AsyncMock())

    async def exercise():
        await llm.ask_gemini_voice(phrase, passive_context=background)
        await asyncio.sleep(0)

    asyncio.run(exercise())
    assert build.await_args.kwargs["query"] == phrase
    if phrase == "привет":
        assert not should_run_semantic_rag(phrase)
    else:
        system = generate.await_args.kwargs["system"]
        assert "Сириус" in system and "SnowRunner" not in system and "YouTube" not in system
    assert background in generate.await_args.args[0][-1].parts[0].text
    assert history.call_args_list[0].args == ("user", phrase)
    assert remember.await_args.args[0] == phrase

@pytest.mark.parametrize("code,other", [("X1", "X2"), ("М3", "М4"), ("RX-21", "TX-21"), ("БК-22", "БК-23")])
def test_local_match_distinguishes_short_identifiers(code, other):
    insert(f"Станция {code} находится в гараже")
    insert(f"Станция {other} находится в мастерской")
    assert [r["text"] for r in db.local_matches(code.lower())] == [f"Станция {code} находится в гараже"]

@pytest.mark.parametrize("a,b", [
    ("Датчик TX-34 на кухне", "Датчик TX-35 на кухне"),
    ("Начало занятия в 12:15", "Начало занятия в 12:45"),
    ("Люблю кофе с молоком", "Не люблю кофе с молоком"),
])
def test_identical_embeddings_do_not_erase_conflicting_facts(monkeypatch, a, b):
    monkeypatch.setattr(db, "_embed", lambda *_: vector(1))
    assert db.add_to_category("facts", a)
    assert db.add_to_category("facts", b)
    assert not db.add_to_category("facts", a)
    db.close()
    assert db.list_memories()[1] == 2


@pytest.mark.parametrize("vec", [None, vector(1), vector(0, 1)])
def test_specific_code_beats_conflicting_vector_after_restart(monkeypatch, vec):
    insert("В мастерской датчик TX-51", vector(1))
    insert("В студии датчик TX-15", vector(0, 1))
    db.close()
    monkeypatch.setattr(db, "_query_embedding", lambda *_: vec)
    reply = db.get_memory_context("Где датчик tx-51?")
    assert "мастерской" in reply and "студии" not in reply
    assert "студии" in db.get_memory_context("Где датчики TX-51 и TX-15?")


def test_persona_uses_recent_live_preferences_without_reversing_negation():
    from personality import get_adaptation_context
    insert("Мастер любит юмор", cat="preferences")
    insert("Мастер больше не любит подколы", cat="preferences")
    insert("Мастер любит сарказм", cat="preferences", expires_at="2000-01-01")
    insert("Вчера смотрел фильм Ночь в музее", cat="patterns")
    context = get_adaptation_context()
    assert "Не навязывай" in context and "Допускает" not in context
    assert "усталости" not in context
    insert("Люблю уместный юмор", cat="preferences")
    assert "Допускает" in get_adaptation_context()
