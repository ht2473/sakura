import asyncio
from datetime import datetime, time, timedelta
from types import SimpleNamespace
from unittest.mock import AsyncMock

import pytest
from aiogram.methods import SendMessage

import config
from modules import proactive as policy
from modules import tasks
from sakura_core import (
    chat_hooks,
    errands,
    experience,
    job_delivery,
    job_devices,
    proactive,
)
from sakura_core import personal_hints as hints
from sakura_core.job_requests import MOSCOW, Request
from sakura_core.preparation import suggestions
from sakura_core.schedule.parse import Lesson
from sakura_core.schedule.store import get_store

OWNER = 753
NOW = datetime(2026, 12, 14, 11, 0, tzinfo=MOSCOW)
ECON = Lesson(NOW.date(), time(12), time(13), "A", "Экономика", "", "seminar", "Семинар", "")


def lesson(item=ECON, stamp=NOW):
    get_store().replace([item], now=stamp, source="local", changes=[])


def task(text, due=None, done=False):
    return {"text": text, "due_date": str(NOW.date()), "due_time": due, "done": done}


@pytest.fixture
def env(tmp_path, monkeypatch):
    monkeypatch.setattr(config, "MASTER_ID", OWNER)
    monkeypatch.setattr(config, "SCHEDULE_STALE_DAYS", 7)
    monkeypatch.setattr(tasks, "TASKS_FILE", str(tmp_path / "tasks.json"))
    monkeypatch.setattr(policy, "PROACTIVE_FILE", str(tmp_path / "proactive.json"))
    monkeypatch.setattr(hints, "_pending", {})
    monkeypatch.setattr(hints, "_retry_after", 0)
    monkeypatch.setattr(hints, "datetime", SimpleNamespace(now=lambda zone: NOW))
    monkeypatch.setattr(hints, "time", SimpleNamespace(time=NOW.timestamp, monotonic=lambda: 1))
    monkeypatch.setattr(proactive, "optional_allowed", AsyncMock(return_value=True))
    monkeypatch.setattr(proactive, "_optional_lock", asyncio.Lock())
    monkeypatch.setattr(hints.db, "write_gate_open", lambda: True)
    monkeypatch.setattr(errands, "blocked", lambda: False)
    monkeypatch.setattr(errands, "handle", AsyncMock(return_value=("Приняла", [])))
    monkeypatch.setattr(experience, "background_styles", set)
    monkeypatch.setattr(job_devices, "_peers", {})
    monkeypatch.setattr(job_devices, "is_master_device", lambda name: name.startswith("pc"))
    pc = connect("pc")
    owner = SimpleNamespace(id=OWNER)
    message = SimpleNamespace(message_id=7, chat=SimpleNamespace(type="private", id=OWNER),
                              from_user=owner, answer=AsyncMock())
    bot = SimpleNamespace(send_message=AsyncMock(return_value=message))
    call = SimpleNamespace(from_user=owner, message=message, answer=AsyncMock())
    lesson()
    tasks.save_tasks([task("Защита курсовой по экономике")])
    return SimpleNamespace(bot=bot, call=call, message=message, pc=pc)


def connect(device):
    sock = SimpleNamespace(secure=True, send=AsyncMock())
    job_devices.st.connected_devices[device] = sock
    job_devices.register(device, sock, ["documents.search"])
    return sock


def offer(env):
    assert asyncio.run(hints.tick(env.bot))
    message = env.bot.send_message.await_args
    assert message.args[0] == OWNER and message.kwargs["parse_mode"] is None
    return {btn.callback_data.split(":")[-1]: btn.callback_data
            for row in message.kwargs["reply_markup"].inline_keyboard for btn in row}


def click(env, data):
    env.call.data = data
    asyncio.run(hints.callback(env.call, env.bot))


def test_study_fact_owner_consent_and_no_text_in_persistent_policy(env):
    buttons = offer(env)
    text = env.bot.send_message.await_args.args[1]
    assert "Экономика" in text and "12:00" in text and "Поискать" in text
    assert "нашла" not in text and "курсовой" not in text
    env.pc.send.assert_not_awaited()
    errands.handle.assert_not_awaited()
    assert policy.load_state()["messages_today"] == 1
    assert "Экономика" not in str(policy.load_state())
    assert "pc" not in str(policy.load_state())
    click(env, buttons["go"])
    click(env, buttons["go"])
    errands.handle.assert_awaited_once()
    assert errands.handle.await_args.args == (Request("search", "презентацию Экономика", "pc"),)
    assert errands.handle.await_args.kwargs["key"].startswith("hint:")


@pytest.mark.parametrize("reason", ["owner", "chat", "message", "closed", "changed",
                                    "reconnected", "private", "expired", "another_pc"])
def test_no_action_if_expired_wrong_origin_or_fact_disappears(env, monkeypatch, reason):
    buttons = offer(env)
    if reason == "owner":
        env.call.from_user = SimpleNamespace(id=OWNER + 1)
    elif reason == "chat":
        env.call.message.chat.type = "group"
    elif reason == "message":
        env.call.message.message_id += 1
    elif reason == "closed":
        tasks.save_tasks([])
    elif reason == "changed":
        get_store().replace([], now=NOW, source="local", changes=[])
    elif reason == "reconnected":
        connect("pc")
    elif reason == "another_pc":
        connect("pc2")
    elif reason == "private":
        monkeypatch.setattr(errands, "blocked", lambda: True)
    else:
        monkeypatch.setattr(hints.time, "time", lambda: NOW.timestamp() + 901)
    click(env, buttons["go"])
    env.pc.send.assert_not_awaited()
    errands.handle.assert_not_awaited()


def test_useful_only_counts_once_per_event_and_two_votes_teach_subject(env, monkeypatch):
    first = offer(env)
    click(env, first["useful"])
    click(env, first["useful"])
    prefs = policy.load_state()["preparation"]
    assert list(prefs["useful"].values()) == [1]
    tasks.save_tasks([])
    assert not suggestions(NOW, prefs, True)
    # Второе, отдельное основание в другой день.
    later = NOW + timedelta(days=1)
    next_class = Lesson(later.date(), time(12), time(13), "A", "Экономика", "", "other", "Защита", "")
    lesson(next_class, later)
    monkeypatch.setattr(hints.datetime, "now", lambda zone: later)
    monkeypatch.setattr(hints.time, "time", later.timestamp)
    monkeypatch.setattr(hints, "_retry_after", 0)
    second = offer(env)
    click(env, second["useful"])
    prefs = policy.load_state()["preparation"]
    lesson()
    assert suggestions(NOW, prefs, True)[0].search == "презентацию Экономика"
    errands.handle.assert_not_awaited()
    click(env, second["less"])
    state = policy.load_state()["preparation"]
    assert not state["useful"] and state["pause"]["study"] == later.timestamp() + 7 * 86400


def test_explicit_controls_and_forwarded_preferences(env):
    def command(text):
        return asyncio.run(hints.telegram(env.message, text, env.bot))

    env.message.forward_origin = object()
    assert command("/hints off")
    assert "preparation" not in policy.load_state()
    env.message.forward_origin = None
    assert command("Сакура, не предлагай презентации.")
    assert not hints._select(True)
    assert command("предлагай презентации перед занятиями")
    tasks.save_tasks([])
    assert hints._select(True)
    assert command("предлагай презентации за 45 минут")
    assert not hints._select(True)
    assert command("/hints reset")
    assert "preparation" not in policy.load_state()
    assert not command("Скажи, что будет, если я попрошу не предлагать презентации?")


def test_voice_preferences_require_current_owner_connection(env):
    speak = AsyncMock()
    data = {"text": "отключи личные подсказки", "device_id": "pc"}
    assert asyncio.run(hints.voice(env.pc, data, speak))
    assert policy.load_state()["preparation"]["mode"] == "off"
    connect("pc")
    data["text"] = "включи личные подсказки"
    assert asyncio.run(hints.voice(env.pc, data, speak))
    assert policy.load_state()["preparation"]["mode"] == "off"


def test_duplicate_skip_after_restart_and_failed_dispatch_keeps_receipt_clean(env, monkeypatch):
    env.bot.send_message.side_effect = TimeoutError
    assert not asyncio.run(hints.tick(env.bot))
    assert not policy.load_state().get("receipts") and not hints._pending
    assert not asyncio.run(hints.tick(env.bot))
    env.bot.send_message.assert_awaited_once()
    env.bot.send_message.side_effect = None
    monkeypatch.setattr(hints, "_retry_after", 0)
    offer(env)
    hints._pending.clear()
    monkeypatch.setattr(hints, "_retry_after", 0)
    assert not asyncio.run(hints.tick(env.bot))
    assert env.bot.send_message.await_count == 2


def test_silence_privacy_and_device_uncertainty(env, monkeypatch):
    policy.save_state({"muted_by_owner": True})
    assert not asyncio.run(hints.tick(env.bot))
    policy.save_state({"gentle_until": NOW.timestamp() + 3600})
    assert not asyncio.run(hints.tick(env.bot))
    policy.save_state({})
    monkeypatch.setattr(errands, "blocked", lambda: True)
    assert not asyncio.run(hints.tick(env.bot))
    monkeypatch.setattr(errands, "blocked", lambda: False)
    proactive.optional_allowed.side_effect = [True, False]
    assert not asyncio.run(hints.tick(env.bot))
    proactive.optional_allowed.side_effect = None
    connect("pc2")
    assert not asyncio.run(hints.tick(env.bot))
    env.bot.send_message.assert_not_awaited()


def test_conflicting_deadlines_offer_summary_without_search(env):
    tasks.save_tasks([task("Забрать ключи", "12:10")])
    job_devices.forget("pc")
    buttons = offer(env)
    assert "занятия" in env.bot.send_message.await_args.args[1]
    assert "Забрать" not in env.bot.send_message.await_args.args[1]
    click(env, buttons["go"])
    assert errands.handle.await_args.args == (Request("daily"),)


def test_stale_data_finished_tasks_and_unrelated_lectures(env):
    lesson(stamp=NOW - timedelta(days=9))
    assert not suggestions(NOW, {}, True)
    lesson()
    tasks.save_tasks([task("Доклад по истории"), task("Доклад по экономике", done=True)])
    assert not suggestions(NOW, {}, True)
    assert not suggestions(NOW, {"mode": "on"}, False)


def test_materials_outside_university_and_sensitive_data(env):
    tasks.save_tasks([task("Проверить договор аренды", "11:30"), task("Смета ремонта пароля", "11:40")])
    proposals = suggestions(NOW, {}, True)
    assert [s.search for s in proposals] == ["договор аренды", ""]
    assert "парол" not in str(proposals)
    assert not suggestions(NOW, {"mode": "off"}, True)


def test_feedback_prioritizes_category_without_implicit_execution(env):
    tasks.save_tasks([task("Купить карандаши", "11:25"), task("Забрать заказ", "11:50")])
    buttons = offer(env)
    click(env, buttons["useful"])
    errands.handle.assert_not_awaited()
    tasks.save_tasks([task("Проверить договор аренды", "11:15"), task("Забрать заказ", "11:50")])
    assert suggestions(NOW, {}, True)[0].category == "document"
    prefs = policy.load_state()["preparation"]
    assert suggestions(NOW, prefs, True)[0].category == "brief"
    assert "Сводка дня" in hints._update("show")
    click(env, buttons["off"])
    assert not hints._select(True)
    errands.handle.assert_not_awaited()


def test_deadline_search_requires_explicit_request(env):
    tasks.save_tasks([task("Подготовить презентацию по истории", "11:42")])
    buttons = offer(env)
    env.pc.send.assert_not_awaited()
    errands.handle.assert_not_awaited()
    click(env, buttons["go"])
    assert errands.handle.await_args.args == (Request("search", "презентацию истории", "pc"),)


def test_telegram_hint_and_document_names_stay_out_of_shared_chat(env, monkeypatch):
    record = AsyncMock()
    monkeypatch.setattr(chat_hooks, "record", record)
    offer(env)
    hint = env.bot.send_message.await_args.kwargs["reply_markup"]
    files = job_delivery.keyboard([[("Задача", "show:1")], [("Получить", "file:abc:raw")]])
    ordinary = job_delivery.keyboard([[("Задача", "show:1")]])
    middleware = chat_hooks.tg_session_middleware()
    send = AsyncMock(return_value=env.message)

    async def case():
        for buttons in (hint, files):
            method = SendMessage(chat_id=OWNER, text="Личный текст", reply_markup=buttons)
            assert await middleware(send, env.bot, method) is env.message
        record.assert_not_awaited()
        for buttons in (ordinary, None):
            method = SendMessage(chat_id=OWNER, text="Задача завершена.", reply_markup=buttons)
            await middleware(send, env.bot, method)
        assert record.await_count == 2
        assert all(call.args[2] == "Задача завершена." for call in record.await_args_list)

    asyncio.run(case())
