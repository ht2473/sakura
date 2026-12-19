"""desktop/core/config.py — все настройки ядра Сакуры в одном месте (порт agent/config.py).

Секреты берутся из .env (python-dotenv) или заданы здесь по умолчанию.
Единственное, что меняется между машинами — DEVICE_ID.

Где искать .env (первый найденный): SAKURA_ENV_FILE → desktop/.env → agent/.env
(пока новая версия не заменила agent/, оба используют один .env).
Данные (кэши приложений, индекс файлов, ключ чайника, settings.json) — в
SAKURA_DATA_DIR или %LOCALAPPDATA%\\Sakura.
"""

import os

from dotenv import load_dotenv

_HERE = os.path.dirname(os.path.abspath(__file__))
_DESKTOP_DIR = os.path.dirname(_HERE)
_REPO_DIR = os.path.dirname(_DESKTOP_DIR)
_AGENT_DIR = os.path.join(_REPO_DIR, "agent")


def _find_env_file() -> str | None:
    if os.getenv("SAKURA_NO_DOTENV"):  # тесты: настоящий .env не читаем
        return None
    for p in (os.getenv("SAKURA_ENV_FILE"), os.path.join(_DESKTOP_DIR, ".env"),
              os.path.join(_AGENT_DIR, ".env")):
        if p and os.path.isfile(p):
            return p
    return None


ENV_FILE = _find_env_file()
if ENV_FILE:
    load_dotenv(ENV_FILE, override=True)

# ── Подключение к VPS ───────────────────────────────────────────────
VPS_WS_URL   = os.getenv("VPS_WS_URL",   "ws://48.102.162.187:8765")
# Адрес для TCP-соединения вместо адреса из VPS_WS_URL (обычно IP сервера). Имя из
# VPS_WS_URL остаётся в TLS (SNI, проверка сертификата) и в заголовке Host. Нужен,
# когда домен за Cloudflare, а провайдер замораживает соединения к Cloudflare.
VPS_CONNECT_HOST = os.getenv("VPS_CONNECT_HOST", "").strip()
# Транспорт до сервера (desktop.core.transport): ws | wss | noise; пусто — по схеме VPS_WS_URL.
SERVER_TRANSPORT = os.getenv("SERVER_TRANSPORT", "")
# Закрепление сертификата для wss: SHA-256 отпечаток DER (hex, двоеточия допустимы).
SERVER_CERT_SHA256 = os.getenv("SERVER_CERT_SHA256", "")
# securechannel: SHA-256 открытого ключа сервера (hex) — дополнительная проверка ключа из спаривания.
SERVER_PUBKEY_SHA256 = os.getenv("SERVER_PUBKEY_SHA256", "")
# SAKURA_DEVICE_ID — переменная процесса для проверочного запуска: .env грузится с override
# и перезаписал бы DEVICE_ID, а сервер не должен принять проверочное ядро за рабочее устройство.
DEVICE_ID    = os.getenv("SAKURA_DEVICE_ID") or os.getenv("DEVICE_ID", "laptop")
# Необязательное отображаемое имя устройства в общей сетке (переопределяет имя на сервере).
DEVICE_NAME  = os.getenv("DEVICE_NAME", "").strip()
# SAKURA_OFFLINE=1 (или --no-server): к VPS не подключаться вовсе — без register и apps_list;
# локальный API, расширение, медиа и слух работают (живая проверка).
OFFLINE      = os.getenv("SAKURA_OFFLINE") == "1"
WS_TOKEN     = os.getenv("WS_TOKEN",      "")  # только из .env, без значения по умолчанию
PING_INTERVAL = int(os.getenv("PING_INTERVAL", "25"))
WINDOW_POLL   = int(os.getenv("WINDOW_POLL", "2"))
RECONNECT_SEC = int(os.getenv("RECONNECT_SEC", "3"))


# ── Discord Local RPC (Call Mode) ──────────────────────────────────
DISCORD_CLIENT_ID = os.getenv("DISCORD_CLIENT_ID", "1517097834057306163")
DISCORD_CLIENT_SECRET = os.getenv("DISCORD_CLIENT_SECRET", "jHAazXp6QYbfHKxz23BP-VvrllJ01k1a")

# ── Аудио-выход (TTS) ───────────────────────────────────────────────
TTS_RATE  = int(os.getenv("TTS_RATE", "24000"))
TTS_SPEED = float(os.getenv("TTS_SPEED", "1.0"))
VOICE_VOLUME = int(os.getenv("VOICE_VOLUME", "50"))
CABLE_VOLUME = int(os.getenv("CABLE_VOLUME", "85"))
# Шаг «громче/тише» для музыки без числа, %
VOLUME_STEP = int(os.getenv("VOLUME_STEP", "10"))

# «Предыдущий трек» в приложении: до этой позиции — одно нажатие «назад», дальше — два
# (первое приложение тратит на перемотку в начало) с паузой между ними.
PREV_RESTART_THRESHOLD_S = float(os.getenv("PREV_RESTART_THRESHOLD_S", "3.0"))
PREV_DOUBLE_GAP_MS = int(os.getenv("PREV_DOUBLE_GAP_MS", "250"))

# Быстрый старт звука (200 мс — адаптивный jitter-буфер растёт только при реальном underrun)
PLAYER_PREROLL_MS = int(os.getenv("PLAYER_PREROLL_MS", "200"))
# Повторный набор буфера после разрыва (underrun): старт 220 мс, шаг вверх до 500 мс внутри одного ответа
PLAYER_REBUFFER_MS = int(os.getenv("PLAYER_REBUFFER_MS", "220"))
PLAYER_REBUFFER_MAX_MS = int(os.getenv("PLAYER_REBUFFER_MAX_MS", "500"))

# Yandex SpeechKit (TTS) — опционально
YANDEX_API_KEY   = os.getenv("YANDEX_API_KEY", "")
YANDEX_FOLDER_ID = os.getenv("YANDEX_FOLDER_ID", "")
YANDEX_MUSIC_TOKEN = os.getenv("YANDEX_MUSIC_TOKEN", "")

# ── Локальный WS-сервер расширения браузера ─────────────────────────
# Агент занимает первый свободный порт из списка; расширение перебирает
# тот же список (agent/extension/background.js). Исторический 8766 может
# занять любая программа — VS Code держал его, и агент без паузы ретраил
# привязку каждые ~10 мс, сжигая ядро CPU. Переопределяется в .env:
#   EXTENSION_PORTS=8766,8767,8768,8769
EXTENSION_PORTS = tuple(
    int(p.strip())
    for p in os.getenv("EXTENSION_PORTS", "8766,8767,8768,8769").split(",")
    if p.strip()
)

# ── Агент браузера (desktop/core/browser_agent.py) ─────────────────
# Папка, файлы из которой агент браузера может загружать на сайты (page.upload);
# пусто — загрузка выключена. Файл вне папки — отказ (desktop/core/upload_store.py).
BROWSER_UPLOAD_DIR = os.getenv("BROWSER_UPLOAD_DIR", "").strip()
# Сколько ждать ответа сервера на шаг (модель, повторы при квоте), с.
BROWSER_STEP_TIMEOUT = float(os.getenv("BROWSER_STEP_TIMEOUT", "360"))

# ── Пути ────────────────────────────────────────────────────────────
# BASE_DIR — ресурсы пакета (command_packs); DATA_DIR — изменяемые данные пользователя.
BASE_DIR  = _HERE
DATA_DIR  = os.getenv("SAKURA_DATA_DIR") or os.path.join(
    os.getenv("LOCALAPPDATA") or os.path.expanduser("~"), "Sakura")
LOG_DIR   = os.path.join(DATA_DIR, "logs")
APPS_FILE = os.path.join(DATA_DIR, "apps.json")
FILES_RECEIVE_DIR = os.getenv("FILES_RECEIVE_DIR", "").strip() or os.path.join(
    os.path.expanduser("~"), "Downloads", "Sakura"
)

# ── Чайник (BLE) ────────────────────────────────────────────────────
KETTLE_MAC      = os.getenv("KETTLE_MAC", "DA:55:99:95:24:76")
KETTLE_KEY_FILE = os.getenv("KETTLE_KEY_FILE") or os.path.join(DATA_DIR, "kettle_key.json")
# Без ключа команды чайника не пытаются подключиться; 1 — разрешить сопряжение (создать ключ).
KETTLE_PAIR     = os.getenv("KETTLE_PAIR", "0") == "1"

# Выключение и перезагрузка — с задержкой: успеть сказать «отмени» или нажать «Отмена».
SHUTDOWN_DELAY_S = int(os.getenv("SHUTDOWN_DELAY_S", "0"))

# Папки с играми
GAME_DIRS = [d.strip() for d in os.getenv("GAME_DIRS", r"C:\Games;D:\Games").split(";") if d.strip()]

# ── Wake word (Vosk) ────────────────────────────────────────────────
def _find_model(name: str) -> str:
    # Модели большие и не в git: ищем рядом с desktop/, затем в agent/ (уже скачана там).
    for d in (os.getenv("SAKURA_MODELS_DIR"), _DESKTOP_DIR, _AGENT_DIR):
        if d and os.path.isdir(os.path.join(d, name)):
            return os.path.join(d, name)
    return os.path.join(_DESKTOP_DIR, name)


VOSK_MODEL_PATH = _find_model("vosk-model-small-ru-0.22")
WAKE_WORDS      = ("сакура", "сакуру", "сакуре", "сакурой", "сакур", "sakura")
# Перебивание голосом («стоп» во время озвучки): BARGE_IN=0 в .env — выключить (U7).
BARGE_IN        = os.getenv("BARGE_IN", "1").strip().lower() not in ("0", "false", "no", "off")
# Режим наушников (Headphones Mode): короткий хвост _TTS_TAIL (0.1с) и естественный Barge-in по VAD
HEADPHONES_MODE = os.getenv("HEADPHONES_MODE", "1").strip().lower() not in ("0", "false", "no", "off")
# Порог VAD для естественного перебивания во время речи Сакуры (повышен от ложных срабатываний)
VAD_BARGE_IN_THRESHOLD  = float(os.getenv("VAD_BARGE_IN_THRESHOLD", "0.65"))
# Сколько кадров непрерывной речи (кадр 32мс) нужно для подтверждения barge-in (~250 мс)
VAD_BARGE_IN_FRAMES     = int(os.getenv("VAD_BARGE_IN_FRAMES", "8"))
# Длительность пре-ролл кольцевого буфера микрофона для подстановки в начало фразы, мс
VAD_BARGE_IN_PREROLL_MS = int(os.getenv("VAD_BARGE_IN_PREROLL_MS", "400"))

# ── Vosk STT (фолбэк, если GigaAM недоступен) ────────────────────────
VOSK_STT_MODEL  = os.getenv("VOSK_STT_MODEL", "vosk-model-small-ru-0.22")
if VOSK_STT_MODEL and not os.path.isabs(VOSK_STT_MODEL):
    VOSK_STT_MODEL = _find_model(VOSK_STT_MODEL)
VOSK_STT_RATE   = 16000

# ── GigaAM STT (основной; проверено вживую на машине Мастера) ───────
# pip install gigaam ставит torch<=2.5.1 (откатывает новее) — так и надо:
# Silero VAD на 2.5.1 работает, слух не ломается.
# Модель v2_ctc (~444 МБ, из кэша ~1.4с), ТОЛЬКО device='cpu'.
# transcribe() требует ffmpeg — НЕ использовать; аудио из памяти идёт
# прямым путём model.forward + decoding.decode (см. core/hearing.py).
# GigaAM v4 (ai-sage/GigaAM-v4, RU+EN dual-head): v4_rnnt | v4_ctc
# (через transformers<5, без ffmpeg).
# Откат на Vosk одной строкой в .env: STT_ENGINE=vosk
STT_ENGINE    = os.getenv("STT_ENGINE", "gigaam").strip().lower()  # gigaam | vosk
GIGAAM_MODEL  = os.getenv("GIGAAM_MODEL", "v2_ctc")
GIGAAM_DEVICE = os.getenv("GIGAAM_DEVICE", "cpu").strip().lower()  # НЕ cuda
# Легаси-переключатель (старый .env): GIGAAM_ENABLED=0 тоже отключает GigaAM.
GIGAAM_ENABLED = os.getenv("GIGAAM_ENABLED", "1").strip().lower() not in ("0", "false", "no", "off")

# ── Захват микрофона ────────────────────────────────────────────────
MIC_RATE        = 16000
MIC_BLOCK       = 512    # кадр для Silero VAD — менять нельзя
WAKE_BLOCK      = 1024   # блок цикла вейк-ворда: 64 мс звука вместо 32
MAX_UTTER_SEC   = float(os.getenv("MAX_UTTER_SEC", "12.0"))
FOLLOWUP_SEC    = 4.0
VAD_THRESHOLD   = 0.45     # Снижен — ловит тихую речь в тихой комнате
VAD_END_SILENCE = float(os.getenv("VAD_END_SILENCE", "0.75"))      # Быстрый отклик разговора
VAD_START_TIMEOUT = 2.0
# Короткая фраза («сделай потише») — конец по укороченной тишине:
# речь от начала VAD до последнего голосового кадра < VAD_SHORT_UTTER_SEC
VAD_END_SILENCE_SHORT = float(os.getenv("VAD_END_SILENCE_SHORT", "0.55"))
VAD_SHORT_UTTER_SEC   = float(os.getenv("VAD_SHORT_UTTER_SEC", "1.5"))

# ── Распознавание речи (备用 — не используется, основное через Vosk) ───
# WHISPER_MODEL       = os.getenv("WHISPER_MODEL", "small")
# WHISPER_DEVICE      = os.getenv("WHISPER_DEVICE", "cpu")
# WHISPER_COMPUTE     = os.getenv("WHISPER_COMPUTE", "int8")
# WHISPER_IDLE_UNLOAD = int(os.getenv("WHISPER_IDLE_UNLOAD", "60"))
# WHISPER_PROMPT      = "Привет, как дела, хорошо, спасибо"

# ── Оверлей ─────────────────────────────────────────────────────────
OVERLAY_WIDTH  = int(os.getenv("OVERLAY_WIDTH", "360"))
OVERLAY_HEIGHT = int(os.getenv("OVERLAY_HEIGHT", "440"))
OVERLAY_MARGIN = int(os.getenv("OVERLAY_MARGIN", "24"))
TRANSCRIPT_MAX = int(os.getenv("TRANSCRIPT_MAX", "12"))
# «Уход» фокуса на другое устройство: до какой прозрачности гасить окно
# (1.0 — не затемнять) и сколько секунд без ввода нужно, чтобы гасить вообще.
OVERLAY_DEPARTURE_OPACITY = float(os.getenv("OVERLAY_DEPARTURE_OPACITY", "0.7"))
OVERLAY_DEPART_IDLE_S = float(os.getenv("OVERLAY_DEPART_IDLE_S", "120"))
# Непрозрачность фона панели, 0..255
OVERLAY_PANEL_ALPHA = int(os.getenv("OVERLAY_PANEL_ALPHA", "235"))

# ── Медиа (встроенные плееры, desktop/docs/media.md) ─────────────────
# Папки по умолчанию (через «;»); в интерфейсе меняются в Настройки → Медиа.
MUSIC_FOLDERS = [p.strip() for p in os.getenv("MUSIC_FOLDERS", "").split(";") if p.strip()]
VIDEO_FOLDERS = [p.strip() for p in os.getenv("VIDEO_FOLDERS", "").split(";") if p.strip()]
CROSSFADE_S = float(os.getenv("CROSSFADE_S", "0"))          # плавный переход между треками, с
PLAYER_DUCK_PCT = int(os.getenv("PLAYER_DUCK_PCT", "30"))   # громкость плееров, пока Сакура слушает/говорит
# ── Внешний Windows Audio Ducking (pycaw) ───────────────────────────
DUCK_MUSIC_FACTOR = float(os.getenv("DUCK_MUSIC_FACTOR", "0.30"))  # до 30% громкости музыки
DUCK_GAME_FACTOR  = float(os.getenv("DUCK_GAME_FACTOR", "0.55"))   # до 55% громкости игры
DUCK_ATTACK_MS    = int(os.getenv("DUCK_ATTACK_MS", "120"))
DUCK_RELEASE_MS   = int(os.getenv("DUCK_RELEASE_MS", "450"))
DUCK_EXCLUDE_PROCESSES = tuple(
    p.strip().lower()
    for p in os.getenv("DUCK_EXCLUDE_PROCESSES", "discord.exe,telegram.exe,slack.exe,zoom.exe,teams.exe").split(",")
    if p.strip()
)
YOUTUBE_MODE = os.getenv("YOUTUBE_MODE", "embedded").strip().lower()  # embedded | remote
YOUTUBE_PROXY = os.getenv("YOUTUBE_PROXY", "").strip()      # прокси только для плеера YouTube
# Не задано — встроенная Яндекс.Музыка включается сама, как только есть YANDEX_MUSIC_TOKEN.
MUSIC_YANDEX_AUTO = not os.getenv("MUSIC_YANDEX", "").strip()
MUSIC_YANDEX = os.getenv("MUSIC_YANDEX", "0").strip().lower() in ("1", "true", "yes", "on")

# ── Аудио-устройство ввода/вывода ───────────────────────────────────
AUDIO_INPUT_DEVICE  = os.getenv("AUDIO_INPUT_DEVICE", "default")
AUDIO_OUTPUT_DEVICE = os.getenv("AUDIO_OUTPUT_DEVICE", "default")

# ── Скриншот ────────────────────────────────────────────────────────
# Кадр смотрит Gemini Vision, а не человек, и все три промпта просят общее
# описание (что на экране / игра или нет / чем занят человек); название
# активного окна уходит в промпт текстом. Поэтому длинная сторона ужимается
# до 1280 — на 2К это ~70 КиБ вместо ~174 КиБ в обычном интерфейсе и ~43 КиБ
# вместо ~375 КиБ в тёмной игре. Полное 2К-разрешение даёт до ~2.6 МБ base64
# в одном WS-кадре, и пока он не дописан, голосовые команды стоят в очереди.
# Только вниз: экран меньше лимита не растягивается.
SCREENSHOT_MAX_SIDE  = int(os.getenv("SCREENSHOT_MAX_SIDE", "1280"))
SCREENSHOT_QUALITY   = int(os.getenv("SCREENSHOT_QUALITY", "70"))
