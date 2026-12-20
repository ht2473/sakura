import asyncio
from datetime import date, datetime, timedelta, timezone
from unittest.mock import AsyncMock

import pytest

from modules import proactive as policy, state, tasks
from sakura_core import initiative, proactive as loop
from sakura_core.send import send_as_conversation, split_tg


@pytest.mark.parametrize("size", [801, 4096, 4097, 12600])
def test_one_message_unless_transport_limit(size):
    text = ("Строка. " * 70 + "\n\nЗадача. ") if size == 801 else "д" * size
    bot = AsyncMock()
    asyncio.run(send_as_conversation(bot, 1, 2, text))
    messages = [c.args[1] for c in bot.send_message.await_args_list]
    assert len(messages) == (size + 4095) // 4096
    assert "".join(messages).strip() == text.strip()
    bot.send_chat_action.assert_not_called()


def test_markup_last_and_line_boundaries():
    text = "г" * 2800 + "\n" + "д" * 2100
    assert "".join(split_tg(text)) == text and split_tg(text)[0].endswith("\n")
    bot = AsyncMock()
    asyncio.run(send_as_conversation(bot, 1, 2, text, reply_markup="last"))
    first, last = bot.send_message.await_args_list
    assert not first.kwargs and last.kwargs == {"reply_markup": "last"}


@pytest.mark.parametrize("change", ["done", "renamed", "rescheduled", "removed"])
def test_changed_task_is_not_delivered(tmp_path, monkeypatch, change):
    monkeypatch.setattr(tasks, "TASKS_FILE", str(tmp_path / "tasks.json"))
    monkeypatch.setattr(loop, "available", AsyncMock(return_value=True))
    item = tasks.add_task("Завершить отчёт", str(date.today()), "00:00")
    event = next(loop._tasks())
    if change == "done":
        tasks.complete_task(item["id"])
    elif change == "removed":
        tasks.save_tasks([])
    else:
        item["text" if change == "renamed" else "due_time"] = "23:59"
        tasks.save_tasks([item])
    send = AsyncMock()
    assert asyncio.run(loop._deliver(event, send)) == "deferred"
    send.assert_not_awaited()


def test_live_device_overrides_stale_offline_flag(tmp_path, monkeypatch):
    monkeypatch.setattr(policy, "PROACTIVE_FILE", str(tmp_path / "policy.json"))
    monkeypatch.setattr("modules.vps_monitor.get_metrics", lambda: {})
    monkeypatch.setattr("modules.steam_integration.get_current_session", lambda: None)
    old = (datetime.now(timezone.utc) - timedelta(hours=1)).isoformat()
    device = {"phone": {"last_seen": old, "online": False}}
    monkeypatch.setattr(state, "connected_devices", {"phone": object()})
    assert policy.get_fact_trigger(device)[0] is None
    state.connected_devices.clear()
    assert policy.get_fact_trigger({"phone": {"last_seen": old}})[0] is None
    assert policy.get_fact_trigger(device)[0] == "monitor_device"


def test_finished_scenario_is_not_a_morning_prompt():
    assert not initiative.open_summary("Проблема с принтером. Принтер починили.")
    assert not initiative.open_summary("Представь, что я потерял отчёт.")
    assert initiative.open_summary("Принтер починили. Вопрос с доставкой не решён.") == "Вопрос с доставкой не решён."
