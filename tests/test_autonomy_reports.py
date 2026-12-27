from dataclasses import replace
from datetime import UTC, datetime, time, timedelta

import pytest

import config
from modules import tasks, vps_monitor
from sakura_core.autonomy.reports import MSK, snapshot
from sakura_core.schedule.parse import Lesson
from sakura_core.schedule.store import get_store

NOW = datetime(2026, 12, 31, 0, 15, tzinfo=MSK)
LESSON = Lesson(NOW.date(), time(8), time(10), "А", "Физика", "301", "lecture", "Лекция", "")


@pytest.fixture(autouse=True)
def isolate(tmp_path, monkeypatch):
    monkeypatch.setattr(tasks, "TASKS_FILE", str(tmp_path / "tasks.json"))
    monkeypatch.setattr(config, "SCHEDULE_STALE_DAYS", 7)
    monkeypatch.setattr(vps_monitor, "_current", {})


def store(lessons, stamp=NOW):
    get_store().replace(lessons, now=stamp, source="local", changes=[])


def test_missing_sources():
    text = snapshot("daily", now=NOW)["text"]
    assert "Расписание недоступно" in text and "Занятий нет" not in text
    assert "Список задач недоступен" in text and "показатели недоступны" in text
    with pytest.raises(ValueError):
        snapshot("other")


def test_daily_handles_moscow_midnight_and_deadlines(monkeypatch):
    store([LESSON, replace(LESSON, date=NOW.date() + timedelta(days=1), subject="Защита")])
    tasks.save_tasks([
        {"text": "Сделано", "done": True},
        {"text": "Перезвонить"},
        {"text": "Проверить", "due_date": "2026-12-31"},
        {"text": "Диплом", "due_date": "2026-12-31", "due_time": "00:05"},
    ])
    before = tasks.load_tasks()
    monkeypatch.setattr(vps_monitor, "_current", {"ts": NOW.timestamp(), "cpu": 5, "ram": 20, "disk": 44})
    text = snapshot("daily", now=NOW.astimezone(UTC))["text"]
    assert "31.12.2026" in text and "Физика" in text and "Защита" not in text
    assert "Сделано" not in text and "00:05 (просрочено)" in text
    assert text.index("Диплом") < text.index("Проверить") < text.index("Перезвонить")
    assert "память 20%" in text
    assert tasks.load_tasks() == before


def test_stale_data(monkeypatch):
    store([LESSON], stamp=(NOW - timedelta(days=9)).replace(tzinfo=None))
    monkeypatch.setattr(vps_monitor, "_current", {"ts": NOW.timestamp() - 181})
    text = snapshot("daily", now=NOW)["text"]
    assert "Данные устарели" in text and "показатели устарели" in text
    assert "только часть недели" in snapshot("schedule", now=NOW)["text"]


def test_schedule_ignores_fetch_timestamp_row_order_and_outside_week():
    last = replace(LESSON, date=NOW.date() + timedelta(days=6), subject="Математика")
    outside = replace(LESSON, date=NOW.date() + timedelta(days=7), subject="Дизайн")
    store([LESSON, last, outside], stamp=NOW - timedelta(hours=4))
    expected = snapshot("schedule", now=NOW)
    assert "Математика" in expected["text"] and "Дизайн" not in expected["text"]
    assert expected["text"].index("Физика") < expected["text"].index("Математика")
    store([replace(outside, room="222"), last, LESSON])
    assert snapshot("schedule", now=NOW) == expected
    store([replace(LESSON, room="123"), last])
    assert snapshot("schedule", now=NOW)["fingerprint"] != expected["fingerprint"]


def test_bounded_but_detects_change_in_omitted_rows():
    lessons = [replace(LESSON, subject=f"{i:04d} " + "ф" * 150) for i in range(70)]
    store(lessons)
    expected = snapshot("schedule", now=NOW)
    assert len(expected["text"]) <= 2900 and "Ещё строк" in expected["text"]
    lessons[-1] = replace(lessons[-1], room="777")
    store(lessons)
    actual = snapshot("schedule", now=NOW)
    assert actual["fingerprint"] != expected["fingerprint"] and actual["text"] == expected["text"]
    tasks.save_tasks([{"text": "Задача" * 2000}])
    text = snapshot("daily", now=NOW)["text"]
    assert len(text) <= 2900 and "Сервер" in text


def test_deadlines_include_overdue_and_horizon_ignore_completed_and_unscheduled():
    tasks.save_tasks([
        {"text": "Вчера", "due_date": "2026-12-30"},
        {"text": "Сегодня", "due_date": "2026-12-31"},
        {"text": "Край", "due_date": "2027-01-01", "due_time": "00:15"},
        {"text": "Дальше", "due_date": "2027-01-01", "due_time": "00:16"},
        {"text": "Готово", "due_date": "2026-12-01", "done": True},
        {"text": "Без даты"},
    ])
    before = tasks.load_tasks()
    report = snapshot("deadlines", now=NOW)
    assert report["alert"] is True
    text = report["text"]
    assert "30.12.2026 (просрочено)" in text and "Сегодня" in text and "Край" in text
    assert "Дальше" not in text and "Готово" not in text and "Без даты" not in text
    assert tasks.load_tasks() == before
    tasks.save_tasks(before[::-1])
    assert snapshot("deadlines", now=NOW + timedelta(seconds=20)) == report
    later = snapshot("deadlines", now=NOW + timedelta(minutes=1))
    assert "Дальше" in later["text"] and later["fingerprint"] != report["fingerprint"]


def test_deadline_crossing_and_empty_state():
    unavailable = snapshot("deadlines", now=NOW)
    assert unavailable["alert"] is False and "недоступен" in unavailable["text"]
    tasks.save_tasks([{"text": "Защита", "due_date": "2026-12-31", "due_time": "08:00"}])
    first = snapshot("deadlines", now=NOW)
    assert first == snapshot("deadlines", now=NOW.replace(hour=6))
    overdue = snapshot("deadlines", now=NOW.replace(hour=9))
    assert overdue["fingerprint"] != first["fingerprint"]
    assert "просрочено" in overdue["text"]
    tasks.save_tasks([])
    assert snapshot("deadlines", now=NOW)["alert"] is False
