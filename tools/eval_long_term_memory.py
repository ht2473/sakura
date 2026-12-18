"""Offline SQLite recall probe. All texts, embeddings and timings are local fixtures.

uv run --python 3.12 --with-requirements requirements.txt python tools/eval_long_term_memory.py
"""
from __future__ import annotations

import os
import random
import statistics
import sys
import tempfile
import time
from contextlib import chdir
from pathlib import Path
from unittest.mock import patch

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))

CASES = (
    ("Домашнего кота зовут Барсик.", "Какая кличка у моего питомца?"),
    ("Мой телескоп называется Сириус.", "Как называется мой прибор для наблюдения за звёздами?"),
    ("По пятницам работаю из дома.", "В какой день недели я на удалёнке?"),
    ("Уведомления о встречах получаю на часы.", "Куда приходят напоминания о совещаниях?"),
    ("В SnowRunner чаще всего езжу на грузовике Azov.", "На чём я езжу в игре?"),
    ("Смотрю ролики на YouTube про японскую кухню.", "Про какую еду я смотрел видео?"),
    ("Мой родной город Омск.", "Откуда я родом?"),
    ("Я пишу код на языке Python.", "На чём я программирую?"),
)


def local_vectors(dims):
    import numpy as np
    from sakura_core.topic_search import TopicSearch

    model = TopicSearch.installed()
    if model is None:
        print("E5 отсутствует, семантическая проверка пропущена.")
        return {}
    model._load()
    inputs = [s for pair in CASES for s in pair]
    encoded = model._tokenizer.encode_batch(["query: " + s for s in inputs])
    mask = np.array([e.attention_mask for e in encoded], dtype=np.int64)
    outputs = model._model.run(None, {
        "input_ids": np.array([e.ids for e in encoded], dtype=np.int64),
        "attention_mask": mask, "token_type_ids": np.zeros_like(mask),
    })[0]
    pooled = (outputs * mask[:, :, None]).sum(axis=1) / mask.sum(axis=1, keepdims=True)
    # Padding preserves cosine. This database contains only E5, never Gemini.
    padded = np.pad(pooled, ((0, 0), (0, dims - pooled.shape[1])))
    return dict(zip(inputs, padded.tolist()))


def semantic(db):
    vectors = local_vectors(db.EMBED_DIMS)
    if not vectors:
        return
    with patch.object(db, "_embed_remote", lambda text, task: vectors[text]):
        for fact, _ in CASES:
            assert db.add_to_category("facts", fact, semantic_merge=False)
        db.close()
        db._embed_cache.clear()
        hits = 0
        for expected, query in CASES:
            first = db.get_memory_context(query).split("•", 2)[1].strip()
            hits += first == expected
            print("✓" if first == expected else "×", query, "→", first)
        print(f"E5, первое место после повторного открытия базы: {hits}/{len(CASES)}")


def measure(name, fn):
    results = []
    for _ in range(151):
        start = time.perf_counter()
        fn()
        results.append(1000 * (time.perf_counter() - start))
    first = results.pop(0)
    print(f"{name}: первый вызов {first:.3f}, медиана {statistics.median(results):.3f}, "
          f"p95 {sorted(results)[142]:.3f} мс")


def benchmark(db):
    rng = random.Random(12)
    conn = db._conn()
    for i in range(350):
        vec = db._normalize([rng.random()+.2] + [rng.random()*.04 for _ in range(db.EMBED_DIMS-1)])
        blob = db._vec_to_bytes(vec)
        row = conn.execute("INSERT INTO master_memory(category,text,embedding_blob) VALUES (?,?,?)",
                           (list(db.CATEGORY_LABELS)[i % 7], f"Мой проект номер {i} находится в разработке", blob))
        db._index_blob(conn, row.lastrowid, blob)
    conn.commit()
    db._embed_cache.clear()
    query = "Что ты помнишь про проект номер 5?"
    with patch.object(db, "_embed_remote", lambda *a: [1.] + [0.] * (db.EMBED_DIMS - 1)):
        measure("Без вопроса", db.get_memory_context)
        measure("Поиск по вектору", lambda: db.get_memory_context(query))
        measure("Поиск похожих фактов", lambda: db.find_similar_candidates("facts", query))
    db._embed_cache.clear()
    with patch.object(db, "_embed_remote", lambda *a: None):
        measure("Поиск по словам", lambda: db.get_memory_context(query))

    def slow(*args):
        time.sleep(1)
        return None

    with patch.object(db, "_embed_remote", slow):
        for phrase in ("Состояние проекта номер 1", "Вспомни проект номер 2"):
            start = time.perf_counter()
            assert db.get_memory_context(phrase)
            print(f"При задержке API в 1 с ответ памяти за {(time.perf_counter()-start)*1000:.1f} мс")
        db._query_workers.shutdown()


if __name__ == "__main__":
    os.environ["PYTHON_DOTENV_DISABLED"] = "1"
    with tempfile.TemporaryDirectory(prefix="sakura-memory-") as directory, chdir(directory):
        os.environ["MEMORY_DB_PATH"] = str(Path(directory) / "semantic.db")
        from memory import db

        try:
            with patch.object(db, "write_gate_open", return_value=True):
                semantic(db)
            db.close()
            db.DB_PATH = str(Path(directory) / "speed.db")
            benchmark(db)
        finally:
            db.close()
