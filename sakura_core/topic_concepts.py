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
        # A semantic role, not a list of supported actions or user topics.
        # Use the same lemma space for the predicate and its implicit patient.
        seeds = self.encode("животное питомец младенец малыш детеныш ребенок пациент ученик")
        self._recipient = None
        if seeds is not None and len(seeds[0]) >= 4:
            axis = seeds[1].mean(axis=0)
            self._recipient = axis / max(np.linalg.norm(axis), 1e-8)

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

    def compare(self, text, topics):
        """One pass over the current candidates, also usable without E5."""
        query = self.encode(text)
        if query is None or len(topics) < 2 or any(value is None for value in topics.values()):
            return {}, {}, set()
        _, vectors, modifiers = query
        evidence = {}
        recipients = {}
        roles = vectors @ self._recipient if self._recipient is not None else None
        implicit = roles is not None and modifiers.all() and float(roles.max()) >= .30
        explicit = roles is not None and float(roles[~modifiers].max(initial=0)) >= .30
        incompatible = set()
        for key, (terms, other, length) in topics.items():
            pairs = vectors @ terms.T
            # At least one endpoint must be a noun. Similar generic verbs
            # are a poor indicator that the subject is still the same.
            pairs[modifiers[:, None] & other[None, :]] = 0
            pairs.clip(min=0, out=pairs)
            peak = float(pairs.max())
            coverage = float(pairs.max(axis=1).mean())
            title = float(pairs[:, :length].max(initial=0))
            # A named participant cannot be inferred solely from another
            # object's similar property. Only veto weak, unsupported links.
            if explicit and peak < .35 and float((terms[~other] @ self._recipient).max(initial=0)) < .25:
                incompatible.add(key)
            if implicit:
                # Only a noun in the user's title can supply a missing participant.
                nouns = terms[:length][~other[:length]]
                recipients[key] = float((nouns @ self._recipient).max(initial=0))
            second = 0.
            if pairs.size > 1:
                flat = pairs.ravel()
                flat.partition(-2)
                second = float(flat[-2])
            evidence[key] = ((peak + coverage + title) / 3, peak, coverage, title, second)
        return evidence, recipients, incompatible

    def resolve(self, text, topics, relevance, winner):
        evidence, recipients, incompatible = self.compare(text, topics)
        return select(evidence, relevance, winner, recipients=recipients, incompatible=incompatible)


def direct_match(evidence, recipients):
    """Reserve the shortcut for distinctive, well-covered title links."""
    if len(evidence) < 2:
        return None
    first, runner = sorted(evidence, key=lambda k: evidence[k][0], reverse=True)[:2]
    score, peak, coverage, title, second = evidence[first]
    if recipients and (recipients[first] < .50 or any(
            value >= .45 for key, value in recipients.items() if key != first)):
        return None
    if (score >= .40 and score > evidence[runner][0] + .20 and title >= .35
            and coverage >= .30 and peak >= .42
            and (second >= .20 or title >= .40 and coverage >= .40)):
        return first
    return None


def select(evidence, relevance, winner, *, recipients=None, borderline=None, incompatible=()):
    candidate = _select(evidence, relevance, winner, recipients=recipients, borderline=borderline)
    if candidate in incompatible and relevance[candidate] < .82:
        return None
    return candidate


def _select(evidence, relevance, winner, *, recipients, borderline):
    """Distinguish corroborating links from a single accidental match."""
    if (len(evidence) < 2 or evidence.keys() != relevance.keys()
            or winner is not None and relevance[winner] >= .82):
        return winner
    if winner is None and recipients:
        # Instrument/material and recipient can both co-occur with the verb.
        # Abstain if multiple plausible recipients compete or E5 disagrees.
        best, other = sorted(recipients, key=recipients.get, reverse=True)[:2]
        if (recipients[best] >= .50 and recipients[other] < .45
                and recipients[best] > recipients[other] + .15
                and evidence[best][3] >= .20 and relevance[best] >= .78
                and relevance[best] >= max(relevance.values()) - .03):
            return best
        return None
    if winner is None and borderline is not None:
        # The full sentence and the keywords can disagree on a rare term.
        # Require the best title link as independent corroboration.
        title = evidence[borderline][3]
        if title >= .15 and title > max(v[3] for k, v in evidence.items() if k != borderline):
            return borderline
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
