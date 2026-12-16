"""Состояние диалога (этап 2) — один объект вместо словарей modules/state.py
(_pending_system / _pending_plan / _pending_clarify) и глобального флага forget.

Поля ожидания: что ждём, от какого устройства, до какого времени, исходное
действие. Логика подтверждения не изобретается: check_confirmation перенесена
как есть из modules/state.py:85 (границы слов, приоритет отрицания, 15 тестов).
"""

from __future__ import annotations

import logging
import time
from dataclasses import dataclass, field
from typing import Optional

from sakura_core.dialog_context import DialogContext

log = logging.getLogger("sakura.session")

# ── check_confirmation: перенесено как есть из modules/state.py ──────────

_PS_CONFIRM_WORDS = frozenset({
    "да", "давай", "подтверждаю", "подтверждай", "подтвердить",
    "конечно", "точно", "ага", "угу", "ок", "окей", "валяй",
    "действуй", "выключай",
})
_PS_CONFIRM_FILLERS = frozenset({"пожалуйста", "ну", "тогда", "уже", "сейчас"})

_PS_DENY_WORDS = (
    "нет", "отмена", "стоп", "не надо", "хватит", "отставить",
    "передумал", "не выключай", "не выключайте", "отмени",
    "отменить", "не надо", "не подтверждаю", "не подтверждай",
)

# Фразы, содержащие отрицание — всегда отменяют, даже если содержат
# слово подтверждения ("не подтверждаю", "не выключай").
_PS_DENY_PHRASES = (
    "не подтверждаю", "не подтверждай", "не выключай", "не выключайте",
    "не надо", "передумал", "отменить", "отмени",
)


def check_confirmation(text: str) -> str | None:
    """Проверить, содержит ли текст подтверждение или отмену.

    Возвращает:
      "confirm" — подтверждение выполнено
      "deny"    — отмена
      None      — ни то, ни другое (обычная реплика)

    Приоритет у отрицания: «нет, не подтверждаю» → deny.
    """
    if not text:
        return None

    def tokenize(value: str) -> list[str]:
        tokens: list[str] = []
        current: list[str] = []
        for character in value.lower():
            if character.isalpha():
                current.append(character)
            elif current:
                tokens.append("".join(current))
                current.clear()
        if current:
            tokens.append("".join(current))
        return tokens

    tokens = tokenize(text)

    def contains_phrase(phrase: str) -> bool:
        phrase_tokens = tokenize(phrase)
        width = len(phrase_tokens)
        return any(tokens[index:index + width] == phrase_tokens
                   for index in range(len(tokens) - width + 1))

    # Отрицание всегда имеет приоритет над подтверждающими словами.
    if any(contains_phrase(phrase) for phrase in _PS_DENY_PHRASES):
        return "deny"
    if any(contains_phrase(word) for word in _PS_DENY_WORDS):
        return "deny"

    allowed = _PS_CONFIRM_WORDS | _PS_CONFIRM_FILLERS
    if (tokens and len(tokens) <= 4
            and set(tokens) <= allowed
            and set(tokens) & _PS_CONFIRM_WORDS):
        return "confirm"

    return None


# ── Ожидание ──────────────────────────────────────────────────────────────

DEFAULT_TTL = 60.0  # как TTL подтверждений system:* в v2


@dataclass
class Pending:
    """Чего мы ждём от Мастера."""

    kind: str                     # "confirm" | "plan" | "clarify"
    action: Optional[str] = None  # исходное действие (для confirm)
    device: Optional[str] = None  # от какого устройства ждём ответ
    until: float = 0.0            # до какого времени (time.monotonic())
    payload: dict = field(default_factory=dict)  # план / варианты уточнения


class Session:
    """Общее подтверждение и независимые уточнения по источникам реплик."""

    def __init__(self):
        self._pending: Optional[Pending] = None
        self.dialog = DialogContext()

    # — выставить ожидание —
    def expect(self, kind: str, *, action: Optional[str] = None,
               device: Optional[str] = None, ttl: float = DEFAULT_TTL,
               payload: Optional[dict] = None) -> Pending:
        from sakura_core import power_confirm
        power_confirm.supersede("задан другой вопрос")
        self._expire()
        pending = Pending(kind=kind, action=action, device=device,
                          until=time.monotonic() + ttl, payload=dict(payload or {}))
        if kind == "clarify":
            self.dialog.ask(pending)
        else:
            self._pending = pending
            self.dialog.pause(pending.payload.get("source") or device)
        return pending

    @property
    def pending(self) -> Optional[Pending]:
        """Есть ли ожидание где-либо (для фоновых задач и индикаторов)."""
        self._expire()
        return self._pending or self.dialog.active_question()

    def pending_for(self, source: str | None) -> Pending | None:
        self._expire()
        current = self.dialog.current(source)
        return self._pending or (current.question if current else None)

    def drop_question(self, source: str | None) -> None:
        current = self.dialog.current(source)
        if current and current.question:
            self.dialog.remove(source, current)

    def cancel(self) -> None:
        self._pending = None
        self.dialog = DialogContext()

    def _expire(self) -> None:
        now = time.monotonic()
        p = self._pending
        if p is not None and p.until is not None and now >= p.until:
            if p.kind == "confirm":
                log.info(f"[confirm] истекло: action={p.action or 'unknown'}")
            self._pending = None

    # — разрешение короткого ответа —
    def resolve(self, text: str, *, source: str | None = None) -> Optional[tuple[str, str, Pending]]:
        """Если ждём ответа, разрешить ожидание.

        Для kind="confirm"/"plan": проверяет check_confirmation (да/нет).
        Уточнения разбирает Router с учётом типа параметра и контекста.

        Возвращает (kind, verdict_or_value, pending) или None.
        """
        self._expire()
        p = self._pending
        if p is None:
            return None

        verdict = check_confirmation(text)
        if p.kind == "confirm":
            if verdict is None:
                self._pending = None
                return None
            if (source != "telegram"
                    and (source is None or p.device is None or source != p.device)):
                return p.kind, "wrong_source", p
            self._pending = None
            return p.kind, verdict, p

        if verdict is None:
            self._pending = None
            return p.kind, "deny", p
        self._pending = None
        return p.kind, verdict, p
