"""Локальный разбор небольших документов. Никаких извлечений на диск или запуска Office."""
from __future__ import annotations

import io
import re
import zipfile
from datetime import date, datetime, timedelta
from xml.etree import ElementTree

FORMATS = {
    "txt": {"txt"}, "md": {"md"}, "csv": {"csv"},
    "docx": {"docx"}, "word": {"docx"}, "ворд": {"docx"},
    "xlsx": {"xlsx"}, "excel": {"xlsx"}, "эксель": {"xlsx"},
    "pptx": {"pptx"}, "powerpoint": {"pptx"},
    "текстовый": {"txt", "md"},
    "таблиц": {"csv", "xlsx"}, "презентаци": {"pptx"},
}
ALLOWED = frozenset().union(*FORMATS.values())
_SKIP = set("найди поищи файл файлы документ документы мне мой моя скинь отправь пожалуйста где про"
            " какой которая котором была было были есть названием содержимым".split())
_DATE = re.compile(r"\b(?:сегодня|вчера|позавчера|(?:прошлую|эту) неделю|(?:прошлый|этот) месяц|\d{2}\.\d{2}\.\d{4})\b")
# Дополнительная страховка. Единственная надёжная граница — папки, выбранные для передачи.
PRIVATE_NAME = re.compile(
    r"парол|секрет|приватн|ключи|токен|password|passwd|secret|private|token|creds?|credential|"
    r"wallet|seed|cookies?|\.env|id_rsa|(?:^|[\s._-])(?:key[s]?|auth)(?:[\s._-]|$)", re.I)
PRIVATE_TEXT = re.compile(
    r"-----BEGIN [\w ]*PRIVATE KEY|(?:password|passwd|пароль|api.?key|access.?token|ws.?token|"
    r"bot.?token|client.?secret|secret.?key|authorization)\s*['\"]?\s*[:=]|"
    r"gh[pousr]_[A-Za-z0-9]{30,}|github_pat_|sk-[A-Za-z0-9_-]{20,}|"
    r"\b\d{7,12}:[\w-]{30,}|AIza[\w-]{35}", re.I)


def _dates(value, today):
    if value in ("сегодня", "вчера", "позавчера"):
        start = today - timedelta(days=("сегодня", "вчера", "позавчера").index(value))
        return start, start + timedelta(days=1)
    if value.endswith("неделю"):
        start = today - timedelta(days=today.weekday() + (7 if value.startswith("прош") else 0))
        return start, start + timedelta(days=7)
    if value.endswith("месяц"):
        start = today.replace(day=1)
        if value.startswith("прош"):
            start = (start - timedelta(days=1)).replace(day=1)
        return start, (start + timedelta(days=31)).replace(day=1)
    start = datetime.strptime(value, "%d.%m.%Y").date()
    return start, start + timedelta(days=1)


def _words(text):
    return re.findall(r"[а-яa-z0-9]+", text.casefold().replace("ё", "е"))


class Query:
    def __init__(self, value, today=None):
        value = value.strip().casefold().replace("ё", "е")
        if not value or len(value) > 400:
            raise ValueError
        dates = _DATE.findall(value)
        if len(dates) > 1:
            raise ValueError
        self.dates = _dates(dates[0], today or date.today()) if dates else None
        self.formats = set()
        self.words = set()
        for word in _words(_DATE.sub("", value)):
            kind = re.sub(r"^(таблиц|презентаци)[а-я]{1,3}$", r"\1", word)
            if kind in FORMATS:
                self.formats.update(FORMATS[kind])
            elif word not in _SKIP and (len(word) >= 3 or word.isdecimal()):
                # Простые склонения русских существительных, без загрузки словарей на ПК.
                stem = re.sub(r"(?<=[а-я]{4})(?:ами|ями|ов|ей|ом|ем|ия|ию|ии|ую|ая|ой|[аеиоуыья])$", "", word)
                self.words.add(stem)
        if len(self.words) > 16 or not (self.words or self.formats or self.dates):
            raise ValueError

    def accepts(self, ext, mtime):
        if self.formats and ext not in self.formats:
            return False
        return not self.dates or self.dates[0] <= date.fromtimestamp(mtime) < self.dates[1]

    def match(self, name, body):
        if not self.words:
            return 1, "тип и дата" if self.formats and self.dates else "тип" if self.formats else "дата"
        title = " ".join(_words(name))
        content = " ".join(_words(body))
        titles = sum(w in title for w in self.words)
        hits = sum(w in title or w in content for w in self.words)
        if hits * 2 < len(self.words):
            return 0, ""
        return hits * 20 + titles, "название" if titles == hits else "содержимое"


def _office(raw, ext):
    required = {"docx": "word/document.xml", "xlsx": "xl/workbook.xml", "pptx": "ppt/presentation.xml"}
    parts = []
    with zipfile.ZipFile(io.BytesIO(raw)) as z:
        items = z.infolist()
        if (len(items) > 256 or sum(i.file_size for i in items) > 4 * 1024**2
                or len(set(z.namelist())) != len(items)
                or required[ext] not in z.namelist() or "[Content_Types].xml" not in z.namelist()):
            raise ValueError
        for item in items:
            name = item.filename.lower()
            if (item.flag_bits & 1 or item.compress_type not in (zipfile.ZIP_STORED, zipfile.ZIP_DEFLATED)
                    or any(s in name for s in ("..", "\\", "vbaproject", "activex/", "embeddings/", "externallinks/"))):
                raise ValueError
            if not name.endswith((".xml", ".rels")):
                if re.fullmatch(r"(?:word|xl|ppt)/printersettings/printersettings\d+\.bin", name):
                    continue
                if not name.endswith((".png", ".jpeg", ".jpg", ".gif", ".emf", ".wmf")):
                    raise ValueError
                continue
            xml = z.read(item).decode("utf-8-sig")
            if "\x00" in xml or "<!DOCTYPE" in xml or "<!ENTITY" in xml:
                raise ValueError
            tree = ElementTree.fromstring(xml)
            if name.endswith(".rels") and any(node.get("TargetMode") == "External"
                                                and not node.get("Type", "").endswith("/hyperlink")
                                                for node in tree.iter()):
                raise ValueError
            if PRIVATE_TEXT.search(xml):
                raise ValueError
            if name.startswith(("word/", "xl/", "ppt/")) and name.endswith(".xml"):
                parts.extend(t.strip() for t in tree.itertext() if t.strip())
    return " ".join(parts)


def extract(raw, ext):
    if ext in ("txt", "md", "csv"):
        if b"\x00" in raw:
            raise ValueError
        body = raw.decode("utf-8-sig")
    elif ext in ("docx", "xlsx", "pptx"):
        body = _office(raw, ext)
    else:
        raise ValueError
    if PRIVATE_TEXT.search(body):
        raise ValueError
    return body
