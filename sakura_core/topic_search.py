"""Локальная подсказка о теме беседы. Доступа к действиям и сессии нет."""
from __future__ import annotations

import asyncio
import hashlib
import logging
import math
import threading
from pathlib import Path

from sakura_core.dialog_context import content_words, vague_reference
from sakura_core.nlu import words

log = logging.getLogger("sakura.topic_search")
MODEL_DIR = Path(__file__).resolve().parents[1] / "data" / "dialog-model"

# Косинус E5 не является вероятностью. Нужны и сходство, и отрыв от
# второй темы. Пороги относятся к конкретной модели и способу сборки текста.
MIN_SIMILARITY = 0.80
MIN_GAP = 0.01


def choose(scores: dict[str, float]) -> str | None:
    if len(scores) < 2 or not all(math.isfinite(x) for x in scores.values()):
        return None
    first, second = sorted(scores, key=scores.get, reverse=True)[:2]
    if scores[first] >= MIN_SIMILARITY and scores[first] > scores[second] + MIN_GAP:
        return first
    return None


def _document(item: dict) -> str:
    """Сначала предмет и последний обмен, затем сведения из прежних ходов."""
    purpose = item.get("purpose", {})
    parts = [item["topic"], item.get("last"), item.get("reply"), purpose.get("goal"),
             *purpose.get("constraints", ())]
    for obj in item.get("objects", ()):
        # Значения свойств не участвуют в поиске.
        parts.extend((obj["name"], obj.get("category_hint"),
                      *obj.get("possible_traits", ()), *obj.get("reported", {})))
    parts.extend(reversed(item.get("earlier", ())))
    # Цель и названия объектов часто извлечены из самой реплики.
    result = []
    seen = " "
    for part in filter(None, parts):
        key = " ".join(words(part))
        if key and f" {key} " not in seen:
            result.append(part)
            seen += key + " "
    return " ".join(result)


def _rank(query, documents: dict) -> str | None:
    """Проверяем выбор по исходным репликам и с добавлением ключевых слов."""
    import numpy as np

    # Оба варианта запроса сравниваются с обоими вариантами каждой темы.
    # Значения — средние косинусы, без повторной нормализации.
    vectors = np.stack(list(documents.values()))
    pairs = vectors @ query.T
    scores = pairs.mean(axis=2)
    combined = dict(zip(documents, scores.mean(axis=1)))
    winner = choose(combined)
    # При пограничной средней оценке полные фразы могут сохранить
    # смысл, потерянный при удалении служебных слов. Нужны три строго
    # согласованных сравнения и отрыв именно по полным фразам.
    complete = dict(zip(documents, pairs[:, 0, 0]))
    strong = choose(complete)
    if winner is None:
        if strong is None or combined[strong] < MIN_SIMILARITY - MIN_GAP:
            return None
        rival = max(v for k, v in combined.items() if k != strong)
        if combined[strong] <= rival + MIN_GAP / 2:
            return None
        index = list(documents).index(strong)
        rivals = np.delete(pairs, index, axis=0)
        if np.count_nonzero(pairs[index] > rivals.max(axis=0)) < 3:
            return None
        winner = strong

    # Оба варианта запроса должны сохранять преимущество выбранной
    # темы в среднем по исходному тексту. При малом отрыве проверяем
    # поддержку полным вопросом или его ключевыми словами отдельно.
    original = dict(zip(documents, scores[:, 0]))
    lead = original[winner] - max(v for k, v in original.items() if k != winner)
    if lead <= 0 or complete[winner] < 0.78:
        return None
    if lead <= MIN_GAP:
        terms = dict(zip(documents, pairs[:, 0, 1]))
        term_lead = terms[winner] - max(v for k, v in terms.items() if k != winner)
        full_lead = complete[winner] - max(v for k, v in complete.items() if k != winner)
        if term_lead <= MIN_GAP and not (
            lead > MIN_GAP / 2 and min(term_lead, full_lead) > 0
        ):
            return None
    return winner


class TopicSearch:
    """Один экземпляр на роутер. Кодировщик загружается по первому запросу."""

    def __init__(self, directory: Path = MODEL_DIR):
        self.directory = directory
        self._model = None
        self._lock = threading.Lock()
        self._disabled = False
        self._previous = {}

    @classmethod
    def installed(cls) -> TopicSearch | None:
        if all((MODEL_DIR / name).is_file() for name in ("model_quantized.onnx", "tokenizer.json")):
            return cls()
        return None

    def _load(self):
        import onnxruntime as ort
        import tokenizers

        tokenizer = tokenizers.Tokenizer.from_file(str(self.directory / "tokenizer.json"))
        tokenizer.enable_truncation(max_length=128)
        tokenizer.enable_padding(pad_id=tokenizer.token_to_id("<pad>"), pad_token="<pad>")
        options = ort.SessionOptions()
        options.intra_op_num_threads = 3
        self._tokenizer = tokenizer
        self._model = ort.InferenceSession(str(self.directory / "model_quantized.onnx"),
                                           sess_options=options, providers=["CPUExecutionProvider"])

    def _prepare(self):
        with self._lock:
            if self._model is None and not self._disabled:
                self._load()

    async def warmup(self):
        """Load optional weights off the event loop, without a user query."""
        try:
            await asyncio.to_thread(self._prepare)
        except Exception as exc:
            self._disabled = True
            log.warning("Локальная модель тем недоступна (%s)", type(exc).__name__)

    def _encode(self, text: str):
        import numpy as np

        # Независимые пары для int8. Шкала квантования темы не зависит от
        # соседних тем, длины нового вопроса и попаданий в кэш.
        rows = self._tokenizer.encode_batch(["query: " + text, "query: " + (content_words(text) or text)])
        mask = np.array([r.attention_mask for r in rows], dtype=np.int64)
        output = self._model.run(None, {
            "input_ids": np.array([r.ids for r in rows], dtype=np.int64),
            "attention_mask": mask,
            "token_type_ids": np.zeros_like(mask),
        })[0]
        pooled = (output * mask[:, :, None]).sum(axis=1) / mask.sum(axis=1, keepdims=True)
        return pooled / np.maximum(np.linalg.norm(pooled, axis=1, keepdims=True), 1e-12)

    def _score(self, text: str, docs: dict[str, str]) -> str | None:
        # Не копим очередь голосовых запросов при холодном старте.
        if not self._lock.acquire(blocking=False):
            return None
        try:
            if self._model is None:
                self._load()
            # Только отпечатки и векторы последнего набора тем. Никогда не
            # извлекаем кандидатов из кэша, список всегда приходит из сессии.
            current = {}
            vectors = {}
            for key, doc in docs.items():
                digest = hashlib.sha256(doc.encode("utf-8")).digest()
                vector = self._previous.get(digest)
                if vector is None:
                    vector = self._encode(doc)
                current[digest] = vectors[key] = vector
            self._previous = current
            return _rank(self._encode(text), vectors)
        finally:
            self._lock.release()

    async def suggest(self, text: str, topics: list[dict]) -> str | None:
        if self._disabled or len(topics) < 2 or not content_words(text) or vague_reference(text):
            return None
        docs = {item["id"]: _document(item) for item in topics if "waiting" not in item}
        if len(docs) < 2:
            return None
        try:
            return await asyncio.wait_for(asyncio.to_thread(self._score, text[:400], docs),
                                          timeout=2.0 if self._model is None else 0.35)
        except asyncio.TimeoutError:
            return None
        except Exception as exc:
            self._disabled = True
            log.warning("Локальная модель тем недоступна (%s)", type(exc).__name__)
            return None
