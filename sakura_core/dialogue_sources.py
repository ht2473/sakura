"""Source attribution in a single conversation, without a second memory store."""
import re

_FICTION = re.compile(
    r"\b(?:представь(?:те)?(?: себе)?[,]? (?:что|ситуац\w*|истори\w*)|"
    r"вымышленн\w*|в (?:моей |нашей |этой )?(?:истории|сказке|игре|сюжете)|"
    r"по (?:сюжету|легенде)|допустим|вообрази|если бы|гипотетически)\b", re.I)
_MAYBE = re.compile(r"\b(?:возможно|наверное|может быть|предположим|кажется|похоже)\b", re.I)
_CHANGE = re.compile(r"\b(?:поправка|на самом деле|выяснилось|исправляю|теперь|оказалось|точнее)\b", re.I)
_PAST = re.compile(r"\b(?:раньше|прежде|когда-то|вчера|в прошлом)\b", re.I)
_WORD = re.compile(r"[а-яёa-z0-9]{4,}", re.I)
_IGNORE = set("како когд поче пред если можн меня тебя тебе сказ напо тепе этом было было дава нужн буде прос рабо сего само толь отве одно имен кажд чего сдел дава моем чтоб долж исти".split())


def hypothetical(text):
    return bool(_FICTION.search(text[:2048]))


def source(text):
    if hypothetical(text):
        return "сценарий"
    if _MAYBE.search(text):
        return "предположение"
    if _CHANGE.search(text) and "?" not in text:
        return "поправка"
    if _PAST.search(text):
        return "прошлое"
    return ""


def _terms(text):
    return {w[:4] for w in _WORD.findall(text[:800].lower().replace("ё", "е"))} - _IGNORE


def guest_window(messages, query, limit):
    """Replace at most two old pairs with matching user sources. Keep the recent tail."""
    messages = messages[-40:]
    window = messages[-limit:]
    if limit < 10 or len(window) == len(messages) or "?" not in query:
        return window
    terms = _terms(query)
    matches = []
    for i, row in enumerate(messages[:-limit]):
        if row["role"] != "user":
            continue
        overlap = terms & _terms(row["text"])
        if overlap:
            matches.append((len(overlap), i))
    if not matches:
        return window
    chosen = sorted(i for _, i in sorted(matches, reverse=True)[:2])
    # Never promote old assistant hypotheses to evidence. Keep updates between
    # a retrieved source and the protected tail when dropping old turns.
    skip = len(chosen)
    dropped = window[:skip]
    if any(row["role"] == "user" and (_CHANGE.search(row["text"]) or
           terms & _terms(row["text"])) for row in dropped):
        return window
    return [dict(messages[i], text="[Ранее] " + messages[i]["text"][:600]) for i in chosen] + window[skip:]


def annotate(text):
    tag = source(text[:2048])
    return f"[{tag}] {text}" if tag else text
