"""Offline delivery, deferral and recovery at the real tick boundary."""
import asyncio
from datetime import date, datetime, timedelta, timezone
from unittest.mock import AsyncMock, Mock

import pytest

from modules import calendar_module, capsules, proactive as policy, reminders, tasks, vps_monitor
from sakura_core import llm, proactive as loop
from sakura_core.callbacks import make_reminder_cb


@pytest.fixture(autouse=True)
def isolate(monkeypatch, tmp_path):
    from sakura_core import initiative
    monkeypatch.setattr(initiative, "_blocked", {})
    monkeypatch.setattr(policy, "PROACTIVE_FILE", str(tmp_path / "policy.json"))
    monkeypatch.setattr(tasks, "TASKS_FILE", str(tmp_path / "tasks.json"))
    monkeypatch.setattr(reminders, "REMINDERS_FILE", str(tmp_path / "timers.json"))
    monkeypatch.setattr(reminders, "_reminder_callback", None)
    monkeypatch.setattr(loop, "_failures", {})
    monkeypatch.setattr(loop, "_reply_proactive", AsyncMock())
    monkeypatch.setattr(loop, "available", AsyncMock(return_value=True))
    monkeypatch.setattr(calendar_module, "get_upcoming_events", lambda **kw: [])
    monkeypatch.setattr(loop, "_facts", lambda: ())
    monkeypatch.setattr(loop, "_notes", lambda: ())
    monkeypatch.setattr(loop, "_milestones", lambda: ())
    monkeypatch.setattr(capsules, "get_due_capsules", lambda: [])
    monkeypatch.setattr(capsules, "get_due_sakura_capsules", lambda: [])
    monkeypatch.setattr(llm, "generate", AsyncMock(return_value=""))


def run(send):
    return asyncio.run(loop.tick(send))


def test_quiet_then_failed_receipts_then_recovery(monkeypatch):
    item = tasks.add_task("Проверить отчёт", str(date.today()), "00:00")
    send = AsyncMock(side_effect=[None, TimeoutError(), False, True])
    loop.available.return_value = False
    assert run(send) == "quiet"
    send.assert_not_awaited()
    loop.available.return_value = True
    for attempt in range(1, 4):
        assert run(send) == "retry"
        assert not tasks.load_tasks()[0]["notified"]
        assert not policy.load_state().get("receipts")
        assert run(send) == "idle"
        key, = loop._failures
        assert loop._failures[key][0] == attempt
        loop._failures[key] = (attempt, 0)
    assert run(send) == "sent"
    assert item["text"] in send.await_args.args[0]
    assert tasks.load_tasks()[0]["notified"]
    assert run(send) == "idle"
    llm.generate.assert_not_awaited()


def test_source_write_failure_repaired_without_second_send(monkeypatch):
    tasks.add_task("Тест", str(date.today()), "00:00")
    send = AsyncMock(return_value=True)
    with monkeypatch.context() as m:
        m.setattr(tasks, "mark_notified", Mock(side_effect=OSError()))
        with pytest.raises(OSError):
            run(send)
    assert run(send) == "idle"
    assert tasks.load_tasks()[0]["notified"]
    send.assert_awaited_once()


def test_calendar_two_events_and_changing_countdown(monkeypatch):
    start = (datetime.now(timezone.utc) + timedelta(minutes=11)).isoformat()
    rows = [dict(start=start, summary="Встреча", event_id=id_) for id_ in ("a", "b")]
    monkeypatch.setattr(calendar_module, "get_upcoming_events", lambda **kw: rows)
    send = AsyncMock(return_value=True)
    assert run(send) == "sent"
    assert run(send) == "sent"
    monkeypatch.setattr(calendar_module, "get_urgent_events",
                        lambda: [dict(row, minutes_left=4) for row in rows])
    assert run(send) == "idle"
    llm.generate.assert_not_awaited()


def test_monitor_commits_only_on_delivery(monkeypatch):
    monkeypatch.setattr(vps_monitor, "get_metrics", lambda: {"disk": 93})
    for _ in range(2):
        pending = {}
        assert policy.get_fact_trigger({}, pending=pending)[0] == "monitor_disk"
        assert not policy.load_state().get("monitor_state")
    policy.mark_sent("monitor_disk", monitor=pending)
    assert policy.load_state()["monitor_state"]["disk_sent"] == 93
    assert policy.get_fact_trigger({}, pending={})[0] != "monitor_disk"


@pytest.mark.parametrize("reply", ["Вот что нашла!", "", TimeoutError()])
def test_capsule_preserves_literal_text_and_survives_no_model(monkeypatch, reply):
    monkeypatch.setattr(policy, "can_send_message", lambda **kw: True)
    monkeypatch.setattr(capsules, "get_due_capsules", lambda: [{"id": 5, "text": "код 77"}])
    opened = Mock()
    monkeypatch.setattr(capsules, "mark_opened", opened)
    llm.generate.side_effect = [reply]
    send = AsyncMock(return_value=True)
    assert run(send) == "sent"
    assert "код 77" in send.await_args.args[0]
    assert "код 77" not in llm.generate.await_args.args[0]
    opened.assert_called_once_with(5)


def test_quiet_during_generation(monkeypatch):
    monkeypatch.setattr(policy, "can_send_message", lambda **kw: True)
    monkeypatch.setattr(capsules, "get_due_capsules", lambda: [{"id": 5, "text": "текст"}])
    opened = Mock()
    monkeypatch.setattr(capsules, "mark_opened", opened)
    loop.available.side_effect = [True, True, False]
    send = AsyncMock()
    assert run(send) == "deferred"
    send.assert_not_awaited()
    opened.assert_not_called()


def test_optional_events_respect_busy(monkeypatch):
    policy.save_state(dict(policy.load_state(), master_status="busy"))
    monkeypatch.setattr(capsules, "get_due_capsules", lambda: [{"id": 7, "text": "текст"}])
    assert run(AsyncMock()) == "idle"
    llm.generate.assert_not_awaited()


def test_timer_retry_preserves_concurrent_addition_and_voice_is_optional():
    reminders.add_reminder("первый", -1)
    telegram = AsyncMock(side_effect=[TimeoutError(), None, True])
    async def voice(*args, **kwargs):
        reminders.add_reminder("второй", 600)
        raise TimeoutError()
    cb = asyncio.run(make_reminder_cb(lambda: (object(), "pc"), voice, telegram, lambda: "ok"))
    reminders.set_callback(cb)
    for count in (1, 2):
        asyncio.run(reminders.check_due())
        row, = reminders._load()
        assert not row["fired"] and row["attempts"] == count
        asyncio.run(reminders.check_due())
        assert telegram.await_count == count
        reminders._save([dict(row, retry_at=0)])
    asyncio.run(reminders.check_due())
    first, second = reminders._load()
    assert first["fired"] and not second["fired"]
    assert first["id"] != second["id"]


def test_milestone_is_not_consumed_on_inspection(monkeypatch):
    from modules import relationship as rel
    store = {}
    monkeypatch.setattr(rel, "_get", store.get)
    monkeypatch.setattr(rel, "_set", store.__setitem__)
    monkeypatch.setattr(rel, "get_relationship_age_days", lambda: 102)
    item = rel.check_milestone()
    assert item["days"] == 100
    assert rel.check_milestone() == item and not store
    rel.mark_milestone(item["days"])
    assert rel.check_milestone() is None


def test_two_reconnecting_devices_share_generation(monkeypatch):
    from sakura_core import ws_protocol as ws
    monkeypatch.setattr(policy, "can_send_message", lambda **kw: True)
    bot = AsyncMock()
    ask = AsyncMock()
    llm.generate.return_value = "Привет"
    ctx = dict(ask_gemini=ask, bot=bot)
    done = Mock()
    async def reconnect():
        await asyncio.gather(*(ws._optional_message(ctx, "greeting", lambda: "prompt", done)
                               for _ in range(2)))
    asyncio.run(reconnect())
    ask.assert_not_awaited()
    llm.generate.assert_awaited_once()
    bot.send_message.assert_awaited_once()
    done.assert_called_once()
    assert not llm.generate.await_args.kwargs.get("tools")


def test_morning_waits_for_receipt(monkeypatch):
    from modules import reflection
    from memory import db
    monkeypatch.setattr(policy, "can_send_message", lambda **kw: True)
    monkeypatch.setattr(db, "get_self_context", lambda: "")
    monkeypatch.setattr(reflection, "_llm_generate", AsyncMock(side_effect=["", "утро", "утро"]))
    monkeypatch.setattr(reflection, "load_reflection_state", dict)
    save = Mock()
    monkeypatch.setattr(reflection, "save_reflection_state", save)
    bot = AsyncMock()
    bot.send_message.side_effect = [None, True]
    for _ in range(3):
        save.assert_not_called()
        asyncio.run(reflection.run_morning_summary(bot, 1, lambda: "вчера"))
    save.assert_called_once()
    assert policy.load_state()["last_topic"] == "morning"


def test_health_cooldown_starts_on_receipt(monkeypatch):
    from modules import evening_pulse as health
    state = {}
    monkeypatch.setattr(health, "_load", state.copy)
    monkeypatch.setattr(health, "_save", state.update)
    for _ in range(2):
        assert health.check_pc_health({"battery": 5, "plugged": False})["severity"] == "critical"
        assert not state
    health.mark_health_alert()
    assert health.check_pc_health({"battery": 5, "plugged": False}) is None
