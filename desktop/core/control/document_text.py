"""Локальный разбор небольших документов. Никаких извлечений на диск или запуска Office."""
from __future__ import annotations

import io
import re
import zipfile
from xml.etree import ElementTree

from desktop.core.control import document_media as media
from desktop.core.control.document_query import ALLOWED as ALLOWED
from desktop.core.control.document_query import IMAGES
from desktop.core.control.document_query import Query as Query

# Дополнительная страховка. Единственная надёжная граница — папки, выбранные для передачи.
PRIVATE_NAME = re.compile(
    r"парол|секрет|приватн|ключи|токен|password|passwd|secret|private|token|creds?|credential|"
    r"wallet|seed|cookies?|\.env|id_rsa|(?:^|[\s._-])(?:key[s]?|auth)(?:[\s._-]|$)", re.I)
PRIVATE_TEXT = re.compile(
    r"-----BEGIN [\w ]*PRIVATE KEY|(?:password|passwd|пароль|api.?key|access.?token|ws.?token|"
    r"bot.?token|client.?secret|secret.?key|authorization)\s{0,32}['\"]?\s{0,32}[:=]|"
    r"gh[pousr]_[A-Za-z0-9]{30,}|github_pat_|sk-[A-Za-z0-9_-]{20,}|"
    r"\b\d{7,12}:[\w-]{30,}|AIza[\w-]{35}", re.I)


def _office(raw, ext):
    required = {"docx": "word/document.xml", "xlsx": "xl/workbook.xml", "pptx": "ppt/presentation.xml"}
    parts = []
    with zipfile.ZipFile(io.BytesIO(raw)) as z:
        items = z.infolist()
        if (len(items) > 256 or sum(i.file_size for i in items) > 20 * 1024**2
                or sum(i.file_size for i in items if i.filename.lower().endswith((".xml", ".rels"))) > 4 * 1024**2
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
                if name.startswith("xl/worksheets/") or any(tag.tag.rsplit("}", 1)[-1] == "tbl" for tag in tree.iter()):
                    parts.append("таблица")
    return " ".join(parts)


def describe(raw, ext, *, ocr=False):
    if ext in ("txt", "md", "csv"):
        if b"\x00" in raw:
            raise ValueError
        try:
            body = raw.decode("utf-8-sig")
        except UnicodeDecodeError:
            body = raw.decode("cp1251")
        result = media.Description(body=body)
    elif ext in ("docx", "xlsx", "pptx"):
        result = media.Description(body=_office(raw, ext))
    elif ext in IMAGES:
        result = media.photo(raw, ext, use_ocr=ocr)
    elif ext == "pdf":
        result = media.Description(body=media.pdf_text(raw))
    else:
        raise ValueError
    if any(PRIVATE_TEXT.search(s) for s in (result.body, result.metadata, result.ocr)):
        raise ValueError
    return result


def extract(raw, ext):
    return describe(raw, ext).body
