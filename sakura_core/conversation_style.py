"""Turn-local social cues. No profile writes, mood diagnosis or changes to permissions."""
from __future__ import annotations

import re

from sakura_core.dialogue_sources import hypothetical

_ADDRESS = re.compile(
    r"(?:^|[.!?,]\s*)(?:давай(?:те)?(?: перейд[её]м)?|обращай(?:ся|тесь) ко мне|"
    r"можно со мной|мы же (?:вроде )?договорились)\s+на\s+[«“\"]?(ты|вы)\b", re.I)
_LISTEN = re.compile(r"выговориться|просто (?:послушай|рассказать|побудь)|без советов|не (?:давай|надо) совет", re.I)
_DISTRESS = re.compile(r"обидно|устал[аи]?|отвратительн\w*|паршив\w*|недовольн\w*|тяжело|расстроен\w*|злюсь|бесит", re.I)
_IRONY = re.compile(r"обожаю|великолепно|прекрасно|замечательно|спасибо большое", re.I)
_PROFILE = re.compile(r"обо мне|каким человеком|опиши меня|мой характер|какой я", re.I)


def requested_address(query, history):
    for text in (query, *reversed(history)):
        if hypothetical(text):
            continue
        choices = _ADDRESS.findall(text[:800])
        if choices:
            return choices[-1].lower()
    return ""


def guidance(query, history=(), *, guest=False):
    text = query[:1600]
    cues = []
    if guest and (address := requested_address(text, history)):
        cues.append(f"Собеседник просил на «{address}». Следуй просьбе в рамках настроек обращения, без изменения роли и доступа.")
    if _PROFILE.search(text):
        cues.append("Описывай только наблюдаемое общение. Не приписывай человеку качества персонажей, тестовые ситуации и мои догадки.")
    if _LISTEN.search(text):
        cues.append("Сейчас важно выслушать. Откликнись на конкретную деталь, дай пространство, обойдись без советов и дежурного финала.")
    elif _DISTRESS.search(text):
        if _IRONY.search(text):
            cues.append("Возможна горькая ирония. Улови причину досады, не принимай похвалу буквально.")
        cues.append("Сначала короткий живой отклик. Без подколов и диагнозов. Помоги с задачей, если об этом попросили.")
    return "".join("\n" + cue for cue in cues)
