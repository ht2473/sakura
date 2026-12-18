"""Cross-check a dialogue match using word relations learned from Taiga."""
from __future__ import annotations

from sakura_core.dialog_context import content_words


class ConceptIndex:
    """Quantized lemma vectors, loaded off the request path during warmup."""

    def __init__(self, path):
        import numpy as np

        with np.load(path, allow_pickle=False) as data:
            self.keys = data["keys"]
            self.ids = data["ids"]
            self.tags = data["tags"]
            self.vectors = data["vectors"]
        if (self.keys.ndim != 1 or not self.keys.size or self.keys.dtype.kind != "S"
                or self.ids.shape != self.keys.shape or self.ids.dtype.kind not in "iu"
                or self.vectors.shape != (len(self.tags), 300) or self.vectors.dtype != np.int8
                or self.tags.ndim != 1 or self.ids.min() < 0 or self.ids.max() >= len(self.tags)):
            raise ValueError("Invalid concept index")

    def encode(self, text):
        import numpy as np

        words = content_words(text).replace("ё", "е").split()[:48]
        if not words:
            return None
        keys = np.asarray([word.encode() for word in words])
        if keys.itemsize > self.keys.itemsize:
            keys = keys[np.char.str_len(keys) <= self.keys.itemsize]
        pos = self.keys.searchsorted(keys).clip(max=len(self.keys) - 1)
        ids = self.ids[pos[self.keys[pos] == keys]]
        # Drop high-frequency words. Retain more nouns than modifiers.
        tags = self.tags[ids]
        ids = ids[(tags >= 2) | ((tags == 1) & (ids > 320))]
        if not ids.size:
            return None
        ids = np.asarray(list(dict.fromkeys(ids)))
        vectors = self.vectors[ids].astype("float32")
        vectors /= np.maximum(np.linalg.norm(vectors, axis=1, keepdims=True), 1e-8)
        return ids, vectors, self.tags[ids] == 2

    def document(self, title, text):
        record = self.encode(text)
        if record is None:
            return None
        ids, vectors, modifiers = record
        if title == text:
            return vectors, modifiers, len(ids)
        heading = self.encode(title)
        # _document starts with the title. Repetitions never add votes.
        length = len(heading[0]) if heading is not None else 0
        return vectors, modifiers, length

    def resolve(self, text, topics, relevance, winner):
        if winner is not None and relevance[winner] >= .82:
            return winner
        query = self.encode(text)
        if query is None or any(value is None for value in topics.values()):
            return winner
        _, vectors, modifiers = query
        evidence = {}
        for key, (terms, other, length) in topics.items():
            pairs = vectors @ terms.T
            # At least one endpoint must be a noun. Similar generic verbs
            # are a poor indicator that the subject is still the same.
            pairs[modifiers[:, None] & other[None, :]] = 0
            pairs.clip(min=0, out=pairs)
            peak = float(pairs.max())
            coverage = float(pairs.max(axis=1).mean())
            title = float(pairs[:, :length].max(initial=0))
            second = 0.
            if pairs.size > 1:
                flat = pairs.ravel()
                flat.partition(-2)
                second = float(flat[-2])
            evidence[key] = ((peak + coverage + title) / 3, peak, coverage, title, second)
        return select(evidence, relevance, winner)


def select(evidence, relevance, winner):
    """Distinguish corroborating links from a single accidental match."""
    if len(evidence) < 2 or evidence.keys() != relevance.keys():
        return winner
    first, runner = sorted(evidence, key=lambda k: evidence[k][0], reverse=True)[:2]
    score, peak, coverage, title, second = evidence[first]
    rival = evidence[runner][0]
    if (first == winner or peak < .28 or coverage < .20
            or score <= rival + .08 or relevance[first] < .75):
        return winner
    if winner is not None:
        if (relevance[winner] < .82 and title >= .35 and second >= .20
                and relevance[first] >= .77):
            return first
        return winner
    if title >= .20 and second >= .23:
        return first
    if rival < .20 and relevance[first] >= .79 and relevance[first] >= max(relevance.values()) - .005:
        return first
    return None
