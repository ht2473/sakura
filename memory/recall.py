"""Read-only search over the bounded fact store (normally 7 × 50 rows).

The blob is authoritative. Old databases can also contain index-only vectors.
Both formats are scored in the same space, including when sqlite-vec is absent.
"""
from __future__ import annotations

import math
import re
import sqlite3
import time
from collections import Counter, defaultdict

import numpy as np

# Retrieval is intentionally less strict than duplicate detection.
MIN_RECALL = 0.50
_STOP = set("как что когда где про мой мои моя мое меня мне помнишь вспомни напомни "
            "расскажи какой какая какие какое это этот есть зовут для или пользователь мастер".split())


def key(text: str) -> str:
    return " ".join(text.casefold().split()).rstrip(".!")


def terms(text: str) -> set[str]:
    # Keep short model numbers and compound IDs intact. A match for
    # RX-21 should not retrieve an unrelated device just because it has 21.
    words = re.findall(r"[a-zа-я]+-\d+[a-zа-я0-9]*(?!\w)|\w+", text.casefold().replace("ё", "е"))
    return {re.sub(r"(?<=[а-я]{4})(?:ами|ом|ах|ам|ов|ей|[аяуеыио])$", "", w)
            for w in words if (len(w) >= 3 or w[0].isdigit() or w[-1].isdigit()) and w not in _STOP}


_CODE = re.compile(r"(?<!\w)[a-zа-яё]+-?\d+[a-zа-яё0-9]*(?!\w)", re.I)
_DETAIL = re.compile(r"\b(?:не|нет|без|никогда|кроме)\b|\d+(?:[.,:]\d+)*", re.I)


def identifiers(text):
    return frozenset(_CODE.findall(text.casefold()))


def compatible(left, right):
    """Cosine alone cannot establish equal quantities, model numbers or polarity."""
    return (identifiers(left) == identifiers(right) and
            _DETAIL.findall(left.casefold()) == _DETAIL.findall(right.casefold()))


def unit(vec, dims):
    if vec is None or len(vec) != dims:
        return None
    data = np.asarray(vec, dtype=np.float64)
    norm = np.linalg.norm(data)
    if not norm or not math.isfinite(norm):
        return None
    return data / norm


class Snapshot:
    def __init__(self, conn, dims, version):
        self.version = version
        self.dims = dims
        rows = conn.execute("""
            SELECT id, category, text, hits, last_access, created_at, pinned, layer,
                   vec_rowid, embedding_blob, unixepoch(expires_at) AS until
            FROM master_memory
            WHERE expires_at IS NULL OR julianday(expires_at) > julianday('now')
            ORDER BY id DESC
        """).fetchall()
        self.rows = []
        self.matrix = np.zeros((len(rows), dims), dtype=np.float32)
        self.expires = math.inf
        self.postings = None
        self.codes = []
        legacy = True
        for i, row in enumerate(rows):
            item = dict(row)
            blob = item.pop("embedding_blob")
            ref = item.pop("vec_rowid")
            until = item.pop("until")
            if until is not None:
                self.expires = min(self.expires, until)
            self.rows.append(item)
            self.codes.append(identifiers(item["text"]))
            if not blob and ref and legacy:
                try:
                    hit = conn.execute("SELECT embedding FROM vec_master WHERE rowid=?", (ref,)).fetchone()
                    blob = hit[0] if hit else None
                except sqlite3.OperationalError:
                    legacy = False
            if isinstance(blob, bytes) and len(blob) == 4 * dims:
                self.matrix[i] = np.frombuffer(blob, dtype=np.float32)
        with np.errstate(over="ignore", invalid="ignore"):
            norms = np.linalg.norm(self.matrix, axis=1)
        self.indexed = np.isfinite(norms) & (norms > 0)
        self.matrix[~self.indexed] = 0
        self.matrix /= np.where(self.indexed, norms, 1)[:, None]

    def current(self, version):
        return version == self.version and time.time() < self.expires

    def _lexical(self, query):
        if self.postings is None:
            self.postings = defaultdict(list)
            for i, row in enumerate(self.rows):
                for term in terms(row["text"]):
                    self.postings[term].append(i)
        scores = Counter()
        for term in terms(query):
            ids = self.postings.get(term, ())
            for i in ids:
                scores[i] += 1 / math.sqrt(len(ids))
        return scores

    def search(self, vec, limit, *, category=None, minimum=MIN_RECALL, query="", vectors=False):
        if limit <= 0 or not self.rows:
            return []
        q = unit(vec, self.dims)
        scores = {}
        if q is not None:
            # One scan avoids truncating to global top-k before category/TTL filtering.
            sims = np.einsum("ij,j->i", self.matrix, q)
            for i in np.flatnonzero(self.indexed & (sims >= minimum)):
                if category is None or self.rows[i]["category"] == category:
                    scores[i] = min(1.0, float(sims[i]))
        ranking = scores
        if query and (q is None or not self.indexed.all()):
            lexical = self._lexical(query)
            ranking = scores.copy()
            for i, value in lexical.items():
                if (q is None or not self.indexed[i]) and (
                        category is None or self.rows[i]["category"] == category):
                    ranking[i] = value
        if query and (wanted := identifiers(query)):
            # Keep general context but reject explicit conflicting identifiers,
            # even if the encoder gave nearly identical vectors.
            ranking = {i: value for i, value in ranking.items()
                       if not self.codes[i] or not self.codes[i].isdisjoint(wanted)}
            for i, codes in enumerate(self.codes):
                if not codes.isdisjoint(wanted) and (i in ranking or category is None):
                    ranking[i] = ranking.get(i, 0) + 2
        result = []
        for i in sorted(ranking, key=ranking.get, reverse=True)[:limit]:
            item = dict(self.rows[i], cosine=scores.get(i))
            if vectors:
                item["vector"] = self.matrix[i]
            result.append(item)
        return result
