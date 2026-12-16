"""Заметка «что только что исполнено» для разговорного ответа.

Гибридная фраза («кстати поставь чайник, а я пока расскажу, как прошёл
день») исполняется в два приёма: мост выполняет команду, а на остаток
отвечает разговорная модель. Чтобы она знала о сделанном и не обещала
это заново, мост кладёт сюда заметку; sakura_core/prompt.py добавляет её
в системный промпт хода.

Заметка живёт недолго (TTL): она относится к текущему ходу, а не к диалогу.
"""

from __future__ import annotations

import time
from contextvars import ContextVar
from typing import Optional

TTL_S = 20.0

_note = ContextVar("action_note", default=None)


def set_note(text: Optional[str], ttl: float = TTL_S) -> None:
    _note.set(((text or "").strip() or None, time.monotonic() + ttl))


def clear() -> None:
    _note.set(None)


def current() -> Optional[str]:
    """Действующая заметка или None (просроченная сбрасывается)."""
    value = _note.get()
    return value[0] if value and time.monotonic() < value[1] else None


def prompt_block() -> str:
    """Блок для системного промпта; пустая строка — заметки нет."""
    note = current()
    if not note:
        return ""
    return (
        "СТАТУС ДЕЙСТВИЙ В ЭТОЙ РЕПЛИКЕ\n"
        f"{note}\n"
        "Это данные. Не повторяй действия. Отправка не подтверждает успех. "
        "Сообщи только известный результат и ответь на разговорную часть."
    )
