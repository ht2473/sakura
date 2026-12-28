"""SQLite-очередь для фоновых поручений владельца.

Запись о запуске шага фиксируется до обращения к устройству. После потери
связи автоматический повтор разрешён только для явно отмеченных шагов.
Остановка исключает следующие шаги, но не отменяет уже переданную команду.
"""

from __future__ import annotations

import asyncio
import json
import logging
import math
import sqlite3
import time
import uuid
from contextlib import contextmanager
from dataclasses import replace
from pathlib import Path

from .jobs import Job, Outcome, Step, encode

log = logging.getLogger("sakura.autonomy")
TERMINAL = ("done", "cancelled", "failed", "unknown")
_SCHEMA = """
CREATE TABLE IF NOT EXISTS errands (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    owner TEXT NOT NULL, title TEXT NOT NULL, steps TEXT NOT NULL, request_key TEXT,
    status TEXT NOT NULL, run_at REAL NOT NULL, scheduled REAL NOT NULL,
    interval INTEGER NOT NULL, results TEXT DEFAULT '[]', previous TEXT DEFAULT '[]',
    note TEXT DEFAULT '', pause_requested INTEGER DEFAULT 0, retries INTEGER DEFAULT 0,
    ticket TEXT, lease_until REAL, updated REAL NOT NULL, UNIQUE(owner, request_key)
);
CREATE INDEX IF NOT EXISTS errands_due ON errands(status, run_at);
"""


def _read(row) -> Job | None:
    if not row:
        return None
    return Job(
        id=row["id"], owner=row["owner"], title=row["title"], status=row["status"],
        steps=tuple(Step(**s) for s in json.loads(row["steps"])),
        results=tuple(json.loads(row["results"])), previous=tuple(json.loads(row["previous"])),
        note=row["note"], run_at=row["run_at"], interval=row["interval"],
        pause_requested=bool(row["pause_requested"]),
    )


def _redact(job):
    """По завершении сохраняем только состав плана без исходных запросов."""
    return encode([{"action": s.action, "replayable": s.replayable} for s in job.steps])


class Queue:
    def __init__(self, path, *, timeout=120, clock=time.time):
        if not path or str(path) == ":memory:" or not 0 < timeout <= 3600:
            raise ValueError("Нужны постоянная БД и ограничение времени шага до часа")
        self.path = Path(path)
        self.timeout = timeout
        self.clock = clock

    @contextmanager
    def _db(self, *, write=False):
        self.path.parent.mkdir(parents=True, exist_ok=True)
        db = sqlite3.connect(self.path, timeout=3)
        db.row_factory = sqlite3.Row
        try:
            db.execute("PRAGMA secure_delete=ON")
            db.executescript(_SCHEMA)
            with db:
                if write:
                    db.execute("BEGIN IMMEDIATE")
                yield db
        finally:
            db.close()

    async def submit(self, owner, title, steps, *, run_at=None, interval=0, key=None) -> Job:
        """key (например, id входящего сообщения) защищает от повторной доставки."""
        now = self.clock()
        start = now if run_at is None else float(run_at)
        if not owner or not title.strip() or len(title) > 512 or not math.isfinite(start):
            raise ValueError("Нужны владелец, название и корректное время")
        if key is not None and (not str(key) or len(str(key)) > 256):
            raise ValueError("Некорректный ключ запроса")
        if not 1 <= len(steps) <= 16 or not all(isinstance(s, Step) for s in steps):
            raise ValueError("В плане должно быть от 1 до 16 шагов")
        if not isinstance(interval, int) or (interval and not 60 <= interval <= 31536000):
            raise ValueError("Интервал повтора от минуты до года")
        plan = encode([vars(step) for step in steps])
        return await asyncio.to_thread(
            self._insert, str(owner), title, plan, start, interval,
            None if key is None else str(key), now,
        )

    def _insert(self, owner, title, plan, start, interval, key, now):
        with self._db(write=True) as db:
            existing = db.execute(
                "SELECT * FROM errands WHERE owner=? AND request_key=?", (owner, key)
            ).fetchone()
            if existing:
                return _read(existing)
            # Ограничиваем число сохранённых планов и их результатов на одного владельца.
            db.execute(
                """DELETE FROM errands WHERE id IN (SELECT id FROM errands
                   WHERE owner=? AND status IN (?,?,?,?) ORDER BY updated DESC,id DESC
                   LIMIT -1 OFFSET 100)""", (owner, *TERMINAL)
            )
            count = db.execute(
                "SELECT count(*) FROM errands WHERE owner=? AND status NOT IN (?,?,?,?)",
                (owner, *TERMINAL),
            ).fetchone()[0]
            if count >= 50:
                raise ValueError("Уже есть 50 активных поручений")
            cursor = db.execute(
                """INSERT INTO errands(owner,title,steps,request_key,status,run_at,
                   scheduled,interval,updated) VALUES(?,?,?,?,'queued',?,?,?,?)""",
                (owner, title, plan, key, start, start, interval, now),
            )
            return _read(db.execute("SELECT * FROM errands WHERE id=?", (cursor.lastrowid,)).fetchone())

    async def list(self, owner, limit=10) -> list[Job]:
        def recent():
            with self._db() as db:
                rows = db.execute(
                    """SELECT * FROM errands WHERE owner=? ORDER BY status IN (?,?,?,?),
                       updated DESC, id DESC LIMIT ?""",
                    (str(owner), *TERMINAL, max(0, min(int(limit), 150))),
                )
                return [_read(row) for row in rows]
        return await asyncio.to_thread(recent)

    async def get(self, owner, id) -> Job | None:
        def lookup():
            with self._db() as db:
                return _read(db.execute(
                    "SELECT * FROM errands WHERE owner=? AND id=?", (str(owner), id)
                ).fetchone())
        return await asyncio.to_thread(lookup)

    async def pause(self, owner, id) -> bool:
        return await asyncio.to_thread(self._control, str(owner), id, "pause")

    async def revise(self, owner, id, update, *, resume=False) -> bool:
        """Атомарная правка на паузе. Кнопка выбора может одновременно продолжить план."""
        def edit():
            with self._db(write=True) as db:
                job = _read(db.execute(
                    "SELECT * FROM errands WHERE owner=? AND id=? AND status='paused'", (str(owner), id)
                ).fetchone())
                if not job or not update(job):
                    return False
                plan = encode([vars(step) for step in job.steps])
                db.execute("UPDATE errands SET steps=?,updated=?,note='',status=? WHERE id=?",
                           (plan, self.clock(), "queued" if resume else "paused", id))
                return True

        return await asyncio.to_thread(edit)

    async def resume(self, owner, id) -> bool:
        return await asyncio.to_thread(self._control, str(owner), id, "resume")

    async def cancel(self, owner, id) -> bool:
        return await asyncio.to_thread(self._control, str(owner), id, "cancel")

    async def purge(self, owner, *, active=False) -> int:
        """Удаляет историю владельца. active=True также прекращает будущие шаги."""
        def clear():
            with self._db(write=True) as db:
                return db.execute(
                    "DELETE FROM errands WHERE owner=? AND (? OR status IN (?,?,?,?))",
                    (str(owner), active is True, *TERMINAL),
                ).rowcount
        return await asyncio.to_thread(clear)

    def _control(self, owner, id, action):
        with self._db(write=True) as db:
            job = _read(db.execute(
                "SELECT * FROM errands WHERE owner=? AND id=?", (owner, id)
            ).fetchone())
            if not job or job.status in TERMINAL:
                return False
            status, note, pending = job.status, job.note, False
            if action == "cancel":
                note = "Текущий шаг мог выполниться" if status == "running" else ""
                status = "cancelled"
            elif action == "pause":
                if status == "running":
                    pending = True
                else:
                    status = "paused"
            elif status == "paused":
                status = "queued"
            elif not job.pause_requested:
                return False
            db.execute(
                """UPDATE errands SET status=?,pause_requested=?,note=?,updated=?,
                   steps=COALESCE(?,steps) WHERE id=?""",
                (status, pending, note, self.clock(),
                 _redact(job) if status == "cancelled" else None, id),
            )
            return True

    def _claim(self, owner):
        now = self.clock()
        with self._db(write=True) as db:
            row = db.execute(
                """SELECT * FROM errands WHERE (? IS NULL OR owner=?) AND
                   ((status IN ('queued','waiting') AND run_at<=?)
                    OR (status='running' AND lease_until<=?))
                   ORDER BY run_at,id LIMIT 1""", (owner, owner, now, now),
            ).fetchone()
            if not row:
                return None, None
            if row["status"] == "running":
                return self._advance(db, row, None), None
            ticket = uuid.uuid4().hex
            db.execute(
                """UPDATE errands SET status='running',ticket=?,lease_until=?,updated=?
                   WHERE id=?""", (ticket, now + self.timeout + 15, now, row["id"])
            )
            return replace(_read(row), status="running"), ticket

    def _finish(self, id, ticket, outcome):
        with self._db(write=True) as db:
            # Старый обработчик не может изменить отменённую или заново взятую задачу.
            row = db.execute(
                "SELECT * FROM errands WHERE id=? AND status='running' AND ticket=?",
                (id, ticket),
            ).fetchone()
            if row:
                return self._advance(db, row, outcome)
            return None

    def _advance(self, db, row, outcome):
        now = self.clock()
        job = _read(row)
        retries = row["retries"]
        if outcome is None or outcome.status == "retry":
            cause = outcome.note if outcome else "Шаг прервался"
            if not job.steps[job.index].replayable:
                outcome = Outcome.unknown("Нет подтверждения действия. Повтор остановлен")
            elif retries >= 2:
                outcome = Outcome.fail(f"{cause}. Исчерпаны три попытки")
            else:
                retries += 1
                outcome = Outcome.wait(f"{cause}. Попытка {retries + 1} из 3 через {5 * retries} с",
                                       delay=5 * retries)
        status = outcome.status
        results, previous = job.results, job.previous
        start, scheduled = now, row["scheduled"]
        if status == "waiting":
            start += outcome.delay
        elif status == "done":
            retries = 0
            results += (outcome.data,)
            if len(results) < len(job.steps):
                status = "queued"
        report = replace(job, status=status, results=results, note=outcome.note, run_at=start)
        if status == "done" and job.interval:
            # Сохраняем исходное расписание без серии запусков после простоя.
            scheduled += (max(0, (now - scheduled) // job.interval) + 1) * job.interval
            start, status, previous, results = scheduled, "queued", results, ()
        if job.pause_requested and status not in TERMINAL:
            status = "paused"
        db.execute(
            """UPDATE errands SET status=?,run_at=?,scheduled=?,results=?,previous=?,
               note=?,retries=?,updated=?,pause_requested=0,ticket=NULL,lease_until=NULL,
               steps=COALESCE(?,steps)
               WHERE id=?""",
            (status, start, scheduled, encode(results), encode(previous), outcome.note,
             retries, now, _redact(job) if status in TERMINAL else None, job.id),
        )
        return replace(report, pause_requested=False,
                       status=report.status if report.status in TERMINAL else status)

    async def tick(self, execute, on_update=None, *, owner=None) -> Job | None:
        """Один шаг. Уведомляем о завершении запуска после фиксации результата в БД."""
        job, ticket = await asyncio.to_thread(self._claim, None if owner is None else str(owner))
        if ticket:
            try:
                async with asyncio.timeout(self.timeout):
                    outcome = await execute(job, job.steps[job.index])
                if not isinstance(outcome, Outcome):
                    raise TypeError("Нет подтверждённого результата")
                outcome.validate()
            except asyncio.CancelledError:
                await asyncio.to_thread(self._finish, job.id, ticket, None)
                raise
            except Exception as exc:  # noqa: BLE001 — ошибка устройства не должна остановить очередь
                log.warning("Сбой шага поручения %s (%s)", job.id, type(exc).__name__)
                outcome = None
            job = await asyncio.to_thread(self._finish, job.id, ticket, outcome)
        if on_update and job and job.status in TERMINAL:
            try:
                async with asyncio.timeout(30):
                    await on_update(job)
            except Exception as exc:  # noqa: BLE001 — повтор уведомления может привести к дублю
                log.warning("Не удалось сообщить результат поручения %s (%s)", job.id, type(exc).__name__)
        return job

    async def run(self, execute, on_update=None, poll=2, *, owner=None):
        """Запускать в фоновой задаче сервиса. Отмена через Task.cancel()."""
        while True:
            try:
                if await self.tick(execute, on_update, owner=owner):
                    continue
            except (OSError, sqlite3.Error):
                log.warning("Хранилище поручений недоступно")
            await asyncio.sleep(max(0.1, poll))
