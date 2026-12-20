from __future__ import annotations

from types import SimpleNamespace

from desktop.core.agent import Agent


class _FakeBus:
    def emit(self, *args, **kwargs):
        pass


def test_pc_presence_at_desk_and_away(monkeypatch):
    # Проверка heartbeat не должна открывать звуковые устройства или оставлять watchdog после теста.
    monkeypatch.setattr("desktop.core.agent.Player", lambda rate: SimpleNamespace())
    monkeypatch.setattr("desktop.core.agent.Hearing", lambda agent, lazy_load: SimpleNamespace())
    agent = Agent(_FakeBus())
    agent._current_track = {"title": "Track", "status": "играет"}

    fake_plat = SimpleNamespace(idle_seconds=lambda: 12.0, is_screen_locked=lambda: False)
    monkeypatch.setattr("desktop.core.platform.get_platform", lambda: fake_plat)
    monkeypatch.setattr("desktop.core.agent.get_active_window", lambda: "Visual Studio Code")

    payload = agent._payload("ping")
    assert payload["pc_presence"] == "AT_DESK"
    assert payload["pc_idle_seconds"] == 12
    assert payload["pc_locked"] is False
    assert payload["pc_media_playing"] is True

    # Idle >= 45s -> AWAY
    fake_plat_away = SimpleNamespace(idle_seconds=lambda: 95.0, is_screen_locked=lambda: False)
    monkeypatch.setattr("desktop.core.platform.get_platform", lambda: fake_plat_away)
    payload_away = agent._payload("ping")
    assert payload_away["pc_presence"] == "AWAY"
    assert payload_away["pc_idle_seconds"] == 95

    # Locked screen -> AWAY even when idle < 45s
    fake_plat_locked = SimpleNamespace(idle_seconds=lambda: 2.0, is_screen_locked=lambda: True)
    monkeypatch.setattr("desktop.core.platform.get_platform", lambda: fake_plat_locked)
    payload_locked = agent._payload("ping")
    assert payload_locked["pc_presence"] == "AWAY"
    assert payload_locked["pc_locked"] is True
