"""Cheap gate for the ordinary dialogue path. No imports of DB, models or office libraries."""

from __future__ import annotations

import re
from dataclasses import dataclass

_NAMES = {
    "xlsx": r"xlsx|excel|экс[еэ]л[ьяе]*|таблиц[уаые]",
    "docx": r"docx|word|ворд[ае]?",
    "pdf": r"pdf|пдф",
    "txt": r"txt|текстов(?:ик|ый файл)",
    "md": r"markdown|маркдаун|md",
    "csv": "csv",
    "json": "json",
    "png": "png|картинк[уае]",
    "pptx": r"pptx|powerpoint|презентаци[юяи]",
}
_FORMAT = re.compile(
    r"\b(?:" + "|".join(f"(?P<{k}>{v})" for k, v in _NAMES.items()) + r")\b"
)
_STUDY = re.compile(r"\b(?:муив[ае]?|moodle|мудл[еа]?|e\.muiv\.ru|муивовск\w*)\b")
_ACTION = re.compile(
    r"\b(?:создай|сделай|составь|подготовь|оформи|запиши|сохрани|сгенерируй|"
    r"собери|выгрузи|пришли|отправь|переделай|переведи|конвертируй|преобразуй|"
    r"обнови|дополни|построй|добавь|исправь|измени|замени|напиши|экспортируй)\b"
)
_PRIOR = re.compile(
    r"\b(?:файл\w*|документ\w*|отчет\w*|таблиц\w*|верси[юяи]|его|ее|тот же|снова|еще раз)\b"
)
_HISTORY = re.compile(
    r"\b(?:журнал (?:работы|действий|задач)|истори[яю] (?:работы|действий|задач)|"
    r"что (?:ты )?(?:(?:сегодня|вчера|уже|мне|для меня|за неделю) ){0,3}"
    r"(?:сделала|выполнила|подготовила|не получилось)|что у тебя не получилось)\b"
)
_EXCLUDE = re.compile(
    r"\b(?:не (?:надо|нужно|делай|отправляй|создавай|сохраняй|начинай|обновляй|проверяй)|"
    r"как (?:создать|сделать|обновить)|что такое|объясни|расскажи про|например|если бы)\b"
)


@dataclass(frozen=True)
class Request:
    op: str
    text: str
    ext: str = ""
    body: str = ""
    number: int | None = None


_FILE_OR_DELIVERY = re.compile(
    r"(?<!\w)(?:"
    r"файл\w*|документ\w*|таблиц\w*|отч[её]т\w*|презентаци\w*|архив\w*|скрипт\w*|"
    r"pdf|пдф|docx|word|ворд\w*|xlsx|excel|экс[еэ]л\w*|pptx|powerpoint|"
    r"csv|json|yaml|yml|markdown|маркдаун|md|html|zip|"
    r"сгенерир\w*|конвертир\w*|передел\w*|перешли|переслать|"
    r"рабоч\w*\s+стол\w*|в\s+загрузк\w*|на\s+оба\s+устройств\w*"
    r")(?!\w)",
    re.IGNORECASE,
)
_MULTI_HINT = re.compile(
    r"(?<!\w)(?:и\s+ещ[её]|а\s+ещ[её]|а\s+также|заодно|плюс\s+(?:ещ[её]|сделай|найди|скинь|отправь|поставь|включи)|"
    r"кроме\s+того|кстати\s+(?:сделай|найди|скинь|отправь|поставь|включи|создай)|"
    r"не\s+то\s+а|ой\s+(?:нет|лучше)|лучше\s+не\s+|я\s+передумал\w*)(?!\w)",
    re.IGNORECASE,
)


def wants_llm_orchestration(text: str) -> bool:
    """True для файловых, составных или самопоправляемых запросов — в обход жёстких перехватчиков в ask_gemini()."""
    raw = (text or "").strip()
    if not raw:
        return False
    from sakura_core.planning import interpret
    if interpret(raw) is not None:
        return False
    # Local file operations rely on registry confirmation and device targeting.
    if (re.match(r"^(?:сакура[ ,]+)?(?:открой|удали|перенеси|переименуй|перемести|скопируй)\s+файл\b", raw, re.I)
            and not re.search(r"[,;]|\sи\s|\sпотом\s", raw, re.I)):
        return False
    if _FILE_OR_DELIVERY.search(raw):
        return True
    try:
        from sakura_core.message_requests import get_pending, parse_send_request
        if get_pending() is not None or parse_send_request(raw) is not None:
            return False
    except Exception:
        pass
    if _MULTI_HINT.search(raw) and not re.search(r",?\s+а я пока\b", raw, re.I):
        return True
    try:
        from sakura_core.nlu import revision_parts, split_units

        rev = revision_parts(raw)
        if rev is not None and not rev.weak:
            if (not rev.replacement or re.fullmatch(r"(?:на |до )?\d+(?:\s*(?:%|градус\w*))?", rev.replacement, re.I)
                    or re.match(r"^(?:добавь|запусти|включи|выключи|открой|отмени|поставь)\b", rev.replacement, re.I)):
                return False
            return True
        if len(split_units(raw)) >= 3:
            return True
    except Exception:
        pass
    # Очень длинная смешанная диктовка без слэш-команды
    if len(raw) >= 180 and not raw.startswith("/"):
        return True
    return False


def parse(text, *, upload=False, strict=False):
    from sakura_core.reply_checks import discussion
    if strict and discussion(text):
        return None
    head, sep, body = text.strip().partition(":")
    if not sep and "\n" in head:
        head, _, body = head.partition("\n")
    s = head.lower().replace("ё", "е").strip(" !?.")
    if not s and not upload:
        return None
    if upload and (not s or not s.startswith("журнал ")):
        names = list(_FORMAT.finditer(s))
        target = (
            names[-1].lastgroup
            if names and (_ACTION.search(s) or s.startswith("в "))
            else ""
        )
        return Request("upload", s, "" if _EXCLUDE.search(s) else target)
    if s == "/work_help":
        return Request("help", s)
    if not upload and text.strip() == "/work_erase_confirm":
        return Request("erase", s)
    if strict:
        # В живом чате и голосе (strict=True) перехватываем ТОЛЬКО явные команды:
        # /work, /muiv, /muiv_sync, журнал «…», явные ссылки №N и запросы сверки МУИВ.
        # Свободная речь о создании/конвертации/отправке файлов уходит напрямую в LLM.
        if s == "/work":
            return Request("history", s)
        if s == "/muiv":
            return Request("study", s)
        if s == "/muiv_sync":
            return Request("sync", s)
        if len(s) > 500 or _EXCLUDE.search(s):
            return None
        if body.strip() and re.fullmatch(r"(?:создай|сделай|запиши|подготовь)\s+\S+", s):
            fmt = _FORMAT.search(s)
            if fmt:
                return Request("new", s, fmt.lastgroup, body.strip())
        topic = re.search(r"\bжурнал[ае]?\s+[«\"]([^»\"]{1,60})[»\"]", s)
        if topic:
            formats = list(_FORMAT.finditer(s))
            explicit = [m for m in formats if not m[0].startswith("таблиц")]
            ext = (explicit or formats)[-1].lastgroup if formats else ""
            if body.strip() and re.search(r"запиши|обнови|добавь", s):
                return Request("register", topic[1], body=body.strip())
            return Request("dataset", s, ext)
        is_study = bool(_STUDY.search(s))
        if is_study and not re.search(r"\b(?:реши|пройди|пересдай|сдай|начни|запусти тест)\b", s):
            if re.search(r"\b(?:сверь|синхронизируй|проверь)\b", s) and not re.search(r"отчет|файл|таблиц", s):
                return Request("sync", s)
            if re.search(r"балл|оцен|тест|попыт|отчет|профил|успева|остал|измен|улучш|сдала|сделала|прошла", s) or s == "муив":
                formats = list(_FORMAT.finditer(s))
                explicit = [m for m in formats if not m[0].startswith("таблиц")]
                ext = (explicit or formats)[-1].lastgroup if formats else ""
                return Request("study", s, ext)
        n = re.search(r"(?:№|#)\s*(\d{1,12})\b|\b(?:файл|отчет)\s+№\s*(\d{1,12})\b", s)
        if n:
            number = int(n[1] or n[2])
            formats = list(_FORMAT.finditer(s))
            explicit = [m for m in formats if not m[0].startswith("таблиц")]
            ext = (explicit or formats)[-1].lastgroup if formats else ""
            if re.search(r"прочитай|покажи|что в|проанализируй", s):
                return Request("inspect", s, number=number)
            if re.search(r"обнови", s):
                return Request("refresh", s, ext, number=number)
            if re.search(r"ячейк|замени|дополни|добавь строк", s):
                return Request("edit", s, ext, body.strip(), number)
            if re.search(r"пришли|отправь", s) or ext:
                return Request("convert" if ext else "resend", s, ext, number=number)
        return None
    if (
        len(s) > 500
        or _EXCLUDE.search(s)
        or re.search(
            r"\bне\s+(?:сверяй|открывай|начинай|надо|присылай|записывай|запускай)\b", s
        )
    ):
        return Request("upload", "") if upload else None
    if not upload and re.search(
        r"\b(?:ему|ей|другу|коллеге|в группу|в чат группы)\b", s
    ):
        return Request("private", s) if _FORMAT.search(s) or "файл" in s else None
    is_study = bool(_STUDY.search(s))
    if is_study and re.search(
        r"\b(?:реши|пройди|пересдай|сдай|начни|запусти тест)\b", s
    ):
        return None
    if s == "/muiv_sync" or (
        is_study
        and re.search(r"\b(?:сверь|синхронизируй|проверь|обнови)\b", s)
        and not re.search(r"отчет|файл|таблиц", s)
    ):
        return Request("sync", s)
    formats = list(_FORMAT.finditer(s))
    explicit = [m for m in formats if not m[0].startswith("таблиц")]
    ext = (explicit or formats)[-1].lastgroup if formats else ""
    topic = re.search(r"\bжурнал[ае]?\s+[«\"]([^»\"]{1,60})[»\"]", s)
    if topic:
        if upload:
            return Request("register", topic[1])
        if body.strip() and re.search(r"запиши|обнови|добавь", s):
            return Request("register", topic[1], body=body.strip())
        return Request("dataset", s, ext)
    if upload:
        return Request(
            "upload",
            s,
            ext if _ACTION.search(s) or s.startswith("в ") else "",
            body.strip(),
        )
    if not (
        is_study
        or formats
        or _HISTORY.search(s)
        or _PRIOR.search(s)
        or s in ("/work", "/muiv")
        or re.search(r"попыт\w*|оценк\w*|ячейк\w*", s)
    ):
        return None
    n = re.search(r"(?:№|#|файл\s+|отчет\s+)(\d{1,12})\b", s)
    number = int(n[1]) if n else None
    if (
        is_study
        or s == "/muiv"
        or re.search(
            r"(?:сколько|остал\w*|где).{0,32}попыт\w*.{0,24}тест|"
            r"какие тесты (?:ты |у меня )?(?:уже )?(?:прошла|остались)",
            s,
        )
    ):
        if (
            not is_study
            or re.search(
                r"балл|оцен|тест|попыт|отчет|профил|успева|остал|измен|улучш|сдала|сделала|прошла",
                s,
            )
            or ext
            or s == "муив"
        ):
            return Request("study", s, ext)
        return None
    if s == "/work" or _HISTORY.search(s):
        return Request("history", s, ext)
    if "задач" in s and ext and (_ACTION.search(s) or "список" in s):
        return Request("tasks", s, ext)
    if not _ACTION.search(s) and not re.search(
        r"^(?:а )?(?:теперь )?в (?:pdf|excel|word|csv|docx|xlsx|пдф|ворд|эксель)$", s
    ):
        if re.search(
            r"(?:прочитай|покажи|что в|проанализируй).*(?:файл|документ|отчет)", s
        ):
            return Request("inspect", s, number=number)
        return None
    if (
        ext
        and body.strip()
        and not re.search(r"замени|измени|дополни|добавь|исправь|ячейк", s)
    ):
        return Request("new", s, ext, body.strip())
    if ext and re.search(r"\b(?:на тему|о том|про|о|об)\s+\S+", s) and not number:
        return Request("draft", s, ext)
    if re.search(r"ячейк|замени|дополни|добавь строк", s) and (
        _PRIOR.search(s) or "ячейк" in s or number
    ):
        return Request("edit", s, ext, body.strip(), number)
    if not ext and not re.search(r"файл|документ|отчет|верси[юяи]", s):
        return None
    if "обнови" in s and _PRIOR.search(s):
        return Request("refresh", s, ext, number=number)
    if ext and not (
        number
        or re.search(
            r"последн|(?:эт|т)от |эт[уа] |его|ее|файл|теперь|из |преобраз|переведи|конверт",
            s,
        )
        or s.startswith(("в ", "а в "))
    ):
        return Request("help", s) if re.search("создай|сделай|подготовь", s) else None
    if not ext and not re.search("пришли|отправь", s):
        return None
    return Request("convert" if ext else "resend", s, ext, number=number)
