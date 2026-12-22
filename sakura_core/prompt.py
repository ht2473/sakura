"""Сборка системного промпта (этап 6, коммит 1).

Перенесено из main.py без изменения логики:
- _build_system — полный промпт с контекстом
- _build_guest_system — промпт для гостей
- _get_reply_context — контекст reply в Telegram
"""

from __future__ import annotations

import hashlib
import logging
import re
import threading

from personality import get_system_prompt

log = logging.getLogger("sakura.prompt")


# ─────────────────────────────────────────────
#  Бюджет сборки промпта по типу пути
# ─────────────────────────────────────────────


def _path_budget(query: str) -> tuple[str, float]:
    """Бюджет сборки промпта по типу пути (этап 7.2, таблица в docs/v3/task.md).

    Команда и воспоминание, чей embed уже в кэше, — 50 мс. Воспоминание
    с первым embed платит один сетевой вызов — это признанная цена
    операции, а не провал: бюджет 600 мс.
    """
    if not (query or "").strip():
        return "команда", 0.050
    try:
        from modules.memory_honesty import is_recall_query
        if not is_recall_query(query):
            return "команда", 0.050
    except Exception:
        return "команда", 0.050
    try:
        from memory.db import embedding_cached
        if embedding_cached(query, "RETRIEVAL_QUERY"):
            return "воспоминание (embed из кэша)", 0.050
    except Exception:
        pass
    return "воспоминание (embed впервые)", 0.600


# ─────────────────────────────────────────────
#  Полный системный промпт
# ─────────────────────────────────────────────

# ── Релевантность блоков ─────────────────────────────────────────────
# Часть блоков полезна только в своём разговоре. Раньше они собирались
# на каждый вызов — даже когда Мастер говорил «Громче». Пустой query
# считается «данных нет» и не режет ничего: текстовый путь query не
# передаёт, и он должен остаться ровно таким, как был.

def _mentions(text: str, keys: tuple) -> bool:
    """Есть ли в запросе хоть одно из ключевых слов (подстрока, регистр не важен)."""
    t = (text or "").strip().lower()
    if not t:
        return False
    return any(k in t for k in keys)


_TRIVIAL_RAG_REPLIES = frozenset({
    "привет", "хай", "здарова", "ку", "доброе утро", "добрый день",
    "добрый вечер", "спокойной ночи", "пока", "до завтра", "ок", "окей",
    "ok", "да", "нет", "ага", "угу", "неа", "понял", "понятно", "ясно",
    "хорошо", "ладно", "круто", "класс", "супер", "спасибо", "спс",
    "благодарю", "пожалуйста", "извини", "прости", "бывает", "ничего",
    "нормально", "норм", "как дела", "что нового", "что", "че", "чего",
    "а", "ну", "мм", "хм", "лол", "кек", "хах", "ахах",
})


def should_run_semantic_rag(query: str) -> bool:
    """Локальный гейт для удалённого embedding-поиска по памяти.

    Тривиальные короткие реплики («ок», «да», «привет», «ага», «спасибо»,
    или < 12 символов без вопроса/маркеров воспоминаний) не платят за
    сетевой вызов эмбеддинга — им хватает быстрого _top_by_importance().
    """
    q = " ".join((query or "").strip().lower().split())
    if not q:
        return False
    q_clean = q.rstrip("!?.,…:;\"'«»").strip()
    if not q_clean or q_clean in _TRIVIAL_RAG_REPLIES:
        return False
    try:
        from modules.memory_honesty import is_recall_query
        if is_recall_query(q):
            return True
    except Exception:
        pass
    if len(q_clean) < 12 and "?" not in q:
        return False
    return True


_JP_KEYS = ("японск", "нихонго", "кандзи", "хирагана", "катакана", "jlpt")
_APP_KEYS = ("открой", "запусти", "включи", "закрой", "приложен", "программ",
             "калькулятор", "браузер", "ютуб", "youtube", "телеграм", "дискорд",
             "steam", "стим", "через приложение")
_CODE_KEYS = ("код", "скрипт", "файл", "баг", "ошибк", "исправь", "почини",
              "рефактор", "функци", "python", "питон", "терминал", "git",
              "mimo", "лог", "трейсбек", "traceback", "тест", "напиши")
_FORTUNE_KEYS = ("предсказ", "погада", "гада", "фортун", "удач", "судьб",
                 "гороскоп", "cookie", "ждёт", "ждет", "меня жд")
_GAME_KEYS = ("игр", "steam", "стим", "библиотек", "ачивк", "достижен",
              "прохожден", "патч", "сохранен")


def _window_category(window: str | None) -> str:
    """Категория активного окна вместо сырого заголовка (7.3).

    Заголовок окна меняется при каждом переключении вкладки — кэш
    промпта с сырым заголовком в ключе почти никогда не попадал.
    Категория (call/game/code/browser/media/other) стабильна.
    """
    try:
        from modules.window_watcher import _classify_window
        return _classify_window(window or "", False)
    except Exception:
        return "unknown"


_build_system_cache: dict = {}
_build_system_lock = threading.Lock()
_build_system_warm = False   # была ли хотя бы одна сборка в этом процессе
_BUILD_SYSTEM_TTL = 20.0   # секунд

# Кэш стабильного префикса (контракт + личность + инварианты + правила честности):
# не зависит от query и situation, поэтому попадает в кэш даже при query != "".
_prefix_cache: dict[tuple, str] = {}
_prefix_cache_hits = 0
_prefix_cache_misses = 0

# Строгий allowlist для режима 18+ (всё остальное вырезается ради изоляции и 16K TPM Gemma).
INTIMATE_ALLOW_BLOCKS = frozenset({"identity", "time"})


def prefix_cache_stats() -> dict[str, int]:
    with _build_system_lock:
        return {
            "entries": len(_prefix_cache),
            "hits": _prefix_cache_hits,
            "misses": _prefix_cache_misses,
        }


def reset_prefix_cache() -> None:
    global _prefix_cache_hits, _prefix_cache_misses
    with _build_system_lock:
        _prefix_cache.clear()
        _prefix_cache_hits = 0
        _prefix_cache_misses = 0


def _rules_signature() -> str:
    try:
        from modules.rules import load_rules
        data = load_rules()
        stable = (
            data.get("address"),
            tuple(data.get("style") or ()),
            tuple(data.get("permissions") or ()),
            tuple(data.get("behaviors") or ()),
        )
        return hashlib.md5(repr(stable).encode("utf-8")).hexdigest()[:12]
    except Exception:
        return "none"


def _get_stable_prefix(
    persona_mode: str,
    channel: str | None,
    *,
    include_time: bool = False,
) -> str:
    """Стабильный кэшируемый префикс (работает и при непустом query)."""
    global _prefix_cache_hits, _prefix_cache_misses
    from sakura_core import persona as _persona
    key = (persona_mode, _persona.version(), channel or "", include_time, _rules_signature())
    with _build_system_lock:
        hit = _prefix_cache.get(key)
        if hit is not None:
            _prefix_cache_hits += 1
            return hit
    built = get_system_prompt(
        mode=persona_mode,
        include_time=include_time,
        channel=channel,
    )
    with _build_system_lock:
        _prefix_cache_misses += 1
        if len(_prefix_cache) > 16:
            _prefix_cache.clear()
        _prefix_cache[key] = built
    return built

# Лёгкий голосовой профиль (perf/voice-2, VOICE_PROMPT_PROFILE=light):
# контекстные блоки, без которых короткий устный ответ обходится. Персона
# (identity), характер (self, style, narrative, version), память о Мастере,
# правила, устройства и трек — не трогаются.
VOICE_LIGHT_DROP = frozenset({
    "graph", "vps", "threads", "focus", "screen", "timeline",
    "achievements", "patterns", "interests", "habits", "summary", "tasks",
    "files_guide",
})
# Блоки «слоя души», которые отключаются при SOUL_LAYER=0.
# Память о Мастере, граф, задачи, резюме, контекст устройств/экрана, правила
# и возможности остаются активными.
SOUL_LAYER_DROP = frozenset({
    "self", "narrative", "identity_model", "return", "version",
    "habits", "jp", "fortune", "trigger", "style", "interests",
})
# Блоки лёгкого профиля, которые возвращаются, если запрос о них (регулярки
# по тексту запроса, без учёта регистра; «ё» читается как «е»).
_ON_DEMAND = (
    (("tasks",), r"сегодня|задач|дел(?:\s|$)|напомн|план|дедлайн|срок|расписан"),
    (("summary",), r"мы говорили|обсуждал|вчера|помнишь|в прошлый раз|на чем остановились"),
    (("timeline", "achievements"), r"достижен|за неделю|за месяц|что было|итог|вспомни"),
    (("threads",), r"продолжим|тема|вернемся"),
    (("screen",), r"экран|на мониторе|в окне"),
    (("files_guide",), r"файл|документ|таблиц|отчет|отчёт|pdf|пдф|word|ворд|excel|эксел|pptx|презентац|архив|zip|формат|конвертир|передел|сгенерир|скинь|отправь|перешли|рабоч\w*\s+стол|загрузк"),
)
VOICE_LIGHT_ON_DEMAND = tuple((labels, re.compile(rx, re.IGNORECASE)) for labels, rx in _ON_DEMAND)


def light_blocks_for(query: str) -> frozenset[str]:
    """Блоки лёгкого профиля, которые нужны этому запросу."""
    q = (query or "").replace("ё", "е").replace("Ё", "Е")
    out: set[str] = set()
    for labels, rx in VOICE_LIGHT_ON_DEMAND:
        if rx.search(q):
            out.update(labels)
    return frozenset(out)


def _persona_mode(channel: str | None) -> str:
    """intimate — только канал Мастера с активным режимом 18+, иначе master."""
    if not channel:
        return "master"
    try:
        from modules.intimacy_mode import CHANNELS, is_active
        if channel in CHANNELS and is_active(channel):
            return "intimate"
    except ImportError as e:
        log.debug(f"[prompt] persona mode: {type(e).__name__}: {e}")
    return "master"


def _with_action_note(system: str) -> str:
    """Гибридная фраза: добавить «что только что исполнено» (в кэш не попадает)."""
    from sakura_core import action_note
    block = action_note.prompt_block()
    return f"{system}\n\n{block}" if block else system


async def _build_system(
    include_calendar: bool = False,
    active_window: str | None = None,
    query: str = "",
    blocks_out: list[str] | None = None,
    profile: str = "full",
    channel: str | None = None,
    situation=None,
) -> str:
    """Строит системный промпт. Кэшируется для повторных вызовов без query.

    channel — канал хода Мастера (voice | tg_private). Только при нём и
    активном режиме 18+ в этом канале берётся образ intimate; без канала
    (фоновые вызовы, уведомления, проактив) — всегда обычный образ.

    Блоки — независимые чтения, собираются параллельно (gather поверх
    to_thread): время сборки растёт как max, а не как сумма, и новые
    блоки её не ухудшают. Состав и порядок блоков прежние.
    """
    import asyncio
    import time as _t

    from modules.state import prompt_track
    _current_track = None if situation else prompt_track()
    if situation:
        active_window = situation.window or None
    persona_mode = _persona_mode(channel)
    if not query and not situation:
        # Only the reusable path needs a cache key and a device-file lookup.
        from memory.db import memory_revision
        from modules.state_arbiter import get_current_emotion
        from sakura_core import persona as _persona
        signature = (
            persona_mode, _persona.version(), profile, include_calendar, _window_category(active_window),
            tuple(sorted(_get_online_devices())), (_current_track or {}).get("title"),
            (_current_track or {}).get("status"), get_current_emotion(),
            __import__('datetime').datetime.now().hour, memory_revision(),
        )
        cache_key = hashlib.md5(repr(signature).encode("utf-8")).hexdigest()
        with _build_system_lock:
            entry = _build_system_cache.get(cache_key)
            if entry and _t.monotonic() < entry[1]:
                return _with_action_note(entry[0])

    _bs_t0 = _t.monotonic()
    context_query = query or ""
    rag_query = context_query if should_run_semantic_rag(context_query) else ""
    if rag_query and situation and situation.anchor and situation.anchor.casefold() not in context_query.casefold():
        rag_query = f"{situation.anchor} {context_query}"
    # Классификация пути — на входе: embed, посчитанный этой сборкой,
    # попадает в кэш и исказил бы тип пути после сборки.
    _kind, _budget = _path_budget(context_query)

    async def _block(label, fn, *args):
        try:
            value = await asyncio.to_thread(fn, *args)
        except Exception as e:
            log.debug(f"[prompt] _build_system: {type(e).__name__}: {e}")
            value = None
        return label, value

    # Ядро личности: стабильный кэшируемый префикс (не зависит от query и situation).
    async def _identity():
        persona = await asyncio.to_thread(
            _get_stable_prefix, persona_mode, channel, include_time=False,
        )
        if persona_mode == "intimate":
            return "identity", (persona, "", "")
        self_blk, session_blk = await asyncio.gather(
            _block("self", _self_ctx) if soul_on else asyncio.sleep(0, result=("self", "")),
            _block("session", _session_ctx),
        )
        return "identity", (persona, self_blk[1], session_blk[1])

    def _full_ctx():
        from modules.context import get_full_context
        return get_full_context()

    def _self_ctx():
        from memory.db import get_self_context
        return get_self_context()

    def _session_ctx():
        from modules.steam_integration import get_session_context
        return get_session_context()

    def _caps():
        from modules.capabilities import get_capabilities_block
        return get_capabilities_block()

    def _rules():
        from modules.rules import get_rules_context
        return get_rules_context()

    def _ctx_block():
        from modules.context import build_context_block
        if situation:
            return build_context_block(active_window, live_snapshot=True)
        return build_context_block(active_window)

    def _devices():
        if situation:
            return situation.block()
        from modules.device_manager import get_device_context
        return get_device_context()

    def _memory():
        # rag_query передаётся только когда гейт разрешает семантический поиск;
        # для коротких/тривиальных реплик — быстрый топ по hits, без сети.
        from memory.db import get_memory_context as db_get_memory_context
        from modules.memory_honesty import enrich_memory_context
        raw_mem = db_get_memory_context(rag_query)
        return enrich_memory_context(raw_mem, rag_query) if raw_mem else ""

    def _graph():
        from modules.graph import get_graph_context
        return get_graph_context(context_query)
    def _vps():
        from modules.vps_monitor import get_vps_context
        return get_vps_context()

    def _threads():
        from modules.threads import get_threads_context
        return get_threads_context()

    def _focus():
        if situation:
            return ""  # already captured for this exact device and window
        from modules.context import get_focus_context
        return get_focus_context()

    def _screen():
        if situation:
            return situation.screen
        from modules.context import get_screen_context
        return get_screen_context()

    def _timeline():
        if situation and situation.events:
            return ""  # already included with the turn's evidence
        from modules.timeline import get_timeline_context
        return get_timeline_context(days=2, limit=5)

    def _achievements():
        from modules.timeline import get_achievements_context
        return get_achievements_context(limit=3)

    def _patterns():
        from modules.patterns import get_patterns_hint
        return get_patterns_hint()

    def _return_hint():
        from modules.rituals import get_return_context
        return (get_return_context() or {}).get("prompt_hint", "")

    def _identity_model():
        from memory.db import get_identity_model
        return get_identity_model()

    def _trigger():
        from modules.emotional_memory import get_trigger_hint
        return get_trigger_hint(context_query)

    def _narrative():
        from modules.sakura_narrative import get_narrative_hint
        return get_narrative_hint()

    def _steam():
        # Steam: текущая игра всегда, библиотека — только если разговор про игры
        from modules.steam_integration import format_current_game_context, format_library_context
        game_ctx = format_current_game_context()
        lib_ctx = None
        if not game_ctx and _mentions(query, _GAME_KEYS):
            lib_ctx = format_library_context()
        return game_ctx, lib_ctx

    def _style():
        from modules.speech_style import get_style_hint
        return get_style_hint()

    def _version_season():
        from modules.emotional_memory import get_version_hint, get_season_hint
        return get_version_hint(), get_season_hint()

    def _interests():
        from modules.relationship import get_interests_hint
        return get_interests_hint()

    def _habits():
        from modules.habits import get_context_for_prompt
        return get_context_for_prompt()

    def _jp():
        from modules.learn_japanese import get_context_for_prompt
        return get_context_for_prompt()

    def _apps():
        from modules.app_launcher import get_context_for_prompt
        return get_context_for_prompt()

    def _files_guide():
        return (
            "ФАЙЛЫ И КРОСС-ДЕВАЙСНАЯ ДОСТАВКА:\n"
            "- Когда пользователь просит создать документ, таблицу, отчёт, PDF, презентацию или архив — "
            "НЕ вываливай простыню текста в чат, а создавай реальный файл через инструмент generate_file.\n"
            "- По умолчанию отправляй в текущий канал (в Telegram, если запрос пришёл оттуда); если неоднозначно — уточни.\n"
            "- Если просят отправить «на комп / на ПК / на рабочий стол / на оба устройства» — передавай deliver_to "
            "в generate_file или используй send_file_to_device (для списка устройств — list_available_devices).\n"
            "- Если просят переслать уже созданный файл — найди его через list_generated_files (или file_ref='latest') "
            "и вызови send_file_to_device, НЕ перегенерируя файл с нуля.\n"
            "- Всегда честно сообщай фактический статус доставки из ответа инструмента "
            "(доставлено в Telegram / отправлено на ПК / поставлено в очередь, т.к. ПК оффлайн / ошибка).\n"
            "СМЕШАННЫЕ ЗАПРОСЫ (MULTI-INTENT) И САМОПОПРАВКИ:\n"
            "- Если в одном сообщении (особенно в длинном голосовом) смешаны несколько просьб и живое общение — "
            "разбери ВСЕ намерения, вызови ВСЕ нужные инструменты (независимые — параллельно в одном шаге) и дай "
            "один связный ответ: итоги по всем действиям + естественный ответ на разговорную часть.\n"
            "- Если пользователь поправляет сам себя по ходу речи («сделай Word… ой нет, лучше в PDF» / "
            "«не на ноут, а на ПК») — применяй ТОЛЬКО итоговый вариант, не делай отменённое действие."
        )

    def _coding():
        # Программирование отключено из личности и системного промпта Сакуры.
        return None

    def _fortune():
        from modules.fortune_cookie import get_context_for_prompt
        return get_context_for_prompt()

    def _calendar():
        from modules.calendar_module import get_calendar_context
        return get_calendar_context()

    def _summary():
        from memory.memory import load_session_summary
        return load_session_summary()

    def _tasks_ctx():
        from modules.tasks import get_tasks_context
        return get_tasks_context()

    # Лёгкий голосовой профиль и SOUL_LAYER: выброшенные блоки не собираются вовсе.
    import config as _cfg
    soul_on = bool(getattr(_cfg, "SOUL_LAYER", True))
    if persona_mode == "intimate":
        # Строгий allowlist для 18+: только образ intimate (+ appearance/kb/invariants)
        # и компактная строка времени; весь рабочий/системный контекст вырезается.
        def _im_time():
            from personality import get_time_context
            return f"Сейчас: {get_time_context()}"

        prefix = await asyncio.to_thread(
            _get_stable_prefix, "intimate", channel, include_time=False,
        )
        im_time = await asyncio.to_thread(_im_time)
        parts = [prefix, f"<time>\n{im_time}\n</time>"]
        if blocks_out is not None:
            blocks_out.extend(parts)
        result = "\n\n".join(parts)
        _dt = _t.monotonic() - _bs_t0
        log.info(
            f"[build_system] intimate allowlist за {_dt:.2f}с, "
            f"блоков={len(parts)} символов={len(result)}"
        )
        if not query and not situation:
            with _build_system_lock:
                _build_system_cache[cache_key] = (result, _t.monotonic() + _BUILD_SYSTEM_TTL)
        return _with_action_note(result)

    drop = frozenset() if soul_on else SOUL_LAYER_DROP
    if profile == "light":
        on_demand = light_blocks_for(query)
        drop = drop | (VOICE_LIGHT_DROP - on_demand)
        if on_demand:
            # В строке [turn] — какие блоки вернул запрос (вне хода — no-op).
            from sakura_core import turn_timing
            turn_timing.flag("blocks+=" + ",".join(sorted(on_demand)))

    def _b(label, fn, *args):
        return None if label in drop else _block(label, fn, *args)

    # Все задачи независимы — собираем одновременно, собираем в прежнем порядке.
    tasks = [
        _identity(),
        _b("caps", _caps),
        _b("files_guide", _files_guide),
        _b("rules", _rules),
        _b("ctx_block", _ctx_block),
        _b("devices", _devices),
        _b("memory", _memory),
        _b("graph", _graph),
        _b("vps", _vps),
        _b("threads", _threads),
        _b("focus", _focus),
        _b("screen", _screen),
        _b("timeline", _timeline),
        _b("achievements", _achievements),
        _b("patterns", _patterns),
        _b("return", _return_hint),
        _b("identity_model", _identity_model),
    ]
    if query:
        tasks.append(_b("trigger", _trigger))
    tasks += [
        _b("narrative", _narrative),
        _b("steam", _steam),
        _b("style", _style),
        _b("version", _version_season),
        _b("interests", _interests),
        _b("habits", _habits),
    ]
    if _mentions(context_query, _JP_KEYS):
        tasks.append(_b("jp", _jp))
    if _mentions(context_query, _APP_KEYS):
        tasks.append(_b("apps", _apps))
    # Блок coding отключён: программирование не входит в личность Сакуры.
    if _mentions(context_query, _FORTUNE_KEYS):
        tasks.append(_b("fortune", _fortune))
    if include_calendar:
        tasks.append(_b("calendar", _calendar))
    tasks += [
        _b("summary", _summary),
        _b("tasks", _tasks_ctx),
    ]

    tasks = [t for t in tasks if t is not None]
    d = dict(await asyncio.gather(*tasks))

    raw_blocks: list[tuple[str, str]] = []

    def _collect(label: str, text) -> None:
        if text:
            raw_blocks.append((label, text))

    persona, self_ctx, session_ctx = d["identity"]
    _collect("identity", persona)
    _collect("self", self_ctx)
    _collect("session", session_ctx)

    _collect("caps", d.get("caps"))
    _collect("files_guide", d.get("files_guide"))
    _collect("rules", d.get("rules"))
    _collect("ctx_block", d.get("ctx_block"))
    _collect("devices", d.get("devices"))

    # Текущий трек — чтобы Сакура всегда знала что играет (с обогащёнными данными YM API)
    if _current_track and _current_track.get("title"):
        t = _current_track
        _track_str = f"Сейчас играет: {t.get('artist','')} — {t.get('title','')} ({t.get('status','?')})"
        if t.get('duration', '?:??') != '?:??':
            _track_str += f" [{t.get('position','?')} / {t.get('duration','?')}]"
        if t.get('genre'):
            _track_str += f" Жанр: {t['genre']}"
        if t.get('album'):
            _track_str += f" Альбом: {t['album']}"
        if t.get('album_year'):
            _track_str += f" ({t['album_year']})"
        if t.get('cover_url'):
            _track_str += f" [обложка: {t['cover_url']}]"
        _collect("track", _track_str)

    _collect("memory", d.get("memory"))
    _collect("graph", d.get("graph"))
    _collect("vps", d.get("vps"))
    _collect("threads", d.get("threads"))
    _collect("focus", d.get("focus"))
    _collect("screen", d.get("screen"))
    _collect("timeline", d.get("timeline"))
    _collect("achievements", d.get("achievements"))
    _collect("patterns", d.get("patterns"))
    _collect("return", d.get("return"))
    _collect("identity_model", d.get("identity_model"))
    if query:
        _collect("trigger", d.get("trigger"))
    _collect("narrative", d.get("narrative"))
    game_ctx, lib_ctx = d.get("steam") or (None, None)
    if game_ctx:
        _collect("steam", game_ctx)
    elif lib_ctx:
        _collect("steam", lib_ctx)
    _collect("style", d.get("style"))
    version_season = d.get("version")
    if version_season is not None:
        _collect("version", version_season[0])
        _collect("season", version_season[1])

    _collect("interests", d.get("interests"))
    _collect("habits", d.get("habits"))
    _collect("jp", d.get("jp"))
    _collect("apps", d.get("apps"))
    _collect("fortune", d.get("fortune"))
    if include_calendar:
        _collect("calendar", d.get("calendar"))
    if d.get("summary"):
        _collect("summary", f"РЕЗЮМЕ ПРОШЛОГО РАЗГОВОРА:\n{d['summary']}")
    _collect("tasks", d.get("tasks"))

    _MEM_LABELS = frozenset({
        "memory", "graph", "threads", "timeline", "achievements",
        "patterns", "identity_model", "self", "narrative", "summary",
    })
    prefix_parts: list[str] = []
    state_parts: list[str] = []
    mem_parts: list[str] = []
    parts: list[str] = []
    labels: list[str] = []
    for lbl, txt in raw_blocks:
        parts.append(txt)
        labels.append(lbl)
        if lbl == "identity":
            prefix_parts.append(txt)
        elif lbl in _MEM_LABELS:
            mem_parts.append(txt)
        else:
            state_parts.append(txt)

    xml_sections = list(prefix_parts)
    if state_parts:
        xml_sections.append("<dynamic_state>\n" + "\n\n".join(state_parts) + "\n</dynamic_state>")
    if mem_parts:
        xml_sections.append("<memory>\n" + "\n\n".join(mem_parts) + "\n</memory>")
    result = "\n\n".join(xml_sections)
    if blocks_out is not None:
        blocks_out.extend(parts)

    _dt = _t.monotonic() - _bs_t0
    # Холодный старт процесса платит за импорты и прогревы модулей — это
    # не превышение бюджета пути, а разовая цена запуска демона.
    global _build_system_warm
    if _dt > _budget and _build_system_warm:
        log.warning(f"[build_system] {_kind}: {_dt * 1000:.0f}мс при бюджете {_budget * 1000:.0f}мс")
    log.info(f"[build_system] {_kind}{'' if _build_system_warm else ' [холодный старт]'} "
             f"за {_dt:.2f}с, блоков={len(parts)} символов={len(result)}"
             + (f" профиль={profile}" if profile != "full" else ""))
    if query or profile != "full":
        # Вклад блоков: метка=символов (без содержимого), крупные первыми.
        sizes: dict[str, int] = {}
        for lbl, txt in zip(labels, parts):
            sizes[lbl] = sizes.get(lbl, 0) + len(txt or "")
        log.info("[build_system] блоки: " + " ".join(
            f"{k}={v}" for k, v in sorted(sizes.items(), key=lambda kv: -kv[1])))
    _build_system_warm = True

    if not query and not situation:
        with _build_system_lock:
            _build_system_cache[cache_key] = (result, _t.monotonic() + _BUILD_SYSTEM_TTL)
            # Очищаем старые ключи
            if len(_build_system_cache) > 10:
                expired = [k for k, (_, exp) in _build_system_cache.items() if exp < _t.monotonic()]
                for k in expired:
                    del _build_system_cache[k]
            if len(_build_system_cache) > 32:
                # выкидываем самые ранние по времени истечения
                for k, _ in sorted(_build_system_cache.items(), key=lambda kv: kv[1][1])[:len(_build_system_cache) - 32]:
                    del _build_system_cache[k]

    return _with_action_note(result)


# ─────────────────────────────────────────────
#  Гостевой промпт
# ─────────────────────────────────────────────


def _build_guest_system(role: str, user_name: str, user_id: int = 0) -> str:
    """Системный промпт для негостевых пользователей — без личной памяти Мастера."""
    system = get_system_prompt(for_master=False)
    from modules.user_prompts import get_role_system_addendum
    addendum = get_role_system_addendum(role, user_name, user_id)
    parts = [system]
    if addendum:
        parts.append(addendum)
    try:
        from modules.guest_config import build_behavior_prompt
        behavior = build_behavior_prompt(role, user_name, user_id)
        if behavior:
            parts.append(behavior)
    except Exception:
        pass
    if role != "blocked" and user_id:
        from modules.guest_relations import get_relation_prompt
        rel_prompt = get_relation_prompt(user_id, user_name)
        if rel_prompt:
            parts.append(rel_prompt)
    return "\n\n".join(parts)


# ─────────────────────────────────────────────
#  Контекст reply
# ─────────────────────────────────────────────


def _get_reply_context(message) -> str:
    if not message.reply_to_message:
        return ""
    replied      = message.reply_to_message
    replied_text = (replied.text or replied.caption or "").strip()
    if not replied_text:
        return ""
    if len(replied_text) > 300:
        replied_text = replied_text[:300] + "..."
    return f"\n\n[Мастер отвечает на твоё сообщение: «{replied_text}»]"


# ─────────────────────────────────────────────
#  Хелпер: онлайн-устройства (для кэш-ключа)
# ─────────────────────────────────────────────


def _get_online_devices() -> set:
    """Обёртка: устройства онлайн. Дублирует modules.device_manager.get_online_devices."""
    try:
        from modules.device_manager import get_online_devices
        return get_online_devices()
    except Exception:
        return set()
