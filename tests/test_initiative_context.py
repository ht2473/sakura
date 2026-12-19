"""Adversarial and multi-day tests with fake agents, clock, model and storage."""

import asyncio
import json
import sqlite3
import time
from datetime import UTC, datetime, timedelta
from types import SimpleNamespace
from unittest.mock import AsyncMock, Mock

import pytest

from adapters import commands
from memory import db, memory
from modules import briefing, mood_vector, reflection, relationship, rituals, state
from modules import proactive as policy
from sakura_core import initiative, llm, proactive, spending
from sakura_core import ws_protocol as ws


@pytest.fixture(autouse=True)
def isolated(monkeypatch, tmp_path):
    for mod, key in [
        (policy, "PROACTIVE_FILE"),
        (rituals, "RITUALS_FILE"),
        (reflection, "REFLECTION_FILE"),
        (briefing, "BRIEFING_FILE"),
        (memory, "HISTORY_FILE"),
        (memory, "SESSION_FILE"),
    ]:
        monkeypatch.setattr(mod, key, str(tmp_path / key))
    monkeypatch.setattr(initiative, "_blocked", {})
    monkeypatch.setattr(policy, "_last_skip", None)
    monkeypatch.setattr(proactive, "available", AsyncMock(return_value=True))
    monkeypatch.setattr(spending, "room", AsyncMock(return_value=True))
    monkeypatch.setattr(
        llm, "generate", AsyncMock(return_value="У этой мелодии есть характер.")
    )
    monkeypatch.setattr(
        mood_vector, "get_master_mood", lambda: {"valence": 0, "trend": "stable"}
    )
    monkeypatch.setattr(relationship, "get_closeness", lambda: 0.8)
    monkeypatch.setattr(state, "device_tracks", {})
    monkeypatch.setattr(state, "connected_devices", {})
    monkeypatch.setattr(ws, "mark_music_commented", Mock())


def test_three_nights_do_not_recycle_dialogue(monkeypatch):
    class Clock(datetime):
        now_value = datetime(2026, 12, 14, 2, tzinfo=UTC)

        @classmethod
        def now(cls):
            return cls.now_value

    monkeypatch.setattr(reflection, "datetime", Clock)
    monkeypatch.setattr(memory, "datetime", Clock)
    for name in ("_save_mood_arc", "_save_time_feeling"):
        monkeypatch.setattr(reflection, name, Mock())
    model = AsyncMock(return_value=json.dumps({"day_summary": "итог"}))
    monkeypatch.setattr(reflection, "_llm_generate", model)
    memory.save_history(
        [
            {"role": "user", "parts": ["без даты"]},
            {"role": "user", "parts": ["старое"], "at": 1},
            {"role": "user", "parts": ["будущее"], "at": 1e12},
        ]
    )
    for day in range(3):
        Clock.now_value = datetime(2026, 12, 14 + day, 1, tzinfo=UTC)
        if day != 1:
            for i in range(4):
                memory.add_to_history("user", f"тема{day} вопрос {i}")
        Clock.now_value += timedelta(hours=1)
        asyncio.run(
            reflection.run_night_reflection(
                None,
                Mock(),
                memory.clear_history,
                memory.save_session_summary,
                memory.get_history,
            )
        )
        if day == 0:
            asyncio.run(
                reflection.run_night_reflection(
                    None,
                    Mock(),
                    memory.clear_history,
                    memory.save_session_summary,
                    memory.get_history,
                )
            )
    assert model.await_count == 2
    first, second = [call.args[0] for call in model.await_args_list]
    assert "тема0" in first and "тема0" not in second and "тема2" in second
    assert all(term not in first for term in ("без даты", "старое", "будущее"))
    assert memory.get_history()[0]["parts"] == ["без даты"]


@pytest.mark.parametrize(
    "delta,night,ok",
    [(-86400, True, False), (60, True, False), (0, False, False), (0, True, True)],
)
def test_morning_provenance(delta, night, ok):
    from pathlib import Path

    memory.save_session_summary("данные", reflection=night)
    path = Path(memory.SESSION_FILE)
    data = json.loads(path.read_text(encoding="utf-8"))
    data["updated"] = str(
        datetime.now(UTC).astimezone().replace(tzinfo=None) + timedelta(seconds=delta)
    )
    path.write_text(json.dumps(data), encoding="utf-8")
    assert bool(memory.load_morning_summary()) == ok
    assert memory.load_session_summary() == "данные"


def test_briefing_selects_only_recent_observation(monkeypatch):
    conn = sqlite3.connect(":memory:")
    try:
        conn.row_factory = sqlite3.Row
        monkeypatch.setattr(db, "_conn", lambda: conn)
        conn.execute(
            "CREATE TABLE self_memory (id INTEGER PRIMARY KEY, tag, text, created_at)"
        )
        conn.execute(
            "INSERT INTO self_memory VALUES (1,'observation','старое','2020-01-01')"
        )
        assert not briefing._get_self_snippet()
        conn.execute(
            "INSERT INTO self_memory VALUES (2,'insight','новое',datetime('now'))"
        )
        conn.execute(
            "INSERT INTO self_memory VALUES (3,'identity','характер',datetime('now'))"
        )
        assert briefing._get_self_snippet() == "новое"
    finally:
        conn.close()


@pytest.mark.parametrize(
    "topic",
    [
        "music",
        "morning",
        "briefing",
        "greeting",
        "game",
        "farewell",
        "sakura_capsule",
        "milestone",
        "glance",
    ],
)
@pytest.mark.parametrize(
    "claim", ["Мастер, переключила трек!", "Я отправила отчёт", "Открыла игру", "SKIP"]
)
def test_claims_are_not_receipts(topic, claim):
    assert not initiative.accept(topic, claim, {})


@pytest.mark.parametrize(
    "mode",
    [
        "offline",
        "stale",
        "paused",
        "other_pc",
        "new_song",
        "disconnect",
        "reconnect",
        "fresh",
    ],
)
def test_music_requires_same_live_source_through_delivery(monkeypatch, mode):
    monkeypatch.setattr(policy, "can_send_message", lambda **kw: True)
    sock, bot = object(), AsyncMock()
    track = {"title": "Aria", "status": "playing", "artist": "Nova"}
    state.connected_devices["pc"] = sock
    state.set_device_track("pc", track)
    if mode == "offline":
        state.connected_devices.clear()
    if mode == "paused":
        state.set_device_track("pc", dict(track, status="paused"))
    if mode == "other_pc":
        state.set_device_track("laptop", track)
        state.device_tracks.pop("pc")
    if mode == "stale":
        state.set_device_track("pc", track, now=time.monotonic() - 70)

    async def render(*args, **kwargs):
        if mode == "new_song":
            state.set_device_track("pc", dict(track, title="Other"))
        if mode == "disconnect":
            state.connected_devices.clear()
        if mode == "reconnect":
            state.connected_devices["pc"] = object()
        return "Тебе тоже нравится этот припев?"

    llm.generate.side_effect = render
    asyncio.run(ws._music_message({"bot": bot}, "pc", sock, track))
    assert bot.send_message.await_count == int(mode == "fresh")
    assert ws.mark_music_commented.call_count == int(mode == "fresh")
    assert llm.generate.await_count == int(
        mode in {"fresh", "new_song", "disconnect", "reconnect"}
    )
    if mode == "fresh":
        asyncio.run(ws._music_message({"bot": bot}, "pc", sock, track))
        assert llm.generate.await_count == 1


def test_repeated_theme_across_channels_expires():
    policy.mark_sent("greeting", text="Принтер повержен!")
    assert not initiative.accept("morning", "Снова победа над принтером!")
    assert initiative.accept("morning", "Как прошла встреча с командой?")
    data = policy.load_state()
    data["recent_messages"][0]["ts"] = str(datetime.now(UTC) - timedelta(days=4))
    assert initiative.accept("morning", "Принтер повержен!", data)


def test_tone_and_explicit_abstention(monkeypatch):
    assert "ирония" in initiative.style()
    monkeypatch.setattr(
        mood_vector, "get_master_mood", lambda: {"valence": -0.6, "trend": "falling"}
    )
    assert "без подколов" in initiative.style()
    llm.generate.return_value = "SKIP"
    for _ in range(4):
        assert not asyncio.run(initiative.compose("morning", "пересказ"))
    llm.generate.assert_awaited_once()
    assert "tools" not in llm.generate.call_args.kwargs


def test_feedback_is_durable_bounded_and_excludes_alerts():
    for _ in range(4):
        policy.initiative_report("music -")
    assert policy._interval(policy.load_state(), "music") == 48
    assert policy._interval(policy.load_state(), "morning") == 6
    policy.initiative_report("music off")
    assert not policy.can_send_message(topic="music")
    assert policy.can_send_message(is_critical=True, topic="monitor_disk")
    policy.initiative_report("music reset")
    assert policy._interval(policy.load_state(), "music") == 6


@pytest.mark.parametrize("private,owner", [(False, True), (True, False), (True, True)])
def test_private_command(monkeypatch, private, owner):
    monkeypatch.setattr(commands, "_is_master", lambda _: owner)
    msg = SimpleNamespace(
        chat=SimpleNamespace(type="private" if private else "group"),
        text="/initiative music off",
        answer=AsyncMock(),
    )
    policy.mark_sent("music", text="Личное содержание")
    asyncio.run(commands.cmd_initiative_impl(msg))
    assert msg.answer.await_count == int(private and owner)
    if private and owner:
        assert "Личное содержание" not in msg.answer.await_args.args[0]
        assert "выкл" in msg.answer.await_args.args[0]
    else:
        assert "initiative_levels" not in policy.load_state()


def test_no_budget_no_model():
    spending.room.return_value = False
    assert not asyncio.run(initiative.compose("morning", "Сводка"))
    llm.generate.assert_not_awaited()


def test_empty_briefing_and_stale_device(monkeypatch):
    sock = AsyncMock()
    state.connected_devices["pc"] = sock
    monkeypatch.setattr(policy, "can_send_message", lambda **kw: True)
    monkeypatch.setattr(
        briefing, "build_briefing_facts", AsyncMock(return_value="Утро")
    )
    asyncio.run(briefing.run_briefing("pc", sock, llm.generate, AsyncMock()))
    llm.generate.assert_not_awaited()
    briefing.build_briefing_facts.return_value = "Утро\nПары сегодня"

    async def gone(*args, **kwargs):
        state.connected_devices.clear()
        return "Пора собираться"

    llm.generate.side_effect = gone
    asyncio.run(briefing.run_briefing("pc", sock, llm.generate, AsyncMock()))
    sock.send.assert_not_awaited()
    assert not policy.load_state().get("last_social")


def test_explicit_quiet_survives_unrelated_dialogue():
    policy.update_master_status("Когда занятия?")
    assert policy.get_master_status() != "busy"
    policy.update_master_status("Не беспокой меня")
    policy.update_master_status("Как работает память?")
    assert not policy.can_send_message(topic="music")
    assert policy.can_send_message(is_critical=True, topic="monitor_mem")
    policy.update_master_status("Можешь писать")
    assert not policy.load_state()["muted_by_owner"]


@pytest.mark.parametrize("event", ["reconnect", "failure", "delivered"])
def test_departure_is_only_consumed_after_delivery(monkeypatch, event):
    monkeypatch.setattr(policy, "can_send_message", lambda **kw: True)
    rituals.mark_master_interaction()
    assert rituals.should_farewell() and rituals.should_farewell()
    bot = AsyncMock()
    bot.send_message.return_value = event != "failure"
    valid = Mock(side_effect=[True, event != "reconnect"])
    asyncio.run(
        ws._optional_message(
            {"bot": bot},
            "farewell",
            rituals.get_farewell_prompt,
            rituals.mark_farewell,
            valid=valid,
        )
    )
    assert rituals.should_farewell() == (event != "delivered")
    assert bot.send_message.await_count == int(event != "reconnect")


def test_disabled_and_rejected_drafts_do_not_consume_user_capsules(monkeypatch):
    event = proactive.Event(
        "capsule", "1", "Капсула времени: мой текст", prompt="Открой"
    )
    llm.generate.return_value = "Загрузила файл"
    assert asyncio.run(proactive._render(event)) == event.text
    automatic = proactive.Event(
        "sakura_capsule", "2", "непроверенный текст", prompt="Наблюдение"
    )
    assert not asyncio.run(proactive._render(automatic))


def test_gentle_mode_is_temporary_and_has_no_raw_text():
    policy.update_master_status("Я устал от отчёта 912")
    assert "без подколов" in initiative.style()
    assert "912" not in str(policy.load_state().get("last_dialogue"))
    policy.update_master_status("Мне уже лучше")
    assert "ирония" in initiative.style()


@pytest.mark.parametrize(
    "line", ["Сейчас играет радио", "Ты за компьютером", "Часы выключены"]
)
def test_summary_cannot_establish_live_device_state(line):
    assert not initiative.accept("morning", line, {})
