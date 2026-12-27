"""Поиск в явно разрешённых каталогах владельца и однократное получение документа."""
from __future__ import annotations

import base64
import hashlib
import os
import secrets
import stat
import time
from dataclasses import dataclass
from pathlib import Path

from desktop.core import results as R
from desktop.core.control import files_safe
from desktop.core.control.document_text import ALLOWED, PRIVATE_NAME, PRIVATE_TEXT, Query, extract

MAX_SIZE = 512 * 1024
MAX_BYTES = 24 * 1024**2
MAX_ENTRIES = 4000
MAX_SECONDS = 8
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
             if Path(p).name in ("Documents", "Desktop", "Downloads") and Path(p).is_absolute()]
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


def _search(roots, query, active):
    deadline = time.monotonic() + MAX_SECONDS
    remaining, entries = MAX_BYTES, MAX_ENTRIES
    best, partial = [], False
    folders = [(root, 0) for root in roots]
    while folders:
        folder, depth = folders.pop()
        try:
            files_safe.check_path(str(folder), must_exist=False)
            if not _visible(folder):
                continue
            with os.scandir(folder) as listing:
                for entry in listing:
                    entries -= 1
                    if entries < 0 or time.monotonic() >= deadline or remaining < MAX_SIZE or not active():
                        return best, True
                    path = Path(entry.path)
                    try:
                        if entry.is_dir(follow_symlinks=False):
                            if depth >= files_safe.MAX_DEPTH:
                                partial = True
                            elif _visible(path):
                                folders.append((path, depth + 1))
                            continue
                        ext = path.suffix[1:].lower()
                        if ext not in ALLOWED or len(path.name) > 160 or not _visible(path):
                            continue
                        info = path.lstat()
                        if not query.accepts(ext, info.st_mtime):
                            continue
                        if info.st_size > MAX_SIZE:
                            partial = True
                            continue
                        raw, info = _read(path, roots)
                        remaining -= len(raw)
                        body = extract(raw, ext)
                    except Exception:  # Битый архив, недоступный документ или отказ при проверке пути.
                        partial = True
                        continue
                    score, match = query.match(path.stem, body)
                    if score:
                        best.append(Candidate(path, _identity(info), hashlib.sha256(raw).hexdigest(), match, score))
                        best.sort(key=lambda c: (c.score, c.identity[2]), reverse=True)
                        del best[3:]
        except (OSError, files_safe.PathRefused):
            partial = True
    return best, partial


class Offers:
    def __init__(self):
        self.offers = {}

    def search(self, arg, roots, active):
        try:
            query = Query(arg)
        except (ValueError, OverflowError):
            return R.failed("уточни тему, тип документа или дату изменения")
        best, partial = _search(roots, query, active)
        files = []
        now = time.monotonic()
        self.offers = {k: v for k, v in self.offers.items() if v[0] > now}
        for item in best:
            if len(self.offers) >= 30:
                self.offers.pop(next(iter(self.offers)))
            token = secrets.token_hex(16)
            self.offers[token] = (now + TTL, item)
            files.append(dict(token=token, name=item.path.name, size=item.identity[3],
                              mtime=item.identity[2] // 10**9, match=item.match))
        if not files:
            detail = "в проверенных документах совпадений нет" if partial else "подходящих документов нет"
            return R.failed(detail, files=[], partial=partial)
        return R.done(f"нашла документов: {len(files)}", files=files, partial=partial)

    def fetch(self, token, roots):
        offer = self.offers.pop(token, None)
        if not offer or offer[0] <= time.monotonic():
            return R.failed("выбор устарел, повтори поиск")
        item = offer[1]
        try:
            raw, info = _read(item.path, roots)
        except (OSError, ValueError):
            return R.failed("документ недоступен, повтори поиск")
        if _identity(info) != item.identity or hashlib.sha256(raw).hexdigest() != item.digest:
            return R.failed("документ изменился, повтори поиск")
        return R.done("документ подготовлен", document={
            "name": item.path.name, "size": len(raw), "sha256": item.digest,
            "data": base64.b64encode(raw).decode("ascii"),
        })
