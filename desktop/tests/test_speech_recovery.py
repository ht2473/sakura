"""Model transitions are deterministic and offline, even on a PC with no ASR weights."""
import asyncio
import threading
import time
from types import SimpleNamespace
from unittest.mock import Mock

import pytest

from desktop.core import hearing as h
from desktop.core.service import CoreService


@pytest.fixture
def rec(monkeypatch):
    monkeypatch.setattr(h.config, "GIGAAM_MODEL", "v4_ctc")
    monkeypatch.setattr(h.config, "GIGAAM_ENABLED", True)
    monkeypatch.setattr(h.config, "STT_ENGINE", "gigaam")
    monkeypatch.setattr(h, "torch", object())
    monkeypatch.setattr(h, "_gigaam_device", lambda: "cpu")
    monkeypatch.setattr(h, "_shared_gigaam_model", object())
    monkeypatch.setattr(h, "_shared_gigaam_name", "v4_ctc")
    r = h.SpeechRecognizer()
    monkeypatch.setattr(r, "_build", lambda: object())
    monkeypatch.setattr(r, "_run_vosk", lambda *args: "резерв")
    monkeypatch.setattr(r, "_run_gigaam", Mock(side_effect=RuntimeError("private")))
    assert r.transcribe([]) == "резерв"
    return r


def wait_ready(rec):
    deadline = time.monotonic() + 3
    while rec._recovering and time.monotonic() < deadline:
        time.sleep(.005)
    assert not rec._recovering


def test_status_is_actual_and_does_not_repeat_failed_inference(rec):
    assert rec.transcribe([]) == "резерв"
    rec._run_gigaam.assert_called_once()
    hearing = SimpleNamespace(recognizer=rec, stream_ready=True, mic_enabled=False)
    service = SimpleNamespace(_agent=SimpleNamespace(hearing=hearing))
    info = asyncio.run(CoreService.cmd_stt_status(service, {}))
    assert info["active"] == "vosk" and info["requested"] == "v4_ctc"
    assert info["stream_ready"] and not info["mic_enabled"]
    assert info["failures"] == 1 and info["last_ms"] >= 0
    assert "private" not in str(info)


@pytest.mark.parametrize("switch", [True, False])
def test_one_background_retry_and_latest_selection_wins(rec, monkeypatch, switch):
    entered, finish = threading.Event(), threading.Event()

    def load(*args):
        entered.set()
        assert finish.wait(3)
        return object()

    loader = Mock(side_effect=load)
    monkeypatch.setattr(h, "_load_gigaam_one", loader)
    rec._retry_at = 0
    try:
        assert rec.transcribe([]) == "резерв"
        assert entered.wait(2)
        assert rec.diagnostics()["recovering"]
        assert rec.transcribe([]) == "резерв"
        if switch:
            rec.reload(engine="vosk")
    finally:
        finish.set()
        wait_ready(rec)
    loader.assert_called_once_with("v4_ctc", "cpu")
    assert rec.diagnostics()["active"] == ("vosk" if switch else "v4_ctc")


def test_failed_retry_keeps_fallback_and_observes_cooldown(rec, monkeypatch):
    loader = Mock(side_effect=OSError)
    monkeypatch.setattr(h, "_load_gigaam_one", loader)
    rec._retry_at = 0
    assert rec.transcribe([]) == "резерв"
    wait_ready(rec)
    assert rec.transcribe([]) == "резерв"
    assert rec.backend == "vosk"
    loader.assert_called_once()
