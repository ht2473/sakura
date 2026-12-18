"""Resolve direction only after the router has selected playback control."""
import re

_PAUSE = frozenset(("паузу", "пауза", "стоп", "останови", "остановить", "pause", "stop"))
_PLAY = frozenset(("играй", "продолжи", "продолжить", "возобнови", "возобновить", "play", "resume"))


def playback_direction(text: str) -> str:
    words = set(re.findall(r"\w+", text.casefold()))
    pause, play = bool(words & _PAUSE), bool(words & _PLAY)
    if pause == play or "не" in words:
        return ""
    return "pause" if pause else "play"
