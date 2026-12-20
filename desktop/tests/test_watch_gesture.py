"""Tests for watch gesture wake routing and independent wake/gesture toggles."""
from __future__ import annotations

import asyncio
import json
import xml.etree.ElementTree as ET
from pathlib import Path
from types import SimpleNamespace

from desktop.core.agent import Agent
from desktop.core.service import DEFAULT_SETTINGS, SETTINGS_KEYS, CoreService


class _FakeWS:
    def __init__(self):
        self.sent = []

    async def send(self, data):
        self.sent.append(json.loads(data))


class _FakeHearing:
    def __init__(self, mic_enabled=True):
        self.mic_enabled = mic_enabled
        self.wake_sensitivity = "auto"
        self.wake_word_enabled = True
        self.followup_calls = 0

    def open_followup(self, seconds=0):
        self.followup_calls += 1


class _FakePlayer:
    def __init__(self):
        self.interrupted = 0

    def interrupt(self):
        self.interrupted += 1


def _make_agent(mic_enabled=True, watch_gesture_enabled=True):
    agent = Agent.__new__(Agent)
    agent._ws = _FakeWS()
    agent._abort_flag = False
    agent._local_results = {}
    agent.hearing = _FakeHearing(mic_enabled=mic_enabled)
    agent.player = _FakePlayer()
    agent.watch_gesture_enabled = watch_gesture_enabled
    agent.states = []
    agent._set_state = lambda s: agent.states.append(s)
    return agent


def test_watch_gesture_wakes_pc_mic_when_enabled():
    agent = _make_agent(mic_enabled=True, watch_gesture_enabled=True)
    asyncio.run(agent._run_command("voice.listen_now", "g1", "watch_gesture", confirmed=True))

    assert agent.player.interrupted == 1
    assert agent.hearing.followup_calls == 1
    assert agent.states == ["listening"]
    assert agent._ws.sent[-1]["ok"] is True


def test_watch_gesture_ignored_when_disabled():
    agent = _make_agent(mic_enabled=True, watch_gesture_enabled=False)
    asyncio.run(agent._run_command("voice.listen_now", "g2", "watch_gesture", confirmed=True))

    assert agent.hearing.followup_calls == 0
    assert agent.states == []
    assert agent._ws.sent[-1]["status"] == "noop"


def test_watch_gesture_never_claims_an_unavailable_microphone():
    for enabled, ready in [(True, False), (False, True)]:
        agent = _make_agent(mic_enabled=enabled)
        agent.hearing.stream_ready = ready
        asyncio.run(agent._run_command("voice.listen_now", "watch_mic_1", "watch_gesture", confirmed=True))
        assert agent._ws.sent[-1]["status"] == "failed"
        assert agent._ws.sent[-1]["id"] == "watch_mic_1"
        assert not agent.states and not agent.hearing.followup_calls and not agent.player.interrupted


def test_service_settings_include_independent_wake_and_gesture_toggles():
    assert "wake_word_enabled" in DEFAULT_SETTINGS
    assert "watch_gesture_enabled" in DEFAULT_SETTINGS
    assert "watch_gesture_target" in DEFAULT_SETTINGS
    assert "mic_routing_mode" in DEFAULT_SETTINGS
    assert {"wake_word_enabled", "watch_gesture_enabled", "watch_gesture_target", "mic_routing_mode"} <= SETTINGS_KEYS

    fake_hearing = _FakeHearing()
    fake_agent = SimpleNamespace(hearing=fake_hearing, stt_replacements=[])
    fake_settings = SimpleNamespace(
        items=lambda: {"wake_word_enabled": False, "watch_gesture_enabled": True}
    )
    svc = CoreService.__new__(CoreService)
    svc._agent = fake_agent
    svc.settings = fake_settings
    svc._apply_voice_settings()

    assert fake_hearing.wake_word_enabled is False
    assert fake_agent.watch_gesture_enabled is True


def test_sakura_os_home_launcher_and_no_watchface():
    android_root = Path(__file__).resolve().parents[2] / "mobile" / "android"
    settings_gradle = (android_root / "settings.gradle").read_text(encoding="utf-8")
    assert "':watchface'" not in settings_gradle

    manifest = (android_root / "wear" / "src" / "main" / "AndroidManifest.xml").read_text(encoding="utf-8")
    assert "SakuraHomeActivity" in manifest
    assert "android.intent.category.HOME" in manifest
    assert "android.intent.action.ASSIST" in manifest

    apdu = (android_root / "wear" / "src" / "main" / "res" / "xml" / "apduservice.xml").read_text(encoding="utf-8")
    apdu_root = ET.fromstring(apdu)
    aid_group = apdu_root.find("./aid-group")
    assert aid_group is not None
    assert aid_group.attrib.get("{http://schemas.android.com/apk/res/android}category") == "other"
