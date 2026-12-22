"""Local server-side STT via GigaAM-v4 (RU+EN dual-head) with v3/v2 fallback.

Converts incoming compressed voice clips (audio/mp4, ogg, webm, wav...) to
16 kHz mono float32 PCM via ffmpeg in memory, applies a fast RMS silence gate,
and runs hot GigaAM inference on CPU inside a worker thread.
"""
from __future__ import annotations

import asyncio
import logging
import os
import shutil
import subprocess
import threading
import time
import warnings
from typing import Optional

log = logging.getLogger("sakura.stt")

SAMPLE_RATE = 16000
MIN_AUDIO_SEC = 0.25
SILENCE_MIN_RMS = float(os.getenv("VPS_STT_MIN_RMS", "0.008"))
SILENCE_MIN_PEAK = float(os.getenv("VPS_STT_MIN_PEAK", "0.03"))

_lock = threading.Lock()
_model = None
_model_name = ""
_retry_at = 0.0
_recovering = False
_RETRY_SECONDS = 300


class SttUnavailableError(RuntimeError):
    """Raised when local STT cannot run so the caller may fall back to Gemini."""


def _is_enabled() -> bool:
    engine = os.getenv("VPS_STT_ENGINE", "gigaam").strip().lower()
    return engine not in ("gemini", "off", "0", "false", "disabled")


def _model_chain() -> list[str]:
    wanted = os.getenv("VPS_STT_MODEL", "v4_ctc").strip().lower() or "v4_ctc"
    chain = [wanted]
    for fb in ("v4_ctc", "v3_e2e_ctc", "v2_ctc"):
        if fb not in chain:
            chain.append(fb)
    return chain


def is_silence(audio_f32, min_rms: float = SILENCE_MIN_RMS, min_peak: float = SILENCE_MIN_PEAK) -> bool:
    """Fast energy gate: rejects empty, too-short, or quiet noise-only clips."""
    import numpy as np
    if audio_f32 is None or audio_f32.size < int(SAMPLE_RATE * MIN_AUDIO_SEC):
        return True
    rms = float(np.sqrt(np.mean(np.square(audio_f32, dtype=np.float32))))
    peak = float(np.max(np.abs(audio_f32)))
    return rms < min_rms or peak < min_peak


def decode_audio_to_f32(audio_bytes: bytes, mime_type: str = "audio/mp4"):
    """Decode arbitrary compressed audio bytes into 16 kHz mono float32 numpy array via ffmpeg."""
    import numpy as np
    if not audio_bytes:
        return np.empty(0, dtype=np.float32)
    ffmpeg = shutil.which("ffmpeg")
    if not ffmpeg:
        raise SttUnavailableError("ffmpeg not found")
    cmd = [
        ffmpeg, "-hide_banner", "-loglevel", "error",
        "-i", "pipe:0",
        "-f", "f32le", "-acodec", "pcm_f32le",
        "-ac", "1", "-ar", str(SAMPLE_RATE),
        "pipe:1",
    ]
    try:
        proc = subprocess.run(
            cmd,
            input=audio_bytes,
            stdout=subprocess.PIPE,
            stderr=subprocess.PIPE,
            timeout=10.0,
            check=False,
        )
    except Exception as e:
        raise SttUnavailableError(f"ffmpeg failed: {e}") from e
    if proc.returncode != 0 or not proc.stdout:
        err = (proc.stderr or b"").decode("utf-8", errors="ignore").strip()[:160]
        raise SttUnavailableError(f"ffmpeg rc={proc.returncode}: {err}")
    n = len(proc.stdout) // 4
    if n <= 0:
        return np.empty(0, dtype=np.float32)
    return np.frombuffer(proc.stdout[: n * 4], dtype=np.float32).copy()


def _load_one(name: str):
    import torch
    low = name.lower()
    if low.startswith("v4"):
        from transformers import AutoModel
        rev = "ctc" if "ctc" in low else "rnnt"
        revisions = {"ctc": "5b81216afa29c8b5a1a3e64c424c8416e18c1e5b",
                     "rnnt": "9fe3ebf50c9e0cce5eed60d546938632238b6a96"}
        kwargs = {"revision": revisions[rev], "trust_remote_code": True}
        try:
            m = AutoModel.from_pretrained("ai-sage/GigaAM-v4", fp16_encoder=False, **kwargs)
        except TypeError:
            m = AutoModel.from_pretrained("ai-sage/GigaAM-v4", **kwargs)
        if hasattr(m, "to"):
            m = m.to("cpu")
        if hasattr(m, "eval"):
            m.eval()
        return m
    if low.startswith("v3"):
        from transformers import AutoModel
        rev = "e2e_ctc" if "e2e" in low else ("ctc" if "ctc" in low else "rnnt")
        m = AutoModel.from_pretrained("ai-sage/GigaAM-v3", revision=rev, trust_remote_code=True)
        if hasattr(m, "to"):
            m = m.to("cpu")
        if hasattr(m, "eval"):
            m.eval()
        return m
    import gigaam
    with warnings.catch_warnings():
        warnings.filterwarnings("ignore", message=".*weights_only.*", category=FutureWarning)
        orig_load = torch.load

        def _trusted(*a, **k):
            k.setdefault("weights_only", False)
            return orig_load(*a, **k)

        torch.load = _trusted
        try:
            m = gigaam.load_model(name, device="cpu", fp16_encoder=False)
        finally:
            torch.load = orig_load
    m.eval()
    return m


def _retry_v4(wanted):
    """Called under _lock. Continue serving the fallback while loading the preferred model."""
    global _recovering
    if _recovering or not wanted.startswith("v4"):
        return

    def recover():
        global _model, _model_name, _retry_at, _recovering
        try:
            candidate = _load_one(wanted)
            with _lock:
                if candidate is not None and _is_enabled() and _model_chain()[0] == wanted:
                    _model, _model_name = candidate, wanted
                    log.info("[STT] восстановлена модель VPS %s", wanted)
        except Exception as exc:
            log.warning("[STT] повторная загрузка %s не удалась (%s)", wanted, type(exc).__name__)
        finally:
            with _lock:
                _recovering = False
                _retry_at = time.monotonic() + _RETRY_SECONDS

    _recovering = True
    threading.Thread(target=recover, daemon=True, name="GigaAMRecovery").start()


def _get_model():
    global _model, _model_name, _retry_at
    chain = _model_chain()
    if _retry_at and time.monotonic() >= _retry_at and _model_name != chain[0]:
        _retry_v4(chain[0])
    if _model is not None:
        return _model, _model_name
    if _recovering or time.monotonic() < _retry_at:
        raise SttUnavailableError("previous GigaAM load failed")
    t_start = time.monotonic()
    for name in chain:
        try:
            m = _load_one(name)
        except Exception as e:
            log.warning("[STT] %s не загрузился (%s: %s), пробую следующую", name, type(e).__name__, e)
            continue
        _model = m
        _model_name = name
        _retry_at = time.monotonic() + _RETRY_SECONDS if name != chain[0] else 0
        log.info("[STT] Движок VPS: GigaAM %s (cpu, загрузка %.2fс)", name, time.monotonic() - t_start)
        return _model, _model_name
    _retry_at = time.monotonic() + _RETRY_SECONDS
    raise SttUnavailableError("no GigaAM model could be loaded")


def _run_model(model, model_name: str, audio_f32) -> str:
    import numpy as np
    import torch
    a = np.ascontiguousarray(audio_f32, dtype=np.float32).ravel()
    if a.size == 0:
        return ""
    low = (model_name or "").lower()
    if low.startswith("v4"):
        inner = getattr(model, "model", model)
        wav = torch.from_numpy(a).unsqueeze(0).to(device="cpu", dtype=torch.float32)
        lengths = torch.tensor([wav.shape[-1]], device="cpu", dtype=torch.long)
        with torch.inference_mode():
            encoded, encoded_lengths = inner.forward(wav, lengths, None)
            decoded = inner._decode(encoded, encoded_lengths, lengths, False)
        key = "e2e" if "e2e" in decoded else next(iter(decoded), "")
        items = decoded.get(key) if key else None
        text = items[0][0] if items and len(items) > 0 else ""
        return (text or "").strip()
    if low.startswith("v3"):
        inner = getattr(model, "model", model)
        if hasattr(inner, "forward") and hasattr(inner, "decoding"):
            wav = torch.from_numpy(a).unsqueeze(0).to(device="cpu", dtype=torch.float32)
            lengths = torch.tensor([wav.shape[-1]], device="cpu", dtype=torch.long)
            with torch.inference_mode():
                enc, enc_len = inner.forward(wav, lengths)
                dec = inner.decoding.decode(inner.head, enc, enc_len)[0]
            text = dec[0] if isinstance(dec, tuple) else dec
            return (text or "").strip()
        if hasattr(model, "transcribe"):
            import tempfile
            import wave
            pcm16 = np.clip(a * 32767.0, -32768, 32767).astype(np.int16)
            with tempfile.NamedTemporaryFile(suffix=".wav", delete=True) as tmp:
                with wave.open(tmp.name, "wb") as wf:
                    wf.setnchannels(1)
                    wf.setsampwidth(2)
                    wf.setframerate(SAMPLE_RATE)
                    wf.writeframes(pcm16.tobytes())
                return (model.transcribe(tmp.name) or "").strip()
    wav = torch.from_numpy(a).unsqueeze(0)
    lengths = torch.tensor([wav.shape[-1]])
    with torch.inference_mode():
        enc, enc_len = model.forward(wav, lengths)
        dec = model.decoding.decode(model.head, enc, enc_len)[0]
    text = dec[0] if isinstance(dec, tuple) else dec
    return (text or "").strip()


def transcribe_bytes_sync(audio_bytes: bytes, mime_type: str = "audio/mp4") -> str:
    """Synchronous entry point executed in a worker thread."""
    global _model, _model_name, _retry_at
    if not _is_enabled():
        raise SttUnavailableError("VPS_STT_ENGINE disabled")
    t0 = time.monotonic()
    audio_f32 = decode_audio_to_f32(audio_bytes, mime_type)
    dur = audio_f32.size / float(SAMPLE_RATE)
    if is_silence(audio_f32):
        log.info("[STT] тишина/шум пропущен (аудио %.1fс, %.0fмс)", dur, (time.monotonic() - t0) * 1000)
        return ""
    with _lock:
        model, name = _get_model()
        t1 = time.monotonic()
        try:
            text = _run_model(model, name, audio_f32)
        except Exception as e:
            _model, _model_name = None, ""
            _retry_at = time.monotonic() + 10
            raise SttUnavailableError(f"GigaAM {name} inference failed: {type(e).__name__}") from e
    log.info("[STT] %r (%.2fс, %s, аудио %.1fс, всего %.2fс)",
             text, time.monotonic() - t1, name, dur, time.monotonic() - t0)
    return text.strip().strip('"\'«»')


async def transcribe_audio_async(audio_bytes: bytes, mime_type: str = "audio/mp4") -> str:
    """Async wrapper for VPS voice/context_envelope handlers."""
    return await asyncio.to_thread(transcribe_bytes_sync, audio_bytes, mime_type)


def warm_up_async() -> Optional[threading.Thread]:
    """Optional background warmup so the very first watch command is instant."""
    if not _is_enabled():
        return None

    def _run():
        try:
            with _lock:
                _get_model()
        except Exception as e:
            log.warning("[STT] warmup skipped: %s", e)

    t = threading.Thread(target=_run, name="GigaAMWarmup", daemon=True)
    t.start()
    return t
