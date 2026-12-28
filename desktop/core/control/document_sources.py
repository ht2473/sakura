"""Поиск в локально синхронизированных папках и вложениях сохранённых писем."""
from __future__ import annotations

import hashlib
import os
import re
import time
from email import policy
from email.parser import BytesParser
from pathlib import Path

from desktop.core.control import files_safe
from desktop.core.control.document_query import ALLOWED, IMAGES
from desktop.core.control.document_text import PRIVATE_NAME, PRIVATE_TEXT

SOURCES = {"mail": "SAKURA_MAIL_ROOTS", "sync": "SAKURA_SYNC_ROOTS"}


def _permitted(path, roots):
    from desktop.core.control.documents import _visible
    if not path.is_absolute() or ".." in path.parts or not any(p == path or p in path.parents for p in roots):
        return False
    try:
        files_safe.check_path(str(path), must_exist=False)
        parent = path
        while parent not in roots and _visible(parent):
            parent = parent.parent
        return parent in roots and _visible(parent) and path.is_dir()
    except (ValueError, OSError):
        return False


def _configured(source):
    return [Path(name.strip()) for name in os.getenv(SOURCES[source], "").split(";") if name.strip()]


def diagnostics(roots):
    """Проверяем право на просмотр каталога без перечисления файлов."""
    flags = {}
    for source in SOURCES:
        paths = _configured(source)
        if not paths:
            continue
        flags[source] = True
        for path in paths:
            if not _permitted(path, roots):
                flags[source] = False
                break
            try:
                with os.scandir(path):
                    pass
            except OSError:
                flags[source] = False
                break
    return flags


def select(source, roots):
    ready = set()
    for path in _configured(source):
        if _permitted(path, roots):
            ready.add(path)
    return tuple(sorted(p for p in ready if not any(other in p.parents for other in ready)))


def parts(raw):
    # Только непосредственные вложения multipart/mixed. Тело, адреса и тема не индексируются.
    if len(raw) > 4 * 1024**2 or raw.lower().count(b"content-type:") > 48:
        raise ValueError
    letter = BytesParser(policy=policy.default).parsebytes(raw)
    if letter.defects or letter.get_content_type() != "multipart/mixed":
        raise ValueError
    for index, part in enumerate(letter.iter_parts()):
        if index >= 24:
            raise ValueError
        if part.get_content_disposition() != "attachment" or part.is_multipart():
            continue
        name = part.get_filename() or ""
        if (not re.fullmatch(r'[^\\/:*?"<>|]{1,149}\.[a-zA-Z0-9]{2,5}', name)
                or name.startswith((".", "~")) or not name.isprintable()
                or PRIVATE_NAME.search(name) or PRIVATE_TEXT.search(name)
                or name.rsplit(".", 1)[1].lower() not in ALLOWED - IMAGES):
            continue
        data = part.get_payload(decode=True)
        if data and not part.defects:
            yield index, name, data


def search(roots, query, active, cache):
    from desktop.core.control import documents as docs

    deadline = time.monotonic() + docs.MAX_SECONDS
    candidates, partial = docs._candidates(roots, query, active, deadline, source="mail")
    best = []
    remaining = 32 * 1024**2
    for _, _, path, _, size in sorted(candidates, reverse=True):
        if time.monotonic() >= deadline or not active():
            return best, True
        if size > remaining or size > 4 * 1024**2:
            partial = True
            continue
        try:
            raw, info = docs._read(path, roots)
            remaining -= len(raw)
            envelope = hashlib.sha256(raw).hexdigest()
            for index, name, data in parts(raw):
                if not active() or time.monotonic() >= deadline:
                    return best, True
                ext = name.rsplit(".", 1)[1].lower()
                if not query.accepts(ext, info.st_mtime):
                    continue
                digest = hashlib.sha256(data).hexdigest()
                try:
                    value = cache.get(data, ext, digest)
                except Exception:  # noqa: BLE001 — повреждённое вложение не скрывает остальные
                    partial = True
                    continue
                partial |= value.incomplete
                score, _, _ = query.rank(name, value.body, value.metadata)
                if score:
                    best.append(docs.Candidate(path, docs._identity(info), digest, "вложение", score,
                                               source="mail", attachment=(index, name, len(data), envelope)))
                    best.sort(key=lambda c: (c.date, c.score) if query.recent else (c.score, c.date), reverse=True)
                    partial |= len(best) > 3
                    del best[3:]
        except Exception:  # noqa: BLE001 — отказ при чтении почты, пути и заголовки остаются на ПК
            partial = True
    return best, partial


def load(item, raw):
    if not item.attachment:
        return raw
    index, name, size, envelope = item.attachment
    if hashlib.sha256(raw).hexdigest() != envelope:
        raise ValueError
    for i, current, data in parts(raw):
        if i == index and current == name and len(data) == size:
            return data
    raise ValueError
