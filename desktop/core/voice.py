"""core/voice.py — голос (выход).

Простая и надёжная реализация без jitter buffer.
PCM пишется в bytearray, callback читает по мере воспроизведения.
"""

import logging
import struct
import threading
import time

log = logging.getLogger("sakura.voice")

try:    import sounddevice as sd
except ImportError: sd = None
try:    import numpy as np
except ImportError: np = None

from desktop.core import config

_BLOCKSIZE = 2048   # ~85мс при 24кГц — стабильнее на Windows
_PREROLL_MAX_WAIT = 0.6   # сек с первого чанка — дальше предзаполнения не ждём
_REBUFFER_MAX_WAIT = 0.55 # сек ожидания повторного набора буфера после underrun
_REBUFFER_STEPS_MS = (220, 350, 500)
_WATCHDOG_POLL_SEC = 1.5  # интервал проверки активного устройства вывода Windows


def _get_windows_default_endpoint() -> tuple[str | None, str | None]:
    """Текущий системный аудио-выход Windows (id, имя) через CoreAudio/pycaw."""
    import os
    if os.name != "nt":
        return None, None
    co_inited = False
    try:
        import comtypes
        try:
            comtypes.CoInitialize()
            co_inited = True
        except Exception:
            pass
        from pycaw.pycaw import AudioUtilities, EDataFlow, ERole
        enum = AudioUtilities.GetDeviceEnumerator()
        dev = enum.GetDefaultAudioEndpoint(EDataFlow.eRender.value, ERole.eConsole.value)
        ep_id = dev.GetId() if dev is not None else None
        ep_name = None
        if dev is not None:
            try:
                ep_name = AudioUtilities.CreateDevice(dev).FriendlyName
            except Exception:
                ep_name = None
        return ep_id, ep_name
    except Exception:
        return None, None
    finally:
        if co_inited:
            try:
                import comtypes
                comtypes.CoUninitialize()
            except Exception:
                pass


_pa_refresh_lock = threading.Lock()
_pa_refresh_hooks: list = []  # list[(before_fn, after_fn)]


def register_pa_refresh_hook(before_fn=None, after_fn=None) -> None:
    """Регистрирует коллбэки, чтобы Hearing закрыл микрофон до sd._terminate()."""
    pair = (before_fn, after_fn)
    if pair not in _pa_refresh_hooks:
        _pa_refresh_hooks.append(pair)


def unregister_pa_refresh_hook(before_fn=None, after_fn=None) -> None:
    pair = (before_fn, after_fn)
    try:
        _pa_refresh_hooks.remove(pair)
    except ValueError:
        pass


def _refresh_sounddevice() -> None:
    """Обновляет кэш устройств PortAudio после подключения/переключения наушников.

    Безопасно координируется с потоком Hearing: сначала просим закрыть
    RawInputStream, чтобы глобальный sd._terminate() не уронил микрофон
    ошибкой PortAudio not initialized (-10000).
    """
    if not sd:
        return
    hooks = list(_pa_refresh_hooks)
    with _pa_refresh_lock:
        for before_fn, _ in hooks:
            if callable(before_fn):
                try:
                    before_fn()
                except Exception as e:
                    log.debug(f"[voice] pa before hook: {e}")
        try:
            term = getattr(sd, "_terminate", None)
            init = getattr(sd, "_initialize", None)
            if callable(term) and callable(init):
                term()
                init()
        except Exception as e:
            log.debug(f"[voice] refresh sounddevice: {e}")
        finally:
            for _, after_fn in hooks:
                if callable(after_fn):
                    try:
                        after_fn()
                    except Exception as e:
                        log.debug(f"[voice] pa after hook: {e}")


def find_output_device():
    if not sd:
        return None, "sounddevice недоступен"
    preferred = getattr(config, "AUDIO_OUTPUT_DEVICE", "default")
    if isinstance(preferred, int) or (isinstance(preferred, str) and str(preferred).isdigit()):
        dev_id = int(preferred)
        try:
            info = sd.query_devices(dev_id)
            return dev_id, info["name"]
        except Exception:
            pass
    if str(preferred).lower() in ("default", ""):
        try:
            info = sd.query_devices(kind="output")
            for i, dev in enumerate(sd.query_devices()):
                if dev["name"] == info["name"] and dev["max_output_channels"] > 0:
                    return i, info["name"]
            return None, info["name"]
        except Exception:
            return None, "неизвестно"
    try:
        pref = str(preferred).lower()
        for i, dev in enumerate(sd.query_devices()):
            if pref in dev["name"].lower() and dev["max_output_channels"] > 0:
                return i, dev["name"]
    except Exception:
        pass
    return None, "дефолт"


def find_cable_device() -> tuple[int | None, str]:
    """Поиск виртуального кабеля (VB-Audio Virtual Cable) с проверкой открытия потока."""
    if not sd:
        return None, ""
    try:
        devices = sd.query_devices()
        apis = sd.query_hostapis()
        keywords = ("cable in", "cable input", "vb-audio", "virtual audio cable")
        candidates = []
        for i, d in enumerate(devices):
            if d.get("max_output_channels", 0) > 0 and any(k in d["name"].lower() for k in keywords):
                api_name = apis[d["hostapi"]]["name"].lower()
                score = 3 if "wasapi" in api_name else (2 if "directsound" in api_name else 1)
                candidates.append((score, i, d["name"]))

        candidates.sort(key=lambda x: x[0], reverse=True)
        for score, idx, name in candidates:
            try:
                s = sd.RawOutputStream(samplerate=48000, channels=2, dtype="int16", blocksize=1024, device=idx)
                s.close()
                return idx, name
            except Exception:
                continue
    except Exception as e:
        log.warning(f"[voice] Ошибка поиска Virtual Cable: {e}")
    return None, ""


def list_output_devices() -> str:
    if not sd:
        return "sounddevice недоступен"
    try:
        lines = []
        default_o = sd.default.device[1]
        for i, dev in enumerate(sd.query_devices()):
            if dev["max_output_channels"] > 0:
                mark = " <- ДЕФОЛТ" if i == default_o else ""
                lines.append(f"  [{i}] {dev['name']}{mark}")
        return "\n".join(lines)
    except Exception as e:
        return f"ошибка: {e}"


def resample_pcm16(pcm: bytes, src: int, dst: int) -> bytes:
    """Пересчёт PCM 16 бит моно из src Гц в dst Гц (линейная интерполяция)."""
    import numpy as np
    x = np.frombuffer(pcm[: len(pcm) // 2 * 2], dtype="<i2").astype(np.float32)
    if not len(x) or src <= 0 or src == dst:
        return pcm
    n = max(1, round(len(x) * dst / src))
    y = np.interp(np.linspace(0, len(x) - 1, n), np.arange(len(x)), x)
    return np.clip(np.round(y), -32768, 32767).astype("<i2").tobytes()


def decode_binary_chunk(data: bytes):
    if len(data) < 4:
        return b"", 24000
    return data[4:], struct.unpack("<I", data[:4])[0]


# ── Студийный Voice DSP (чистый numpy, <0.1 мс на чанк) ─────────────
_HPF_KERNELS: dict[int, "np.ndarray"] = {}


def _get_hpf_kernel(sample_rate: int = 24000, cutoff: float = 80.0):
    import numpy as np
    # Окно Hamming для среза ~80 Гц (длительность ~12.5 мс = 301 сэмпл при 24 кГц)
    window_len = int(round(sample_rate / cutoff))
    if window_len % 2 == 0:
        window_len += 1
    w = np.hamming(window_len)
    w /= np.sum(w)
    return w.astype(np.float32)


def apply_voice_dsp_stream(pcm: bytes, sample_rate: int = 24000, prev_tail=None):
    """Потоковый DSP voice-chain с переносом хвоста линейно-фазового FIR-фильтра.
    Исключает щелчки/сброс фильтра на стыках длинного ответа.
    Возвращает (pcm_out, new_tail)."""
    if not pcm or np is None:
        return pcm, prev_tail
    try:
        sr = int(sample_rate)
        kernel = _HPF_KERNELS.get(sr)
        if kernel is None:
            kernel = _get_hpf_kernel(sr, 80.0)
            _HPF_KERNELS[sr] = kernel
        need_tail = len(kernel) - 1
        half_delay = need_tail // 2
        samples = np.frombuffer(pcm, dtype=np.int16).astype(np.float32) / 32768.0
        if len(samples) == 0:
            return pcm, prev_tail
        if prev_tail is None or len(prev_tail) != need_tail:
            # Первый чанк ответа — нулевое заполнение слева (без скачка)
            padded = np.concatenate([np.zeros(need_tail, dtype=np.float32), samples])
        else:
            padded = np.concatenate([prev_tail, samples])
        new_tail = padded[-need_tail:].copy()
        # 1. Линейно-фазовый HPF 80 Гц FIR: совмещаем задержку сигнала с центром окна
        lp = np.convolve(padded, kernel, mode="valid")
        delayed = padded[half_delay : half_delay + len(samples)]
        filtered = delayed - lp
        # 2. RMS Leveling
        rms = np.sqrt(np.mean(filtered**2) + 1e-9)
        target_rms = 0.12
        makeup_gain = np.clip(target_rms / max(rms, 0.03), 0.95, 2.2)
        boosted = filtered * makeup_gain
        # 3. tanh soft-clipper / limiter
        compressed = np.tanh(boosted * 1.05) / 1.05
        out = np.clip(np.round(compressed * 32767.0), -32768, 32767).astype(np.int16).tobytes()
        return out, new_tail
    except Exception as e:
        log.debug(f"[voice] DSP stream ошибка: {e}")
        return pcm, prev_tail


def apply_voice_dsp(pcm: bytes, sample_rate: int = 24000) -> bytes:
    """Мягкий voice-chain (stateless-обёртка для совместимости)."""
    out, _ = apply_voice_dsp_stream(pcm, sample_rate, None)
    return out


def _fade_out_pcm(pcm_bytes: bytearray, samples_count: int, channels: int = 1) -> bytes:
    """Применяет плавный линейный fade-out на samples_count сэмплов для устранения щелчков."""
    if not pcm_bytes or np is None:
        return b""
    total_bytes = min(len(pcm_bytes), samples_count * channels * 2)
    total_bytes = (total_bytes // (channels * 2)) * (channels * 2)
    if total_bytes <= 0:
        return b""
    arr = np.frombuffer(pcm_bytes[:total_bytes], dtype=np.int16).astype(np.float32)
    num_frames = total_bytes // (channels * 2)
    ramp = np.linspace(1.0, 0.0, num_frames, dtype=np.float32)
    if channels == 1:
        arr = arr * ramp
    else:
        ramp_stereo = np.repeat(ramp, channels)
        arr = arr * ramp_stereo
    return np.clip(np.round(arr), -32768, 32767).astype(np.int16).tobytes()


class Player:
    """
    Простой потоковый плеер без jitter buffer.
    feed() добавляет PCM в очередь, callback читает синхронно.
    """

    # Значения по умолчанию (экземпляр, созданный без __init__, тоже работает)
    _preroll_bytes = 0
    _rebuffer_bytes = 0
    _rebuffer_max_bytes = 0
    _rebuffer_level = 0
    _dsp_tail = None
    _first_chunk_ts = 0.0
    _rebuffer_ts = 0.0
    _rebuffering = False
    _started = False
    _ended = False
    _format_logged = False
    _ur_count = _ur_total = _ur_max = _ur_cur = 0
    _cable_stream = None
    _cable_lock = None
    _cable_buf = None

    def __init__(self, rate: int):
        self._rate   = rate
        self._buf    = bytearray()
        self._lock   = threading.Lock()
        self._stream = None
        self._stream_lock = threading.Lock()
        self.last_feed_ts = 0.0   # time.monotonic() последнего feed/feed_binary
        # Адаптивный jitter-буфер: быстрый старт (PLAYER_PREROLL_MS=200мс),
        # при реальном underrun внутри ответа плавно расширяется до PLAYER_REBUFFER_MAX_MS.
        self._preroll_bytes = int(getattr(config, "PLAYER_PREROLL_MS", 200) * rate / 1000) * 2
        self._rebuffer_bytes = int(getattr(config, "PLAYER_REBUFFER_MS", 220) * rate / 1000) * 2
        self._rebuffer_max_bytes = int(getattr(config, "PLAYER_REBUFFER_MAX_MS", 500) * rate / 1000) * 2
        self._cable_stream = None
        self._cable_lock = threading.Lock()
        self._cable_buf = bytearray()
        self._last_cable_retry = 0.0
        self._current_device_id = None
        self._last_win_endpoint_id, _ = _get_windows_default_endpoint()
        self._resuming_from_underrun = False
        self._reset_response()
        if sd is None:
            self._output_disabled = True
            log.warning("[voice] sounddevice unavailable, audio output disabled")
            return
        self._open_stream()
        # Виртуальный кабель открывает сторожевой поток, а не конструктор:
        # поиск кабеля пробует реальные аудиопотоки, это медленно и может
        # уронить процесс на проблемном драйвере (и в тестах без карты).
        threading.Thread(target=self._watchdog, daemon=True).start()

    def _open_stream(self, force: bool = False):
        dev_id, name = find_output_device()
        with self._stream_lock:
            if not force and self._stream and getattr(self._stream, "active", False):
                if getattr(self, "_current_device_id", "unset") == dev_id:
                    # Устройство не менялось и поток активен — не переоткрываем, сохраняя непрерывность потока
                    return
            self._current_device_id = dev_id
            if self._stream:
                try:
                    self._stream.stop()
                    self._stream.close()
                except Exception:
                    pass
                self._stream = None

            for dev in ([dev_id] if dev_id is not None else []) + [None]:
                try:
                    s = sd.RawOutputStream(
                        samplerate=self._rate,
                        channels=1,
                        dtype="int16",
                        blocksize=_BLOCKSIZE,
                        device=dev,
                        callback=self._callback,
                        latency="low",
                    )
                    s.start()
                    self._stream = s
                    log.info(f"[voice] Аудио-выход открыт: {name if dev == dev_id else 'дефолт'}")
                    log.info(f"[voice] Все устройства вывода:\n{list_output_devices()}")
                    break
                except Exception as e:
                    log.warning(f"[voice] Устройство {dev}: {e}")

    def _open_cable_stream(self):
        if not sd:
            return
        cable_idx, cable_name = find_cable_device()
        if cable_idx is None:
            log.warning("[voice] Виртуальный кабель не найден среди устройств вывода")
            return
        with self._cable_lock:
            if self._cable_stream:
                try:
                    self._cable_stream.stop()
                    self._cable_stream.close()
                except Exception:
                    pass
                self._cable_stream = None
            try:
                # 48000 Hz, 2 канала (Stereo), blocksize 1024 сэмплов
                # Полное совпадение с нативной конфигурацией VB-Audio Cable (ch 2, 48000 Hz, 1024 smp)
                self._cable_stream = sd.RawOutputStream(
                    samplerate=48000,
                    channels=2,
                    dtype="int16",
                    blocksize=1024,
                    device=cable_idx,
                    callback=self._cable_callback,
                    latency="low",
                )
                self._cable_stream.start()
                log.info(f"[voice] Вывод в виртуальный кабель Discord открыт (WASAPI 48кГц Стерео, блок 1024): dev {cable_idx} ({cable_name})")
            except Exception as e:
                log.warning(f"[voice] Кабель Discord (dev {cable_idx}) не открыт: {e}")

    def _cable_callback(self, outdata, frames, time_info, status):
        need = frames * 4  # 2 channels * 2 bytes/sample
        n = 0
        with self._lock:
            n = min(need, len(self._cable_buf))
            if n:
                outdata[:n] = bytes(self._cable_buf[:n])
                del self._cable_buf[:n]
        if n < need:
            outdata[n:] = b"\x00" * (need - n)

    def _check_audio_output_switch(self) -> bool:
        """Проверяет смену системного аудио-выхода Windows и переоткрывает поток без сброса буфера."""
        preferred = str(getattr(config, "AUDIO_OUTPUT_DEVICE", "default") or "default").lower()
        if preferred in ("default", ""):
            ep_id, ep_name = _get_windows_default_endpoint()
            prev_ep = getattr(self, "_last_win_endpoint_id", None)
            if ep_id is not None and ep_id != prev_ep:
                self._last_win_endpoint_id = ep_id
                if prev_ep is not None:
                    log.info(f"[voice] Авто-переключение аудио-выхода Windows → {ep_name or ep_id}")
                    _refresh_sounddevice()
                    self._open_stream(force=True)
                    return True
        return False

    def _watchdog(self):
        try:
            self._last_cable_retry = time.monotonic()
            self._open_cable_stream()
        except Exception as e:
            log.warning(f"[voice] Кабель Discord: {type(e).__name__}: {e}")
        time.sleep(2.0)
        while True:
            time.sleep(_WATCHDOG_POLL_SEC)
            try:
                switched = self._check_audio_output_switch()
                if not switched:
                    with self._stream_lock:
                        alive = self._stream and self._stream.active
                    if not alive:
                        log.warning("[voice] Стрим упал — переоткрываем")
                        _refresh_sounddevice()
                        self._open_stream(force=True)
            except Exception:
                pass
            try:
                now = time.monotonic()
                with self._cable_lock:
                    cable_alive = self._cable_stream and self._cable_stream.active
                if not cable_alive and (now - self._last_cable_retry) >= 30.0:
                    self._last_cable_retry = now
                    self._open_cable_stream()
            except Exception:
                pass

    def _reset_response(self):
        """Счётчики одного ответа (под self._lock или в __init__)."""
        self._format_logged = False  # формат и частота ответа — один раз в лог
        self._first_chunk_ts = 0.0
        self._rebuffer_ts = 0.0
        self._rebuffering = False
        self._rebuffer_level = 0
        self._dsp_tail = None
        self._started = False     # звук этого ответа уже пошёл
        self._ended   = False     # tts_end получен
        self._ur_count = 0        # разрывов (underrun) за ответ
        self._ur_total = 0        # байт тишины в разрывах
        self._ur_max   = 0        # самая длинная пауза, байт
        self._ur_cur   = 0        # текущая пауза, байт

    def _current_rebuffer_target(self) -> int:
        """Текущий адаптивный порог повторного набора буфера (в байтах)."""
        base = getattr(self, "_rebuffer_bytes", 0)
        if base <= 0:
            return self._preroll_bytes
        cap = getattr(self, "_rebuffer_max_bytes", 0) or int(500 * self._rate / 1000) * 2
        lvl = int(getattr(self, "_rebuffer_level", 0))
        if lvl <= 0:
            return min(base, cap)
        ms = _REBUFFER_STEPS_MS[min(lvl, len(_REBUFFER_STEPS_MS) - 1)]
        target = max(base, int(ms * self._rate / 1000) * 2)
        return min(target, cap)

    def _bytes_ms(self, n: int) -> int:
        return int(n / 2 / self._rate * 1000)

    def _finish_response(self):
        """Конец ответа: один INFO о разрывах, сброс счётчиков (под self._lock)."""
        if self._started and self._ur_count:
            log.info(f"[voice] underrun: {self._ur_count} раз, всего "
                     f"{self._bytes_ms(self._ur_total)} мс, макс. пауза "
                     f"{self._bytes_ms(self._ur_max)} мс")
        self._reset_response()

    def _callback(self, outdata, frames, time_info, status):
        need = frames * 2
        with self._lock:
            n = 0
            now = time.monotonic()
            if not self._started and self._buf:
                # Ждём предзаполнения (PLAYER_PREROLL_MS)
                if (len(self._buf) >= self._preroll_bytes or self._ended
                        or now - self._first_chunk_ts >= _PREROLL_MAX_WAIT):
                    self._started = True
            if self._started and getattr(self, "_rebuffering", False):
                rebuf_need = self._current_rebuffer_target()
                if (len(self._buf) >= rebuf_need or self._ended
                        or now - getattr(self, "_rebuffer_ts", 0.0) >= _REBUFFER_MAX_WAIT):
                    self._rebuffering = False
                    self._rebuffer_ts = 0.0
                else:
                    # Ждём повторного набора буфера, чтобы не дребезжать микро-паузами
                    self._ur_cur += need
                    self._ur_total += need
                    self._ur_max = max(self._ur_max, self._ur_cur)
                    outdata[:] = b"\x00" * need
                    return
            if self._started:
                n = min(need, len(self._buf))
                if n:
                    chunk = bytes(self._buf[:n])
                    del self._buf[:n]
                    # Если была пауза/underrun и звук возобновляется — плавный micro fade-in (3-4 мс)
                    if getattr(self, "_resuming_from_underrun", False) and n >= 96 and np is not None:
                        try:
                            fade_len = min(n // 2, 96)
                            arr = np.frombuffer(chunk, dtype=np.int16).astype(np.float32)
                            arr[:fade_len] *= np.linspace(0.0, 1.0, fade_len, dtype=np.float32)
                            chunk = np.clip(np.round(arr), -32768, 32767).astype(np.int16).tobytes()
                        except Exception:
                            pass
                        self._resuming_from_underrun = False
                    outdata[:n] = chunk
                if n < need and not self._ended:
                    # Звук шёл, а данных не хватило — разрыв (underrun) + включаем re-buffer
                    # Применяем micro fade-out (3-4 мс) к хвосту outdata[:n] перед тишиной
                    if n >= 96 and np is not None:
                        try:
                            fade_len = min(n // 2, 96)
                            tail_arr = np.frombuffer(outdata[n - fade_len * 2:n], dtype=np.int16).astype(np.float32)
                            tail_arr *= np.linspace(1.0, 0.0, fade_len, dtype=np.float32)
                            outdata[n - fade_len * 2:n] = np.clip(np.round(tail_arr), -32768, 32767).astype(np.int16).tobytes()
                        except Exception:
                            pass
                    self._resuming_from_underrun = True
                    if self._ur_cur == 0:
                        self._ur_count += 1
                    if getattr(self, "_rebuffer_bytes", 0) > 0 and not self._buf:
                        if not getattr(self, "_rebuffering", False):
                            # Адаптивно поднимаем запас для следующего возможного провала в этом же ответе
                            self._rebuffer_level = min(
                                getattr(self, "_rebuffer_level", 0) + (1 if self._ur_count > 1 else 0),
                                len(_REBUFFER_STEPS_MS) - 1,
                            )
                        self._rebuffering = True
                        self._rebuffer_ts = now
                    self._ur_cur += need - n
                    self._ur_total += need - n
                    self._ur_max = max(self._ur_max, self._ur_cur)
                elif n == need:
                    self._ur_cur = 0
                    self._resuming_from_underrun = False
                if self._ended and not self._buf:
                    self._finish_response()
        if n < need:
            outdata[n:] = b"\x00" * (need - n)

    def feed(self, pcm: bytes, rate: int | None = None, fmt: str = "json"):
        """Добавляет PCM (16 бит, моно) в буфер. rate — частота чанка: если она не совпадает
        с частотой выхода, звук пересчитывается, иначе голос звучит выше или ниже («другой голос»)."""
        if not pcm or getattr(self, "_output_disabled", False):
            return
        rate = int(rate) if rate else self._rate
        if rate != self._rate:
            pcm = resample_pcm16(pcm, rate, self._rate)
        # Потоковый DSP voice-chain с переносом хвоста FIR-фильтра (без щелчков на стыках)
        with self._lock:
            if not self._format_logged:
                self._format_logged = True
                log.info("[voice] ответ: %s, %d Гц%s", fmt, rate,
                         "" if rate == self._rate else f" → пересчёт в {self._rate} Гц")
            if self._ended:
                # Новый ответ после tts_end, а старый ещё не доигран
                self._finish_response()
            if not self._started and not self._first_chunk_ts:
                self._first_chunk_ts = time.monotonic()
            prev_tail = getattr(self, "_dsp_tail", None)
        pcm, new_tail = apply_voice_dsp_stream(pcm, self._rate, prev_tail)
        with self._lock:
            if getattr(self, "_dsp_tail", None) is prev_tail:
                self._dsp_tail = new_tail
            import numpy as np
            # 1. Громкость наушников мастера (микшер VOICE_VOLUME 0..100%)
            vol_pct = getattr(config, "VOICE_VOLUME", 50)
            gain = max(0.0, min(1.0, vol_pct / 100.0))
            if gain != 1.0:
                pcm_arr = np.frombuffer(pcm, dtype=np.int16)
                pcm_head = (pcm_arr * gain).astype(np.int16).tobytes()
            else:
                pcm_head = pcm
            self._buf.extend(pcm_head)

            # 2. Вывод в кабель Discord ТОЛЬКО при включённом режиме звонка (Call Mode)!
            from desktop.core.features import get_call_mode_manager
            cm = get_call_mode_manager()
            cable_s = getattr(self, '_cable_stream', None)
            if cm.active and cable_s and getattr(cable_s, 'active', False):
                pcm_arr = np.frombuffer(pcm, dtype=np.int16)
                # Переводим 24кГц моно -> 48кГц стерео для виртуального кабеля Discord
                pcm_48k = np.repeat(pcm_arr, 2)
                c_pct = getattr(config, "CABLE_VOLUME", 85)
                c_gain = max(0.0, min(1.0, c_pct / 100.0))
                if c_gain != 1.0:
                    pcm_scaled = (pcm_48k * c_gain).astype(np.int16)
                else:
                    pcm_scaled = pcm_48k
                pcm_stereo = np.column_stack((pcm_scaled, pcm_scaled)).ravel().tobytes()
                if getattr(self, '_cable_buf', None) is not None:
                    self._cable_buf.extend(pcm_stereo)
            self.last_feed_ts = time.monotonic()

    def feed_binary(self, data: bytes):
        """Бинарный чанк: 4 байта заголовок (частота, little-endian) + PCM."""
        pcm, rate = decode_binary_chunk(data)
        if pcm:
            self.feed(pcm, rate, fmt="binary")

    def flush(self):
        """Конец фразы (tts_end): буфер доиграет сам, затем итог по разрывам."""
        with self._lock:
            self._ended = True
            if not self._buf:
                self._finish_response()

    def interrupt(self):
        """Баржинг — плавный fade-out на 8–10 мс перед сбросом, чтобы убрать щелчки."""
        with self._lock:
            fade_samples = int(self._rate * 0.010)
            faded_main = _fade_out_pcm(self._buf, fade_samples, channels=1)
            self._buf.clear()
            if faded_main:
                self._buf.extend(faded_main)

            fade_cable_samples = int(48000 * 0.010)
            faded_cable = _fade_out_pcm(self._cable_buf, fade_cable_samples, channels=2)
            self._cable_buf.clear()
            if faded_cable:
                self._cable_buf.extend(faded_cable)

            self._finish_response()
            if self._buf:
                # Хвост fade-out (10 мс) доиграет и тихо завершится без ложного underrun
                self._started = True
                self._ended = True

    def buffer_bytes(self) -> int:
        with self._lock:
            return len(self._buf)

    def switch_device(self, device_id=None):
        if device_id is not None:
            import os
            os.environ["AUDIO_OUTPUT_DEVICE"] = str(device_id)
        self._open_stream()

    def is_playing(self) -> bool:
        with self._lock:
            return len(self._buf) > 0

    def is_drained(self) -> bool:
        """В буфере нет непроигранного звука."""
        with self._lock:
            return len(self._buf) == 0

    def get_buffer_ms(self) -> float:
        with self._lock:
            return (len(self._buf) // 2) / self._rate * 1000
