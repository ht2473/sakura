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
