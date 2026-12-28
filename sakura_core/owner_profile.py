"""Локальные предпочтения владельца. В счётчики попадает только день и вид действия."""

from __future__ import annotations

import json
import re
import sqlite3
import uuid
from contextlib import closing
from dataclasses import asdict, dataclass, field
from datetime import date
from pathlib import Path

from memory import db

PERIODS = {"morning": "утром", "day": "днём", "evening": "вечером"}
KINDS = {"daily": "сводка дня", "health": "нагрузка на ПК",
         "project": "вернуться к проекту",
         "docs": "список названий документов", "app": "любимое приложение"}
DEVICE = re.compile(r"[a-zA-Z0-9][a-zA-Z0-9_.-]{0,63}")
_PRIVATE = re.compile(
    r"парол|секрет|токен|пин[ -]?код|ключ[аи]?\b|паспорт|кошел[ье]|seed|password|"
    r"secret|private|api[ -]?key|token|creds?|credential|cookie|auth[ -]?key|sk-|ghp-|"
    r"\b(?:отправь|пришли|пошли|позвони|напиши|удали|запусти|открой|скачай|выполни|pin|код)\b"
    r"|(?:[0-9][ -]*){5}|[a-z0-9]{21}", re.IGNORECASE,
)


def safe(value, limit):
    """Короткая подпись или описание, без путей, контактов и управляющего синтаксиса."""
    return (isinstance(value, str) and 2 <= len(value) <= limit
            and bool(re.fullmatch(r"[а-яёa-z0-9][а-яёa-z0-9 -]*", value, re.IGNORECASE))
            and bool(re.search("[а-яёa-z]", value, re.IGNORECASE))
            and not _PRIVATE.search(value) and not re.search(r"\b[a-z0-9-]{17,}\b", value, re.IGNORECASE))


def period(now):
    if 7 <= now.hour < 12:
        return "morning"
    if 12 <= now.hour < 17:
        return "day"
    if 17 <= now.hour < 22:
        return "evening"
    return ""


@dataclass
class Profile:
    paused: bool = False
    learning: bool = False
    revision: str = ""
    pc: str = ""
    phone: str = ""
    app: str = ""
    docs: dict[str, str] = field(default_factory=dict)
    habits: dict[str, str] = field(default_factory=dict)
    days: dict[str, list[int]] = field(default_factory=dict)
    quiet: dict[str, int] = field(default_factory=dict)
    projects: dict[str, dict[str, str]] = field(default_factory=dict)
    active: str = ""
    backlog: dict[str, list[str]] = field(default_factory=dict)
    due: dict[str, int] = field(default_factory=dict)
    contextual: bool = False

    def __post_init__(self):
        slots = {f"{part}:{kind}" for part in PERIODS for kind in KINDS}
        if (not isinstance(self.projects, dict) or len(self.projects) > 8
                or (self.active != "" and self.active not in self.projects)
                or any(not safe(name, 30) or not isinstance(item, dict)
                       or not safe(item.get("topic"), 100)
                       or any(k not in {"topic", "progress", "next"} or not safe(v, 100)
                              for k, v in item.items()) for name, item in self.projects.items())):
            raise ValueError("Повреждены данные проекта")
        if (not isinstance(self.backlog, dict) or not isinstance(self.due, dict)
                or any(name not in self.projects or not isinstance(items, list) or len(items) > 6
                       or any(not safe(value, 100) for value in items) for name, items in self.backlog.items())
                or any(name not in self.projects or type(day) is not int or not 1 <= day <= date.max.toordinal()
                       for name, day in self.due.items())):
            raise ValueError("Повреждён список шагов проекта")
        if (type(self.paused) is not bool or type(self.learning) is not bool
                or type(self.contextual) is not bool
                or not isinstance(self.revision, str)
                or any(name != "" and not DEVICE.fullmatch(name) for name in (self.pc, self.phone))
                or (self.app != "" and not safe(self.app, 60))
                or len(self.docs) > 12 or any(not safe(k, 30) or not safe(v, 100) for k, v in self.docs.items())
                or any(k not in PERIODS or v not in KINDS for k, v in self.habits.items())
                or any(k not in slots | {"day:context"} or type(v) is not int for k, v in self.quiet.items())
                or any(k not in slots or not isinstance(v, list) or len(v) > 15
                       or any(type(day) is not int for day in v) for k, v in self.days.items())):
            raise ValueError("Повреждён профиль владельца")

    def observe(self, kind, now):
        part = period(now)
        if self.paused or not self.learning or not part or kind not in KINDS:
            return False
        today = now.date().toordinal()
        slot = f"{part}:{kind}"
        if today in self.days.get(slot, []):
            return False
        self.days = {k: [d for d in values if today - 14 <= d <= today]
                     for k, values in self.days.items()}
        self.days.setdefault(slot, []).append(today)
        return True

    def due_soon(self, now):
        day = self.due.get(self.active)
        return day is not None and -1 <= day - now.date().toordinal() <= 2

    def choices(self, now):
        part = period(now)
        if self.paused or not part:
            return []
        today = now.date().toordinal()
        choices = []
        explicit = self.habits.get(part)
        for kind in KINDS:
            slot = f"{part}:{kind}"
            days = self.days.get(slot, [])
            if self.quiet.get(slot, 0) > today or today in days:
                continue
            recent = [day for day in days if today - 14 <= day < today]
            if not explicit and kind == "project" and self.due_soon(now):
                choices.append((100, kind))
            elif explicit == kind or (not explicit and self.learning and len(recent) >= 3):
                # Сравниваем будни с буднями, выходные с выходными. Новых данных не собираем.
                same = sum(((day - 1) % 7 < 5) == (now.weekday() < 5) for day in recent)
                choices.append((len(recent) + same, kind))
        return [kind for _, kind in sorted(choices, reverse=True)]


def transact(owner, edit=None, *, create=False, clear=False):
    """Короткие транзакции из рабочего потока. Пустое чтение не создаёт БД."""
    if not owner or not db.DB_PATH or str(db.DB_PATH) == ":memory:":
        raise ValueError("Нет постоянного хранилища владельца")
    path = Path(str(db.DB_PATH) + ".owner.db")
    if not path.exists():
        if not create:
            return Profile()
        path.parent.mkdir(parents=True, exist_ok=True)
    with closing(sqlite3.connect(path, timeout=1)) as conn, conn:
        conn.execute("PRAGMA secure_delete=ON")
        if create:
            conn.execute("CREATE TABLE IF NOT EXISTS profiles(owner INTEGER PRIMARY KEY, data TEXT NOT NULL)")
        if clear:
            conn.execute("DELETE FROM profiles WHERE owner=?", (owner,))
            return Profile()
        if edit:
            conn.execute("BEGIN IMMEDIATE")
        row = conn.execute("SELECT data FROM profiles WHERE owner=?", (owner,)).fetchone()
        profile = Profile(**json.loads(row[0])) if row else Profile()
        if edit and edit(profile):
            if create:
                profile.revision = uuid.uuid4().hex
            data = json.dumps(asdict(profile), separators=(",", ":"), ensure_ascii=False)
            conn.execute("INSERT OR REPLACE INTO profiles(owner,data) VALUES(?,?)", (owner, data))
        return profile
