"""Exercise the actual command dispatcher with synthetic devices only."""
import asyncio
import json
import sys
from contextlib import nullcontext
from types import SimpleNamespace
from unittest.mock import AsyncMock, Mock

import pytest
from PIL import Image, ImageGrab

from desktop.core import agent, app_launch, results, screens, yamusic_app
from desktop.core.control import registry
from desktop.core.vision_capture import VisionCapture


class Socket:
    def __init__(self, *messages):
        self.messages = messages
        self.sent = []

    async def send(self, raw):
        self.sent.append(json.loads(raw))

    async def __aiter__(self):
        for message in self.messages:
            yield json.dumps(message)


def client():
    a = agent.Agent.__new__(agent.Agent)
    a._ws = Socket()
    a.media = a.bus = a.server_link = None
    return a


def test_repeated_delivery_and_bad_payload(monkeypatch):
    async def run():
        a = client()
        msg = dict(type="command", id="a", action="volume", arg=30)
        a._ws = Socket(msg, msg, dict(msg, id="b", action=[]), dict(msg, id="c", arg={}))
        a._execute_command = AsyncMock(side_effect=ValueError("private"))
        await a._recv_loop()
        await asyncio.sleep(0)
        a._execute_command.assert_awaited_once_with("volume", "a", "30", False)
        assert sorted(m["id"] for m in a._ws.sent) == ["a", "b", "c"]
        assert all(not m["ok"] and "private" not in m["detail"] for m in a._ws.sent)
    asyncio.run(run())


def test_reconnect_discards_previous_result(monkeypatch):
    a = client()
    old = a._ws

    async def handler(*args):
        a._ws = Socket()
        await a._send_result("x", results.done("late"))
    a._execute_command = handler
    asyncio.run(a._receive_command(old, "volume", "x", "5", False))
    monkeypatch.setattr(agent, "scan_apps", lambda: {"app": 1})
    asyncio.run(a._publish_apps(old))
    assert not old.sent and not a._ws.sent


@pytest.mark.parametrize("action", ["screenshot.run", "screenshot.describe", "screenshot:"])
def test_screenshot_privacy_and_delivery(action):
    a = client()
    grab = Mock(return_value=Image.new("RGB", (78, 40), "red"))
    win = {"title": "x" * 500 + " Incognito"}
    a.vision = VisionCapture(grab=grab, foreground=lambda: win, password_focused=lambda: False)
    asyncio.run(a._run_command(action, "blocked"))
    assert not a._ws.sent[-1]["ok"] and "screenshot" not in a._ws.sent[-1]
    grab.assert_not_called()
    win.clear()
    win["title"] = "Example"
    asyncio.run(a._run_command(action, "allowed"))
    got = a._ws.sent[-1]
    assert got["ok"] and got["screenshot"].startswith("/9j/")
    assert bool(got.get("describe")) == action.endswith("describe")


def test_capture_fallback_matches_selected_monitor(monkeypatch):
    monkeypatch.setattr(screens, "_target", screens.Bounds(-50, 0, 50, 20))
    backend = Mock()
    backend.grab.return_value = SimpleNamespace(size=(50, 20), rgb=bytes(3000))
    monkeypatch.setitem(sys.modules, "mss", SimpleNamespace(MSS=lambda: nullcontext(backend)))
    monkeypatch.setattr(ImageGrab, "grab", Mock(side_effect=OSError()))
    assert screens.grab().size == (50, 20)
    backend.grab.assert_called_once_with({"left": -50, "top": 0, "width": 50, "height": 20})


def test_ambiguous_window_never_picks_first():
    ctx = SimpleNamespace(platform=SimpleNamespace(windows=lambda: [
        {"title": "Report copy", "process": "writer.exe"},
        {"title": "Report", "process": "writer.exe"}]))
    assert registry._target_window("report", ctx)["title"] == "Report"
    with pytest.raises(registry.AmbiguousWindow):
        registry._target_window("writer", ctx)


def test_failed_launch_does_not_play(monkeypatch):
    assert not app_launch.app_key("яндекс браузер")
    a = client()
    a.app_launcher = SimpleNamespace(state=lambda key: {}, launch=lambda key: results.failed("offline"))
    wave = Mock()
    monkeypatch.setattr(yamusic_app, "open_wave", wave)
    asyncio.run(a._run_command("open.app", "x", "яндекс музыка"))
    assert not a._ws.sent[-1]["ok"]
    wave.assert_not_called()


def test_explicit_play_and_pause(monkeypatch):
    session = SimpleNamespace(try_pause_async=Mock(return_value=True), try_play_async=Mock(return_value=False))
    monkeypatch.setattr(yamusic_app, "_yandex_smtc_session", lambda: session)
    a = client()
    for i, action in enumerate(("music.pause", "music:pause", "music.play")):
        asyncio.run(a._run_command(action, str(i)))
    assert [r["ok"] for r in a._ws.sent] == [True, True, False]
    assert session.try_pause_async.call_count == 2 and session.try_play_async.call_count == 1


@pytest.mark.parametrize("payload", [{}, {"status": "done", "ok": False}, {"ok": False, "result": "ok"}])
def test_no_false_success(payload):
    assert not results.from_legacy(payload)["ok"]

@pytest.mark.parametrize("text,verb", [("пауза", "pause"), ("играй", "play"), ("продолжи", "play")])
def test_local_playback_direction(monkeypatch, text, verb):
    from desktop.core.media.router import MediaRouter
    a = client()
    a.bus = SimpleNamespace(emit=Mock())
    a._set_state = Mock()
    a.media = SimpleNamespace(handle_command=AsyncMock(return_value=(True, verb)))
    assert asyncio.run(a._offline_text(text))["ok"]
    a.media.handle_command.assert_awaited_once_with("music." + verb, "")
    router = MediaRouter()
    router.update("music", status="playing")
    assert router.plan("music." + verb).cmd == verb


def test_invalid_capture_purpose_cannot_override_consent():
    grab = Mock()
    capture = VisionCapture(grab=grab)
    assert capture.capture({"purpose": "other"})["status"] == "skipped"
    grab.assert_not_called()


def test_no_audio_driver_does_not_accumulate_pcm(monkeypatch):
    from desktop.core import voice
    monkeypatch.setattr(voice, "sd", None)
    monkeypatch.setattr(voice, "_get_windows_default_endpoint", lambda: (None, None))
    player = voice.Player(24000)
    player.feed(bytes(10000))
    assert player.is_drained()

def test_audio_session_restore_after_focus_change(monkeypatch):
    from desktop.core import config
    from desktop.core.platform.windows_ducking import WindowsAudioDucker

    monkeypatch.setattr(WindowsAudioDucker, "_start_worker", lambda self: None)
    d = WindowsAudioDucker()
    monkeypatch.setattr(config, "DUCK_ATTACK_MS", 0, raising=False)
    monkeypatch.setattr(config, "DUCK_RELEASE_MS", 0, raising=False)
    sessions = []
    for name, gain in (("a", 0.8), ("b", 0.45)):
        volume = SimpleNamespace(GetMasterVolume=lambda v=gain: v, SetMasterVolume=Mock())
        sessions.append(SimpleNamespace(ProcessId=456789, InstanceIdentifier=name, SimpleAudioVolume=volume))
    backend = SimpleNamespace(AudioUtilities=SimpleNamespace(GetAllSessions=lambda: sessions))
    monkeypatch.setitem(sys.modules, "pycaw.pycaw", backend)
    monkeypatch.setattr(d, "_get_foreground_process", lambda: (456789, "game.exe"))
    d._target_ducked = True
    d._process_ramp(True)
    for s in sessions:
        assert s.SimpleAudioVolume.SetMasterVolume.call_args.args[0] < s.SimpleAudioVolume.GetMasterVolume()
    monkeypatch.setattr(d, "_get_foreground_process", lambda: (123456, "editor.exe"))
    d._target_ducked = False
    d._process_ramp(False)
    for s in sessions:
        assert s.SimpleAudioVolume.SetMasterVolume.call_args.args[0] == s.SimpleAudioVolume.GetMasterVolume()
        s.SimpleAudioVolume.SetMasterVolume.reset_mock()
    d._process_ramp(False)
    assert not d._orig_volumes and not any(s.SimpleAudioVolume.SetMasterVolume.called for s in sessions)


def test_ducking_missing_com_is_nonfatal(monkeypatch):
    from desktop.core.platform.windows_ducking import WindowsAudioDucker
    monkeypatch.setattr(WindowsAudioDucker, "_start_worker", lambda self: None)
    monkeypatch.setitem(sys.modules, "comtypes", None)
    d = WindowsAudioDucker()
    d._ramp_loop()
    assert not d._enabled
