"""Тесты: авто-переподключение Hearing, безопасный PortAudio refresh, input_device, GigaAM v4, uplay://."""
from types import SimpleNamespace
from unittest.mock import MagicMock

import numpy as np
import pytest
import torch

import desktop.core.hearing as H
import desktop.core.voice as V


# ── input_device resolution ──────────────────────────────────────────

def test_resolve_input_device_rejects_output_index(monkeypatch, caplog):
    devices = [
        {"name": "Mic 1", "max_input_channels": 1, "max_output_channels": 0, "hostapi": 0},
        {"name": "Headphones", "max_input_channels": 0, "max_output_channels": 2, "hostapi": 0},
    ]
    apis = [{"name": "MME"}]
    monkeypatch.setattr(H, "sd", SimpleNamespace(
        query_devices=lambda: devices,
        query_hostapis=lambda: apis,
    ))
    with caplog.at_level("WARNING", logger="sakura.hearing"):
        dev_id, name = H._resolve_input_device(1)
    assert dev_id is None
    assert "по умолчанию" in name
    assert "не является микрофоном" in caplog.text


def test_resolve_input_device_by_name_prefers_mme(monkeypatch):
    devices = [
        {"name": "Микрофон (ME6S)", "max_input_channels": 1, "max_output_channels": 0, "hostapi": 1},
        {"name": "Микрофон (3- ME6S)", "max_input_channels": 1, "max_output_channels": 0, "hostapi": 0},
    ]
    apis = [{"name": "MME"}, {"name": "Windows WDM-KS"}]
    monkeypatch.setattr(H, "sd", SimpleNamespace(
        query_devices=lambda: devices,
        query_hostapis=lambda: apis,
    ))
    dev_id, name = H._resolve_input_device("ME6S")
    assert dev_id == 1
    assert "ME6S" in name


# ── safe PortAudio refresh hooks ─────────────────────────────────────

def test_refresh_sounddevice_runs_hooks_around_reinit(monkeypatch):
    order = []
    fake_sd = SimpleNamespace(
        _terminate=lambda: order.append("term"),
        _initialize=lambda: order.append("init"),
    )
    monkeypatch.setattr(V, "sd", fake_sd)
    before = lambda: order.append("before")
    after = lambda: order.append("after")
    V.register_pa_refresh_hook(before, after)
    try:
        V._refresh_sounddevice()
    finally:
        V.unregister_pa_refresh_hook(before, after)
    assert order == ["before", "term", "init", "after"]


# ── GigaAM v4 support & fallback chain ───────────────────────────────

def test_v4_helpers():
    assert H._is_v4_model("v4_rnnt") is True
    assert H._is_v4_model("v4_ctc") is True
    assert H._is_v4_model("v3_e2e_ctc") is False
    assert H._giga_v4_revision("v4_ctc") == "ctc"
    assert H._giga_v4_revision("v4_rnnt") == "rnnt"


def test_run_gigaam_v4_in_memory_without_ffmpeg():
    class FakeInner:
        _device = torch.device("cpu")

        def forward(self, wav, lengths, language):
            assert wav.shape == (1, 1600)
            assert lengths.tolist() == [1600]
            assert language is None
            return "enc", "enc_len"

        def _decode(self, enc, enc_len, lengths, word_timestamps):
            assert word_timestamps is False
            return {
                "raw": [("запусти crew motorfest", [])],
                "e2e": [("Запусти The Crew Motorfest.", [])],
            }

    fake_model = SimpleNamespace(model=FakeInner())
    audio = np.zeros(1600, dtype=np.float32)
    assert H.SpeechRecognizer._run_gigaam(
        H.SpeechRecognizer.__new__(H.SpeechRecognizer), fake_model, audio, "v4_rnnt"
    ) == "Запусти The Crew Motorfest."


def test_v4_chain_falls_back_to_v3_then_v2(monkeypatch):
    monkeypatch.setattr(H, "_shared_gigaam_model", None)
    monkeypatch.setattr(H, "_shared_gigaam_name", "")
    monkeypatch.setattr(H, "_GIGAAM_AVAILABLE", True)
    monkeypatch.setattr(H, "torch", torch)
    monkeypatch.setattr(H.config, "GIGAAM_MODEL", "v4_rnnt", raising=False)
    calls = []

    def fake_load_one(name, device):
        calls.append(name)
        if name in ("v4_rnnt", "v3_e2e_ctc"):
            raise RuntimeError(f"{name}: unavailable")
        return MagicMock(name=name)

    monkeypatch.setattr(H, "_load_gigaam_one", fake_load_one)
    m = H._get_gigaam_model()
    assert m is not None
    assert calls == ["v4_rnnt", "v3_e2e_ctc", "v2_ctc"]
    assert H._shared_gigaam_name == "v2_ctc"


# ── stt_model reload switching to/from vosk ──────────────────────────

def test_recognizer_reload_switches_to_vosk_and_back(monkeypatch):
    monkeypatch.setattr(H, "_shared_gigaam_model", None)
    monkeypatch.setattr(H, "_shared_gigaam_name", "")
    monkeypatch.setattr(H, "_GIGAAM_AVAILABLE", True)
    monkeypatch.setattr(H, "torch", torch)
    monkeypatch.setattr(H, "_giga_load_model", lambda name, **kw: MagicMock(name=name))
    vosk_sentinel = object()

    r = H.SpeechRecognizer.__new__(H.SpeechRecognizer)
    r._gigaam = MagicMock()
    r._gigaam_name = "v2_ctc"
    r._model = None
    r._lock = H.threading.Lock()
    r.backend = "gigaam"
    r._fallback_reason = ""
    monkeypatch.setattr(r, "_build", lambda: vosk_sentinel)

    assert r.reload(engine="vosk") == "vosk"
    assert r.backend == "vosk"
    assert r._gigaam is None

    assert r.reload(engine="gigaam", model_name="v3_e2e_ctc") == "gigaam:v3_e2e_ctc"
    assert r.backend == "gigaam"
    assert r._gigaam_name == "v3_e2e_ctc"


# ── hands: uplay:// & game dir filtering ─────────────────────────────

def test_hands_recognizes_uplay_uri_as_target(monkeypatch):
    import desktop.core.hands as hands
    assert hands._is_target("uplay://launch/16732/0") is True
    monkeypatch.setattr(hands, "_resolve_target_with_name",
                        lambda q: ("the crew motorfest", "uplay://launch/16732/0"))
    key, target, exe_names = hands._resolve_exe_names("the crew motorfest")
    assert key == "the crew motorfest"
    assert target == "uplay://launch/16732/0"
    # URI не должен разбираться как имя .exe файла ("0" / "0.exe")
    assert "0" not in exe_names and "0.exe" not in exe_names
