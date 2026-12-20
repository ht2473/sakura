from dotenv import load_dotenv
import os
import json
import threading
import time
import logging
from datetime import date

load_dotenv()

log = logging.getLogger(__name__)

TELEGRAM_TOKEN = os.getenv("TELEGRAM_TOKEN")
MASTER_ID      = int(os.getenv("MASTER_ID", "0"))
HIMARI_ID      = int(os.getenv("HIMARI_ID", "0")) or None
GROUP_CHAT_ID  = int(os.getenv("GROUP_CHAT_ID", "0")) or None
UNSPLASH_KEY  = os.getenv("UNSPLASH_KEY", "")

# ── Координаты Мастера (для погоды) ───────────────────────────────
# Москва по умолчанию. Можно переопределить через .env
MASTER_LAT = float(os.getenv("MASTER_LAT", "55.7558"))
MASTER_LON = float(os.getenv("MASTER_LON", "37.6173"))
MASTER_CITY = os.getenv("MASTER_CITY", "Москва")

# ── Discord интеграция ────────────────────────────────────────────
DISCORD_TOKEN     = os.getenv("DISCORD_TOKEN", "")
DISCORD_MASTER_ID = os.getenv("DISCORD_MASTER_ID", "0")  # твой Discord user ID

# ── Steam интеграция (№28) ────────────────────────────────────────
# Получить: steamcommunity.com/dev/apikey
STEAM_KEY = os.getenv("STEAM_KEY", "")
# Твой Steam ID64 (steamid.io чтобы найти)
STEAM_ID  = os.getenv("STEAM_ID", "")

# ── WebSocket аутентификация (Фаза 0) ─────────────────────────────
# Генерация: python generate_token.py
WS_SECRET = os.getenv("WS_SECRET", "")
MASTER_DEVICES = set(
    d.strip() for d in os.getenv("MASTER_DEVICES", "laptop,pc").split(",") if d.strip()
)
# Известные устройства (modules/device_manager.KNOWN_DEVICES): список id через запятую.
DEVICES = [d.strip() for d in os.getenv("DEVICES", "pc,laptop,mostech,phone").split(",") if d.strip()]
# Нити разговора (modules/threads.py): по умолчанию выключены.
THREADS = os.getenv("THREADS", "off").strip().lower() in ("1", "true", "yes", "on")
# Рассылка вектора настроения всем клиентам (mood_update). По умолчанию выключена;
# переходы между ПК (presence) от флага не зависят.
MOOD_BROADCAST = os.getenv("MOOD_BROADCAST", "off").strip().lower() in ("1", "true", "yes", "on")
CONFIRM_LISTEN_SEC = float(os.getenv("CONFIRM_LISTEN_SEC", "10"))
# Шлюз «классификатор ∥ голосовой стрим»: без вердикта дольше этого —
# считаем «не команда» (adapters/voice.py VoiceGate).
VOICE_GATE_WAIT_S = float(os.getenv("VOICE_GATE_WAIT_S", "3.0"))
# LLM-разбор намерений (sakura_core/llm.py parse_intent): дольше не ждём —
# роутер переходит на локальный разбор. Держать меньше VOICE_GATE_WAIT_S.
INTENT_TIMEOUT_S = float(os.getenv("INTENT_TIMEOUT_S", "2.5"))
# Порог уверенности LLM-разбора: ниже INTENT_MIN_CONFIDENCE, но не ниже
# INTENT_CLARIFY_MIN_CONFIDENCE — задаём короткий уточняющий вопрос вместо сброса в чат.
INTENT_MIN_CONFIDENCE = float(os.getenv("INTENT_MIN_CONFIDENCE", "0.70"))
INTENT_CLARIFY_MIN_CONFIDENCE = float(os.getenv("INTENT_CLARIFY_MIN_CONFIDENCE", "0.50"))
# Стилизация справочного ответа команды (sakura_core/stylize.py): не успела —
# звучит исходный текст.
STYLIZE_TIMEOUT_S = float(os.getenv("STYLIZE_TIMEOUT_S", "0.8"))
# Голосовые подтверждения команд агента (modules/acks.py): включены,
# доля «сухих» реплик, через сколько без command_result сказать «Выполняю.».
# computer.do / computer_step (агент сам управляет компьютером по шагам):
# 1 — включено; по умолчанию выключено. До 20 шагов на задачу, кадр ≤ 400 КБ.
COMPUTER_USE = os.getenv("COMPUTER_USE", "0").strip().lower() in ("1", "true", "yes")
COMPUTER_MAX_STEPS = 20
COMPUTER_MAX_SHOT_BYTES = 400 * 1024
# Защищённый канал Noise поверх WebSocket (securechannel/, docs/security):
# off — только старый протокол (JSON + token); optional — Noise и токен;
# required — только Noise. Ключ сервера и реестр устройств — SECURE_DIR (600).
SECURE_CHANNEL = os.getenv("SECURE_CHANNEL", "off").strip().lower()
SECURE_DIR = os.getenv("SECURE_DIR", "memory/secure")
SECURE_BACKEND = os.getenv("SECURE_BACKEND", "lib").strip().lower()   # lib | edu
# Адрес сервера для QR спаривания (клиент подключается к нему).
SECURE_PUBLIC_URL = os.getenv("SECURE_PUBLIC_URL", "wss://sub.kizune-ryoiki.ru/ws-f35dd3bb670e9cc3")
# Журнал чата (modules/chat_log.py): SQLite вне git, права 600.
CHAT_DB_PATH = os.getenv("CHAT_DB_PATH", "memory/chat.db")
# 1 — запись журнала на паузе (как после команды «не записывай»).
CHAT_LOG_PAUSED = os.getenv("CHAT_LOG_PAUSED", "0").strip().lower() in ("1", "true", "yes")
# 1 — писать в журнал и подтверждения команд («Готово.», «Выполняю.»).
CHAT_LOG_ACKS = os.getenv("CHAT_LOG_ACKS", "0").strip().lower() in ("1", "true", "yes")
try:
    # Срок хранения журнала в днях; 0 — бессрочно.
    CHAT_LOG_RETENTION_DAYS = max(0, int(os.getenv("CHAT_LOG_RETENTION_DAYS", "0")))
except ValueError:
    CHAT_LOG_RETENTION_DAYS = 0
# Приватные классы v2 (чат, память, профиль) — только secure-соединение.
PRIVATE_REQUIRES_SECURE = os.getenv("PRIVATE_REQUIRES_SECURE", "1").strip().lower() not in ("0", "false", "no")
# Протокол v2 настольного клиента (sakura_core/proto_v2.py): 0 — сервер
# ведёт себя как v1 (нет registered, запросы v2 — error/unsupported).
PROTO_V2 = os.getenv("PROTO_V2", "1").strip().lower() not in ("0", "false", "no", "")
# Сторож зависшего голосового хода (sakura_core/voice_turns.py): не
# завершился за TURN_TIMEOUT_S — «Не получилось ответить, повтори» и
# tts_end; пока звук идёт (сообщения моложе TURN_ACTIVE_GRACE_S) — не
# зависание, но не дольше TURN_TIMEOUT_MAX_S. 0 — сторож выключен.
TURN_TIMEOUT_S = float(os.getenv("TURN_TIMEOUT_S", "30"))
TURN_ACTIVE_GRACE_S = 12.0   # живой синтез Gemini отдаёт звук рывками с паузами > 5 с
TURN_TIMEOUT_MAX_S = 120.0
# «на рабочем ноутбуке» в команде → это устройство (feat/pc-control).
WORK_LAPTOP_DEVICE = os.getenv("WORK_LAPTOP_DEVICE", "mostech").strip()
ACKS_ENABLED = os.getenv("ACKS_ENABLED", "1").strip().lower() not in ("0", "false", "no", "")
ACK_WIT_PROB = float(os.getenv("ACK_WIT_PROB", "0.1"))
ACK_PENDING_S = float(os.getenv("ACK_PENDING_S", "1.2"))
# Кэш озвученных фраз (modules/tts_cache.py), вне git.
TTS_CACHE_DIR = os.getenv("TTS_CACHE_DIR", "memory/tts_cache")

# ── perf/voice-2: скорость голосового ответа ─────────────────────────
def _flag(name: str, default: str) -> bool:
    return os.getenv(name, default).strip().lower() not in ("0", "false", "no", "")

# Предсинтез: стадия TTS синтезируется сразу, звук держится до вердикта.
VOICE_PRESYNTH = _flag("VOICE_PRESYNTH", "1")
# Ранний шлюз: вопрос без командных глаголов — звук не ждёт вердикта.
VOICE_EARLY_GATE = _flag("VOICE_EARLY_GATE", "1")
# Профиль системного промпта голоса: light — без тяжёлых контекстных
# блоков (персона не меняется; блоки возвращаются по словам запроса),
# full — как в чате.
VOICE_PROMPT_PROFILE = os.getenv("VOICE_PROMPT_PROFILE", "light").strip().lower()
TTS_TONE_FROM_LLM = _flag("TTS_TONE_FROM_LLM", "0")
MEMORY_EXTRACT_BATCH_SIZE = max(1, int(os.getenv("MEMORY_EXTRACT_BATCH_SIZE", "6")))
MEMORY_EXTRACT_IDLE_S = float(os.getenv("MEMORY_EXTRACT_IDLE_S", "300"))
# Предел длины голосового ответа (символов, по границе предложения); 0 — нет.
VOICE_MAX_CHARS = max(0, int(os.getenv("VOICE_MAX_CHARS", "320") or 0))
# Слой «души» в системном промпте (self_memory, narrative, identity_model,
# secret_diary, relationship/closeness, mood_arc, revenge, return, version,
# season, jp, fortune, habits, interests, style, trigger).
# В коде по умолчанию "1" ради обратной совместимости; на проде ставится SOUL_LAYER=0.
SOUL_LAYER = _flag("SOUL_LAYER", "1")
# Контекстное кеширование статического префикса системного промпта Gemini API.
GEMINI_CONTEXT_CACHE = _flag("GEMINI_CONTEXT_CACHE", "0")
# Сводка [turn] p50/p90 — раз в столько секунд.
TURN_STATS_PERIOD_S = float(os.getenv("TURN_STATS_PERIOD_S", "3600"))

def _history_limit(name, default):
    try:
        return max(0, int(os.getenv(name, str(default))))
    except (TypeError, ValueError):
        log.warning("Invalid %s; using default %s", name, default)
        return default

VOICE_HISTORY_LIMIT = _history_limit("VOICE_HISTORY_LIMIT", 10)
CHAT_HISTORY_LIMIT = _history_limit("CHAT_HISTORY_LIMIT", 30)

# ── Основная текстовая LLM ────────────────────────────────────────
# ЕДИНАЯ точка задания основной модели для всего кода (main.py и modules/*).
# Переопределяется через .env: MAIN_MODEL=gemini-3.1-flash-lite
# НЕ трогать здесь: TTS Live API (modules/tts_server.py TTS_MODEL) и
# эмбеддинги — у них свои модели.
MAIN_MODEL     = os.getenv("MAIN_MODEL", "gemini-3.5-flash-lite")
FALLBACK_MODEL = os.getenv("FALLBACK_MODEL", "gemini-3.1-flash-lite")


def _parse_model_chain(name, default):
    value = os.getenv(name, "")
    configured = tuple(model.strip() for model in value.split(",") if model.strip())
    return tuple(dict.fromkeys(configured or default))


MODEL_CHAIN = _parse_model_chain("MODEL_CHAIN", (MAIN_MODEL, FALLBACK_MODEL))
VOICE_MODEL_CHAIN = _parse_model_chain("VOICE_MODEL_CHAIN", MODEL_CHAIN)
INTENT_MODEL_CHAIN = _parse_model_chain("INTENT_MODEL_CHAIN", MODEL_CHAIN)
BACKGROUND_MODEL_CHAIN = _parse_model_chain("BACKGROUND_MODEL_CHAIN", MODEL_CHAIN)
VISION_MODEL_CHAIN = _parse_model_chain(
    "VISION_MODEL_CHAIN",
    ("gemini-3.5-flash-lite", "gemini-3.1-flash-lite", "gemma-4-31b-it"),
)


# ── feat/vision: зрение по запросу и редкий «взгляд» (sakura_core/vision) ──
def _env_int(name: str, default: int, minimum: int = 0) -> int:
    try:
        return max(minimum, int(os.getenv(name, str(default))))
    except (TypeError, ValueError):
        log.warning(f"Invalid {name}; using default {default}")
        return default


# Глобальный выключатель взгляда (поверх голосового «поглядывай»): 0 — никогда.
VISION_GLANCE = _flag("VISION_GLANCE", "1")
VISION_SETTINGS_PATH = os.getenv("VISION_SETTINGS_PATH", "memory/vision_settings.json")
VISION_CAPTURE_TIMEOUT_S = 5.0
GLANCE_BASE_MIN = _env_int("GLANCE_BASE_MIN", 30, 5)              # средний интервал
GLANCE_SPOKEN_PER_DAY = _env_int("GLANCE_SPOKEN_PER_DAY", 6, 0)
GLANCE_ATTEMPTS_PER_HOUR = _env_int("GLANCE_ATTEMPTS_PER_HOUR", 3, 1)
GLANCE_AFTER_TURN_S = _env_int("GLANCE_AFTER_TURN_S", 120)        # тишина после хода
GLANCE_AFTER_SPOKEN_S = _env_int("GLANCE_AFTER_SPOKEN_S", 900)    # после своей реплики
SEEN_TTL_S = _env_int("SEEN_TTL_S", 1800, 60)                     # «увиденное» в контексте

# ── feat/schedule: расписание вуза (sakura_core/schedule, docs/SCHEDULE.md) ──
# Группа — не секрет. Значения — ровно как на странице расписания МУИВ.
MUIV_TIMETABLE_URL = os.getenv("MUIV_TIMETABLE_URL", "https://www.muiv.ru/services/timetable/ajax.php")
MUIV_BRANCH = os.getenv("MUIV_BRANCH", "gv")
MUIV_FACULTY = os.getenv("MUIV_FACULTY", "Информационных технологий")
MUIV_YEAR = os.getenv("MUIV_YEAR", "Курс 2")
MUIV_STUDYFORM = os.getenv("MUIV_STUDYFORM", "Очная")
MUIV_GROUP = os.getenv("MUIV_GROUP", "ИД 86.1/М1-25")
SCHEDULE_PATH = os.getenv("SCHEDULE_PATH", "memory/muiv_schedule.json")
# direct — VPS опрашивает www.muiv.ru сам (только если вуз внёс IP в исключения:
# JS-проверку антибота не обходим, R2); push — присылает браузер Мастера.
# eios — сервер входит в ЭИОС (e.muiv.ru) под учёткой Мастера (R11). С VPS
# ЭИОС показывает капчу вместо расписания (R14) — по умолчанию выключен.
SCHEDULE_SOURCES = tuple(s.strip() for s in os.getenv("SCHEDULE_SOURCES", "direct").split(",") if s.strip())
EIOS_URL = os.getenv("EIOS_URL", "https://e.muiv.ru")
# Учётка ЭИОС — секрет: только в .env, не логировать, на диск не писать.
EIOS_USERNAME = os.getenv("EIOS_USERNAME", "")
EIOS_PASSWORD = os.getenv("EIOS_PASSWORD", "")
SCHEDULE_SYNC_HOURS = tuple(int(h) for h in os.getenv("SCHEDULE_SYNC_HOURS", "7,19").split(",") if h.strip())
SCHEDULE_REMIND_BEFORE_MIN = _env_int("SCHEDULE_REMIND_BEFORE_MIN", 90, 0)   # 0 — не напоминать
SCHEDULE_STALE_DAYS = _env_int("SCHEDULE_STALE_DAYS", 7, 1)
# Приём из букмарклета: слушает только localhost, наружу — через Caddy.
# Пустой токен — приёмник не запускается. Токен — секрет: не логировать.
SCHEDULE_PUSH_TOKEN = os.getenv("SCHEDULE_PUSH_TOKEN", "")
SCHEDULE_PUSH_HOST = os.getenv("SCHEDULE_PUSH_HOST", "127.0.0.1")
SCHEDULE_PUSH_PORT = _env_int("SCHEDULE_PUSH_PORT", 8771, 1)

# ── feat/search-searxng: поставщики поиска (sakura_core/search/providers.py) ──
# parallel — Parallel Search MCP; searxng — свой метапоисковик (deploy/searxng).
SEARCH_PROVIDERS = os.getenv("SEARCH_PROVIDERS", "parallel,searxng")
# Пусто — SearXNG выключен. Установка: scripts/install_searxng.sh → http://127.0.0.1:8888
SEARXNG_URL = os.getenv("SEARXNG_URL", "").strip()

# Параметры генерации по модели (sakura_core/llm.filter_params):
# gemma-* — только принятые моделью по scripts/probe_gemma.py (docs/PROGRESS.md);
# NO_SAMPLING_MODELS не принимают пользовательские temperature/top_p.
GEMMA_PARAMS = tuple(p.strip() for p in os.getenv(
    "GEMMA_PARAMS",
    "system_instruction,max_output_tokens,temperature,top_p,top_k,stop_sequences,"
    "seed,candidate_count,safety_settings,response_mime_type,response_schema,tools,"
    "tool_config,automatic_function_calling").split(",") if p.strip())
NO_SAMPLING_MODELS = ("gemini-3.5-flash-lite",)
# Квоты бесплатного тарифа Gemma — на каждую модель отдельно
# (sakura_core/rate_limiter.py; сутки — по тихоокеанскому времени).
GEMMA_RPM = int(os.getenv("GEMMA_RPM", "15"))
GEMMA_RPD = int(os.getenv("GEMMA_RPD", "1500"))
# Токенов в минуту на модель (0 — без лимита): прогон 28.10 — 429 на 26b при
# 5–8 вызовах/мин по 2–4 тыс. токенов, то есть упор в токены, а не в RPM.
GEMMA_TPM = int(os.getenv("GEMMA_TPM", "15000"))

# ── Browser agent (browser.do / browser_step, sakura_core/browser_step.py) ──
# Модели агента — только Gemma 4 через тот же ключ Gemini API: навигатор
# gemma-4-26b-a4b-it, решатель тестов gemma-4-31b-it (квоты — на модель).
# Gemini 3.x фолбэком агента не бывает: не-Gemma из цепочек отбрасываются.
BROWSER_AGENT = os.getenv("BROWSER_AGENT", "0").strip().lower() in ("1", "true", "yes")


def _gemma_only(name, chain):
    kept = tuple(m for m in chain if m.startswith("gemma-"))
    if kept != tuple(chain):
        log.warning("%s: не-Gemma модели отброшены", name)
    return kept


BROWSER_MODEL_CHAIN = _gemma_only("BROWSER_MODEL_CHAIN", _parse_model_chain(
    "BROWSER_MODEL_CHAIN", ("gemma-4-26b-a4b-it", "gemma-4-31b-it")))
# Решатель: полноразмерная 31b первой для точности рассуждений, 26b в резерве.
QUIZ_MODEL_CHAIN = _gemma_only("QUIZ_MODEL_CHAIN", _parse_model_chain(
    "QUIZ_MODEL_CHAIN", ("gemma-4-31b-it", "gemma-4-26b-a4b-it")))
# Мысли навигатора: thinking_level для Gemma 4 (minimal — почти без мыслей,
# быстрее); пусто — по умолчанию модели. Решатель думает по умолчанию.
BROWSER_NAV_THINKING = os.getenv("BROWSER_NAV_THINKING", "minimal").strip().lower()
# Кадр-вырезка к вопросу: media — только вопросы с картинкой (текст и так из
# DOM); all — ещё и все не-single (прежнее правило, медленно на Gemma).
QUIZ_CROP = os.getenv("QUIZ_CROP", "media").strip().lower()
# Температура первой попытки решателя; пусто — по умолчанию модели (Gemma 1.0).
QUIZ_TEMPERATURE = (lambda v: float(v) if v else None)(os.getenv("QUIZ_TEMPERATURE", "").strip())
# Потолок токенов первой попытки решателя: 3072, чтобы thinking_level=high
# и подробное reasoning не обрывали JSON до поля answer.
QUIZ_MAX_TOKENS = max(256, int(os.getenv("QUIZ_MAX_TOKENS", "3072")))
# Сколько вопросов теста решать одновременно (каждый вызов — через лимитер квот).
QUIZ_PARALLEL = max(1, int(os.getenv("QUIZ_PARALLEL", "3")))
# Целевой балл (%) для автоматического прохождения и пересдачи тестов ЛК.
QUIZ_TARGET_SCORE = max(0.0, min(100.0, float(os.getenv("QUIZ_TARGET_SCORE", "85"))))
# Максимум попыток на один тест за одну кампанию (защита от бесконечных пересдач).
QUIZ_MAX_RETRIES = max(1, int(os.getenv("QUIZ_MAX_RETRIES", "5")))
# Верификация решателя (строго Gemma: 31b независимая перепроверка + арбитр 31b;
# 26b только в резерве — по боевым логам 26b на high-thinking давала 69% сбоев и 42с/вызов).
QUIZ_VERIFY = os.getenv("QUIZ_VERIFY", "1").strip().lower() not in ("0", "false", "no", "")
QUIZ_VERIFY_CHAIN = _gemma_only("QUIZ_VERIFY_CHAIN", _parse_model_chain(
    "QUIZ_VERIFY_CHAIN", ("gemma-4-31b-it", "gemma-4-26b-a4b-it")))
# Автопоиск в интернете (SearXNG/Parallel) для точных формулировок text/match/order и спорных вопросов.
QUIZ_WEB_SEARCH = os.getenv("QUIZ_WEB_SEARCH", "1").strip().lower() not in ("0", "false", "no", "")
QUIZ_SEARCH_TIMEOUT = float(os.getenv("QUIZ_SEARCH_TIMEOUT", "6.0"))
# Лимит шагов для кампании обхода всего ЛК (0 — без лимита).
BROWSER_CAMPAIGN_MAX_STEPS = int(os.getenv("BROWSER_CAMPAIGN_MAX_STEPS", "3000"))
# Лимиты задачи; 0 — без лимита. Время считается без пауз (капча, квота);
# по умолчанию без лимита: Gemma отвечает десятки секунд на шаг.
BROWSER_MAX_STEPS = int(os.getenv("BROWSER_MAX_STEPS", "200"))
BROWSER_MAX_SECONDS = int(os.getenv("BROWSER_MAX_SECONDS", "0"))
BROWSER_MAX_TOKENS = int(os.getenv("BROWSER_MAX_TOKENS", "0"))
BROWSER_FRAMES_IN_CONTEXT = int(os.getenv("BROWSER_FRAMES_IN_CONTEXT", "3"))
BROWSER_SUMMARIZE_EVERY = int(os.getenv("BROWSER_SUMMARIZE_EVERY", "15"))
BROWSER_MAX_FRAMES_PER_STEP = 4
BROWSER_MAX_FRAME_BYTES = 400 * 1024
# 1 — подтверждение перед отправкой форм и вводом в поля пароля (пауза до
# «готово»); 0 — без вопросов.
BROWSER_CONFIRM_SENSITIVE = os.getenv("BROWSER_CONFIRM_SENSITIVE", "0").strip().lower() in ("1", "true", "yes")

try:
    VOICE_MAX_TOKENS = max(1, int(os.getenv("VOICE_MAX_TOKENS", "120")))
except (TypeError, ValueError):
    log.warning("Invalid VOICE_MAX_TOKENS; using default 120")
    VOICE_MAX_TOKENS = 120
VOICE_MAX_TOKENS_OVERRIDE = "VOICE_MAX_TOKENS" in os.environ
CHAT_MAX_TOKENS = max(256, int(os.getenv("CHAT_MAX_TOKENS", "2048")))
INTIMATE_MAX_TOKENS = max(256, int(os.getenv("INTIMATE_MAX_TOKENS", "2500")))

# «Золотая середина» сэмплинга (temperature / top_p) по режимам генерации:
INTIMATE_TEMPERATURE = float(os.getenv("INTIMATE_TEMPERATURE", "0.62"))
INTIMATE_TOP_P = float(os.getenv("INTIMATE_TOP_P", "0.82"))
CHAT_TEMPERATURE = float(os.getenv("CHAT_TEMPERATURE", "0.65"))
CHAT_TOP_P = float(os.getenv("CHAT_TOP_P", "0.90"))
SMART_TEMPERATURE = float(os.getenv("SMART_TEMPERATURE", "0.35"))
SMART_TOP_P = float(os.getenv("SMART_TOP_P", "0.85"))

# ── Поиск в интернете через Gemini Search grounding ─────────────────────
# Имя модели — по решению Мастера: gemini-2.5-flash (категория «Gemini 2.5»,
# квота 1.5K/день). НЕ менять на другое. ЖИВАЯ ПРОВЕРКА 2026-09: вызов с
# именованными аргументами доходит до API, но на обоих ключах пула Google
# отвечает 404 «models/gemini-2.5-flash is no longer available to new
# users» (модель числится в ListModels, но не обслуживается на этих
# аккаунтах). До изменения ситуации на стороне Google — честный отказ
# (ok=False). Переопределяется через .env: SEARCH_MODEL=...
SEARCH_MODEL = os.getenv("SEARCH_MODEL", "gemini-2.5-flash")

GEMINI_KEYS = []
i = 1
while True:
    key = os.getenv(f"GEMINI_KEY_{i}")
    if not key:
        break
    GEMINI_KEYS.append(key)
    i += 1

KEYS_FILE = "memory/api_keys.json"
_KEYS_LOCK = threading.RLock()


def load_keys_state():
    with _KEYS_LOCK:
        if not os.path.exists(KEYS_FILE):
            state = {
                "keys":       [{"key": k, "used_today": 0, "exhausted": False, "cooldown_until": 0} for k in GEMINI_KEYS],
                "last_reset": str(date.today()),
            }
            save_keys_state(state)
            return state
        with open(KEYS_FILE, "r", encoding="utf-8") as f:
            state = json.load(f)
        # Миграция: добавить cooldown_until если нет
        changed = False
        for k in state["keys"]:
            if "cooldown_until" not in k:
                k["cooldown_until"] = 0
                changed = True
        if changed:
            save_keys_state(state)
        return state


def save_keys_state(state):
    import tempfile
    with _KEYS_LOCK:
        parent = os.path.dirname(os.path.abspath(KEYS_FILE)) or "."
        os.makedirs(parent, exist_ok=True)
        fd, tmp_path = tempfile.mkstemp(prefix=".api_keys_", suffix=".tmp", dir=parent)
        try:
            with os.fdopen(fd, "w", encoding="utf-8") as f:
                json.dump(state, f, indent=2)
                f.flush()
                os.fsync(f.fileno())
            os.replace(tmp_path, KEYS_FILE)
        except Exception:
            try:
                if os.path.exists(tmp_path):
                    os.unlink(tmp_path)
            except OSError:
                pass
            raise


def get_active_key():
    with _KEYS_LOCK:
        state = load_keys_state()
        now = time.time()
        if state["last_reset"] != str(date.today()):
            for k in state["keys"]:
                k["used_today"] = 0
                k["exhausted"]  = False
                k["cooldown_until"] = 0
            state["last_reset"] = str(date.today())
            save_keys_state(state)
        for k in state["keys"]:
            if not k["exhausted"] and now >= k.get("cooldown_until", 0):
                return k["key"]
        return None


def mark_key_used(key: str):
    if not key:
        return
    with _KEYS_LOCK:
        state = load_keys_state()
        for k in state["keys"]:
            if k["key"] == key:
                k["used_today"] += 1
        save_keys_state(state)


def mark_key_rate_limited(key: str, cooldown_seconds: int = 60):
    """Временная блокировка ключа при 429 — через cooldown_seconds снова доступен."""
    with _KEYS_LOCK:
        state = load_keys_state()
        for k in state["keys"]:
            if k["key"] == key:
                k["cooldown_until"] = time.time() + cooldown_seconds
                log.info(f"[keys] {key[:12]}... в cooldown {cooldown_seconds}с")
        save_keys_state(state)


def mark_key_exhausted(key: str):
    """Полная блокировка ключа (например, невалидный ключ). До следующего дня."""
    with _KEYS_LOCK:
        state = load_keys_state()
        for k in state["keys"]:
            if k["key"] == key:
                k["exhausted"] = True
        save_keys_state(state)


# Выделенный ключ для разговоров Сакуры с другими (гости, VIP, доверенные, Химари, общий чат, Discord).
# Если GUEST_API_KEY не задан — автоматически берётся ключ голоса (TTS_API_KEY).
GUEST_API_KEY = os.getenv("GUEST_API_KEY", "").strip()
GUEST_API_FALLBACK = os.getenv("GUEST_API_FALLBACK", "0").strip().lower() in ("1", "true", "yes")


def get_dedicated_guest_key() -> str:
    """Выделенный ключ для общения с другими: GUEST_API_KEY или ключ голоса TTS_API_KEY."""
    return (
        os.getenv("GUEST_API_KEY", "").strip()
        or os.getenv("TTS_API_KEY", "").strip()
    )


def get_guest_key_source() -> str:
    """Имя источника ключа для других: 'GUEST_API_KEY' | 'TTS_API_KEY' | ''."""
    if os.getenv("GUEST_API_KEY", "").strip():
        return "GUEST_API_KEY"
    if os.getenv("TTS_API_KEY", "").strip():
        return "TTS_API_KEY"
    return ""


def get_guest_key(*, api_key_mode: str = "tts") -> tuple[str | None, str]:
    """Возвращает (ключ, источник) для разговоров Сакуры с другими.

    Источники: 'GUEST_API_KEY', 'TTS_API_KEY', 'pool', ''.
    """
    if api_key_mode == "pool":
        return get_active_key(), "pool"
    dedicated = get_dedicated_guest_key()
    if dedicated:
        return dedicated, get_guest_key_source()
    return get_active_key(), "pool"


# Эпизоды «Выполнила команду: …» (executor) — служебный след, не память:
# 199 из 199 эпизодов были такими. 0 — не писать (по умолчанию).
EPISODES_LOG_COMMANDS = os.getenv("EPISODES_LOG_COMMANDS", "0").strip().lower() in ("1", "true", "yes")
PROFILE_PATH = os.getenv("PROFILE_PATH", "memory/profile_v2.json")
SCENARIOS_PATH = os.getenv("SCENARIOS_PATH", "memory/scenarios.json")
DIALOG_CONTEXT_PATH = os.getenv("DIALOG_CONTEXT_PATH", "memory/dialog_context.json")

# ── Универсальная генерация и кросс-девайсная доставка файлов ────────
ARTIFACTS_DIR = os.getenv("ARTIFACTS_DIR", "data/artifacts")
ARTIFACTS_DB_PATH = os.getenv("ARTIFACTS_DB_PATH", "data/artifacts.db")
ARTIFACTS_TTL_DAYS = _env_int("ARTIFACTS_TTL_DAYS", 7, 1)
ARTIFACTS_MAX_BYTES = _env_int("ARTIFACTS_MAX_BYTES", 25 * 1024 * 1024, 1024)
ARTIFACTS_TOKEN_TTL_S = _env_int("ARTIFACTS_TOKEN_TTL_S", 900, 30)
ARTIFACTS_SENDING_STALE_S = _env_int("ARTIFACTS_SENDING_STALE_S", 180, 30)
ARTIFACTS_HTTP_HOST = os.getenv("ARTIFACTS_HTTP_HOST", "127.0.0.1")
ARTIFACTS_HTTP_PORT = _env_int("ARTIFACTS_HTTP_PORT", 8772, 1)
# Внешний базовый URL (например https://your.domain.com) для download_url; пусто — inline fallback до лимита.
ARTIFACTS_PUBLIC_URL = os.getenv("ARTIFACTS_PUBLIC_URL", "").strip().rstrip("/")
ARTIFACTS_INLINE_MAX_BYTES = _env_int("ARTIFACTS_INLINE_MAX_BYTES", 2 * 1024 * 1024, 0)
TELEGRAM_MAX_DOC_BYTES = _env_int("TELEGRAM_MAX_DOC_BYTES", 50 * 1024 * 1024, 1024)
SAKURA_REPORT_FONT = os.getenv("SAKURA_REPORT_FONT", "").strip()
SAKURA_REPORT_FONT_BOLD = os.getenv("SAKURA_REPORT_FONT_BOLD", "").strip()
