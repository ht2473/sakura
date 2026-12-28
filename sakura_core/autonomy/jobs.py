"""Шаги плана и результаты. В БД попадают только короткие метаданные."""

from __future__ import annotations

import json
import re
from dataclasses import dataclass, field


def encode(value) -> str:
    return json.dumps(value, ensure_ascii=False, allow_nan=False, separators=(",", ":"))


def _check_data(value):
    if not isinstance(value, dict) or len(encode(value).encode()) > 16384:
        raise ValueError("Ожидается словарь метаданных до 16 КиБ")


@dataclass(frozen=True)
class Step:
    """replayable разрешает автоматический повтор при сбое. По умолчанию запрещён."""

    action: str
    args: dict = field(default_factory=dict)
    replayable: bool = False

    def __post_init__(self):
        if not re.fullmatch(r"[A-Za-z0-9._:-]{1,80}", self.action):
            raise ValueError("Недопустимый идентификатор действия")
        if not isinstance(self.replayable, bool):
            raise TypeError("Признак повтора должен быть логическим значением")
        _check_data(self.args)


@dataclass(frozen=True)
class Job:
    id: int
    owner: str
    title: str
    steps: tuple[Step, ...]
    status: str
    run_at: float
    interval: int = 0
    results: tuple[dict, ...] = ()
    previous: tuple[dict, ...] = ()
    note: str = ""
    pause_requested: bool = False

    @property
    def index(self):
        return len(self.results)


@dataclass(frozen=True)
class Outcome:
    """done означает проверенный результат. wait допустим только до отправки команды."""

    status: str
    data: dict = field(default_factory=dict)
    note: str = ""
    delay: int = 0

    @classmethod
    def done(cls, data=None, note=""):
        return cls("done", {} if data is None else data, note)

    @classmethod
    def wait(cls, note="", delay=30):
        return cls("waiting", note=note, delay=delay)

    @classmethod
    def retry(cls, note):
        """Известная временная ошибка чтения. Допуск и число попыток проверяет очередь."""
        return cls("retry", note=note)

    @classmethod
    def fail(cls, note=""):
        return cls("failed", note=note)

    @classmethod
    def unknown(cls, note=""):
        return cls("unknown", note=note)

    def validate(self):
        if self.status not in {"done", "waiting", "failed", "unknown", "retry", "paused"}:
            raise ValueError("Неизвестный результат")
        _check_data(self.data)
        if not isinstance(self.note, str) or len(self.note.encode()) > 4096:
            raise ValueError("Слишком длинное сообщение")
        if self.status == "waiting" and (
            not isinstance(self.delay, (int, float)) or not 1 <= self.delay <= 86400
        ):
            raise ValueError("Повторная проверка должна быть назначена в пределах суток")
