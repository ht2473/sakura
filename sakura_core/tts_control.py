"""TTS stop detection — shared between TG and voice adapters.

Matches "стоп", "хватит", etc. and returns True if TTS was stopped.
The adapter handles I/O (send confirmation to user).
"""

import re

_STOP_EXACT = frozenset({
    "стоп", "хватит", "достаточно", "замолчи", "тихо", "прекрати",
    "останови чтение", "перестань читать", "хватит читать", "выключи звук",
})

# Короткая самостоятельная стоп-команда (<= 4 слов, строгие границы слов).
# Не срабатывает на «стопка», «достаточный», «хватит работать, расскажи...»,
# «мне этого достаточно».
_STOP_CMD_RE = re.compile(
    r"^(?:сакура\s+)?"
    r"(?:стоп|хватит|достаточно|замолчи|тихо|прекрати|"
    r"останови\s+чтение|перестань\s+читать|хватит\s+читать|выключи\s+звук)"
    r"(?:\s+(?:читать|чтение|пожалуйста|плиз|хватит|стоп|музыку|звук|уже|сакура))*$",
    re.IGNORECASE,
)

# «стоп задача», «стоп браузер», «хватит в браузере» — команды остановки
# задачи агента браузера (browser.stop), а не чтения: их ловит реестр.
_TASK_STOP_RE = re.compile(r"(?<!\w)(?:задач\w*|браузер\w*)", re.IGNORECASE)


def is_tts_stop(text: str) -> bool:
    """Return True if text is a short standalone TTS-stop command (<= 4 words)."""
    if not text:
        return False
    t = text.lower().strip()
    if _TASK_STOP_RE.search(t):
        return False
    words = re.findall(r"[а-яёa-z0-9]+", t)
    if not words or len(words) > 4:
        return False
    normalized = " ".join(words)
    if normalized in _STOP_EXACT:
        return True
    return bool(_STOP_CMD_RE.fullmatch(normalized))
