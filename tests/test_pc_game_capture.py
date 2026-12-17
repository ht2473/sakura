import asyncio
from types import SimpleNamespace
from unittest.mock import AsyncMock

import pytest


@pytest.mark.parametrize("mode", ["no_permission", "old_client", "private", "reconnect", "event"])
def test_background_game_capture(monkeypatch, mode):
    from modules import state, game_detector, tts_server
    from sakura_core import proactive
    from sakura_core.vision import capture, glance
    ws = AsyncMock()
    monkeypatch.setitem(state.connected_devices, "pc", ws)
    monkeypatch.setattr(glance, "instance", lambda: SimpleNamespace(enabled=lambda: mode != "no_permission"))
    monkeypatch.setattr(proactive, "optional_allowed", AsyncMock(return_value=True))
    monkeypatch.setattr(capture, "supports", lambda device: mode != "old_client")

    async def grab(*args, **kwargs):
        if mode == "reconnect":
            state.connected_devices["pc"] = AsyncMock()
        if mode == "private":
            return capture.Skipped("private_window")
        return capture.Frame("pc", b"frame")
    request = AsyncMock(side_effect=grab)
    detect = AsyncMock(return_value="event")
    speak = AsyncMock()
    monkeypatch.setattr(capture, "request", request)
    monkeypatch.setattr(game_detector, "detect_game_event", detect)
    monkeypatch.setattr(game_detector, "make_event_prompt", lambda event: event)
    monkeypatch.setattr(proactive, "_render", AsyncMock(return_value="reply"))
    monkeypatch.setattr(tts_server, "stream_tts_to_device", speak)
    asyncio.run(proactive._game_check(ws, "pc"))
    ws.send.assert_not_called()
    if mode in ("no_permission", "old_client"):
        request.assert_not_awaited()
    else:
        request.assert_awaited_once_with("pc", "glance", need_change=True)
    assert detect.await_count == speak.await_count == int(mode == "event")

@pytest.mark.parametrize("text,expected", [("на паузу", "pause"), ("Сакура, продолжи музыку!", "play"),
                                           ("играй", "play"), ("переключить", "")])
def test_server_preserves_playback_direction(text, expected):
    from capabilities.music import MUSIC_COMMANDS
    wire = MUSIC_COMMANDS["music.play_pause"](SimpleNamespace(extra={"text": text}))
    assert (wire.action, wire.arg) == ("music.play_pause", expected)
