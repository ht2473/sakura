"""core/hearing.py — слух.

Архитектура:
  - Vosk ловит wake word «Сакура» (лёгкая модель small-ru-0.22)
  - Silero VAD определяет начало/конец речи
  - GigaAM v4_ctc распознаёт фразу (по умолчанию, CPU)
  - Vosk — фолбэк STT, если GigaAM недоступен
  - Анализ просодии голоса (энергия/темп → mood_vector)
  - Голосовые закладки («запомни это» → память без VPS-вызова)
"""

import gc
import json
import logging
import os
import re
import threading
import time
import warnings

from desktop.core import config

try:    import sounddevice as sd
except ImportError: sd = None
try:    import numpy as np
except ImportError: np = None
try:    import torch; torch.set_num_threads(1)
except ImportError: torch = None
try:    from vosk import Model as VoskModel, KaldiRecognizer
except ImportError: VoskModel = KaldiRecognizer = None
try:    from silero_vad import load_silero_vad
except ImportError: load_silero_vad = None

# GigaAM — основной STT. Импорт ленивый (в _get_gigaam_model),
# здесь только флаг наличия пакета для отчётов Hearing.run().
try:
    import importlib.util as _ilu
    _GIGAAM_AVAILABLE = _ilu.find_spec("gigaam") is not None
except Exception:
    _GIGAAM_AVAILABLE = False

# ── Подавить безобидный шум GigaAM/torch в логах ─────────────────────
# FutureWarning про weights_only (torch.load внутри gigaam) и
# WARNING про fp16 на CPU — проверено, на качество не влияют.
warnings.filterwarnings(
    "ignore", message=".*weights_only.*", category=FutureWarning,
)
for _noisy_logger in ("gigaam",):
    logging.getLogger(_noisy_logger).setLevel(logging.ERROR)

log = logging.getLogger("sakura.hearing")

logging.getLogger("httpx").setLevel(logging.WARNING)

# Микрофон и слово «Сакура» глушатся, пока Сакура говорит, и ещё столько секунд после —
# чтобы хвост озвучки из колонок не распознался как команда.
_TTS_TAIL = 0.7


def _end_silence_for(speech_sec: float) -> float:
    """Сколько тишины ждать до конца фразы: короткая речь — меньше."""
    if speech_sec < config.VAD_SHORT_UTTER_SEC:
        return config.VAD_END_SILENCE_SHORT
    return config.VAD_END_SILENCE

# ── Общие Vosk-модели для wake-word и STT ─────────────────────────
_shared_vosk_model_wake = None
_shared_vosk_model_stt  = None
_shared_vosk_path_wake  = None
_shared_vosk_path_stt   = None


def _get_shared_model(kind: str = "wake"):
    """Загружает Vosk-модель для wake-word или STT и кеширует результат."""
    global _shared_vosk_model_wake, _shared_vosk_model_stt
    global _shared_vosk_path_wake, _shared_vosk_path_stt

    if kind == "wake" and _shared_vosk_model_wake is not None:
        return _shared_vosk_model_wake
    if kind == "stt" and _shared_vosk_model_stt is not None:
        return _shared_vosk_model_stt

    def _load_model(path: str, kind_name: str):
        if not os.path.isdir(path):
            return None
        try:
            model = VoskModel(path)
            log.info(f"[Vosk] {kind_name} модель загружена: {path}")
            return model
        except MemoryError:
            log.error(f"Недостаточно памяти для {kind_name} модели ({path}).")
            return None
        except Exception as e:
            log.error(f"Ошибка загрузки {kind_name} модели ({path}): {e}")
            return None

    if not VoskModel:
        log.warning("Vosk не установлен, модели загрузить нельзя.")
        return None

    wake_path = os.path.join(config.BASE_DIR, config.VOSK_MODEL_PATH) \
        if not os.path.isabs(config.VOSK_MODEL_PATH) else config.VOSK_MODEL_PATH
    if kind == "wake":
        model = _load_model(wake_path, "wake-word")
        if model is not None:
            _shared_vosk_model_wake = model
            _shared_vosk_path_wake = wake_path
        return model

    # STT model may be different from wake-word model.
    _stt_cfg = getattr(config, "VOSK_STT_MODEL", None)
    if _stt_cfg and os.path.isabs(_stt_cfg):
        stt_path = _stt_cfg
    elif _stt_cfg:
        stt_path = os.path.join(config.BASE_DIR, _stt_cfg)
    else:
        stt_path = None
    if stt_path and os.path.isdir(stt_path):
        model = _load_model(stt_path, "STT")
        if model is not None:
            _shared_vosk_model_stt = model
            _shared_vosk_path_stt = stt_path
            return model
        log.warning("Откат на wake-word модель для STT.")
    else:
        if stt_path:
            log.info(f"STT модель не найдена: {stt_path}. Буду использовать wake-word модель.")

    model = _load_model(wake_path, "STT")
    if model is not None:
        _shared_vosk_model_stt = model
        _shared_vosk_path_stt = wake_path
    return model

_BOOKMARK_RE = re.compile(
    r"сакура[,\s]*|запомни это[,\s]*|сохрани это[,\s]*|заметь это[,\s]*|в память[,\s]*",
    re.IGNORECASE,
)
_BOOKMARK_KW = ("запомни это", "сохрани это", "заметь это", "в память")


def _bookmark_content(text: str) -> str | None:
    """Текст закладки («Сакура, запомни это: …») или None, если не закладка.

    e2e-модели ставят запятые, двоеточия, «!»/«?» — снимаем их по краям.
    """
    if not any(kw in text.lower() for kw in _BOOKMARK_KW):
        return None
    content = _BOOKMARK_RE.sub("", text).strip(" ,.:;!?…—")
    return content if len(content) > 2 else None


def _enable_cuda_libs():
    if os.name != "nt":
        return
    import site
    roots = list(site.getsitepackages())
    user  = site.getusersitepackages()
    if user:
        roots.append(user)
    for base in roots:
        for lib in ("cublas", "cudnn"):
            path = os.path.join(base, "nvidia", lib, "bin")
            if os.path.isdir(path):
                try:
                    os.add_dll_directory(path)
                except OSError:
                    pass


class SileroVAD:
    SR    = 16000
    FRAME = 512

    def __init__(self):
        self._model = load_silero_vad()

    def speech_prob(self, pcm16: bytes) -> float:
        audio = np.frombuffer(pcm16, dtype=np.int16).astype(np.float32) / 32768.0
        if len(audio) != self.FRAME:
            return 0.0
        return self._model(torch.from_numpy(audio), self.SR).item()

    def reset(self):
        self._model.reset_states()


# ── Определение вопроса (Vosk редко ставит «?») ────────────────────────

# Вопросительные слова в начале фразы
_Q_FIRST = (
    "что", "чё", "чо", "как", "какой", "какая", "какое", "какие", "каков",
    "который", "которая", "которое", "во сколько",
    "где", "куда", "откуда", "когда", "почему", "зачем", "отчего",
    "кто", "кого", "кому", "чей", "чья", "чьё", "сколько", "насколько",
    "разве", "неужели", "правда", "правда ли", "можешь", "можно",
    "а что", "а как", "а где", "а когда", "а кто", "а сколько", "а почему",
)
# Вопросительные обороты в любом месте
_Q_ANY = (
    "можешь ли", "можно ли", "не так ли", "не правда ли",
    "что думаешь", "как думаешь", "как считаешь", "что скажешь",
    "согласна", "знаешь ли", "помнишь ли",
)


def _normalize_question(text: str) -> str:
    """
    Vosk редко ставит «?». Определяем вопрос по вопросительным
    словам и дописываем «?», чтобы дальше его правильно разграничивали.
    """
    if not text:
        return text
    t = text.strip()
    if t.endswith("?"):
        return t

    low = t.lower().lstrip("аи, ")  # «а что...», «и где...»
    first_word = low.split()[0] if low.split() else ""

    is_question = (
        first_word in _Q_FIRST
        or any(low.startswith(q + " ") or low == q for q in _Q_FIRST)
        or any(q in low for q in _Q_ANY)
    )

    if is_question:
        # Убираем точку в конце если есть, ставим «?»
        t = t.rstrip(" .…")
        return t + "?"
    return t


def _is_question(text: str) -> bool:
    """Распознаёт вопрос в тексте без знака препинания.

    1) Первое слово/оборот из _Q_FIRST или оборот из _Q_ANY —
       проверяем через сам _normalize_question, чтобы правило
       совпадало с логикой «вопросительное слово в начале»;
    2) частица «ли» («работает ли это»), кроме составного «то ли»
       («то ли дождь то ли снег» — это не вопрос).
    """
    if _normalize_question(text).endswith("?"):
        return True

    parts = [w.strip(",.!?:;«»…") for w in text.lower().split()]
    for i, w in enumerate(parts):
        if w == "ли" and not (i > 0 and parts[i - 1] == "то"):
            return True
    return False


# ── GigaAM STT (основной; грузится ОДИН раз при старте, device='cpu') ──
# Проверено вживую: gigaam.load_model('v2_ctc', device='cpu'),
# первый запуск качает ~444 МБ, из кэша грузится за ~1.4с,
# «открой дискорд» → 'открой дискорд' за 0.47с (Vosk давал мусор).
_shared_gigaam_model = None
_shared_gigaam_name = ""     # имя загруженной модели (v2_ctc, v3_e2e_ctc, …)
_shared_gigaam_lock = threading.Lock()


def _gigaam_wanted() -> bool:
    """Выбран ли GigaAM через STT_ENGINE (с учётом легаси GIGAAM_ENABLED)."""
    engine = str(getattr(config, "STT_ENGINE", "gigaam") or "gigaam").strip().lower()
    if engine not in ("gigaam", "vosk"):
        log.warning(f"Неизвестный STT_ENGINE={engine!r} — использую gigaam.")
        engine = "gigaam"
    if engine == "vosk":
        return False
    return bool(getattr(config, "GIGAAM_ENABLED", True))


def _gigaam_device() -> str:
    """ТОЛЬКО cpu: на GPU у GigaAM жалобы на утечку памяти."""
    dev = str(getattr(config, "GIGAAM_DEVICE", "cpu") or "cpu").strip().lower()
    if dev != "cpu":
        log.warning(f"GIGAAM_DEVICE={dev!r} не поддерживается — использую 'cpu'.")
        dev = "cpu"
    return dev


# ── GigaAM: точка подмены для тестов ────────────────────────────────
# hearing.py делает ленивый `from gigaam import load_model` ВНУТРИ
# _get_gigaam_model(). Чтобы тесты могли подсунуть мок БЕЗ скачивания
# 444 МБ чекпоинта, резолвим загрузчик через эту обёртку.
def _giga_load_model(model_name, device="cpu", **kw):
    from gigaam import load_model as _real_load
    return _real_load(model_name, device=device, **kw)


_GIGAAM_FALLBACK_MODEL = "v2_ctc"


def _audio_seconds(audio) -> float:
    """Длина аудио (float32 моно, MIC_RATE) в секундах — для лога [STT]."""
    try:
        n = getattr(audio, "size", None)
        if n is None:
            n = len(audio)
        return n / float(getattr(config, "MIC_RATE", 16000))
    except Exception:
        return 0.0


def _is_v4_model(model_name: str) -> bool:
    """Модель GigaAM v4 (ai-sage/GigaAM-v4 через HuggingFace transformers)."""
    return (model_name or "").strip().lower().startswith("v4")


def _giga_v4_revision(model_name: str) -> str:
    """v4_ctc / v4_e2e_ctc → 'ctc', всё остальное v4* → 'rnnt'."""
    low = (model_name or "").strip().lower()
    return "ctc" if "ctc" in low else "rnnt"


def _giga_v4_load_model(model_name: str, device: str = "cpu"):
    """Загружает ai-sage/GigaAM-v4 через transformers (RU+EN dual-head)."""
    from transformers import AutoModel
    rev = _giga_v4_revision(model_name)
    # Pin the executable model code, including on background retries.
    revisions = {"ctc": "5b81216afa29c8b5a1a3e64c424c8416e18c1e5b", "rnnt": "9fe3ebf50c9e0cce5eed60d546938632238b6a96"}
    kwargs = {"revision": revisions[rev], "trust_remote_code": True}
    try:
        model = AutoModel.from_pretrained("ai-sage/GigaAM-v4", fp16_encoder=False, **kwargs)
    except TypeError:
        model = AutoModel.from_pretrained("ai-sage/GigaAM-v4", **kwargs)
    if hasattr(model, "to"):
        model = model.to(device)
    if hasattr(model, "eval"):
        model.eval()
    return model


def _load_gigaam_one(model_name: str, device: str):
    """Загружает одну модель GigaAM (v2/v3/multilingual или v4). Исключение — если не вышло."""
    if _is_v4_model(model_name):
        return _giga_v4_load_model(model_name, device)
    with warnings.catch_warnings():
        # Глушим FutureWarning про weights_only (внутри torch.load
        # в gigaam) — безобиден, но засоряет вывод. Проверено.
        warnings.filterwarnings(
            "ignore", message=".*weights_only.*",
            category=FutureWarning,
        )
        # Загрузчик резолвится через _giga_load_model (точка подмены
        # для тестов) — в проде это настоящий gigaam.load_model.
        _giga_load = _giga_load_model
        # Совместимость torch: gigaam вызывает torch.load() без
        # weights_only, что ломается на torch>=2.6 (UnpicklingError:
        # дефолт стал True). Чекпоинт — из доверенного кэша gigaam,
        # поэтому на время загрузки подменяем дефолт на False.
        # ТОЛЬКО device='cpu'.
        _orig_torch_load = torch.load

        def _trusted_load(*a, **k):
            k.setdefault("weights_only", False)
            return _orig_torch_load(*a, **k)

        torch.load = _trusted_load
        try:
            # fp16_encoder=False: на CPU fp16 всё равно не
            # поддерживается, зато не эмитится WARNING
            # «fp16 is not supported on CPU».
            model = _giga_load(
                model_name, device=device, fp16_encoder=False,
            )
        finally:
            torch.load = _orig_torch_load
    model.eval()
    return model


def _get_gigaam_model():
    """Загружает GigaAM один раз и кеширует. Возвращает None если недоступен.

    Цепочка:
      - v4*: GIGAAM_MODEL → v3_e2e_ctc → v2_ctc → (None: Vosk)
      - остальные: GIGAAM_MODEL → v2_ctc → (None: Vosk)
    """
    global _shared_gigaam_model, _shared_gigaam_name
    if _shared_gigaam_model is not None:
        return _shared_gigaam_model
    with _shared_gigaam_lock:
        if _shared_gigaam_model is not None:
            return _shared_gigaam_model
        if torch is None:
            log.warning("GigaAM недоступен: нет torch.")
            return None
        wanted = str(getattr(config, "GIGAAM_MODEL", _GIGAAM_FALLBACK_MODEL)
                     or _GIGAAM_FALLBACK_MODEL).strip()
        if not _GIGAAM_AVAILABLE and not _is_v4_model(wanted):
            return None
        chain = [wanted]
        if _is_v4_model(wanted):
            for fb in ("v3_e2e_ctc", _GIGAAM_FALLBACK_MODEL):
                if fb not in chain and _GIGAAM_AVAILABLE:
                    chain.append(fb)
        elif wanted != _GIGAAM_FALLBACK_MODEL:
            chain.append(_GIGAAM_FALLBACK_MODEL)
        device = _gigaam_device()
        for i, model_name in enumerate(chain):
            try:
                model = _load_gigaam_one(model_name, device)
            except Exception as e:
                nxt = chain[i + 1] if i + 1 < len(chain) else "Vosk"
                log.warning(f"[STT] модель {model_name} не загрузилась ({e}), пробую {nxt}")
                continue
            _shared_gigaam_model = model
            _shared_gigaam_name = model_name
            log.info(f"[STT] Движок: GigaAM {model_name} ({device})")
            return model
        return None


class SpeechRecognizer:
    """GigaAM — основной STT; Vosk — фолбэк, если GigaAM недоступен.

    transcribe(audio) принимает numpy float32 16 кГц моно (ровно то, что
    отдаёт Hearing._capture после нормализации int16/32768) и возвращает
    строку. Потокобезопасно (один lock на оба бэкенда).
    """

    def __init__(self):
        self._gigaam  = None
        self._gigaam_name = ""
        self._model   = None  # Vosk fallback (ленивый: грузим по требованию)
        self._lock    = threading.Lock()
        self.backend  = "none"
        self._fallback_reason = ""
        self._retry_at = time.monotonic() + 60
        self._recovering = False
        self._last_stt_ms = None
        self._failures = 0
        self._generation = 0
        # Грузить ОДИН раз при старте агента, держать в памяти.
        reason = ""
        if not _gigaam_wanted():
            engine = str(getattr(config, "STT_ENGINE", "gigaam") or "gigaam").strip().lower()
            if engine == "vosk":
                reason = "STT_ENGINE=vosk"
            else:
                reason = "GIGAAM_ENABLED=0"
        elif torch is None:
            reason = "нет torch"
        elif not _GIGAAM_AVAILABLE and not _is_v4_model(getattr(config, "GIGAAM_MODEL", "")):
            reason = "gigaam не установлен"
        else:
            self._gigaam = _get_gigaam_model()
            self._gigaam_name = _shared_gigaam_name
            if self._gigaam is None:
                reason = "не загрузился"
        if self._gigaam is not None:
            self.backend = "gigaam"
        else:
            self._fallback_reason = reason or "недоступен"
            # Vosk грузим СРАЗУ (не лениво): фолбэк должен быть готов
            # к первой же фразе, а wake-модель всё равно уже в памяти.
            self._model = self._build()
            if self._model is not None:
                self.backend = "vosk"
                log.info(f"[STT] Движок: Vosk (фолбэк, причина: {self._fallback_reason})")
            else:
                log.warning("STT недоступен: ни GigaAM, ни Vosk не загружены.")

    def reload(self, engine: str | None = None, model_name: str | None = None) -> str:
        """Переключает STT-движок/модель на лету без перезапуска ядра."""
        global _shared_gigaam_model, _shared_gigaam_name
        with self._lock:
            if engine:
                config.STT_ENGINE = str(engine).strip().lower()
            if model_name:
                config.GIGAAM_MODEL = str(model_name).strip().lower()
            self._generation = getattr(self, "_generation", 0) + 1
            self._retry_at = time.monotonic() + 60
            self._failures = 0
            self._last_stt_ms = None
            if not _gigaam_wanted():
                self._gigaam = None
                self._gigaam_name = ""
                self._model = self._model or self._build()
                self.backend = "vosk" if self._model is not None else "none"
                self._fallback_reason = "STT_ENGINE=vosk"
                log.info(f"[STT] Переключено на {self.backend}")
                return self.backend
            with _shared_gigaam_lock:
                _shared_gigaam_model = None
                _shared_gigaam_name = ""
            gc.collect()
            model = _get_gigaam_model()
            if model is not None:
                self._gigaam = model
                self._gigaam_name = _shared_gigaam_name
                self.backend = "gigaam"
                self._fallback_reason = ""
                log.info(f"[STT] Переключено на GigaAM {self._gigaam_name}")
                return f"gigaam:{self._gigaam_name}"
            self._gigaam = None
            self._gigaam_name = ""
            self._model = self._model or self._build()
            self.backend = "vosk" if self._model is not None else "none"
            self._fallback_reason = "не загрузился"
            log.warning("[STT] Не удалось переключить на GigaAM — остался на %s", self.backend)
            return self.backend

    def diagnostics(self) -> dict:
        wanted = config.GIGAAM_MODEL if _gigaam_wanted() else "vosk"
        active = self._gigaam_name or self.backend
        return {
            "requested": wanted, "active": active,
            "reason": (self._fallback_reason or "основная модель недоступна") if active != wanted else "",
            "recovering": self._recovering, "last_ms": self._last_stt_ms, "failures": self._failures,
        }

    def _retry_primary(self):
        """Called under _lock. A failed retry must not evict a usable fallback."""
        if not hasattr(self, "_retry_at") or not _gigaam_wanted() or self._gigaam_name == config.GIGAAM_MODEL:
            return
        now = time.monotonic()
        if self._recovering or now < self._retry_at or torch is None:
            return
        generation, wanted = self._generation, config.GIGAAM_MODEL
        self._recovering = True
        self._retry_at = now + 300

        def recover():
            global _shared_gigaam_model, _shared_gigaam_name
            try:
                with _shared_gigaam_lock:
                    loaded = _load_gigaam_one(wanted, _gigaam_device())
                    if loaded is None:
                        return
                with self._lock:
                    if generation != self._generation or not _gigaam_wanted() or config.GIGAAM_MODEL != wanted:
                        return
                    with _shared_gigaam_lock:
                        _shared_gigaam_model, _shared_gigaam_name = loaded, wanted
                    self._gigaam, self._gigaam_name = loaded, wanted
                    self.backend, self._fallback_reason = "gigaam", ""
                    log.info("[STT] восстановлена модель %s", wanted)
            except Exception as exc:
                log.warning("[STT] %s: повторная загрузка не удалась (%s)", wanted, type(exc).__name__)
            finally:
                self._recovering = False

        threading.Thread(target=recover, name="stt-recovery", daemon=True).start()

    def transcribe(self, audio) -> str:
        with self._lock:
            start = time.monotonic()
            try:
                self._retry_primary()
                return self._transcribe_locked(audio)
            finally:
                self._last_stt_ms = round((time.monotonic() - start) * 1000)

    def _transcribe_locked(self, audio) -> str:
        """Принимает numpy array float32, возвращает строку."""
        audio_sec = _audio_seconds(audio)
        start = time.monotonic()
        if self._gigaam is not None:
            try:
                text = self._run_gigaam(self._gigaam, audio, self._gigaam_name)
                if text:
                    log.info("[STT] %r (%.2fс, %s, аудио %.1fс)", text, time.monotonic() - start,
                             self._gigaam_name, audio_sec)
                return text
            except Exception as exc:
                self._failures += 1
                self._fallback_reason = "сбой распознавания: " + type(exc).__name__
                log.warning("[STT] %s, пробую Vosk", self._fallback_reason)
                self._gigaam, self._gigaam_name = None, ""
                self._retry_at = time.monotonic() + 10
        try:
            self._model = self._model or self._build()
            self.backend = "vosk" if self._model is not None else "none"
            if self._model is None:
                return ""
            text = self._run_vosk(self._model, audio)
            if text:
                log.info("[STT] %r (%.2fс, vosk, аудио %.1fс)", text, time.monotonic() - start, audio_sec)
            return text
        except Exception as exc:
            self.backend = "none"
            self._model = None
            self._fallback_reason = "ошибка Vosk: " + type(exc).__name__
            log.warning("[STT] %s", self._fallback_reason)
            return ""

    def _build(self):
        """Загружает Vosk модель для STT-фолбэка (переиспользует пул моделей)."""
        model = _get_shared_model("stt")
        if model is None:
            log.warning("Vosk STT-фолбэк недоступен: модель не загружена.")
        return model

    def _run_gigaam(self, model, audio, model_name: str = "") -> str:
        """Прямой путь из памяти БЕЗ ffmpeg (transcribe() требует ffmpeg,
        которого на машине нет). Проверенный рабочий код.
        Для GigaAM v4 (HuggingFace) использует тензор в памяти
        и читает dual-head результат e2e/raw."""
        import numpy as _np
        if torch is None:
            return ""
        a = _np.ascontiguousarray(audio, dtype=_np.float32).ravel()
        if a.size == 0:
            return ""
        if _is_v4_model(model_name):
            return self._run_gigaam_v4(model, a, model_name)
        wav = torch.from_numpy(a).unsqueeze(0)
        length = torch.tensor([wav.shape[-1]])
        with torch.inference_mode():
            enc, enc_len = model.forward(wav, length)
            dec = model.decoding.decode(model.head, enc, enc_len)[0]
        # gigaam 0.2.0: (текст, id токенов, кадры); 0.1.0: строка
        text = dec[0] if isinstance(dec, tuple) else dec
        text = (text or "").strip()
        # e2e-модели сами ставят пунктуацию, заглавные и нормализуют
        # числа — пост-обработка им только вредит.
        if "e2e" in (model_name or ""):
            return text
        # Та же пост-обработка, что и для Vosk (капитализация/пунктуация),
        # но _add_smart_punctuation не трогает текст, где пунктуация уже есть.
        text = _post_process(text)
        return text

    @staticmethod
    def _run_gigaam_v4(model, audio_f32, model_name: str = "") -> str:
        """Прямой инференс ai-sage/GigaAM-v4 (RU+EN dual-head) из памяти без ffmpeg."""
        inner = getattr(model, "model", model)
        want_raw = "raw" in (model_name or "").lower()
        dev = getattr(inner, "_device", None)
        if dev is None and hasattr(inner, "parameters"):
            try:
                dev = next(inner.parameters()).device
            except StopIteration:
                dev = torch.device("cpu")
        wav = torch.from_numpy(audio_f32).unsqueeze(0).to(device=dev or "cpu", dtype=torch.float32)
        lengths = torch.tensor([wav.shape[-1]], device=wav.device, dtype=torch.long)
        with torch.inference_mode():
            encoded, encoded_lengths = inner.forward(wav, lengths, None)
            decoded = inner._decode(encoded, encoded_lengths, lengths, False)
        key = "raw" if want_raw and "raw" in decoded else ("e2e" if "e2e" in decoded else next(iter(decoded), ""))
        items = decoded.get(key) if key else None
        text = items[0][0] if items and len(items) > 0 else ""
        text = (text or "").strip()
        return _post_process(text) if want_raw else text

    def _run_vosk(self, model, audio) -> str:
        """Распознаёт аудио через Vosk с пост-обработкой."""
        # KaldiRecognizer берём из связанного на верхнем уровне имени
        # (точка подмены для тестов), НЕ через повторный from-import.
        _Rec = KaldiRecognizer

        # Конвертируем float32 → int16 (принимаем и numpy, и list из тестов)
        import array as _arr_mod

        import numpy as _np_mod
        try:
            _a = _np_mod.ascontiguousarray(audio, dtype=_np_mod.float32).ravel()
            _a = (_a * 32768).astype(_np_mod.int16)
            audio_int16 = _a.tobytes()
        except Exception:
            audio_int16 = _arr_mod.array(
                "h", [max(-32768, min(32767, int(x * 32768)))
                      for x in list(audio)]).tobytes()

        rec = _Rec(model, config.VOSK_STT_RATE)
        rec.SetWords(True)

        # Разбиваем на блоки по 4000 сэмплов (250мс) для потоковой обработки
        chunk_size = 4000 * 2  # int16 = 2 байта на сэмпл
        for i in range(0, len(audio_int16), chunk_size):
            chunk = audio_int16[i:i + chunk_size]
            rec.AcceptWaveform(chunk)

        result = json.loads(rec.FinalResult())
        text = result.get("text", "").strip()

        # Пост-обработка
        text = _post_process(text)
        return text

    def _unload(self):
        """Выгрузка модели (не нужна для Vosk — модель лёгкая)."""
        pass


# ── Пост-обработка текста Vosk ──────────────────────────────────────

# Стоп-слова для разделения предложений
_SPLITTERS = (
    "и", "а", "но", "или", "что", "как", "где", "когда", "потому",
    "поэтому", "тоже", "также", "кроме", "помимо", "однако",
)

# Слова которые точно начинают предложение
_SENTENCE_STARTERS = (
    "привет", "здравствуй", "добрый", "доброе", "доброе утро", "добрый вечер",
    "слушай", "смотрите", "кстати", "пошли", "давай", "ладно",
    "хорошо", "плохо", "отлично", "прекрасно",
)

# Слова которые не нужно капитализировать (служебные)
_LOWERCASE_WORDS = (
    "и", "а", "но", "в", "на", "с", "к", "по", "для", "из", "за", "о", "у",
    "не", "ни", "да", "нет", "уже", "ещё", "еще", "вот", "тут", "там",
)


def _post_process(text: str) -> str:
    """
    Пост-обработка текста от Vosk:
    1. Капитализация первых букв предложений
    2. Добавление пунктуации
    3. Исправление типичных ошибок
    """
    if not text or len(text) < 2:
        return text

    # Разбиваем на слова
    words = text.split()
    if not words:
        return text

    # 1. Капитализация
    result = _capitalize_text(words)

    # 2. Пунктуация
    result = _add_smart_punctuation(result)

    # 3. Исправление типичных ошибок Vosk
    result = _fix_common_errors(result)

    return result


def _capitalize_text(words: list) -> str:
    """Капитализация первых букв предложений."""
    if not words:
        return ""

    result = []
    capitalize_next = True  # Первое слово всегда с заглавной

    for i, word in enumerate(words):
        if capitalize_next and word and word[0].isalpha():
            word = word[0].upper() + word[1:]
            capitalize_next = False

        result.append(word)

        # Следующее слово будет с заглавной если:
        # - Текущее заканчивается на "." или "!"
        # - Текущее — разделитель в начале фразы
        if word.endswith((".", "!", "?")):
            capitalize_next = True
        elif word.lower() in _SPLITTERS and i > 0:
            # Проверяем длину текущей фразы
            phrase_len = sum(len(w) for w in result[-5:])
            if phrase_len > 30:
                capitalize_next = True

    return " ".join(result)


def _add_smart_punctuation(text: str) -> str:
    """Добавляет пунктуацию на основе анализа слов."""
    if not text:
        return text

    # Если уже есть знаки препинания — не трогаем
    if any(c in text for c in ".!?"):
        return text

    words = text.split()
    if len(words) < 2:
        return text + "."

    # Вопрос — только если узнаём его по _Q_FIRST/_Q_ANY (первое
    # слово/оборот) или по частице «ли». Вопросительное слово
    # в середине фразы («я знаю что делать») — это не вопрос.
    if _is_question(text):
        return text + "?"

    return text + "."


def _fix_common_errors(text: str) -> str:
    """Исправляет типичные ошибки Vosk."""
    # Исправляем "как бы" → "как бы" (оставляем как есть)
    # Исправляем "ну" в начале
    # Исправляем "эээ" → убираем

    # Убираем повторяющиеся слова
    import re
    text = re.sub(r'\b(\w+)\s+\1\b', r'\1', text)

    # Убираем "эээ", "ммм" и т.д.
    text = re.sub(r'\b(э+|м+|мм+|ээ+)\b', '', text)
    text = re.sub(r'\s+', ' ', text).strip()

    return text




# ── Анализ просодии (Фаза 5) ─────────────────────────────────────────

def analyze_voice_emotion(pcm_bytes: bytes, sample_rate: int = 16000) -> dict:
    """Быстрый анализ энергии и темпа голоса без внешних библиотек."""
    if not np or not pcm_bytes:
        return {"label": "neutral", "valence_hint": 0.0, "arousal_hint": 0.0}
    audio  = np.frombuffer(pcm_bytes, dtype=np.int16).astype(np.float32) / 32768.0
    dur    = len(audio) / sample_rate
    if dur < 0.1:
        return {"label": "neutral", "valence_hint": 0.0, "arousal_hint": 0.0}
    rms    = float(np.sqrt(np.mean(audio ** 2)))
    energy = min(1.0, rms * 10)
    zcr    = float(np.mean(np.abs(np.diff(np.sign(audio)))) / 2)
    tempo  = min(2.0, zcr / 0.08)
    if energy > 0.65 and tempo > 1.3:
        label, av, aa = "excited", +0.05, +0.15
    elif energy > 0.70 and tempo < 0.8:
        label, av, aa = "angry",   -0.20, +0.18
    elif energy < 0.25 and tempo < 0.7:
        label, av, aa = "tired",   -0.08, -0.15
    elif energy < 0.30:
        label, av, aa = "calm",    +0.05, -0.08
    else:
        label, av, aa = "neutral",  0.0,   0.0
    return {"label": label, "valence_hint": av, "arousal_hint": aa}


def apply_voice_emotion(prosody: dict):
    if prosody["label"] == "neutral":
        return
    try:
        from modules.mood_vector import get_current, set_target
        cur = get_current()
        set_target(cur["valence"] + prosody["valence_hint"],
                   cur["arousal"] + prosody["arousal_hint"],
                   blend=0.20)
    except Exception:
        pass


# ── Разрешение устройства ввода (микрофон) ──────────────────────────

def _resolve_input_device(preferred) -> tuple[int | None, str]:
    """Возвращает (device_id | None, человеческое имя).

    Принимает None/'default' (системный микрофон), int/цифровую строку
    (с проверкой max_input_channels > 0 — защищает от протухшего индекса)
    или строку-подстроку имени устройства (устойчиво к смещению индексов).
    """
    if sd is None:
        return None, "sounddevice недоступен"
    if preferred is None:
        return None, "по умолчанию Windows"
    raw = str(preferred).strip()
    if not raw or raw.lower() == "default":
        return None, "по умолчанию Windows"
    try:
        devices = sd.query_devices()
        apis = sd.query_hostapis()
    except Exception as e:
        log.warning(f"[hearing] не удалось получить список аудио-устройств: {e}")
        return None, "по умолчанию Windows"

    if isinstance(preferred, int) or raw.isdigit():
        idx = int(raw)
        if 0 <= idx < len(devices) and devices[idx].get("max_input_channels", 0) > 0:
            return idx, devices[idx]["name"]
        name_hint = devices[idx]["name"] if 0 <= idx < len(devices) else "не существует"
        log.warning(
            "[hearing] input_device=%s (%s) не является микрофоном — беру устройство по умолчанию Windows",
            preferred, name_hint,
        )
        return None, "по умолчанию Windows"

    pref_low = raw.lower()
    exact, partial = [], []
    for i, d in enumerate(devices):
        if d.get("max_input_channels", 0) <= 0:
            continue
        dname = str(d.get("name", ""))
        dlow = dname.lower()
        api_name = str(apis[d["hostapi"]]["name"]).lower() if 0 <= d.get("hostapi", -1) < len(apis) else ""
        # Предпочитаем MME/DirectSound/WASAPI для стабильного захвата 16 кГц (WDM-KS часто капризен)
        score = 3 if "mme" in api_name else (2 if "directsound" in api_name else (1 if "wasapi" in api_name else 0))
        if dlow == pref_low:
            exact.append((score, i, dname))
        elif pref_low in dlow:
            partial.append((score, i, dname))
    candidates = exact or partial
    if candidates:
        candidates.sort(key=lambda x: x[0], reverse=True)
        _, idx, name = candidates[0]
        return idx, name
    log.warning("[hearing] микрофон %r не найден — беру устройство по умолчанию Windows", preferred)
    return None, "по умолчанию Windows"


# ── Основной класс ────────────────────────────────────────────────────

class Hearing(threading.Thread):
    """Vosk ловит «Сакура». Фразу режет Silero, распознаёт GigaAM (Vosk — фолбэк)."""

    def __init__(self, agent, lazy_load: bool = False):
        super().__init__(daemon=True)
        self.agent         = agent
        self.ok            = bool(sd and np and torch and VoskModel
                                  and load_silero_vad)
        self._follow_until = 0.0
        self.stream_ready = False
        self._dialog       = False
        self._mute_until   = 0.0
        self._stop_event   = threading.Event()
        self._reopen_event = threading.Event()
        self._pa_paused    = threading.Event()
        self._stream_closed = threading.Event()
        self._stream_closed.set()
        self.input_device  = getattr(config, "AUDIO_INPUT_DEVICE", "default")
        # Микрофон выключен пользователем (локальный API mic_toggle / трей):
        # поток читает звук, но не слушает слово и не записывает фразы.
        # SAKURA_MIC_OFF=1 — выключен с самого старта (живая проверка: не слушать до подключения).
        self.mic_enabled   = os.getenv("SAKURA_MIC_OFF") != "1"
        # Чувствительность слова «Сакура»: auto (по шуму) | low | normal | high (Настройки → Голос).
        self.wake_sensitivity = "auto"
        # Опциональный вейк-ворд (при False микрофон можно будить хоткеем или жестом с часов).
        self.wake_word_enabled = True
        from desktop.core.voice_tuning import NoiseFloor
        self.noise = NoiseFloor()
        self._timeline_sequence = 0
        self.vad           = None
        self.recognizer    = None
        self._models_loaded = False
        if not lazy_load:
            self._init_models()

    def _init_models(self):
        if self._models_loaded or not self.ok:
            return
        self._models_loaded = True
        try:
            self.vad = SileroVAD()
        except MemoryError:
            log.error("Недостаточно памяти для Silero VAD. Слух выключен.")
            self.ok = False
        except Exception as e:
            log.error(f"Silero VAD не загрузился: {e}")
            self.ok = False
        try:
            self.recognizer = SpeechRecognizer()
        except MemoryError:
            log.error("Недостаточно памяти для STT. Работаю без слуха.")
            self.recognizer = None
        except Exception as e:
            log.error(f"SpeechRecognizer не создался: {e}")
            self.recognizer = None

    def _tts_tail(self) -> float:
        return 0.1 if getattr(config, "HEADPHONES_MODE", True) else _TTS_TAIL

    def _tts_active(self) -> bool:
        """Озвучка идёт: в буфере плеера есть звук ИЛИ агент в speaking (пауза между чанками)."""
        return self.agent.player.is_playing() or getattr(self.agent, "_state", "") == "speaking"

    def tts_muted(self, now: float | None = None) -> bool:
        """Глушить ли микрофон сейчас; продлевает хвост, пока озвучка идёт."""
        now = time.monotonic() if now is None else now
        if self._tts_active():
            self._mute_until = now + self._tts_tail()
            return True
        return now < self._mute_until

    def reset_dialog(self):
        self._dialog = False
        self._follow_until = 0.0
        self._dialog_idle_count = 0
        if getattr(self.agent, "_state", "") == "listening":
            self.agent.set_state("idle")
        log.info("[dialog] диалог и прослушка принудительно сброшены")

    def open_followup(self, seconds: float = config.FOLLOWUP_SEC):
        self._follow_until = time.monotonic() + seconds

    def request_reopen(self):
        """Запрашивает чистое переоткрытие микрофона (смена устройства / восстановление)."""
        self._reopen_event.set()

    def stop(self):
        """Останавливает поток слуха."""
        self._stop_event.set()
        self._reopen_event.set()

    def _before_pa_refresh(self):
        """Коллбэк перед sd._terminate(): закрыть входной поток до сброса PortAudio."""
        self._pa_paused.set()
        self._reopen_event.set()
        self._stream_closed.wait(timeout=1.5)

    def _after_pa_refresh(self):
        """Коллбэк после sd._initialize(): разрешить Hearing снова открыть микрофон."""
        self._pa_paused.clear()

    def run(self):
        try:
            self._run()
        finally:
            self.stream_ready = False
            sc = getattr(self, "_stream_closed", None)
            if sc is not None:
                sc.set()
            log.error("[hearing] поток слуха остановлен")
            try:
                self.agent.bus.emit("hearing_stopped")
            except Exception:
                log.exception("[hearing] не удалось отправить событие остановки")

    def _run(self):
        if self.ok and not self._models_loaded:
            self._init_models()
        if not self.ok:
            missing = []
            if not sd:               missing.append("sounddevice")
            if not np:               missing.append("numpy")
            if not torch:            missing.append("torch")
            if not VoskModel:        missing.append("vosk")
            if not load_silero_vad:  missing.append("silero-vad")
            if not _GIGAAM_AVAILABLE: missing.append("gigaam (фолбэк: Vosk STT)")
            log.warning(f"Слух выключен. Отсутствует: {', '.join(missing) or 'инициализация упала'}")
            log.warning("Установи: pip install vosk silero-vad sounddevice gigaam")
            return
        if not os.path.isdir(os.path.join(config.BASE_DIR, config.VOSK_MODEL_PATH)):
            log.warning(f"Слух выключен: нет модели Vosk в {config.VOSK_MODEL_PATH}")
            log.warning("Скачай: https://alphacephei.com/vosk/models → vosk-model-small-ru-0.22")
            return
        model = _get_shared_model("wake")
        if model is None:
            log.warning("Слух выключен: Vosk-модель не загрузилась (память/файл).")
            return

        wake = KaldiRecognizer(model, config.MIC_RATE)
        # Перебивание во время озвучки: узкая грамматика — только стоп-слова (собственная речь не совпадает).
        from desktop.core import voice_tuning as VT
        stop_rec = KaldiRecognizer(model, config.MIC_RATE, json.dumps(VT.STOP_GRAMMAR, ensure_ascii=False))
        stop_rec.SetWords(True)   # уверенность по словам — для VT.is_stop
        _last_reset   = time.monotonic()
        _WAKE_MAX_AGE = 60.0  # секунд без сброса до принудительного пересоздания
        _last_warn    = 0.0   # троттлинг предупреждений о бюджете блока
        _budget_ms   = config.WAKE_BLOCK / config.MIC_RATE * 1000

        def _fresh_wake():
            """Сбрасывает распознаватель вейк-ворда и отмечает сброс."""
            nonlocal _last_reset
            wake.Reset()
            _last_reset = time.monotonic()
            return wake

        def _drain(stream):
            """Выбрасывает хвост команды, накопившийся за время захвата фразы."""
            started = time.monotonic()
            dropped = 0
            limit = 2 * config.MIC_RATE // config.WAKE_BLOCK
            for _ in range(limit):
                available = stream.read_available
                if available < config.WAKE_BLOCK:
                    break
                stream.read(config.WAKE_BLOCK)
                dropped += config.WAKE_BLOCK
            else:
                log.debug("[hearing] сброс буфера: достигнут лимит %s блоков", limit)
            elapsed_ms = (time.monotonic() - started) * 1000
            log.debug("[hearing] сброшено %s сэмплов за %.1fмс", dropped, elapsed_ms)
            return dropped

        import collections
        preroll_bytes_limit = int(config.MIC_RATE * 2 * (getattr(config, "VAD_BARGE_IN_PREROLL_MS", 400) / 1000.0))
        preroll_blocks = collections.deque()
        preroll_cur_bytes = 0
        consecutive_barge_frames = 0
        barge_accum_frames = []

        # Регистрируем хуки, чтобы voice._refresh_sounddevice() не ронял микрофон при sd._terminate().
        _reg_pa = _unreg_pa = None
        try:
            from desktop.core.voice import (
                register_pa_refresh_hook as _reg_pa,
                unregister_pa_refresh_hook as _unreg_pa,
            )
            _reg_pa(self._before_pa_refresh, self._after_pa_refresh)
        except Exception:
            _reg_pa = _unreg_pa = None

        backoff = 1.0
        first_open = True
        try:
            while not self._stop_event.is_set():
                if self._pa_paused.is_set():
                    time.sleep(0.05)
                    continue
                self._reopen_event.clear()
                dev_id, dev_name = _resolve_input_device(self.input_device)
                candidates = ([dev_id] if dev_id is not None else []) + [None]
                opened_stream = None
                opened_name = dev_name
                last_open_err = None
                for cand in candidates:
                    try:
                        opened_stream = sd.RawInputStream(
                            samplerate=config.MIC_RATE, channels=1,
                            dtype="int16", blocksize=config.WAKE_BLOCK,
                            device=cand,
                        )
                        if cand is None and dev_id is not None:
                            opened_name = "по умолчанию Windows"
                        break
                    except Exception as oe:
                        last_open_err = oe
                        if cand is not None:
                            log.warning(f"[hearing] не открылся микрофон {dev_name!r} (id={cand}): {oe}, пробую по умолчанию")
                if opened_stream is None:
                    log.error(f"Слух не смог открыть микрофон ({last_open_err}) — повтор через {backoff:.0f}с")
                    self._try_refresh_portaudio(str(last_open_err or ""))
                    if self._stop_event.wait(backoff):
                        break
                    backoff = min(backoff * 2.0, 5.0)
                    continue

                self._stream_closed.clear()
                try:
                    with opened_stream as stream:
                        if first_open:
                            log.info(f"Слух включён (микрофон: {opened_name}). Жду «Сакура…»")
                            first_open = False
                        else:
                            log.info(f"[hearing] Слух восстановлен (микрофон: {opened_name})")
                        backoff = 1.0
                        wake = _fresh_wake()
                        stop_rec.Reset()
                        while not self._stop_event.is_set() and not self._reopen_event.is_set():
                            data = bytes(stream.read(config.WAKE_BLOCK)[0])
                            self.stream_ready = True
                            if self._stop_event.is_set() or self._reopen_event.is_set():
                                break

                            if self.tts_muted():
                                wake = _fresh_wake()
                                if self.mic_enabled and config.BARGE_IN and self._tts_active():
                                    # 1. Стоп-слово ("стоп", "хватит", "замолчи", "тихо")
                                    if stop_rec.AcceptWaveform(data) and VT.is_stop(stop_rec.Result()):
                                        stop_rec.Reset()
                                        preroll_blocks.clear()
                                        preroll_cur_bytes = 0
                                        consecutive_barge_frames = 0
                                        barge_accum_frames.clear()
                                        self._barge_in()
                                        continue

                                    # 2. Естественное перебивание по Silero VAD (в режиме наушников)
                                    if getattr(config, "HEADPHONES_MODE", True) and self.vad:
                                        preroll_blocks.append(data)
                                        preroll_cur_bytes += len(data)
                                        while preroll_cur_bytes > preroll_bytes_limit and preroll_blocks:
                                            preroll_cur_bytes -= len(preroll_blocks.popleft())

                                        frame_len = SileroVAD.FRAME * 2
                                        for offset in range(0, len(data), frame_len):
                                            frame = data[offset:offset + frame_len]
                                            if len(frame) == frame_len:
                                                prob = self.vad.speech_prob(frame)
                                                if prob >= getattr(config, "VAD_BARGE_IN_THRESHOLD", 0.65):
                                                    consecutive_barge_frames += 1
                                                    barge_accum_frames.append(frame)
                                                else:
                                                    consecutive_barge_frames = max(0, consecutive_barge_frames - 1)
                                                    if consecutive_barge_frames == 0:
                                                        barge_accum_frames.clear()

                                        if consecutive_barge_frames >= getattr(config, "VAD_BARGE_IN_FRAMES", 8):
                                            log.info("[hearing] Естественный Barge-in VAD! Обнаружена речь пользователя во время реплики Сакуры.")
                                            try:
                                                self._interrupt_agent_speech()
                                            except Exception:  # noqa: BLE001
                                                pass
                                            self._mute_until = 0.0
                                            try:
                                                self.agent.bus.emit("barge_in")
                                            except Exception:  # noqa: BLE001
                                                pass
                                            stop_rec.Reset()
                                            consecutive_barge_frames = 0

                                            initial_pcm = bytearray(b"".join(preroll_blocks))
                                            preroll_blocks.clear()
                                            preroll_cur_bytes = 0
                                            barge_accum_frames.clear()

                                            self._timeline_sequence += 1
                                            timeline = {
                                                "id": self._timeline_sequence,
                                                "wake": time.monotonic(),
                                                "barge_in": True,
                                            }
                                            log.info("[timeline] id=%s phase=natural_barge_in (пре-ролл %d байт)", timeline["id"], len(initial_pcm))
                                            self._capture(stream, timeline=timeline, initial_pcm=initial_pcm)
                                            _drain(stream)
                                            wake = _fresh_wake()
                                continue
                            else:
                                consecutive_barge_frames = 0
                                barge_accum_frames.clear()
                                preroll_blocks.clear()
                                preroll_cur_bytes = 0
                            stop_rec.Reset()

                            if not self.mic_enabled:
                                wake = _fresh_wake()
                                continue

                            if self._dialog or time.monotonic() < self._follow_until:
                                self._follow_until = 0.0
                                got_voice = self._capture(stream)
                                if self._dialog and not got_voice:
                                    _dialog_idle_count = getattr(self, '_dialog_idle_count', 0) + 1
                                    self._dialog_idle_count = _dialog_idle_count
                                    if _dialog_idle_count >= 2:
                                        self._dialog = False
                                        self._dialog_idle_count = 0
                                        log.info("[dialog] режим диалога ВЫКЛ по таймауту тишины")
                                else:
                                    self._dialog_idle_count = 0
                                _drain(stream)
                                wake = _fresh_wake()
                                continue

                            # Бюджет вейк-блока: WAKE_BLOCK=1024 при 16000 Гц — 64 мс звука.
                            _t0 = time.monotonic()
                            self.noise.feed(VT.rms_db(data))
                            final = ""
                            if wake.AcceptWaveform(data):  # True — фраза завершена
                                final = json.loads(wake.Result()).get("text", "")  # внутреннее состояние сброшено
                                _last_reset = time.monotonic()
                                partial = ""
                            else:
                                partial = json.loads(wake.PartialResult()).get("partial", "")

                            if time.monotonic() - _last_reset > _WAKE_MAX_AGE:
                                # Тишины долго не было (телевизор, музыка) — распознаватель
                                # копит одну бесконечную фразу, сбрасываем принудительно.
                                wake = _fresh_wake()

                            _dt = (time.monotonic() - _t0) * 1000
                            if _dt > _budget_ms and time.monotonic() - _last_warn >= 5.0:
                                _last_warn = time.monotonic()
                                log.warning(f"[hearing] блок обработан за {_dt:.0f}мс при бюджете {_budget_ms:.0f}мс — поток отстаёт")
                                avail = getattr(stream, 'read_available', 0)
                                if avail > config.WAKE_BLOCK * 2:
                                    for _ in range(min(5, avail // config.WAKE_BLOCK)):
                                        stream.read(config.WAKE_BLOCK)
                            mode = VT.choose_mode(self.wake_sensitivity, self.noise.db)
                            if self.wake_word_enabled and VT.wake_hit(tuple(config.WAKE_WORDS), mode, partial, final):
                                self._timeline_sequence += 1
                                timeline = {
                                    "id": self._timeline_sequence,
                                    "wake": time.monotonic(),
                                }
                                log.info("[timeline] id=%s phase=wake_word", timeline["id"])
                                self._capture(stream, timeline=timeline)
                                _drain(stream)
                                wake = _fresh_wake()
                except Exception as e:
                    if self._stop_event.is_set():
                        break
                    if self._reopen_event.is_set() or self._pa_paused.is_set():
                        log.debug(f"[hearing] поток переоткрывается: {e}")
                        continue
                    log.error(f"Слух упал: {e} — переподключение через {backoff:.0f}с")
                    self._stream_closed.set()
                    self.stream_ready = False
                    self._try_refresh_portaudio(str(e))
                    if self._stop_event.wait(backoff):
                        break
                    backoff = min(backoff * 2.0, 5.0)
                finally:
                    self.stream_ready = False
                    self._stream_closed.set()
        finally:
            if callable(_unreg_pa):
                try:
                    _unreg_pa(self._before_pa_refresh, self._after_pa_refresh)
                except Exception:
                    pass

    def _try_refresh_portaudio(self, err_text: str):
        """Безопасный сброс PortAudio при ошибках драйвера (MME error 6 / -10000)."""
        low = (err_text or "").lower()
        if not any(k in low for k in ("portaudio not initialized", "mme error", "paerrorcode -9999", "paerrorcode -10000", "unanticipated host error")):
            return
        try:
            from desktop.core.voice import _refresh_sounddevice
            _refresh_sounddevice()
        except Exception as e:
            log.debug(f"[hearing] refresh portaudio: {e}")

    def _interrupt_agent_speech(self):
        fn = getattr(self.agent, "interrupt_speech", None)
        if callable(fn):
            fn()
        else:
            self.agent.player.interrupt()

    def _barge_in(self):
        """«Стоп» во время озвучки: остановить речь и очередь ответа, снять хвост глушения."""
        log.info("[hearing] перебивание: «стоп» во время озвучки")
        try:
            self._interrupt_agent_speech()
        except Exception:  # noqa: BLE001
            pass
        self._mute_until = 0.0
        self.agent.set_state("idle")
        try:
            self.agent.bus.emit("barge_in")
        except Exception:  # noqa: BLE001
            pass

    def _capture(self, stream, timeline: dict | None = None, initial_pcm: bytes | bytearray | None = None):
        self.agent.set_state("listening")
        self.vad.reset()
        pcm       = bytearray(initial_pcm) if initial_pcm else bytearray()
        speaking  = bool(initial_pcm)
        silence   = 0.0
        now_ts    = time.monotonic()
        speech_t0 = now_ts if speaking else 0.0   # начало VAD и последний голосовой кадр
        speech_t1 = now_ts if speaking else 0.0
        start     = now_ts
        frame_dur = SileroVAD.FRAME / config.MIC_RATE

        while True:
            if self._stop_event.is_set() or self._reopen_event.is_set():
                if getattr(self.agent, "_state", "") != "speaking":
                    self.agent.set_state("idle")
                return False
            if self._tts_active():
                self._mute_until = time.monotonic() + self._tts_tail()
                # Ответ уже звучит (агент в speaking) — его состояние не перебиваем.
                if getattr(self.agent, "_state", "") != "speaking":
                    self.agent.set_state("idle")
                return

            data    = bytes(stream.read(config.MIC_BLOCK)[0])
            elapsed = time.monotonic() - start

            speech_probability = self.vad.speech_prob(data)
            frame_checked_at = time.monotonic()
            if speech_probability >= config.VAD_THRESHOLD:
                if not speaking and timeline is not None:
                    timeline["vad_start"] = frame_checked_at
                    log.info("[timeline] id=%s phase=vad_start", timeline["id"])
                if not speaking:
                    speech_t0 = frame_checked_at
                speech_t1 = frame_checked_at
                speaking, silence = True, 0.0
                if timeline is not None:
                    timeline["speech_end"] = frame_checked_at
                pcm.extend(data)
            elif speaking:
                pcm.extend(data)
                silence += frame_dur
                if silence >= _end_silence_for(speech_t1 - speech_t0):
                    break
            elif elapsed >= config.VAD_START_TIMEOUT:
                self.agent.set_state("idle")
                return

            if elapsed >= config.MAX_UTTER_SEC:
                break

        if not speaking:
            self.agent.set_state("idle")
            return False

        if timeline is not None:
            log.info("[timeline] id=%s phase=last_voice_frame", timeline["id"])
        recording_ended_at = time.monotonic()
        if timeline is not None:
            timeline["recording_end"] = recording_ended_at
            log.info("[timeline] id=%s phase=recording_end", timeline["id"])

        self.agent.set_state("thinking")
        audio = np.frombuffer(bytes(pcm), dtype=np.int16).astype(np.float32) / 32768.0

        try:
            text = self.recognizer.transcribe(audio)
        except Exception as e:
            log.error(f"Распознавание не удалось: {e}")
            self.agent.set_state("idle")
            return

        stt_ready_at = time.monotonic()
        if timeline is not None:
            timeline["stt_ready"] = stt_ready_at
            log.info("[timeline] id=%s phase=stt_ready", timeline["id"])

        if not text:
            self.agent.set_state("idle")
            return

        # (лог "[STT] 'текст' (N.NNс, модель, аудио N.Nс)" уже пишет transcribe())

        # Анализ просодии — мягко влияет на настроение
        prosody = analyze_voice_emotion(bytes(pcm))
        if prosody["label"] != "neutral":
            apply_voice_emotion(prosody)
            self.agent.last_voice_prosody = prosody

        # Голосовая закладка (Фаза 5)
        content = _bookmark_content(text)
        if content:
            self.agent.bus.emit("voice_bookmark", text=content)
            log.info(f"[bookmark] {content[:60]}")
            return

        if self._maybe_scrap_mechanic_command(text):
            return
        if self._maybe_snowrunner_command(text):
            return
        if self._maybe_game_mode(text):
            return
        self._update_dialog(text)
        self.agent.submit_user_text(text, timeline=timeline)
        return True

    def _maybe_scrap_mechanic_command(self, text: str) -> bool:
        if not text:
            return False

        # Очистка от знаков препинания и нормализация
        clean = re.sub(r"[^\w\s]", " ", text).lower()
        words = clean.split()
        if not words:
            return False
        norm = " " + " ".join(words) + " "

        # Проверка, запущен ли Scrap Mechanic в системе (даже в фоне или borderless)
        def _is_sm_process_running() -> bool:
            try:
                import psutil
                for p in psutil.process_iter(['name']):
                    name = (p.info['name'] or '').lower()
                    if 'scrapmechanic' in name:
                        return True
            except Exception:
                pass
            return False

        if not _is_sm_process_running():
            return False

        from desktop.core.game_hud.telemetry.registry import get_telemetry_provider
        prov = get_telemetry_provider("scrapmechanic.exe")
        if not prov:
            return False

        # 1. Отхил / здоровье
        is_heal = (
            any(w.startswith(("отхил", "похил", "вылеч", "полеч", "лечи", "хиль", "хилл")) for w in words)
            or ("восстанови" in norm and any(x in norm for x in (" хп ", " здоров", " жизн")))
        )
        if is_heal:
            log.info("[ScrapMechanic] Intercepted voice cmd: %r (cmd=heal)", text)
            prov.heal()
            log.info("[ScrapMechanic] Wrote command heal to sakura_cmd.json")
            self.agent.bus.emit("sakura_text", text="Восстановила твоё здоровье и все показатели!", kind="command")
            self.agent.set_state("idle")
            return True

        # 2. Телепорт к рюкзаку / вещам
        is_tp = any(w.startswith(("телепорт", "тп")) for w in words)
        is_bag = any(w.startswith(("вещ", "рюкзак", "лут")) for w in words)
        is_elev = any(w.startswith(("лифт", "выход")) for w in words)
        is_where = any(w.startswith(("где", "куда", "найди", "покажи", "ищи")) for w in words)

        # 2a. Запрос направления к вещам ("где вещи", "где рюкзак", "найди рюкзак")
        if is_where and is_bag and not is_tp:
            st = prov.get_state()
            nav = st.metrics.get("bag_nav", "нет потерянных вещей") if st else "нет данных"
            reply = f"Твой рюкзак: {nav}!"
            log.info("[ScrapMechanic] Answered bag location: %s", reply)
            self.agent.bus.emit("sakura_text", text=reply, kind="command")
            self.agent.set_state("idle")
            return True

        # 2b. Запрос направления к лифту ("где лифт", "где выход")
        if is_where and is_elev and not is_tp:
            st = prov.get_state()
            nav = st.metrics.get("elevator_nav", "лифтов не найдено") if st else "нет данных"
            reply = f"Ближайший лифт: {nav}!"
            log.info("[ScrapMechanic] Answered elevator location: %s", reply)
            self.agent.bus.emit("sakura_text", text=reply, kind="command")
            self.agent.set_state("idle")
            return True

        if is_tp and is_bag:
            log.info("[ScrapMechanic] Intercepted voice cmd: %r (cmd=tp_to_bag)", text)
            prov.tp_to_bag()
            log.info("[ScrapMechanic] Wrote command tp_to_bag to sakura_cmd.json")
            reply = "Телепортирую тебя прямо к твоим вещам!"
            st = prov.get_state()
            if st and st.metrics:
                bag_nav = st.metrics.get("bag_nav", "")
                if "внутри склада" in bag_nav:
                    reply = "Переношу тебя сквозь измерения прямо к вещам на склад!"
            self.agent.bus.emit("sakura_text", text=reply, kind="command")
            self.agent.set_state("idle")
            return True

        # 3. Телепорт к лифту
        if is_tp and is_elev:
            log.info("[ScrapMechanic] Intercepted voice cmd: %r (cmd=tp_to_elevator)", text)
            prov.tp_to_elevator()
            log.info("[ScrapMechanic] Wrote command tp_to_elevator to sakura_cmd.json")
            self.agent.bus.emit("sakura_text", text="Телепортирую к ближайшему лифту склада!", kind="command")
            self.agent.set_state("idle")
            return True

        # 4. Бессмертие / Режим бога
        is_god_kw = any(w.startswith(("бессмерт", "годмод")) for w in words) or "режим бога" in norm
        is_off = any(w.startswith(("выключ", "отключ", "убер", "сним", "выруб")) for w in words) or "off" in words
        is_on = any(w.startswith(("включ", "активир", "дай", "вруб")) for w in words) or "on" in words

        if is_god_kw and is_off:
            log.info("[ScrapMechanic] Intercepted voice cmd: %r (cmd=godmode_off)", text)
            prov.godmode(False)
            log.info("[ScrapMechanic] Wrote command godmode_off to sakura_cmd.json")
            self.agent.bus.emit("sakura_text", text="Бессмертие выключено!", kind="command")
            self.agent.set_state("idle")
            return True

        if is_god_kw and (is_on or not is_off):
            log.info("[ScrapMechanic] Intercepted voice cmd: %r (cmd=godmode_on)", text)
            prov.godmode(True)
            log.info("[ScrapMechanic] Wrote command godmode_on to sakura_cmd.json")
            self.agent.bus.emit("sakura_text", text="Бессмертие включено!", kind="command")
            self.agent.set_state("idle")
            return True

        # 5. Убей ботов / зачисти комнату
        is_kill = any(w.startswith(("убей", "уничтож", "зачист", "перебей", "смерт")) for w in words)
        is_bot = any(w.startswith(("бот", "враг", "робот", "комнат")) for w in words)
        if is_kill and is_bot:
            log.info("[ScrapMechanic] Intercepted voice cmd: %r (cmd=kill_nearby_bots)", text)
            prov.kill_nearby_bots()
            log.info("[ScrapMechanic] Wrote command kill_nearby_bots to sakura_cmd.json")
            self.agent.bus.emit("sakura_text", text="Уничтожаю всех роботов поблизости!", kind="command")
            self.agent.set_state("idle")
            return True

        # 6. Навигация к вещам
        is_where = any(w.startswith(("где", "куда", "найди", "покажи")) for w in words)
        if is_where and is_bag:
            log.info("[ScrapMechanic] Intercepted voice cmd: %r (cmd=nav_bag)", text)
            st = prov.get_state()
            if st and st.metrics.get("bag_nav"):
                nav = st.metrics["bag_nav"]
                self.agent.bus.emit("sakura_text", text=f"Твой рюкзак: {nav}.", kind="command")
            else:
                self.agent.bus.emit("sakura_text", text="Я пока не вижу твоих потерянных вещей в этом мире.", kind="command")
            self.agent.set_state("idle")
            return True

        # 7. Навигация к лифту
        if is_where and is_elev:
            log.info("[ScrapMechanic] Intercepted voice cmd: %r (cmd=nav_elevator)", text)
            st = prov.get_state()
            if st and st.metrics.get("elevator_nav"):
                nav = st.metrics["elevator_nav"]
                self.agent.bus.emit("sakura_text", text=f"Ближайший лифт склада: {nav}.", kind="command")
            else:
                self.agent.bus.emit("sakura_text", text="Лифтов на текущем этаже склада не найдено.", kind="command")
            self.agent.set_state("idle")
            return True

        return False

    def _maybe_snowrunner_command(self, text: str) -> bool:
        from desktop.core.snowrunner import (
            dispatch_action,
            is_snowrunner_running,
            match_snowrunner_voice,
        )
        if not text or not is_snowrunner_running():
            return False
        matched = match_snowrunner_voice(text)
        if not matched:
            return False
        subcmd, arg = matched
        log.info("[SnowRunner] Intercepted voice cmd: %r -> %s(%s)", text, subcmd, arg)
        _, detail = dispatch_action(subcmd, arg)
        self.agent.bus.emit("sakura_text", text=detail, kind="command")
        self.agent.set_state("idle")
        return True

    def _maybe_game_mode(self, text: str) -> bool:
        import difflib
        low   = text.lower()
        words = low.replace(",", " ").split()

        def has(targets, cutoff=0.75):
            return any(difflib.get_close_matches(w, targets, n=1, cutoff=cutoff) for w in words)

        # Команды HUD: пересканирование и отладка
        if "пересканируй" in low and any(k in low for k in ("интерфейс", "экран", "худ", "hud", "игр")):
            self.agent.bus.emit("game_hud_rescan", {})
            self.agent.set_state("idle")
            log.info("[game] пересканирование HUD запрошено голосом")
            return True
        if any(k in low for k in ("отладка", "дебаг", "debug", "калибровка")) and any(k in low for k in ("интерфейс", "худ", "hud")):
            self.agent.bus.emit("game_hud_debug", {})
            self.agent.set_state("idle")
            log.info("[game] отладка HUD запрошена голосом")
            return True

        is_game_or_comp = (
            has(("игровой", "игры", "игру")) or
            has(("компаньон", "компаньона", "компаньонский", "напарник", "напарница")) or
            ("режим" in low and ("игр" in low or "комп" in low))
        )

        if ((("выйди" in low) or ("выход" in low) or ("обычный" in low) or ("выключи" in low) or ("отключи" in low) or ("стоп" in low))
                and (is_game_or_comp or "режим" in low)):
            self.agent.bus.emit("game_mode", on=False)
            self.agent.set_state("idle")
            log.info("[game] игровой режим / режим компаньона ВЫКЛ")
            return True
        if is_game_or_comp and (has(("включи", "запусти", "активируй", "режим")) or "режим" in low or has(("компаньон", "компаньона"))):
            self.agent.bus.emit("game_mode", on=True)
            self.agent.set_state("idle")
            log.info("[game] игровой режим / режим компаньона ВКЛ")
            return True
        return False

    def _update_dialog(self, text: str):
        import difflib
        words = text.lower().replace(",", " ").split()

        def has(targets, cutoff=0.75):
            return any(difflib.get_close_matches(w, targets, n=1, cutoff=cutoff) for w in words)

        if not self._dialog and has(("поболтаем", "поболтать", "поговорим", "болтать")):
            self._dialog = True
            log.info("[dialog] режим диалога ВКЛ")
        elif self._dialog and len(words) <= 4 and has(
                ("хватит", "всё", "стоп", "спасибо", "пока", "достаточно", "закончили")):
            self._dialog = False
            log.info("[dialog] режим диалога ВЫКЛ")
