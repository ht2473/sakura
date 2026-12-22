import asyncio
from unittest.mock import AsyncMock, patch

import numpy as np
import pytest

from sakura_core import llm, stt_server


def test_is_silence_rejects_short_and_quiet_clips():
    assert stt_server.is_silence(np.zeros(100, dtype=np.float32)) is True
    assert stt_server.is_silence(np.full(16000, 0.002, dtype=np.float32)) is True
    t = np.linspace(0, 1.0, 16000, dtype=np.float32)
    speech_like = 0.15 * np.sin(2 * np.pi * 300.0 * t)
    assert stt_server.is_silence(speech_like) is False


def test_transcribe_bytes_skips_model_on_silence(monkeypatch):
    monkeypatch.setenv("VPS_STT_ENGINE", "gigaam")
    quiet = np.zeros(16000, dtype=np.float32)
    with patch.object(stt_server, "decode_audio_to_f32", return_value=quiet), \
         patch.object(stt_server, "_get_model") as get_model:
        assert stt_server.transcribe_bytes_sync(b"dummy", "audio/mp4") == ""
        get_model.assert_not_called()


def test_transcribe_bytes_runs_v4_dual_head(monkeypatch):
    monkeypatch.setenv("VPS_STT_ENGINE", "gigaam")
    t = np.linspace(0, 1.0, 16000, dtype=np.float32)
    loud = 0.2 * np.sin(2 * np.pi * 240.0 * t)

    class FakeInner:
        def forward(self, wav, lengths, _arg):
            return wav, lengths

        def _decode(self, enc, elen, lengths, _flag):
            return {"e2e": [["Заблокируй компьютер."]], "raw": [["заблокируй компьютер"]]}

    class FakeV4:
        model = FakeInner()

    with patch.object(stt_server, "decode_audio_to_f32", return_value=loud), \
         patch.object(stt_server, "_get_model", return_value=(FakeV4(), "v4_ctc")):
        res = stt_server.transcribe_bytes_sync(b"dummy", "audio/mp4")
    assert res == "Заблокируй компьютер."


def test_llm_transcribe_audio_does_not_fallback_on_clean_silence():
    with patch.object(stt_server, "transcribe_audio_async", new=AsyncMock(return_value="")), \
         patch.object(llm, "generate", new=AsyncMock(return_value="00:00")) as gen:
        res = asyncio.run(llm.transcribe_audio(b"abc", "audio/mp4"))
    assert res == ""
    gen.assert_not_called()


def test_llm_transcribe_audio_falls_back_to_gemini_on_error():
    with patch.object(
        stt_server, "transcribe_audio_async",
        new=AsyncMock(side_effect=stt_server.SttUnavailableError("offline"))
    ), patch.object(llm, "generate", new=AsyncMock(return_value="«Привет»")) as gen:
        res = asyncio.run(llm.transcribe_audio(b"abc", "audio/mp4"))
    assert res == "Привет"
    gen.assert_awaited_once()


def test_vps_model_retry_does_not_block_or_replace_the_fallback_early(monkeypatch):
    import threading
    import time

    ready, release = threading.Event(), threading.Event()
    fallback, primary = object(), object()
    calls = []

    def load(name):
        calls.append(name)
        ready.set()
        assert release.wait(3)
        return primary

    for key, value in {"_model": fallback, "_model_name": "v3_e2e_ctc", "_recovering": False,
                       "_retry_at": time.monotonic() - 1, "_load_one": load}.items():
        monkeypatch.setattr(stt_server, key, value)
    monkeypatch.setenv("VPS_STT_MODEL", "v4_ctc")
    monkeypatch.setenv("VPS_STT_ENGINE", "gigaam")
    try:
        with stt_server._lock:
            assert stt_server._get_model()[0] is fallback
            assert ready.wait(2)
            assert stt_server._get_model()[0] is fallback
    finally:
        release.set()
        deadline = time.monotonic() + 3
        while stt_server._recovering and time.monotonic() < deadline:
            time.sleep(.005)
    assert calls == ["v4_ctc"]
    assert stt_server._get_model() == (primary, "v4_ctc")


def test_vps_total_load_failure_is_rate_limited(monkeypatch):
    monkeypatch.setattr(stt_server, "_model", None)
    monkeypatch.setattr(stt_server, "_retry_at", 0)
    with patch.object(stt_server, "_load_one", side_effect=OSError) as loader:
        for _ in range(2):
            with pytest.raises(stt_server.SttUnavailableError):
                stt_server._get_model()
    assert loader.call_count == len(stt_server._model_chain())
