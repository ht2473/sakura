"""Проба на синтетических данных. Рабочие поручения не запускаются и не меняются."""
from __future__ import annotations

import asyncio
import tempfile
from pathlib import Path

import config
from sakura_core import device_check, owner_memory
from sakura_core.autonomy import Outcome, Queue, Step

_busy = False


def _document(ext):
    from sakura_core import documents, file_reader
    from sakura_core.file_generator import validate_generated

    marker = "Сакура 6184"
    raw = documents.render(ext, "Проверка", body=marker)
    validate_generated(raw, ext)
    # Прямое чтение разрешено только для созданного здесь образца без ввода пользователя.
    content = file_reader.extract(ext, raw)
    return marker in "\n".join(documents.lines(content["body"], content["rows"]))


def _documents():
    ready, failed = [], []
    for ext in ("docx", "xlsx", "pptx", "pdf"):
        try:
            ok = _document(ext)
        except Exception:  # noqa: BLE001 — сбой одного формата не скрывает остальные
            ok = False
        (ready if ok else failed).append(ext.upper())
    lines = []
    if ready:
        lines.append("Создала и прочитала контрольный текст — " + ", ".join(ready) + ".")
    if failed:
        lines.append("Не прошли проверку — " + ", ".join(failed) + ". Проверь библиотеки документов и шрифт PDF.")
    return "\n".join(lines)


async def _queue():
    from sakura_core.errands import queue

    work = queue().path.parent
    if not work.is_dir():
        return False
    visits = []

    async def probe(job, step):
        visits.append(step.action)
        return Outcome.done({"index": job.index})

    # Проба проверяет и права записи на том же диске. Рабочая БД не открывается.
    with tempfile.TemporaryDirectory(dir=work, prefix=".sakura-probe-") as folder:
        path = Path(folder) / "probe.db"
        first = Queue(path)
        job = await first.submit(1, "Проба", [Step("probe.one"), Step("probe.two")])
        await first.tick(probe)
        if not await first.pause(1, job.id):
            return False
        second = Queue(path)
        if await second.tick(probe) or not await second.resume(1, job.id):
            return False
        done = await second.tick(probe)
        return done.status == "done" and visits == ["probe.one", "probe.two"] and not await second.tick(probe)


async def run(req):
    global _busy
    owner = config.MASTER_ID
    if owner_memory.blocked():
        return "Самодиагностика приостановлена настройками приватности."
    if _busy:
        return "Проверка уже идёт. Дождись её завершения."
    _busy = True
    try:
        try:
            ok = await _queue()
        except Exception:  # noqa: BLE001 — исключение может содержать локальный путь
            ok = False
        queue = ("Пробная очередь — оба шага выполнены по одному разу после паузы и повторного открытия."
                 if ok else "Сбой пробной очереди. Проверь место на диске и право записи в папку базы.")
        documents = await asyncio.to_thread(_documents)
        if owner_memory.blocked() or config.MASTER_ID != owner:
            return "Проверка остановлена."
        try:
            devices = await device_check.inspect_pair(req, detailed=True)
        except Exception:  # noqa: BLE001 — результаты независимых проверок сервера остаются полезны
            devices = "Нет ответа от устройств. Проверь /devices_check."
        profile = await owner_memory.read()
        if owner_memory.blocked() or config.MASTER_ID != owner:
            return "Проверка остановлена."
        context = ("нет данных" if profile is None else "память на паузе" if profile.paused
                   else "включены" if profile.contextual else "выключены")
        return (f"Самодиагностика Сакуры\n\nСервер\n{queue}\n{documents}\nПодсказки по плану дня — {context}."
                f"\n\n{devices}\n\nВручную проверь поиск на тестовой странице, голос в режиме без звонка "
                "и получение пробного документа в Telegram. Проверка не звонит и не отправляет файлы.")
    finally:
        _busy = False
