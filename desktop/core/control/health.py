"""Короткое измерение загрузки ПК. Не читает заголовки окон, аргументы запуска и пути."""
from __future__ import annotations

import os
import re
import time

from desktop.core import results as R
from desktop.core.control.document_text import PRIVATE_NAME, PRIVATE_TEXT

GIB = 1024**3
_NAME = re.compile(r"[A-Za-zА-Яа-яЁё0-9][A-Za-zА-Яа-яЁё0-9_ .()-]{0,40}\.[Ee][Xx][Ee]")


def _sample(psutil):
    by_id = {}
    for process in psutil.process_iter():
        try:
            row = process.as_dict(attrs=["name", "create_time", "cpu_times", "memory_info"])
        except (OSError, psutil.Error):
            continue
        name = row["name"] or ""
        if (not _NAME.fullmatch(name) or PRIVATE_NAME.search(name)
                or PRIVATE_TEXT.search(name) or row["create_time"] is None):
            continue
        cpu = row["cpu_times"]
        rss = row["memory_info"]
        # PID может быть повторно использован между двумя замерами.
        identity = process.pid, row["create_time"], name.lower()
        by_id[identity] = ((cpu.user + cpu.system) if cpu else None, rss.rss if rss else 0)
    return by_id


def _top(before, after, duration, count):
    memory, cpu_time = {}, {}
    for key, (seconds, rss) in after.items():
        name = key[-1]
        memory[name] = memory.get(name, 0) + rss
        previous = before.get(key, (None,))[0]
        if seconds is not None and previous is not None and seconds > previous:
            cpu_time[name] = cpu_time.get(name, 0) + seconds - previous
    notes = []
    if cpu_time and duration > 0 and count:
        name = max(cpu_time, key=cpu_time.get)
        usage = cpu_time[name] * 100 / duration / count
        if usage >= 1:
            notes.append(f"По ЦП лидирует {name} (около {min(100, usage):.0f}%).")
    if memory and max(memory.values()) >= 1024**2:
        name = max(memory, key=memory.get)
        notes.append(f"По памяти — {name} ({memory[name] / 1024**2:.0f} МиБ по RSS).")
    return notes


def diagnose():
    import psutil

    before = _sample(psutil)
    started = time.monotonic()
    cpu = psutil.cpu_percent(interval=1.0)
    duration = time.monotonic() - started
    after = _sample(psutil)
    ram = psutil.virtual_memory()
    notes = [f"За секунду ЦП загружен на {cpu:.0f}%. Занято {ram.percent:.0f}% памяти,"
             f" доступно {ram.available / GIB:.1f} ГиБ."]
    warnings = []
    if cpu >= 85:
        warnings.append("высокая нагрузка на ЦП")
    if ram.percent >= 90:
        warnings.append("нехватка памяти")
    try:
        disk = psutil.disk_usage(os.getenv("SystemDrive", "C:") + "\\" if os.name == "nt" else "/")
        notes.append(f"На системном диске свободно {disk.free / GIB:.1f} ГиБ.")
        if disk.free < 5 * GIB:
            warnings.append("мало места на диске")
    except (OSError, psutil.Error):
        notes.append("Не удалось проверить диск.")
    notes.extend(_top(before, after, duration, psutil.cpu_count()))
    if warnings:
        notes.append("Возможные причины замедления — " + ", ".join(warnings) + ".")
    else:
        notes.append("Явной перегрузки за этот замер не видно. Повтори проверку во время задержки.")
    return R.done(" ".join(notes)[:480])
