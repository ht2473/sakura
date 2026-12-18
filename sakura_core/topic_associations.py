"""Optional, local noun similarities for resolving dialogue topics."""
from __future__ import annotations

from sakura_core.dialog_context import content_words


class NounIndex:
    """Compressed Navec vectors. The index contains no conversation data."""

    def __init__(self, path):
        import numpy as np

        with np.load(path, allow_pickle=False) as data:
            self.keys = data["keys"]
            self.ids = data["ids"]
            self.codes = data["codes"]
            self.vectors = data["vectors"]
        if (self.keys.ndim != 1 or not self.keys.size or self.keys.dtype.kind != "S"
                or self.ids.shape != (len(self.keys), 2)
                or self.vectors.ndim != 2 or self.vectors.shape[1] != 100
                or self.codes.shape != (100, 256, 3)):
            raise ValueError("Invalid noun index")
        self.columns = np.arange(100)

    def nouns(self, text):
        import numpy as np

        tokens = list(dict.fromkeys(content_words(text).replace("ё", "е").split()))[:32]
        if not tokens:
            return None
        keys = np.asarray([word.encode() for word in tokens])
        pos = self.keys.searchsorted(keys).clip(max=len(self.keys) - 1)
        ids = np.unique(self.ids[pos[self.keys[pos] == keys]])
        if not ids.size:
            return None
        vectors = self.codes[self.columns, self.vectors[ids]].reshape(len(ids), -1)
        return vectors / np.maximum(np.linalg.norm(vectors, axis=1, keepdims=True), 1e-8)

    def scores(self, text, topics, *, require_support=True):
        query = self.nouns(text)
        if query is None:
            return {}
        result = {}
        isolated = set()
        for key, title in topics.items():
            terms = self.nouns(title)
            if terms is not None:
                pairs = query @ terms.T
                result[key] = max(0., float(pairs.max()))
                if pairs.size == 1:
                    isolated.add(key)
        # One isolated word pair can be related without sharing a topic.
        # It can count as a competitor, but cannot justify a new link.
        if require_support and result and max(result, key=result.get) in isolated:
            return {}
        return result


def refine(winner, relevance, titles, context):
    """Require evidence for competitors too. Missing vectors are not negative votes."""
    if len(relevance) < 2 or not titles:
        return winner
    all_scores = None
    if titles.keys() != relevance.keys():
        # A title can be a verb phrase. Use its conversation to check
        # competition, but do not promote a title we could not score.
        all_scores = context()
        if all_scores.keys() != relevance.keys():
            return winner
        original = titles
        titles = {**all_scores, **titles}
        if max(titles, key=titles.get) not in original or max(original.values()) < .30:
            return winner
    if not all(0 <= score <= 1.00001 for score in titles.values()):
        return winner
    first, second = sorted(titles, key=titles.get, reverse=True)[:2]
    strength = titles[first]
    if first == winner or strength < .20 or strength <= titles[second] + .10:
        return winner

    # A title can break a near tie, but must not revive a distant topic.
    if winner is None and relevance[first] >= .79 and relevance[first] >= max(relevance.values()) - .01:
        return first

    # For disagreement, check whether any competing topic also has a
    # plausible link in its replies or history, not just its short title.
    if strength >= .30 and relevance[first] >= .75 and max(relevance.values()) < .85:
        if all_scores is None:
            all_scores = context()
        if (all_scores.keys() == relevance.keys() and all_scores[first] >= .30
                and all(v < .20 for k, v in all_scores.items() if k != first)):
            return first
    return winner
