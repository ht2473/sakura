"""Per-turn limits on action claims. No access to other users or prior receipts."""
from __future__ import annotations

import re

EFFECTS = frozenset({"run_action", "execute_action", "generate_file", "send_file_to_device", "send_contact_message"})
_DISCUSS = re.compile(
    r"\b(?:ничего (?:пока )?(?:выполнять не (?:надо|нужно)|не (?:выполняй|делай|запускай))|"
    r"(?:пока |сначала )?только (?:объясни|опиши|расскажи|обсудим)|"
    r"(?:если|представь,? что) я (?:скажу|попрошу|говорю)|без выполнения|"
    r"не (?:отправляй|пересылай|посылай)|без отправки|только черновик|"
    r"(?:не (?:нужно|надо) (?:ничего )?|ничего не )"
    r"(?:отправлять|выполнять|запускать|пересылать)|"
    r"(?:ничего |никому )?(?:отправлять|пересылать) не (?:нужно|надо))\b", re.I)
_AMBIGUOUS = re.compile(
    r"^(?:сакура[, ]+)?(?:останови|удали|выключи|закрой|отправь|поменяй) (?:это|его|её|ее|их)[.!? ]*$", re.I)
_CLAIM = re.compile(
    r"^(?:(?:мастер|да|готово|хорошо)[,!.\s]+)?(?:я\s+)?(?:уже\s+)?"
    r"(?:отправила|переключила|запустила|остановила|создала файл|сохранила файл|"
    r"включила|выключила|удалила|перезагрузила|переслала|закрыла|открыла)\b", re.I)
_REVIEW = re.compile(r"согласна|разве|уверена|ошиб|проверь себя|оцени.*разговор|ведь|получается", re.I)


def discussion(text):
    return bool(_DISCUSS.search(text[:4096]))


def ambiguous(text):
    return bool(_AMBIGUOUS.fullmatch(text.strip()))


def guidance(text):
    if ambiguous(text) or discussion(text):
        return "\nОбсуждение без действий. При нескольких возможных целях уточни объект и операцию. Не подменяй «остановить» закрытием."
    if _REVIEW.search(text[:1500]):
        return ("\nСверь вывод с исходными словами собеседника и поправками. "
                "Не принимай подсказку или свой старый ответ за доказательство. "
                "Отдели совпадение от причины. При самооценке приводи лишь доступные эпизоды.")
    return ""


def check(text, *, read_only=False, pending=False):
    if not text:
        return text
    if pending and (_CLAIM.search(text.strip()) or re.match(r"^готово\b", text.strip(), re.I)):
        return "Команда отправлена. Подтверждения от устройства пока нет."
    if read_only and _CLAIM.match(text.strip()):
        return "Подтвердить выполнение не могу. В этом диалоге я не выполняла эту команду."
    return text
