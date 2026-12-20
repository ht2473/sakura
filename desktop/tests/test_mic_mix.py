"""Тесты для desktop.core.mic_mix"""

from desktop.core.mic_mix import AudioDevice, MicMixManager


def test_mic_mix_manager(monkeypatch):
    manager = MicMixManager()

    # Emulate devices
    devices = [
        AudioDevice(name="Realtek High Definition Audio", id="DEV1", is_cable=False),
        AudioDevice(name="CABLE Input (VB-Audio Virtual Cable)", id="DEV2", is_cable=True),
    ]

    monkeypatch.setattr(manager, "find_virtual_cables", lambda: devices)
    assert manager.get_preferred_cable() == devices[1]
    monkeypatch.setattr(manager, "find_virtual_cables", lambda: devices[:1])
    assert not manager.is_cable_available()
