"""Прицельные unit-тесты на неконфликтующие фиксы Фазы 1 поверх Sakura Evolution (PR #4).

Run: .venv\\Scripts\\python.exe -m pytest -q tests/test_phase1_fixes.py
"""
from __future__ import annotations

import asyncio
import os
import sys
from datetime import datetime
from types import SimpleNamespace
from unittest.mock import AsyncMock, MagicMock, patch

import pytest

os.environ.setdefault("MASTER_ID", "123456789")
os.environ.setdefault("TELEGRAM_TOKEN", "test:fake-token")
os.environ.setdefault("GEMINI_KEY_1", "fake-gemini-key")
os.environ.setdefault("WS_SECRET", "test-secret-minimum-16-chars")
os.environ.setdefault("MASTER_DEVICES", "laptop,pc")

_root = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
if _root not in sys.path:
    sys.path.insert(0, _root)


def test_self_correction_no_false_positives_on_common_russian_words():
    from modules.self_correction import detect_correction

    benign = [
        "Это мой новый проект.",
        "Твой голос сегодня классный.",
        "Какой сегодня день недели?",
        "Такой вариант мне подходит.",
        "Давай попробуем другой способ.",
        "У меня большой монитор дома.",
        "Я иду домой после пар.",
        "Свой код я уже залил.",
    ]
    for phrase in benign:
        assert detect_correction("расскажи", phrase) is None, f"Ложное срабатывание на: {phrase!r}"

    real_apologies = [
        "Ой, перепутала расписание!",
        "Прости, я ошиблась с датой.",
        "Извини, не туда посмотрела.",
    ]
    for phrase in real_apologies:
        assert detect_correction("ты перепутала время", phrase) is not None, f"Не поймано реальное извинение: {phrase!r}"


def test_is_tts_stop_strict():
    from sakura_core.tts_control import is_tts_stop

    # Настоящие стоп-команды
    for cmd in ("стоп", "Стоп.", "хватит", "тихо", "достаточно", "хватит читать", "выключи звук"):
        assert is_tts_stop(cmd) is True, f"Ожидалось True для {cmd!r}"

    # Бытовые фразы и подстроки НЕ должны перехватываться
    for normal in (
        "Хватит работать, расскажи шутку",
        "Мне этого достаточно",
        "стопка бумаг на столе",
        "достаточный уровень громкости",
        "стоп задача",
        "хватит в браузере сидеть, пошли играть",
    ):
        assert is_tts_stop(normal) is False, f"Ложный перехват: {normal!r}"


def test_intimacy_mode_channel_normalization():
    from modules import intimacy_mode as im

    im._reset_state()
    im.mark("давай в интимный режим", "telegram")
    assert im.is_active("tg_private") is True
    assert im.is_active("telegram") is True

    im.deactivate("telegram")
    assert im.is_active("tg_private") is False
    im._reset_state()


def test_chains_respects_confirm_autonomy():
    from modules.chains import run_chain

    fake_ws = AsyncMock()
    ask_mock = AsyncMock(return_value="ок")
    asyncio.run(run_chain(
        {"name": "опасная цепочка", "steps": [{"action": "system_shutdown:", "label": "выключить ПК"}]},
        {"laptop": fake_ws},
        ask_gemini_fn=ask_mock,
        stream_tts_fn=AsyncMock(),
        device_id="laptop",
        confirmed=False,
    ))
    fake_ws.send.assert_not_awaited()
    assert ask_mock.await_count == 1
    prompt_arg = ask_mock.await_args.args[0].lower()
    assert "подтвержден" in prompt_arg


def test_group_chat_master_vs_guest_isolation():
    from adapters.group_chat import handle_group_message

    def _make_msg(uid: int, text: str):
        m = MagicMock()
        m.chat.id = -100999
        m.from_user.id = uid
        m.from_user.full_name = "User"
        m.from_user.is_bot = False
        m.text = text
        m.reply = AsyncMock()
        return m

    common = dict(
        bot=SimpleNamespace(id=1),
        GROUP_CHAT_ID=-100999,
        is_himari=lambda uid: False,
        add_guest_message=MagicMock(),
        update_master_status=MagicMock(),
        mark_master_interaction=MagicMock(),
        mood_mark_interaction=MagicMock(),
        update_master_mood=MagicMock(),
        increase_closeness=MagicMock(),
        extract_topics_from_text=MagicMock(return_value=[]),
        track_topic=MagicMock(),
        track_speech=MagicMock(),
        track_topic_reaction=MagicMock(),
        detect_joke_about_sakura=MagicMock(return_value=False),
        save_joke=MagicMock(),
        is_voice_note_request=MagicMock(return_value=False),
        save_voice_note=AsyncMock(),
        is_capsule_request=MagicMock(return_value=False),
        parse_open_date=MagicMock(return_value=None),
        create_capsule=MagicMock(),
        make_create_prompt=MagicMock(),
        parse_chain=MagicMock(return_value=[{"action": "volume_up:"}]),
        run_chain=AsyncMock(return_value="chain ok"),
        connected_devices={"laptop": MagicMock()},
        handle_audio_command=AsyncMock(return_value="audio"),
        stream_tts_to_device=AsyncMock(),
        get_current_emotion=MagicMock(return_value="neutral"),
        send_to_master=AsyncMock(),
        send_as_conversation=AsyncMock(),
    )

    ask_master = AsyncMock(return_value="master reply")
    ask_guest = AsyncMock(return_value="guest reply")
    guest_msg = _make_msg(555, "сделай громче и открой дискорд")

    async def _run_guest():
        handled = await handle_group_message(
            guest_msg,
            ask_gemini=ask_master,
            ask_gemini_as_guest=ask_guest,
            get_role=lambda uid: "guest",
            **common,
        )
        await asyncio.sleep(0)
        return handled

    assert asyncio.run(_run_guest()) is True
    ask_guest.assert_awaited_once()
    common["run_chain"].assert_not_awaited()
    common["increase_closeness"].assert_not_called()
    common["mark_master_interaction"].assert_not_called()

    ask_master2 = AsyncMock(return_value="Привет, Мастер!")
    ask_guest2 = AsyncMock(return_value="guest reply")
    master_common = dict(common)
    master_common["parse_chain"] = MagicMock(return_value=None)
    master_common["send_as_conversation"] = AsyncMock()
    master_msg = _make_msg(123456789, "Привет, Сакура!")

    async def _run_master():
        handled = await handle_group_message(
            master_msg,
            ask_gemini=ask_master2,
            ask_gemini_as_guest=ask_guest2,
            get_role=lambda uid: "master",
            **master_common,
        )
        await asyncio.sleep(0)
        return handled

    assert asyncio.run(_run_master()) is True
    ask_master2.assert_awaited_once()
    ask_guest2.assert_not_awaited()
    master_common["send_as_conversation"].assert_awaited_once_with(-100999, "Привет, Мастер!")


def test_utilities_patterns_threads_tg_monitor_voice_info(tmp_path, monkeypatch):
    from modules.patterns import _extract_music_patterns

    pats = _extract_music_patterns([
        ("Linkin Park — Numb", 4),
        ("Linkin Park — Faint", 2),
    ])
    assert len(pats) == 1
    assert pats[0]["artist"] == "Linkin Park"
    assert "музыку" in pats[0]["hint"]
    assert "音乐" not in pats[0]["hint"]

    from memory import db as mdb
    from modules import threads as th

    monkeypatch.setattr(mdb, "DB_PATH", str(tmp_path / "threads.db"))
    mdb.close()
    th._ensure_table()
    for i in range(th._MAX_THREADS + 2):
        th._upsert_thread(f"topic-{i}", f"summary-{i}")
    open_cnt = mdb._conn().execute("SELECT COUNT(*) FROM conversation_threads WHERE closed=0").fetchone()[0]
    assert open_cnt == th._MAX_THREADS
    mdb.close()

    from modules import tg_monitor as tgm

    monkeypatch.setattr(tgm, "WHITELIST_FILE", str(tmp_path / "tg_wl.json"))
    resp = tgm.handle_whitelist_command("мониторь -1001234567890")
    assert resp is not None and "-1001234567890" in resp
    assert "-1001234567890" in tgm.get_whitelist()

    from modules import voice_info as vi

    vi._ach_query_cache.clear()
    with patch.object(vi, "_steam_achievements_uncached", new=AsyncMock(return_value=("Steam недоступен", False))):
        _, ok = asyncio.run(vi.steam_achievements("неделя"))
    assert ok is False
    assert "неделя" not in vi._ach_query_cache

    with patch("modules.music_memory.format_top", return_value="Топ") as ft:
        asyncio.run(vi.music_top("месяц"))
        ft.assert_called_once_with(days=30)


def test_schedule_notify_commits_only_after_successful_deliver(tmp_path):
    from sakura_core.schedule.notify import Notifier
    from sakura_core.schedule.store import ScheduleStore

    store = ScheduleStore(str(tmp_path / "sched.json"))
    store.set_meta("pending", ["Пара перенесена в 204"])

    async def failing_deliver(_text):
        raise RuntimeError("network down")

    n_fail = Notifier(store=store, deliver=failing_deliver, quiet=lambda: False)
    sent = asyncio.run(n_fail.tick(datetime(2026, 10, 10, 12, 0)))
    assert sent == []
    assert store.meta("pending") == ["Пара перенесена в 204"]

    delivered = []

    async def ok_deliver(text):
        delivered.append(text)

    n_ok = Notifier(store=store, deliver=ok_deliver, quiet=lambda: False)
    sent2 = asyncio.run(n_ok.tick(datetime(2026, 10, 10, 12, 5)))
    assert len(sent2) == 1
    assert store.meta("pending") == []


def test_rate_limiter_5xx_does_not_overwrite_longer_429_delay():
    from sakura_core import rate_limiter as rl

    now = [1_800_000_000.0]
    lim = rl.RateLimiter(rpm=100, rpd=100, path=None, clock=lambda: now[0], tpm=0)
    assert lim.on_429("m", retry_delay=45.0) is True
    assert lim.wait("m") == pytest.approx(45.0)
    assert lim.on_server_error("m") is True
    assert lim.wait("m") == pytest.approx(45.0)


def test_run_schema_once_executes_ddl_only_once(tmp_path, monkeypatch):
    from memory import db as mdb

    monkeypatch.setattr(mdb, "DB_PATH", str(tmp_path / "ddl_once.db"))
    mdb.close()

    calls = []

    def _init(conn):
        calls.append(conn)
        conn.execute("CREATE TABLE IF NOT EXISTS _phase1_probe (id INTEGER PRIMARY KEY)")
        conn.commit()

    mdb.run_schema_once("_phase1_probe", _init)
    mdb.run_schema_once("_phase1_probe", _init)
    mdb.run_schema_once("_phase1_probe", _init)
    assert len(calls) == 1

    mdb.close()
    mdb.run_schema_once("_phase1_probe", _init)
    assert len(calls) == 2
    mdb.close()
