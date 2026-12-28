"""Поиск в явно разрешённых каталогах владельца и однократное получение документа."""
from __future__ import annotations

import base64
import hashlib
import os
import re
import secrets
import stat
import time
from collections import OrderedDict
from dataclasses import dataclass, replace
from pathlib import Path

from desktop.core import results as R
from desktop.core.control import document_semantic as semantic_search
from desktop.core.control import document_sources, files_safe
from desktop.core.control.document_labels import Labels
from desktop.core.control.document_query import ALLOWED, IMAGES, Query
from desktop.core.control.document_text import PRIVATE_NAME, PRIVATE_TEXT, describe

semantic_configured = semantic_search.semantic_configured
CHUNK_SIZE = 512 * 1024
MAX_SIZE = 8 * 1024**2
MAX_BYTES = 96 * 1024**2
MAX_ENTRIES = 4000
MAX_SECONDS = 12
TTL = 600
_UNSAFE = (stat.FILE_ATTRIBUTE_HIDDEN | stat.FILE_ATTRIBUTE_SYSTEM | stat.FILE_ATTRIBUTE_OFFLINE
           | stat.FILE_ATTRIBUTE_REPARSE_POINT)


def _visible(path):
    if (path.name.startswith((".", "~")) or not path.name.isprintable()
            or PRIVATE_NAME.search(path.name) or PRIVATE_TEXT.search(path.name)):
        return False
    info = path.lstat()
    return not (getattr(info, "st_file_attributes", 0) & _UNSAFE or stat.S_ISLNK(info.st_mode))


def allowed_roots():
    known = [Path(p) for p in files_safe.allowed_roots()
             if Path(p).name in ("Documents", "Desktop", "Downloads", "Pictures") and Path(p).is_absolute()]
    roots = set()
    for value in os.getenv("SAKURA_DOCUMENT_ROOTS", "").split(";"):
        root = Path(value.strip())
        if (not root.is_absolute() or ".." in root.parts or str(root).startswith("\\\\")
                or not any(base in root.parents or root == base for base in known)):
            continue
        try:
            files_safe.check_path(str(root), must_exist=False)
            folder = root
            while folder not in known and _visible(folder):
                folder = folder.parent
            if folder in known and _visible(folder) and root.is_dir():
                roots.add(root)
        except (OSError, files_safe.PathRefused):
            continue
    return tuple(sorted(p for p in roots if not any(other in p.parents for other in roots)))


def _identity(info):
    return info.st_dev, info.st_ino, info.st_mtime_ns, info.st_size


def _read(path, roots):
    if not any(root in path.parents for root in roots) or not _visible(path):
        raise ValueError
    for parent in path.parents:
        if not _visible(parent):
            raise ValueError
        if parent in roots:
            break
    files_safe.check_path(str(path))
    expected = path.lstat()
    if not (stat.S_ISREG(expected.st_mode) and expected.st_nlink == 1 and 0 < expected.st_size <= MAX_SIZE):
        raise ValueError
    with path.open("rb") as stream:
        actual = os.fstat(stream.fileno())
        if not os.path.samestat(expected, actual) or actual.st_nlink != 1:
            raise ValueError
        raw = stream.read(MAX_SIZE + 1)
        if len(raw) != expected.st_size or _identity(expected) != _identity(os.fstat(stream.fileno())):
            raise ValueError
    return raw, expected


@dataclass(frozen=True)
class Candidate:
    path: Path
    identity: tuple
    digest: str
    match: str
    score: int
    taken: int | None = None
    ocr: str = ""
    offset: int = 0
    strong: bool = False
    source: str = ""
    attachment: tuple[int, str, int, str] | None = None

    @property
    def name(self):
        return self.attachment[1] if self.attachment else self.path.name

    @property
    def size(self):
        return self.attachment[2] if self.attachment else self.identity[3]

    @property
    def date(self):
        return self.taken if self.taken is not None else self.identity[2] // 10**9


class _Cache:
    """Результаты разбора привязаны к хэшу содержимого и живут только в текущем сеансе."""
    def __init__(self):
        self.items = OrderedDict()
        self.cost = 0

    def get(self, raw, ext, digest):
        ocr = ext in IMAGES and os.getenv("SAKURA_DOCUMENT_OCR") == "1"
        key = (digest, ext, ocr)
        now = time.monotonic()
        if key in self.items:
            expires, value = self.items.pop(key)
            self.cost -= value.cost
            if expires <= now:
                value = None
        else:
            value = None
        if value is None:
            value = describe(raw, ext, ocr=ocr)
            expires = now + TTL
        if value.cost <= 2 * 1024**2 and not value.incomplete:
            self.items[key] = (expires, value)
            self.cost += value.cost
            while self.cost > 8 * 1024**2 or len(self.items) > 160:
                _, (_, old) = self.items.popitem(last=False)
                self.cost -= old.cost
        return value


def _candidates(roots, query, active, deadline, *, modified=None, source=""):
    entries = MAX_ENTRIES
    possible = []
    mail = source == "mail"
    setting = document_sources.SOURCES.get(source, "SAKURA_DOCUMENT_ROOTS")
    configured = [Path(p.strip()) for p in os.getenv(setting, "").split(";") if p.strip()]
    partial = any(not any(r == p or r in p.parents for r in roots) for p in configured)
    folders = [(root, 0) for root in roots]
    while folders:
        folder, depth = folders.pop()
        try:
            files_safe.check_path(str(folder), must_exist=False)
            if not _visible(folder):
                partial = True
                continue
            with os.scandir(folder) as listing:
                for entry in listing:
                    entries -= 1
                    if entries < 0 or time.monotonic() >= deadline or not active():
                        return possible, True
                    path = Path(entry.path)
                    try:
                        if entry.is_dir(follow_symlinks=False):
                            if depth >= files_safe.MAX_DEPTH:
                                partial = True
                            elif _visible(path):
                                folders.append((path, depth + 1))
                            else:
                                partial = True
                            continue
                        if entry.is_symlink():
                            partial = True
                            continue
                        if not mail and query.literal and path.name.lower() != query.literal:
                            continue
                        ext = path.suffix[1:].lower()
                        if mail:
                            if ext != "eml":
                                continue
                        elif ext not in ALLOWED or (query.formats and ext not in query.formats):
                            continue
                        if len(path.name) > 160 or not _visible(path):
                            partial = True
                            continue
                        info = path.lstat()
                        if modified and not modified(info):
                            continue
                        # Дату съёмки нельзя отсеивать по времени копирования файла.
                        if not mail and ext not in IMAGES and not query.accepts(ext, info.st_mtime):
                            continue
                        if info.st_size > MAX_SIZE:
                            partial = True
                            continue
                        possible.append((query.priority(path.stem), info.st_mtime_ns, path, ext, info.st_size))
                    except (OSError, ValueError, OverflowError):
                        partial = True
        except (OSError, files_safe.PathRefused):
            partial = True
    return possible, partial


def _search(roots, query, active, cache, *, ranking=None, modified=None, source=""):
    deadline = time.monotonic() + (semantic_search.MAX_SECONDS if ranking else MAX_SECONDS)
    remaining = MAX_BYTES
    possible, partial = _candidates(roots, query, active, deadline, modified=modified, source=source)
    labels = Labels(roots)
    best = []
    for _, _, path, ext, size in sorted(possible, reverse=True):
        if time.monotonic() >= deadline or not active():
            return best, True
        if ranking and ranking.text is None and ext not in IMAGES:
            partial = True
            continue
        if size > remaining:
            partial = True
            continue
        try:
            raw, info = _read(path, roots)
            remaining -= len(raw)
            if modified and not modified(info):
                continue
            digest = hashlib.sha256(raw).hexdigest()
            value = cache.get(raw, ext, digest)
            partial |= value.incomplete
            timestamp = info.st_mtime if value.taken is None else value.taken
            if not query.accepts(ext, timestamp):
                continue
            root = next(r for r in roots if r in path.parents)
            folder = " ".join(path.parent.relative_to(root).parts)
            label = labels.for_file(root, path)
            score, match, strong = query.rank(
                path.name, value.body, value.metadata, value.ocr, value.taken, folder, label)
            if ranking:
                if not score and not query.permits(path.name, value.body, value.metadata, value.ocr, folder, label):
                    continue
                if not active() or time.monotonic() >= deadline:
                    return best, True
                score, match, strong = ranking.rank(path, digest, raw, value, folder, label, score)
                partial |= ranking.incomplete
        except semantic_search.Unavailable:
            raise
        except Exception:  # Битый архив, недоступный документ или отказ при проверке пути.
            partial = True
            continue
        if score:
            best.append(Candidate(path, _identity(info), digest, match, score,
                                  value.taken, value.ocr[:10000], strong=strong, source=source))
            best.sort(key=lambda c: (c.date, c.score) if query.recent else (c.score, c.date), reverse=True)
            if len(best) > 3:
                partial = True
            del best[3:]
    return best, partial or not active() or time.monotonic() >= deadline


class Offers:
    def __init__(self):
        self.offers = {}
        self.cache = _Cache()
        self.models = semantic_search.Models()

    def search(self, arg, roots, active, *, after=None):
        try:
            query = Query(arg)
        except (ValueError, OverflowError):
            return R.failed("уточни тему, тип документа или дату изменения")
        # Отбор до ранжирования и повторно после чтения. Дата съёмки фото тут не участвует.
        upper = int(time.time())

        def modified(info):
            return after < info.st_mtime_ns // 10**9 <= upper

        best, partial = _search(roots, query, active, self.cache, modified=modified if after is not None else None)
        return self._publish(query, best, partial)

    def source(self, arg, roots, active):
        source, _, text = arg.partition(" ")
        if source not in document_sources.SOURCES or not text.isprintable() or not 1 <= len(text) <= 360:
            return R.failed("уточни источник и описание")
        selected = document_sources.select(source, roots)
        if not selected:
            return R.failed("нет разрешённых папок для источника")
        query = Query(text)
        if source == "mail":
            best, partial = document_sources.search(selected, query, active, self.cache)
        else:
            best, partial = _search(selected, query, active, self.cache, source=source)
        return self._publish(query, best, partial, manual=True)

    def semantic(self, arg, roots, active):
        try:
            query = Query(arg)
            if not (query.ordered or query.phrases or query.literal):
                raise ValueError
        except (ValueError, OverflowError):
            return R.failed("опиши, о чём документ или что на снимке", reason="invalid_query")
        if not active():
            return R.failed("поиск остановлен", reason="busy")
        try:
            ranking = self.models.prepare(query)
            best, partial = _search(roots, query, active, self.cache, ranking=ranking)
        except semantic_search.Unavailable:
            return R.failed("локальная модель поиска недоступна", reason="model_unavailable")
        if not active():
            return R.failed("поиск остановлен", reason="busy")
        result = self._publish(query, best, partial, manual=True)
        result.update(visual=ranking.visual is not None, text=ranking.text is not None)
        if not best:
            result["reason"] = "no_results"
        return result

    def _publish(self, query, best, partial, *, manual=False):
        files = []
        now = time.monotonic()
        self.offers = {k: v for k, v in self.offers.items() if v[0] > now}
        for item in best:
            if len(self.offers) >= 30:
                self.offers.pop(next(iter(self.offers)))
            token = secrets.token_hex(16)
            self.offers[token] = (now + TTL, item)
            record = dict(token=token, name=item.name, size=item.size,
                          mtime=item.identity[2] // 10**9, match=item.match)
            if item.taken is not None:
                record["taken"] = item.taken
            if item.ocr:
                record["ocr"] = True
            if not manual and query.literal and item.path.name.lower() == query.literal:
                record["exact"] = True
            elif not manual and item.strong:
                record["strong"] = True
            files.append(record)
        if not files:
            detail = "в проверенных документах совпадений нет" if partial else "подходящих документов нет"
            return R.failed(detail, files=[], partial=partial)
        return R.done(f"нашла документов: {len(files)}", files=files, partial=partial)

    def fetch(self, arg, roots):
        return self._send(arg, roots, parts=False)

    def fetch_part(self, arg, roots):
        return self._send(arg, roots, parts=True)

    def _send(self, arg, roots, parts):
        preview = arg.endswith(":ocr")
        token, sep, pos = arg.removesuffix(":ocr").partition(":")
        if (not re.fullmatch(r"[a-f0-9]{32}", token) or bool(sep) != parts
                or (parts and not re.fullmatch(r"0|[1-9]\d{0,6}", pos))):
            return R.failed("неверный запрос документа")
        offset = int(pos or 0)
        offer = self.offers.pop(token, None)
        if not offer or offer[0] <= time.monotonic():
            return R.failed("выбор устарел, повтори поиск")
        expires, item = offer
        if (offset != item.offset or (not parts and item.size > CHUNK_SIZE)
                or (preview and (offset or not item.ocr or os.getenv("SAKURA_DOCUMENT_OCR") != "1"))):
            return R.failed("выбор недействителен, повтори поиск")
        try:
            if item.source:
                roots = document_sources.select(item.source, roots)
            raw, info = _read(item.path, roots)
            raw = document_sources.load(item, raw)
        except (OSError, ValueError):
            return R.failed("документ недоступен, повтори поиск")
        if _identity(info) != item.identity or hashlib.sha256(raw).hexdigest() != item.digest:
            return R.failed("документ изменился, повтори поиск")
        if preview:
            return R.done("текст снимка подготовлен", document={
                "name": item.path.name, "size": len(raw), "preview_text": item.ocr,
                "preview_sha256": hashlib.sha256(item.ocr.encode("utf-8")).hexdigest(),
            })
        end = offset + CHUNK_SIZE
        result = {
            "name": item.name, "size": len(raw), "sha256": item.digest,
            "data": base64.b64encode(raw[offset:end]).decode("ascii"),
        }
        if parts:
            result["offset"] = offset
            if end < len(raw):
                self.offers[token] = (expires, replace(item, offset=end, ocr=""))
        return R.done("документ подготовлен", document=result)
