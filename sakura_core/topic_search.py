"""Локальная подсказка о теме беседы. Доступа к действиям и сессии нет."""
from __future__ import annotations

import asyncio
import logging
import math
import threading
from pathlib import Path

from sakura_core.dialog_context import content_words

log = logging.getLogger("sakura.topic_search")
MODEL_DIR = Path(__file__).resolve().parents[1] / "data" / "dialog-model"

# Косинус E5 не является вероятностью. Нужны и сходство, и отрыв от
# второй темы. Пороги относятся к конкретной модели и способу сборки текста.
MIN_SIMILARITY = 0.80
MIN_GAP = 0.015


def choose(scores: dict[str, float]) -> str | None:
    if len(scores) < 2 or not all(math.isfinite(x) for x in scores.values()):
        return None
    first, second = sorted(scores, key=scores.get, reverse=True)[:2]
    if scores[first] >= MIN_SIMILARITY and scores[first] - scores[second] >= MIN_GAP:
        return first
    return None


class TopicSearch:
    """Один экземпляр на роутер. Кодировщик загружается по первому запросу."""

    def __init__(self, directory: Path = MODEL_DIR):
        self.directory = directory
        self._model = None
        self._lock = threading.Lock()
        self._disabled = False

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

    def _score(self, text: str, docs: dict[str, str]) -> str | None:
        import numpy as np

        # Не копим очередь голосовых запросов при холодном старте.
        if not self._lock.acquire(blocking=False):
            return None
        try:
            if self._model is None:
                self._load()
            # Симметричное сравнение реплик E5, один батч без общего кэша текстов.
            texts = [text, *docs.values()]
            # Усредняем оценки по полной фразе и содержательным словам,
            # чтобы одинаковые вводные обороты не перевешивали предмет вопроса.
            rows = self._tokenizer.encode_batch(["query: " + s for s in
                                                 [*texts, *map(content_words, texts)]])
            mask = np.array([r.attention_mask for r in rows], dtype=np.int64)
            output = self._model.run(None, {
                "input_ids": np.array([r.ids for r in rows], dtype=np.int64),
                "attention_mask": mask,
                "token_type_ids": np.zeros_like(mask),
            })[0]
            pooled = (output * mask[:, :, None]).sum(axis=1) / mask.sum(axis=1, keepdims=True)
            vectors = pooled / np.maximum(np.linalg.norm(pooled, axis=1, keepdims=True), 1e-12)
            full, terms = np.split(vectors, 2)
            original = full[1:] @ full[0]
            scores = (original + terms[1:] @ terms[0]) / 2
            # Не приписываем указательное «он» теме по одному обрывку,
            # если полная фраза с этой темой связана слабо.
            if original[scores.argmax()] < 0.78:
                return None
            return choose(dict(zip(docs, scores)))
        finally:
            self._lock.release()

    async def suggest(self, text: str, topics: list[dict]) -> str | None:
        docs = {}
        for item in topics:
            if "waiting" in item:
                continue
            # Подмешиваем названия свойств, без самих значений. E5 может
            # связать перефразировку с объектом после выпадения хода из истории.
            descriptors = []
            for obj in item.get("objects", ()):
                descriptors.extend((obj["name"], obj.get("category_hint"),
                                    *obj.get("possible_traits", ()), *obj.get("reported", {})))
            purpose = item.get("purpose", {})
            parts = [item["topic"], purpose.get("goal"), *purpose.get("constraints", ()),
                     *descriptors, *item.get("earlier", []),
                     item.get("last"), item.get("reply")]
            docs[item["id"]] = " ".join(dict.fromkeys(filter(None, parts)))
        if self._disabled or len(docs) < 2 or not content_words(text):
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
