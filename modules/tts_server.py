"""
modules/tts_server.py — TTS с быстрым первым звуком.

Схема:
  текст → [ТОН:]/очистка → разбивка на речевые чанки
  короткий текст  → одна Live-сессия
  длинный         → гибрид: первое предложение — отдельная быстрая сессия,
                    остальное — вторая сессия ПАРАЛЛЕЛЬНО (asyncio),
                    пакеты на устройство строго по порядку (FIFO-буфер)

Итог: первый звук < 3с, между предложениями нет слышимой паузы.
"""

import asyncio
from sakura_core import spending
import base64
import contextlib
import json
import logging
import os
import re
import time
from typing import AsyncIterator

from google import genai
from google.genai import types

from config import get_active_key, mark_key_used, VOICE_MODEL_CHAIN, TTS_TONE_FROM_LLM
from sakura_core.llm import generate as _llm_generate, stream_tokens as _llm_stream
from sakura_core import voice_turns

log = logging.getLogger(__name__)

# ── Модель, стиль и тон озвучки ──────────────────────────────────────
# По умолчанию — gemini-4-live; при ошибке коннекта каскадный откат на
# gemini-3.8-live → gemini-2.5-flash-native-audio-latest.
TTS_MODEL          = os.getenv("TTS_MODEL", "gemini-4-live").strip()
TTS_FALLBACK_MODELS = tuple(dict.fromkeys(
    m.strip()
    for m in os.getenv(
        "TTS_FALLBACK_MODELS",
        "gemini-3.8-live,gemini-2.5-flash-native-audio-latest",
    ).split(",")
    if m.strip()
))
TTS_FALLBACK_MODEL = os.getenv(
    "TTS_FALLBACK_MODEL",
    TTS_FALLBACK_MODELS[0] if TTS_FALLBACK_MODELS else "gemini-3.8-live",
).strip()
TTS_FALLBACK_HOLD_S = 600.0   # сколько держать откат, прежде чем снова пробовать
# Голос задаётся через .env (TTS_VOICE) — смена без правки кода.
# Список из 30 предустановленных голосов см. в .env.example;
# прослушать кандидатов: python3 tools/voice_test.py
TTS_VOICE       = os.getenv("TTS_VOICE", "Aoede")
# Стиль подачи текста:
#   S2 — инструкция в system_instruction, в реплике только сам текст;
#   S1 — инструкция префиксом в тексте реплики.
# Прежний префикс «Озвучь … ровным голосом» убран: «ровным голосом» и
# озвучка каждого предложения отдельно давали плоскую интонацию.
# На 2.5 native audio S2 ломается (в A/B отвечала вместо чтения в 14 из
# 15 фраз) — для моделей 2.5 всегда S1.
TTS_STYLE = os.getenv("TTS_STYLE", "S2").strip().upper()
# Тон — строка в инструкции (нейтрально | тепло | сухо-иронично | серьёзно |
# тихо | бодро). [ТОН: …] от LLM переопределяет его на предложение, только
# если TTS_TONE_FROM_LLM=1.
TTS_TONE = os.getenv("TTS_TONE", "нейтрально").strip().lower()
# Низкая температура для Live API: снижает перефразирование и «отсебятину» при дословной озвучке.
TTS_TEMPERATURE = float(os.getenv("TTS_TEMPERATURE", "0.15"))
TTS_SAMPLE_RATE = 24000
SESSION_TIMEOUT = 25

# Семафор — не более 2 параллельных TTS сессий
_sem = asyncio.Semaphore(2)


# ── Очистка текста перед TTS ─────────────────────────────────────────

# Идентификационные утечки модели («я Gemini») — вырезаем где угодно:
# осмысленного текста с такими фразами не бывает.
_LEAK_ANYWHERE = [
    "Live API", "live api", "LiveApi",
    "I'm Gemini", "I am Gemini", "я Gemini", "я Гемини",
]

# Фразы-отказы/извинения/дисклеймеры — вырезаем ТОЛЬКО если реплика
# НАЧИНАЕТСЯ с них, и целиком до конца предложения. Середину текста не
# трогаем: «поищу в Google», «я не могу открыть дверь» — это нормальный
# ответ Сакуры, а не утечка.
_LEAK_STARTERS = [
    "as an ai", "как ai", "как искусственный интеллект",
    "i'm a language model", "я языковая модель",
    "i can't", "i cannot", "я не могу", "i'm not able", "я не способна",
    "i apologize", "приношу извинения", "извините", "простите",
    "как синтезатор речи", "as a text-to-speech",
]


def _strip_leading_leak(text: str) -> str:
    """Если реплика начинается с фразы-утечки — убирает её до конца
    предложения (включая саму фразу). Повторяет, пока начало — утечка."""
    while text:
        stripped = text.lstrip()
        lead = len(text) - len(stripped)
        low = stripped.lower()
        hit_len = 0
        for phrase in sorted(_LEAK_STARTERS, key=len, reverse=True):
            if low.startswith(phrase):
                after = stripped[len(phrase):len(phrase) + 1]
                # граница слова: после фразы не буква/цифра
                if not after or not after.isalnum():
                    hit_len = len(phrase)
                    break
        if not hit_len:
            break
        rest = stripped[hit_len:]
        m = re.search(r'[.!?…\n]', rest)
        text = (rest[m.end():] if m else "").lstrip()
    return text


_REMARK = re.compile(r"[а-яё][а-яё\s,.\-–—…!?]*", re.IGNORECASE)


def _drop_remark(m: re.Match) -> str:
    """Ремарка — короткая (до 6 слов) русская фраза со строчной буквы без латиницы
    и цифр: убрать целиком. Остальное (названия, годы, пояснения) — оставить."""
    inner = (m.group(1) or "").strip()
    if not inner:
        return " "
    if inner[0].islower() and _REMARK.fullmatch(inner) and len(inner.split()) <= 6:
        return " "
    return f" {inner} "


def _clean_tts_text(text: str) -> str:
    """Удаляет мусор из текста перед отправкой в TTS."""
    if not text:
        return text
    original = text
    # Сценические ремарки («*улыбается*», «(вздыхает)») — вырезаются; выделение
    # и пояснения («**Valheim**», «*Palworld*», «(2021)») — остаются без разметки.
    # Раньше вырезалось всё в звёздочках и скобках: названия игр пропадали из
    # голоса и из чата («закреплены: , , , и .»).
    text = re.sub(r'\*\*([^*]+)\*\*', r'\1', text)
    text = re.sub(r'\*([^*]*)\*', _drop_remark, text)
    text = re.sub(r'\(([^)]*)\)', _drop_remark, text)
    # Идентификационные утечки — везде
    for junk in _LEAK_ANYWHERE:
        text = text.replace(junk, "")
    # Отказы/извинения — только если стоят в начале реплики
    text = _strip_leading_leak(text)
    # Нормализация дат (08.12 → 8 декабря) и сокращений (ауд., м/с, °C) для живой озвучки
    from sakura_core.speech_format import humanize_dates_and_abbrevs
    text = humanize_dates_and_abbrevs(text)
    # Убираем двойные пробелы
    text = re.sub(r'\s+', ' ', text).strip()
    # Если после очистки текст пуст — берём первый непустой фрагмент исходного
    if not text:
        for frag in original.split('\n'):
            frag = frag.strip()
            if frag:
                return frag
    return text


def _prepare_tts_speech(text: str) -> str:
    """Препроцессор текста строго перед синтезом речи в TTS:
    переводит «8 декабря» → «восьмого декабря», не меняя текст для чата."""
    if not text:
        return text
    from sakura_core.speech_format import prepare_for_tts
    return prepare_for_tts(text)


# Тег [ТОН: …] может стоять в начале, в середине и в любом регистре
_TONE_RE = re.compile(r'\[\s*ТОН\s*:\s*([^\]]*)\]\s*', re.IGNORECASE)


def strip_tone(text: str) -> tuple[str, str]:
    """Вырезает ВСЕ теги [ТОН: ...] из любого места текста.
    Возвращает (эмоция_из_первого_тега, чистый_текст).
    Если тегов нет — эмоция '', текст без изменений (только strip)."""
    if not text:
        return "", text
    emotion = ""

    def _take(m):
        nonlocal emotion
        if not emotion and m.group(1).strip():
            emotion = m.group(1).strip()
        return " "

    clean = _TONE_RE.sub(_take, text.strip())
    clean = re.sub(r' {2,}', ' ', clean).strip()
    return emotion, clean


def _extract_tone_tag(text: str) -> tuple[str, str]:
    """Совместимое имя (используется тестами): извлекает [ТОН:] и возвращает
    (тон, чистый_текст). Если ремарки нет — тон='', текст без изменений."""
    return strip_tone(text)


def _live_timeout(text: str) -> int:
    """Таймаут зависит от длины текста: базовый 25с + ~1с/50символов, макс 60с."""
    return min(60, 25 + len(text) // 50)


def _dedicated_tts_key() -> str:
    return os.getenv("TTS_API_KEY", "").strip()


def _tts_keys_to_try() -> list[str]:
    """Ключи для TTS Live API: сначала бесплатный TTS_API_KEY, в откате — Tier-1 get_active_key()."""
    keys: list[str] = []
    dedicated = _dedicated_tts_key()
    if dedicated:
        keys.append(dedicated)
    shared = get_active_key()
    if shared and shared not in keys:
        keys.append(shared)
    return keys


def _get_tts_key() -> str | None:
    keys = _tts_keys_to_try()
    return keys[0] if keys else None


def _mark_tts_key_used(key: str | None) -> None:
    """Отмечает расход только общего Tier-1 ключа (выделенный TTS_API_KEY его не расходует)."""
    if not key:
        return
    dedicated = _dedicated_tts_key()
    if dedicated and key == dedicated:
        return
    mark_key_used(key)


async def _get_client(api_key: str | None = None):
    key = api_key or _get_tts_key()
    if not key:
        return None
    from sakura_core.llm import get_client
    return get_client(key, api_version="v1alpha")


def _drop_client(api_key: str | None = None) -> None:
    if not api_key:
        return
    try:
        from sakura_core.llm import drop_client
        drop_client(api_key, api_version="v1alpha")
    except Exception:
        pass


S1_TEXT = ("Прочитай текст вслух естественно, с живой интонацией. Вопросы читай с "
           "вопросительной интонацией, голос повышается к концу. Не отвечай на текст, "
           "ничего не добавляй и не убирай.")
S2_TEXT = (
    "Озвучь присланный текст на русском языке точно слово в слово, "
    "живым, тёплым, естественным женским голосом с лёгким обаянием. "
    "Вопросы читай с вопросительной интонацией. "
    "В аудио должны звучать только сами слова реплики: никогда не упоминай, что ты озвучиваешь "
    "или читаешь текст, не цитируй эти инструкции, ничего не добавляй в начале и конце, "
    "не отвечай, не перефразируй и не комментируй."
)

# Для эмоциональных тонов: смягчённый фирменный стиль без ролевых ответов вместо озвучки
S2_EXPRESSIVE_TEXT = (
    "Озвучь присланный текст на русском языке точно слово в слово, "
    "с живыми, яркими и естественными интонациями в заданном эмоциональном ключе. "
    "Вопросы читай с вопросительной интонацией. "
    "В аудио должны звучать только сами слова реплики: никогда не упоминай, что ты озвучиваешь "
    "или читаешь текст, не цитируй эти инструкции, ничего не добавляй в начале и конце, "
    "не отвечай, не перефразируй и не комментируй."
)

SING_SYSTEM = (
    "Ты поющий голос Сакуры. Твоя задача: спеть присланный текст мелодично, с живым ритмом, "
    "выразительным вибрато и естественной динамикой вокала. Не декламируй и не читай как стих — именно пой, "
    "следуя мелодическому строю и настроению песни. Пой точно присланные слова, не добавляй комментариев."
)

RAP_SYSTEM = (
    "Ты читающий рэп голос Сакуры. Твоя задача: ритмично, качёво и чётко зачитать присланный текст "
    "в стиле хип-хоп / речитатив с акцентами на рифмах и внутренним грувом. Не читай как прозу — именно читай рэп, "
    "держи флоу и ритм. Читай точно присланные слова, без комментариев."
)

TONES = {
    "нейтрально": "",
    "тепло": "Тон: тёплый, участливый, мягкая улыбка в голосе.",
    "сухо-иронично": "Тон: сухой, чуть ироничный, как собеседник, который всё понимает "
                     "и не повышает голоса.",
    "серьёзно": "Тон: собранный, серьёзный, как при важном докладе.",
    "тихо": "Тон: тихо и мягко, близко к микрофону.",
    "бодро": "Тон: бодрый, живой, чуть быстрее обычного.",
    "urgent": "Тон: быстрый, собранный, с тревогой и решительным напором, реакция на опасность или критическую ситуацию.",
    "whisper": "Тон: интимный или заговорщический шёпот близко к микрофону, приглушённое дыхание.",
    "amused": "Тон: с живой лукавой усмешкой, лёгким смешком в голосе, весёлая ирония и задор.",
    "hype": "Тон: искренний восторг, мощный драйв, яркая заразительная энергия и радость триумфа.",
}
# [ТОН: …] от LLM — свободный текст; к тонам выше приводим по корню слова.
_TONE_HINTS = (
    ("срочн", "urgent"), ("трево", "urgent"), ("опасн", "urgent"), ("паник", "urgent"),
    ("критич", "urgent"), ("urgent", "urgent"),
    ("whisper", "whisper"), ("заговорщ", "whisper"), ("интимн", "whisper"),
    ("усмеш", "amused"), ("amused", "amused"), ("ехидн", "amused"), ("лукав", "amused"),
    ("хайп", "hype"), ("hype", "hype"), ("драйв", "hype"), ("эйфор", "hype"), ("триумф", "hype"), ("восторг", "hype"),
    ("тепл", "тепло"), ("нежн", "тепло"), ("мягк", "тепло"),
    ("ирон", "сухо-иронично"), ("насмеш", "сухо-иронично"), ("сух", "сухо-иронично"),
    ("серьёз", "серьёзно"), ("серьез", "серьёзно"), ("строг", "серьёзно"),
    ("тих", "тихо"), ("шёпот", "тихо"), ("шепот", "тихо"),
    ("бодр", "бодро"), ("весел", "бодро"), ("радост", "бодро"), ("игрив", "бодро")
)

# Тег [РЕЖИМ: пение|рэп|вокал] или [MODE: sing|rap|speech]
_PERF_MODE_RE = re.compile(
    r'\[\s*(?:РЕЖИМ|MODE)\s*:\s*(пение|рэп|вокал|sing|rap|song|speech|речь)\s*\]',
    re.IGNORECASE
)


def strip_performance_mode(text: str) -> tuple[str, str]:
    """Извлекает [РЕЖИМ: пение|рэп] из любого места текста.
    Возвращает (performance_mode, чистый_текст). Режим: 'sing' | 'rap' | 'speech'.
    """
    if not text:
        return "speech", text
    mode = "speech"

    def _take(m):
        nonlocal mode
        raw = (m.group(1) or "").strip().lower()
        if raw in ("пение", "вокал", "sing", "song"):
            mode = "sing"
        elif raw in ("рэп", "rap"):
            mode = "rap"
        else:
            mode = "speech"
        return " "

    clean = _PERF_MODE_RE.sub(_take, text.strip())
    clean = re.sub(r' {2,}', ' ', clean).strip()
    return mode, clean


def _is_legacy(model: str | None = None) -> bool:
    """2.5 native audio: свой конфиг (thinking/affective) и только S1."""
    return (model or TTS_MODEL).startswith("gemini-2.5")


def _style(model: str | None = None) -> str:
    return "S1" if _is_legacy(model) or TTS_STYLE != "S2" else "S2"


def _tone(tone: str | None = None) -> str:
    t = (tone or TTS_TONE or "нейтрально").strip().lower()
    return t if t in TONES else "нейтрально"


def tone_from_tag(tag: str) -> str | None:
    """[ТОН: …] → один из TONES; None — не распознан (берётся TTS_TONE)."""
    low = (tag or "").lower()
    for root, tone in _TONE_HINTS:
        if root in low:
            return tone
    return None


def _stage_tone(text: str) -> tuple[str | None, str]:
    """Тон стадии и текст без [ТОН: …] (теги вслух не читаются никогда).

    Тон из тега — только при TTS_TONE_FROM_LLM=1; иначе None (TTS_TONE)."""
    tag, clean = strip_tone(text)
    if not tag or not TTS_TONE_FROM_LLM:
        return None, clean
    return tone_from_tag(tag), clean


def _system_instruction(model: str | None = None, tone: str | None = None,
                        performance_mode: str = "speech") -> str:
    """Инструкция сессии для S2 (пусто для S1): S2/вокал + строка тона."""
    if _style(model) != "S2":
        return ""
    mode = (performance_mode or "speech").lower().strip()
    if mode == "sing":
        line = TONES.get(_tone(tone), "")
        return f"{SING_SYSTEM} {line}".strip()
    elif mode == "rap":
        line = TONES.get(_tone(tone), "")
        return f"{RAP_SYSTEM} {line}".strip()

    t = _tone(tone)
    base = S2_EXPRESSIVE_TEXT if t in ("urgent", "hype", "amused", "whisper") else S2_TEXT
    line = TONES.get(t, "")
    return f"{base} {line}".strip()


def _tts_prefix(emotion: str = "спокойная", model: str | None = None,
                tone: str | None = None, performance_mode: str = "speech") -> str:
    """Префикс реплики: для S1 — инструкция (+ тон), для S2 — пусто.

    emotion не используется (совместимость сигнатуры)."""
    if _style(model) != "S1":
        return ""
    mode = (performance_mode or "speech").lower().strip()
    if mode == "sing":
        return f"{SING_SYSTEM}\nТекст песни:\n"
    elif mode == "rap":
        return f"{RAP_SYSTEM}\nТекст трека:\n"
    line = TONES[_tone(tone)]
    return f"{S1_TEXT} {line}".strip() + "\nТекст:\n"


# Стиль и инструкция основной модели — часть ключа кэша фраз (tts_cache).
TTS_SYSTEM_INSTRUCTION = _system_instruction()


def _user_text(text: str, model: str | None = None, tone: str | None = None,
               performance_mode: str = "speech") -> str:
    from modules.speech_prep import prepare
    return _tts_prefix(model=model, tone=tone, performance_mode=performance_mode) + prepare(text)


def _speech_config(voice: str | None = None):
    return types.SpeechConfig(
        voice_config=types.VoiceConfig(
            prebuilt_voice_config=types.PrebuiltVoiceConfig(
                voice_name=voice or TTS_VOICE
            )
        )
    )


def _live_config(model: str | None = None, voice: str | None = None,
                 tone: str | None = None, performance_mode: str = "speech"):
    """Конфиг Live-сессии по модели и режиму исполнения."""
    model = model or TTS_MODEL
    base = dict(response_modalities=["AUDIO"], speech_config=_speech_config(voice))
    si = _system_instruction(model, tone, performance_mode=performance_mode)
    if si:
        base["system_instruction"] = types.Content(parts=[types.Part(text=si)])
    if not _is_legacy(model):
        try:
            return types.LiveConnectConfig(temperature=TTS_TEMPERATURE, **base)
        except TypeError:
            return types.LiveConnectConfig(**base)
    base["thinking_config"] = types.ThinkingConfig(thinking_budget=0)
    try:
        return types.LiveConnectConfig(enable_affective_dialog=True, **base)
    except TypeError:
        log.debug("[TTS] SDK не поддерживает enable_affective_dialog")
        return types.LiveConnectConfig(**base)


# Откат модели: время (monotonic), до которого основная считается упавшей.
_primary_down_until = 0.0


def _active_model() -> str:
    if TTS_MODEL != TTS_FALLBACK_MODEL and time.monotonic() < _primary_down_until:
        return TTS_FALLBACK_MODEL
    return TTS_MODEL


def _fallback_chain(primary: str) -> tuple[str, ...]:
    """Модели отката после отказа primary (учитывает TTS_FALLBACK_MODEL и TTS_FALLBACK_MODELS)."""
    candidates = [TTS_FALLBACK_MODEL, *TTS_FALLBACK_MODELS]
    out: list[str] = []
    for m in candidates:
        if m and m != primary and m not in out:
            out.append(m)
    return tuple(out)


def _models_for_synth() -> tuple[str, ...]:
    """Цепочка моделей синтеза с приоритетом активной и гарантированным откатом."""
    primary = _active_model()
    return (primary, *_fallback_chain(primary))


def _mark_primary_down(model: str | None) -> None:
    """Временно переключить primary на резервную модель после сбоя или 0 пакетов."""
    global _primary_down_until
    if model and model == TTS_MODEL and TTS_MODEL != TTS_FALLBACK_MODEL:
        _primary_down_until = time.monotonic() + TTS_FALLBACK_HOLD_S


@contextlib.asynccontextmanager
async def _open_session(client, voice: str | None = None, tone: str | None = None,
                        performance_mode: str = "speech",
                        connect_timeout: float | None = None,
                        model_override: str | None = None):
    """Открыть Live-сессию активной модели → (session, model).

    Основная модель не поднялась (ошибка handshake/setup/таймаут) — WARNING и
    каскадный откат на TTS_FALLBACK_MODEL / TTS_FALLBACK_MODELS на TTS_FALLBACK_HOLD_S;
    при model_override открывает строго указанную модель."""
    global _primary_down_until
    if model_override:
        models_to_try: tuple[str, ...] = (model_override,)
    else:
        primary = _active_model()
        models_to_try = (primary, *_fallback_chain(primary))
    last_exc = None
    session = None
    chosen_model = models_to_try[0]
    stack = contextlib.AsyncExitStack()

    for idx, model in enumerate(models_to_try):
        try:
            stack = contextlib.AsyncExitStack()
            cm = client.aio.live.connect(
                model=model,
                config=_live_config(model, voice, tone, performance_mode=performance_mode),
            )
            enter = stack.enter_async_context(cm)
            session = await (asyncio.wait_for(enter, connect_timeout) if connect_timeout else enter)
            chosen_model = model
            break
        except Exception as e:
            await stack.aclose()
            last_exc = e
            has_next = idx + 1 < len(models_to_try)
            if not has_next:
                raise
            _primary_down_until = time.monotonic() + TTS_FALLBACK_HOLD_S
            log.warning(
                f"[TTS] модель {model} не поднялась ({type(e).__name__}: {e}) — "
                f"откат на {models_to_try[idx + 1]} на {TTS_FALLBACK_HOLD_S:.0f}с"
            )
    if session is None:
        raise last_exc  # type: ignore[misc]
    async with stack:
        yield session, chosen_model

# ── Предконнект Live-сессии (п.3 perf/voice-latency) ──────────────────
# Между получением голосовой команды и первым токеном LLM есть окно
# (классификатор роутера + первый токен) — за него успевает пройти
# TCP/TLS/WS-handshake и setup Live API (1-3с). Поэтому сессию открываем
# ЗАРАНЕЕ и держим «в предбаннике»: первая стадия синтеза забирает её
# готовой и платит только за саму генерацию звука.
# Отдельного таймаута простоя у Live API в документации нет: соединение
# живёт «around 10 minutes», перед обрывом сервер шлёт GoAway
# (https://ai.google.dev/gemini-api/docs/live-session; в SDK —
# types.LiveServerGoAway.time_left, клиентского idle-таймера нет). На
# форуме разработчиков простаивающее соединение рвётся через ~2-3 мин.
# Всё это ≫ PRECONNECT_TTL, так что держим 10 с — дольше это уже не наш
# запрос.

PRECONNECT_TTL     = 10.0  # сколько держать готовую сессию в предбаннике
PRECONNECT_GRACE   = 0.15  # фора «успел ли» перед своей сессией
PRECONNECT_TIMEOUT = 8.0   # таймаут самого handshake

_preconnect_task    = None   # задача-держатель коннекта
_preconnect_ready   = None   # Future: _Preconnected | None
_preconnect_release = None   # Event: потребитель закончил работу
_preconnect_lock    = asyncio.Lock()

# ── Warm Standby: 1 прогретая Live-сессия в фоне (автообновление 180-240с) ──
WARM_STANDBY_TTL_S = float(os.getenv("TTS_WARM_STANDBY_TTL_S", "210.0"))
_standby_task: asyncio.Task | None = None
_standby_ready = None
_standby_stop = False


class _Preconnected:
    """Забранная из предбанника сессия: её жизнью владеет потребитель."""

    __slots__ = ("claimed", "key", "model", "release", "session", "task")

    def __init__(self, session, key, release, task, model=None, claimed=None):
        self.session = session
        self.key     = key
        self.release = release
        self.task    = task
        self.model   = model or TTS_MODEL
        self.claimed = claimed or asyncio.Event()


def _clear_if_current(ready) -> None:
    """Снять имена предбанника, если они всё ещё указывают на этот коннект."""
    global _preconnect_task, _preconnect_ready, _preconnect_release
    if _preconnect_ready is ready:
        _preconnect_task = _preconnect_ready = _preconnect_release = None


def preconnect_status() -> str:
    """Состояние предбанника (логи/тесты): off|connecting|ready|failed|done."""
    if _preconnect_task is None:
        return "off"
    if _preconnect_ready is not None and _preconnect_ready.done():
        if _preconnect_ready.cancelled() or _preconnect_ready.result() is None:
            return "failed"
        return "ready"
    return "done" if _preconnect_task.done() else "connecting"


async def preconnect(ttl: float = PRECONNECT_TTL) -> bool:
    """Открыть Live-сессию заранее — до первого токена LLM.

    Идемпотентно: если сессия уже греется или готова (в предбаннике или
    в Warm Standby), новую не открывает.
    True — готовая/прогреваемая сессия уже доступна.
    """
    global _preconnect_task, _preconnect_ready, _preconnect_release
    if voice_turns.is_silent():
        return False        # speak:false — Live-сессия не нужна
    if not _get_tts_key() or not await spending.room("tts", 4500):
        return False
    if _standby_ready is not None and not _standby_ready.claimed.is_set():
        return True
    async with _preconnect_lock:
        if _standby_ready is not None and not _standby_ready.claimed.is_set():
            return True
        if _preconnect_task is not None and not _preconnect_task.done():
            return True
        _preconnect_ready   = asyncio.get_running_loop().create_future()
        _preconnect_release = asyncio.Event()
        _preconnect_task = asyncio.create_task(
            _preconnect_holder(_preconnect_ready, _preconnect_release, ttl),
            name="tts-preconnect",
        )
        log.info("[TTS] предконнект: старт")
        return True


def warm_standby_status() -> str:
    """Состояние фонового Warm Standby: off|connecting|ready."""
    if _standby_task is None or _standby_task.done():
        return "off"
    if _standby_ready is not None and not _standby_ready.claimed.is_set():
        return "ready"
    return "connecting"


def _claim_warm_standby():
    """Забрать прогретую сессию из Warm Standby, если она готова."""
    global _standby_ready
    p = _standby_ready
    if p is None or p.claimed.is_set():
        return None
    _standby_ready = None
    p.claimed.set()
    log.info(f"[TTS] warm standby: отдана прогретая сессия ({p.model})")
    return p


async def _warm_standby_loop(ttl: float = WARM_STANDBY_TTL_S) -> None:
    """Держит 1 прогретую Live-сессию в фоне, обновляя её каждые 180-240с.

    Не занимает слот _sem во время простоя, чтобы не блокировать параллельные
    стадии синтеза; закрывается через stop_warm_standby() при отключении.
    """
    global _standby_ready
    while not _standby_stop:
        if voice_turns.is_silent() or not await spending.room("tts", 4500):
            await asyncio.sleep(5.0)
            continue
        keys = _tts_keys_to_try()
        if not keys:
            await asyncio.sleep(5.0)
            continue
        opened = False
        for idx, key in enumerate(keys):
            if _standby_stop:
                break
            try:
                client = await (_get_client() if idx == 0 else _get_client(key))
                if client is None:
                    continue
                s0 = time.monotonic()
                async with _open_session(client, connect_timeout=PRECONNECT_TIMEOUT) as (session, model):
                    claimed = asyncio.Event()
                    release = asyncio.Event()
                    p = _Preconnected(session, key, release, asyncio.current_task(), model, claimed=claimed)
                    _standby_ready = p
                    opened = True
                    log.info(f"[TTS] warm standby: сессия готова за {time.monotonic()-s0:.1f}с ({model}, TTL={ttl:.0f}с)")
                    claim_task = asyncio.create_task(claimed.wait())
                    rel_task = asyncio.create_task(release.wait())
                    try:
                        await asyncio.wait(
                            {claim_task, rel_task},
                            timeout=ttl,
                            return_when=asyncio.FIRST_COMPLETED,
                        )
                    finally:
                        for t in (claim_task, rel_task):
                            if not t.done():
                                t.cancel()
                    if _standby_ready is p and not claimed.is_set():
                        _standby_ready = None
                    if claimed.is_set() and not release.is_set():
                        try:
                            await asyncio.wait_for(release.wait(), timeout=max(65.0, float(SESSION_TIMEOUT) + 40.0))
                        except asyncio.TimeoutError:
                            log.warning("[TTS] warm standby: таймаут ожидания release — закрываю")
                    elif not claimed.is_set():
                        log.info(f"[TTS] warm standby: плановое обновление через {ttl:.0f}с ({model})")
                break
            except asyncio.CancelledError:
                _standby_ready = None
                raise
            except Exception as err:
                _standby_ready = None
                _drop_client(key)
                log.debug(f"[TTS] warm standby ошибка на ключе {idx}: {type(err).__name__}: {err}")
        if not opened and not _standby_stop:
            await asyncio.sleep(10.0)


def start_warm_standby(ttl: float | None = None) -> bool:
    """Запустить фоновый прогрев 1 Live-сессии (если есть активный event loop)."""
    global _standby_task, _standby_stop
    if _standby_task is not None and not _standby_task.done():
        return True
    try:
        loop = asyncio.get_running_loop()
    except RuntimeError:
        return False
    _standby_stop = False
    eff_ttl = WARM_STANDBY_TTL_S if ttl is None else float(ttl)
    _standby_task = loop.create_task(_warm_standby_loop(ttl=eff_ttl), name="tts-warm-standby")
    return True


async def stop_warm_standby() -> None:
    """Остановить Warm Standby и закрыть прогретую сессию без висящих задач."""
    global _standby_task, _standby_ready, _standby_stop
    _standby_stop = True
    p = _standby_ready
    _standby_ready = None
    if p is not None:
        p.release.set()
    task = _standby_task
    _standby_task = None
    if task is not None and not task.done():
        task.cancel()
        try:
            await task
        except asyncio.CancelledError:
            pass
        except Exception:
            pass


async def _preconnect_holder(ready, release, ttl: float) -> None:
    """Держит заранее открытую сессию до claim()/release()/ttl.

    Слот семафора берётся здесь и передаётся потребителю вместе с сессией:
    предконнект не увеличивает число одновременных Live-сессий.
    """
    s0 = time.monotonic()
    try:
        async with _sem:
            keys = _tts_keys_to_try()
            if not keys:
                raise RuntimeError("нет клиента TTS (пустой ключ)")
            last_err: Exception | None = None
            for idx, key in enumerate(keys):
                try:
                    client = await (_get_client() if idx == 0 else _get_client(key))
                    if client is None:
                        raise RuntimeError("нет клиента TTS (пустой ключ)")
                    async with _open_session(client, connect_timeout=PRECONNECT_TIMEOUT) as (session, model):
                        log.info(f"[TTS] предконнект: готов за {time.monotonic()-s0:.1f}с ({model})")
                        if ready.done():
                            return  # потребителя уже нет — сессия не нужна
                        claimed = asyncio.Event()
                        ready.set_result(_Preconnected(
                            session, key, release, asyncio.current_task(), model, claimed=claimed))
                        claim_task = asyncio.create_task(claimed.wait())
                        rel_task = asyncio.create_task(release.wait())
                        try:
                            done, pending = await asyncio.wait(
                                {claim_task, rel_task},
                                timeout=ttl,
                                return_when=asyncio.FIRST_COMPLETED,
                            )
                        finally:
                            for t in (claim_task, rel_task):
                                if not t.done():
                                    t.cancel()
                        if not claimed.is_set() and not release.is_set():
                            log.info(f"[TTS] предконнект: не востребован "
                                     f"за {ttl:.0f}с — закрываю")
                            _clear_if_current(ready)
                        elif not release.is_set():
                            # Сессия уже передана Стадии 1 — даём договорить без обрыва на TTL.
                            try:
                                await asyncio.wait_for(release.wait(), timeout=max(ttl, 70.0))
                            except asyncio.TimeoutError:
                                log.warning("[TTS] предконнект: превышен таймаут ожидания release — закрываю")
                    return
                except asyncio.CancelledError:
                    raise
                except Exception as err:
                    _drop_client(key)
                    last_err = err
                    if idx + 1 < len(keys):
                        log.warning(f"[TTS] предконнект на выделенном ключе не удался ({type(err).__name__}) — откат на общий ключ")
                        continue
            if last_err is not None:
                raise last_err
    except asyncio.CancelledError:
        if not ready.done():
            ready.set_result(None)
        raise
    except Exception as e:
        log.debug(f"[TTS] предконнект не удался: {type(e).__name__}: {e}")
        if not ready.done():
            ready.set_result(None)


async def release_preconnect() -> None:
    """Закрыть предконнект: команда/отмена/не успел — слот освобождается.

    Забранную сессию (claim) не трогает: её закрывает потребитель через
    release-событие.
    """
    global _preconnect_task, _preconnect_ready, _preconnect_release
    task    = _preconnect_task
    ready   = _preconnect_ready
    release = _preconnect_release
    _preconnect_task = _preconnect_ready = _preconnect_release = None
    if ready is not None and not ready.done():
        ready.cancel()  # ждать нечего: сессии не будет
    if task is None:
        return
    if release is not None:
        release.set()
    if not task.done():
        task.cancel()
    try:
        await task
    except asyncio.CancelledError:
        if asyncio.current_task().cancelling():
            raise  # отменили не держателя, а НАС
    except Exception as e:
        log.debug(f"[TTS] предконнект: закрытие: {e}")




async def _synthesize(text: str, emotion: str = "спокойная", voice: str | None = None) -> list[bytes]:
    """
    Буферный синтез — возвращает список пакетов.
    voice — имя предустановленного голоса Live API (None → TTS_VOICE);
    используется tools/voice_test.py для прослушивания кандидатов.
    """
    keys = _tts_keys_to_try()
    if not keys:
        return []
    tone, clean_text = _stage_tone(text)
    async with _sem:
        t0 = time.monotonic()
        for idx, key in enumerate(keys):
            client = await (_get_client() if idx == 0 else _get_client(key))
            if client is None:
                continue
            models = _models_for_synth()
            last_err: Exception | None = None
            for m_idx, model in enumerate(models):
                packets: list[bytes] = []
                try:
                    async with _voice_charge(model, clean_text, tone) as charge:
                        if not charge:
                            return []
                        async with _open_session(client, voice, tone, model_override=model) as (session, used_model):
                            await session.send_client_content(
                                turns=types.Content(role="user", parts=[types.Part(text=_user_text(clean_text, used_model, tone))]),
                                turn_complete=True,
                            )
                            async with asyncio.timeout(SESSION_TIMEOUT):
                                async for response in session.receive():
                                    charge.observe(response)
                                    if response.data:
                                        packets.append(response.data)
                                    if (response.server_content
                                            and response.server_content.turn_complete):
                                        break
                    if packets:
                        _mark_tts_key_used(key)
                        log.info(f"[TTS] синтез (буфер, {model}) за {time.monotonic()-t0:.1f}с | {len(packets)} пакетов")
                        return packets
                    _mark_primary_down(model)
                    if m_idx + 1 < len(models):
                        log.warning(f"[TTS] модель {model} вернула 0 аудио-пакетов — откат на {models[m_idx + 1]}")
                        continue
                except Exception as e:
                    last_err = e
                    if packets:
                        log.error(f"[TTS] Ошибка синтеза (буфер, {model}) после {len(packets)} пакетов: {e}")
                        return packets
                    _mark_primary_down(model)
                    if m_idx + 1 < len(models):
                        log.warning(f"[TTS] ошибка синтеза на {model} ({e}) — откат на {models[m_idx + 1]}")
                        continue
            _drop_client(key)
            if idx + 1 < len(keys):
                reason = last_err or "0 аудио-пакетов"
                log.warning(f"[TTS] синтез на выделенном ключе не удался ({reason}) — откат на общий ключ")
                continue
            if last_err is not None:
                log.error(f"[TTS] Ошибка синтеза: {last_err}")
            return []
    return []


async def _synthesize_stream(text: str, websocket, device_id: str, t0: float, emotion: str = "спокойная") -> bool:
    """
    Синтезирует чанк и отправляет агенту.
    """
    keys = _tts_keys_to_try()
    if not keys:
        return False

    tone, clean_text = _stage_tone(text)
    async with _sem:
        s0 = time.monotonic()
        for idx, key in enumerate(keys):
            client = await (_get_client() if idx == 0 else _get_client(key))
            if client is None:
                continue
            models = _models_for_synth()
            last_err: Exception | None = None
            for m_idx, model in enumerate(models):
                sent = 0
                first = True
                try:
                    async with _voice_charge(model, clean_text, tone) as charge:
                        if not charge:
                            return False
                        async with _open_session(client, tone=tone, model_override=model) as (session, used_model):
                            await session.send_client_content(
                                turns=types.Content(
                                    role="user",
                                    parts=[types.Part(text=_user_text(clean_text, used_model, tone))]
                                ),
                                turn_complete=True,
                            )
                            async with asyncio.timeout(SESSION_TIMEOUT):
                                async for response in session.receive():
                                    charge.observe(response)
                                    if response.data:
                                        if first:
                                            log.info(f"[TTS] первый звук за {time.monotonic()-t0:.1f}с")
                                            first = False
                                        if voice_turns.is_cancelled():
                                            return sent > 0
                                        try:
                                            await websocket.send(json.dumps(voice_turns.tag({
                                                "type":        "tts_chunk",
                                                "device_id":   device_id,
                                                "audio":       base64.b64encode(response.data).decode(),
                                                "sample_rate": TTS_SAMPLE_RATE,
                                            })))
                                            sent += 1
                                        except Exception as e:
                                            log.error(f"[TTS] Отправка: {e}")
                                            return sent > 0
                                    if (response.server_content
                                            and response.server_content.turn_complete):
                                        break
                    if sent > 0:
                        _mark_tts_key_used(key)
                        log.info(f"[TTS] синтез+отправка ({model}) за {time.monotonic()-s0:.1f}с | {sent} пакетов")
                        return True
                    _mark_primary_down(model)
                    if m_idx + 1 < len(models):
                        log.warning(f"[TTS] модель {model} вернула 0 аудио-пакетов — откат на {models[m_idx + 1]}")
                        continue
                except Exception as e:
                    last_err = e
                    if sent > 0:
                        log.error(f"[TTS] Ошибка синтеза ({model}) после {sent} пакетов: {e!r}")
                        return True
                    _mark_primary_down(model)
                    if m_idx + 1 < len(models):
                        log.warning(f"[TTS] стрим на {model} не удался ({e!r}) — откат на {models[m_idx + 1]}")
                        continue
            _drop_client(key)
            if idx + 1 < len(keys):
                reason = repr(last_err) if last_err else "0 аудио-пакетов"
                log.warning(f"[TTS] стрим на выделенном ключе не удался ({reason}) — откат на общий ключ")
                continue
            if last_err is not None:
                log.error(f"[TTS] Ошибка синтеза: {last_err!r}")
            return False
    return False


def _make_audio_sender(websocket, device_id: str):
    """Фабрика отправщиков аудио-пакетов на устройство."""
    async def send_audio(data: bytes):
        # Ход вытеснен новым запросом устройства — запоздавший пакет не уходит.
        if not data or not voice_turns.can_deliver(websocket, device_id):
            return
        from sakura_core import turn_timing
        await websocket.send(json.dumps(voice_turns.tag({
            "type":        "tts_chunk",
            "device_id":   device_id,
            "audio":       base64.b64encode(data).decode(),
            "sample_rate": TTS_SAMPLE_RATE,
        })))
        turn_timing.mark("first_audio")
    return send_audio


async def _claim_preconnected(grace: float = PRECONNECT_GRACE):
    """Забрать готовую сессию из предбанника или Warm Standby: _Preconnected | None.

    None — прогретая сессия не открылась за grace секунд: вызывающий
    синтезирует своей сессией, а предбанник снимается (слот освобождается).
    Забравший ОБЯЗАН выставить release — держатель закроет сессию и вернёт слот.
    """
    standby = _claim_warm_standby() if _preconnect_ready is None else None
    if standby is not None:
        return standby
    ready = _preconnect_ready
    if ready is None:
        return None
    if not ready.done():
        # Первое предложение готово — даём предконнекту крошечную фору.
        try:
            await asyncio.wait_for(asyncio.shield(ready), grace)
        except asyncio.TimeoutError:
            await release_preconnect()
            return _claim_warm_standby()
    if ready.cancelled() or ready.result() is None:
        await release_preconnect()
        return _claim_warm_standby()
    p = ready.result()
    p.claimed.set()
    # Сессия забрана: глобальные имена свободны для следующего предконнекта
    # (этот держатель доработает в фоне за потребителем).
    _clear_if_current(ready)
    return p


class _VoiceBudgetHold(Exception):
    """A local spending limit is not a model outage."""


def _voice_charge(model, text, tone, mode="speech", route="tts"):
    return spending.meter(model, route, (text, _system_instruction(model, tone, performance_mode=mode)),
                          25 * max(15, 5 + len(text) // 6))


async def _pump_session(session, text: str, emotion: str, on_packet,
                        model: str | None = None, tone: str | None = None,
                        performance_mode: str = "speech", charge=None) -> int:
    """Отправить текст в Live-сессию и выкачать аудио-пакеты.

    Реплика одна, turn_complete=True один раз: повторная отправка в той же
    сессии прерывает генерацию (3.8 Live)."""
    sent = 0
    billing = (contextlib.nullcontext(charge) if charge is not None
               else _voice_charge(model or TTS_MODEL, text, tone, performance_mode))
    async with billing as charge:
        if not charge:
            raise _VoiceBudgetHold()
        await session.send_client_content(
            turns=types.Content(
                role="user",
                parts=[types.Part(text=_user_text(text, model, tone, performance_mode=performance_mode))]
            ),
            turn_complete=True,
        )
        async for response in session.receive():
            charge.observe(response)
            if response.data:
                await on_packet(response.data)
                sent += 1
            if (response.server_content
                    and response.server_content.turn_complete):
                break
    return sent



async def _live_synthesize(text: str, emotion: str, on_packet,
                           label: str = "", strict: bool = False,
                           performance_mode: str = "speech") -> int:
    """Одна Live-сессия: шлёт текст, каждый аудио-пакет отдаёт в on_packet.
    При 0 полученных пакетов или сбое модели/ключа немедленно повторяет
    озвучку на модели отката (gemini-3.8-live и т.д.) и/или общем ключе."""
    keys = _tts_keys_to_try()
    if not keys:
        return 0
    tag = f"[TTS] {label}: " if label else "[TTS] "
    mode_tag, clean_mode_text = strip_performance_mode(text)
    mode = mode_tag if mode_tag != "speech" else (performance_mode or "speech")
    tone, clean_text = _stage_tone(clean_mode_text)
    clean_text = _prepare_tts_speech(clean_text)
    timeout = 60 if mode in ("sing", "rap") else _live_timeout(clean_text)
    async with _sem:
        s0 = time.monotonic()
        for idx, key in enumerate(keys):
            client = await (_get_client() if idx == 0 else _get_client(key))
            if client is None:
                if idx + 1 < len(keys):
                    continue
                if strict:
                    raise RuntimeError("нет клиента TTS")
                return 0
            models = _models_for_synth()
            last_err: Exception | None = None
            for m_idx, model in enumerate(models):
                sent = 0

                async def _counted(data):
                    nonlocal sent
                    await on_packet(data)
                    sent += 1

                try:
                    route = "background_tts" if label == "кэш" else "tts"
                    async with _voice_charge(model, clean_text, tone, mode, route) as charge:
                        if not charge:
                            return 0
                        async with asyncio.timeout(timeout):
                            async with _open_session(client, tone=tone, performance_mode=mode,
                                                     model_override=model) as (session, used_model):
                                log.info(f"{tag}коннект ({used_model}) за {time.monotonic()-s0:.1f}с | таймаут: {timeout}с | mode={mode} tone={tone}")
                                await _pump_session(session, clean_text, emotion, _counted,
                                                    model=used_model, tone=tone, performance_mode=mode, charge=charge)
                    if sent > 0:
                        _mark_tts_key_used(key)
                        log.info(f"{tag}синтез ({model}) за {time.monotonic()-s0:.1f}с | {sent} пакетов")
                        return sent
                    _mark_primary_down(model)
                    if m_idx + 1 < len(models):
                        log.warning(f"{tag}модель {model} вернула 0 аудио-пакетов — откат на {models[m_idx + 1]}")
                        continue
                except _VoiceBudgetHold:
                    return 0
                except Exception as e:
                    last_err = e
                    if sent > 0:
                        _drop_client(key)
                        log.error(f"{tag}Ошибка синтеза ({model}) после {sent} пакетов: {e!r}")
                        if strict:
                            raise
                        return sent
                    _mark_primary_down(model)
                    if m_idx + 1 < len(models):
                        log.warning(f"{tag}ошибка на {model} ({e!r}) — откат на {models[m_idx + 1]}")
                        continue
            _drop_client(key)
            if idx + 1 < len(keys):
                reason = repr(last_err) if last_err else "0 аудио-пакетов"
                log.warning(f"{tag}ошибка синтеза на выделенном ключе ({reason}) — откат на общий ключ")
                continue
            if last_err is not None:
                log.error(f"{tag}Ошибка синтеза: {last_err!r}")
                if strict:
                    raise last_err
            else:
                log.error(f"{tag}Ошибка синтеза: все модели вернули 0 аудио-пакетов")
            return 0
    return 0


async def _live_synthesize_preferred(text: str, emotion: str, on_packet,
                                     label: str = "", synth=None,
                                     performance_mode: str = "speech") -> int:
    """Синтез в УЖЕ подключённой сессии из предбанника (п.3), иначе обычный.

    Экономит handshake (1-3с) на первой стадии: сессия открыта заранее,
    пока роутер классифицировал запрос и шёл первый токен LLM. Слот
    семафора взят держателем предконнекта и вернётся при release.
    synth — вызывающий может дать свой синтез-фолбэк (по умолчанию
    _live_synthesize; так подмена синтеза в тестах сохраняется).
    """
    if synth is None:
        synth = _live_synthesize
    mode_tag, clean_mode_text = strip_performance_mode(text)
    mode = mode_tag if mode_tag != "speech" else (performance_mode or "speech")
    tone, _ = _stage_tone(clean_mode_text)
    if mode != "speech" or (tone is not None and _tone(tone) != _tone()):
        # Инструкция сессии задаётся при коннекте: вокальный режим или специфичный тон —
        # открываем отдельную специализированную сессию
        if mode != "speech":
            return await synth(text, emotion, on_packet, label=label, performance_mode=mode)
        return await synth(text, emotion, on_packet, label=label)
    p = await _claim_preconnected()
    if p is None:
        if mode != "speech":
            return await synth(text, emotion, on_packet, label=label, performance_mode=mode)
        return await synth(text, emotion, on_packet, label=label)
    _, text = _stage_tone(clean_mode_text)
    text = _prepare_tts_speech(text)

    tag = f"[TTS] {label}: " if label else "[TTS] "
    sent = 0
    s0 = time.monotonic()
    retry = False

    async def _counted(data):
        nonlocal sent
        await on_packet(data)
        sent += 1

    try:
        log.info(f"{tag}предконнект: синтез на заранее открытой сессии ({p.model})")
        async with asyncio.timeout(_live_timeout(text)):
            await _pump_session(p.session, text, emotion, _counted, model=p.model)
        if sent == 0:
            _mark_primary_down(p.model)
            log.warning(f"{tag}предконнект: модель {p.model} вернула 0 аудио-пакетов — фолбэк на обычный синтез")
            retry = True
        else:
            if p.key:
                _mark_tts_key_used(p.key)
            log.info(f"{tag}синтез за {time.monotonic()-s0:.1f}с | {sent} пакетов "
                     f"(без коннекта)")
    except _VoiceBudgetHold:
        return 0
    except Exception as e:
        _drop_client(p.key)
        if sent == 0:
            _mark_primary_down(p.model)
            log.warning(f"{tag}предконнект: сессия упала до первого пакета "
                        f"({e!r}) — фолбэк на обычный синтез")
            retry = True
        else:
            log.error(f"{tag}Ошибка синтеза (предконнект) после {sent} "
                      f"пакетов: {e!r}")
    finally:
        # Держатель закроет сессию и вернёт слот семафора — до фолбэка:
        # обычный синтез сам берёт слот, иначе ждал бы чужую стадию.
        p.release.set()
    if retry:
        return await synth(text, emotion, on_packet, label=label)
    return sent



async def _synthesize_and_stream(text: str, websocket, device_id: str,
                                 emotion: str = "спокойная",
                                 performance_mode: str = "speech") -> int:
    """Одна Live-сессия на весь текст: пакеты сразу на устройство."""
    send_audio = _make_audio_sender(websocket, device_id)
    return await _live_synthesize(text, emotion, send_audio, performance_mode=performance_mode)


# ── Быстрый старт: первое предложение — сразу, остальное — параллельно ──

_SENT_SPLIT_RE = re.compile(r'(?<=[.!?…])\s+')
_MAX_FIRST_CHUNK = 200  # символов; длиннее — режем по запятым/пробелам
# Короткий ответ — одной сессией (единая интонация): до стольких символов
# и предложений. Длинный — стадиями ради быстрого первого звука.
SINGLE_MAX_CHARS = 200
SINGLE_MAX_SENTENCES = 2
# Выключатель: 0 — короткие ответы снова стадиями, как до этапа 3
# (минимальная длина первой стадии при этом остаётся).
TTS_SHORT_SINGLE = os.getenv("TTS_SHORT_SINGLE", "1").strip().lower() not in ("0", "false", "no")
# Первая стадия не короче: «Здесь.» (6 симв, 1 пакет) звучала обрывком,
# а следующая стадия начиналась после паузы.
MIN_FIRST_CHUNK = 25


def _sentences(text: str) -> list[str]:
    return [s.strip() for s in _SENT_SPLIT_RE.split(text or "") if s and s.strip()]


def is_short_reply(text: str) -> bool:
    """Озвучивать одним запросом: ≤ SINGLE_MAX_CHARS и ≤ SINGLE_MAX_SENTENCES
    (и TTS_SHORT_SINGLE включён)."""
    if not TTS_SHORT_SINGLE:
        return False
    t = (text or "").strip()
    return len(t) <= SINGLE_MAX_CHARS and len(_sentences(t)) <= SINGLE_MAX_SENTENCES


def glue_first(parts: list[str], min_len: int = MIN_FIRST_CHUNK) -> list[str]:
    """Склеить первый чанк со следующими, пока он короче min_len."""
    parts = list(parts)
    while len(parts) > 1 and len(parts[0]) < min_len:
        parts[0:2] = [f"{parts[0]} {parts[1]}"]
    return parts


def _split_speech(text: str) -> list[str]:
    """Режет текст на речевые чанки: по предложениям, слишком длинные
    предложения — по запятым, затем по пробелам. Пустые не возвращаются."""
    sentences = [s.strip() for s in _SENT_SPLIT_RE.split(text) if s and s.strip()]
    if not sentences:
        return [text.strip()] if text.strip() else []

    parts: list[str] = []
    for s in sentences:
        while len(s) > _MAX_FIRST_CHUNK:
            # режем по запятой в пределах лимита, иначе по пробелу
            cut = s.rfind(",", 0, _MAX_FIRST_CHUNK)
            sep = 1
            if cut < _MAX_FIRST_CHUNK // 2:
                cut = s.rfind(" ", 0, _MAX_FIRST_CHUNK)
                sep = 0
            if cut <= 0:
                break
            parts.append(s[:cut].strip())
            s = s[cut + sep:].strip()
        if s:
            parts.append(s)
    return parts


async def _stream_two_stage(first: str, rest: str, websocket, device_id: str,
                            emotion: str, t0: float,
                            stop=None, performance_mode: str = "speech") -> int:
    """Гибрид быстрого старта БЕЗ пауз между предложениями.

    Первое предложение синтезируется отдельной быстрой сессией и уходит
    на устройство сразу; остальной текст стартует ВТОРОЙ сессией
    ПАРАЛЛЕЛЬНО — её ранние пакеты буферизуются и вытекают строго после
    пакетов первой, поэтому порядок сохранён. Каждый продюсер кладёт
    sentinel None (в finally) — drain заканчивается сразу по концу потока.

    stop — опциональный callable(): вызывается МЕЖДУ пакетами drain-а.
    Вернул True → озвучка обрывается: продюсеры отменяются, пакеты не
    отправляются, возвращаем -1 (означает «прервано»).
    """

    send_audio = _make_audio_sender(websocket, device_id)

    q_first: asyncio.Queue = asyncio.Queue()
    q_rest: asyncio.Queue = asyncio.Queue()

    async def _produce(text: str, q: "asyncio.Queue", stage: int) -> None:
        """Продюсер стадии: синтез + гарантированный sentinel конца потока."""
        log.info(f"[TTS] стадия {stage}: старт (+{time.monotonic()-t0:.1f}с от начала, {len(text)} симв)")
        try:
            # Стадия 1 — из предбанника (п.3): коннект открыт заранее,
            # первая стадия не платит за handshake.
            synth = (_live_synthesize_preferred if stage == 1
                     else _live_synthesize)
            kw = {"label": f"стадия {stage}"}
            if performance_mode != "speech":
                kw["performance_mode"] = performance_mode
            await synth(text, emotion, q.put, **kw)
        finally:
            await q.put(None)

    task_first = asyncio.create_task(_produce(first, q_first, 1))
    task_rest  = asyncio.create_task(_produce(rest,  q_rest, 2))

    sent = 0
    first_logged = False

    async def drain(q: "asyncio.Queue", stage: int) -> bool:
        """Выкачивает очередь стадии на устройство до sentinel-а конца.

        Раньше выход по таймауту БРОСАЛ остаток очереди, а заблокированное
        ожидание не замечало завершения продюсера — отсюда лишние секунды
        после «синтез за …» обеих стадий. Теперь конец потока приходит
        sentinel-ом немедленно.
        → True — стадия дочитана; False — прервана (stop=True)."""
        nonlocal sent, first_logged
        warned = False
        while True:
            if stop is not None and stop():
                log.info(f"[TTS] two-stage: стадия {stage} — прервано по стоп-сигналу")
                return False
            try:
                data = await asyncio.wait_for(q.get(), timeout=0.1)
            except asyncio.TimeoutError:
                # Poll stop-а и тихий повтор; от длинного wait_for отказались,
                # чтобы «стоп» срабатывал быстро. Продюсер, завернившись,
                # всегда ставит sentinel — конец потока не теряется.
                continue
            if data is None:
                log.info(f"[TTS] стадия {stage}: поток завершён (+{time.monotonic()-t0:.1f}с)")
                return True
            try:
                await send_audio(data)
            except Exception as e:
                log.error(f"[TTS] Отправка: {e}")
                return True
            sent += 1
            if not first_logged:
                log.info(f"[TTS] первый звук за {time.monotonic()-t0:.1f}с")
                first_logged = True

    # Фаза 1: первая сессия (быстрый старт); Фаза 2 — вторая.
    ok1 = await drain(q_first, 1)
    ok2 = await drain(q_rest, 2)

    # Прервано по стоп-сигналу — снимаем продюсеров и возвращаем -1.
    stopped = (stop is not None) and stop()
    if not (ok1 and ok2) or stopped:
        for t in (task_first, task_rest):
            if not t.done():
                t.cancel()
            try:
                await t
            except asyncio.CancelledError:
                pass
            except Exception as e:
                log.debug(f"[TTS] producer: {e}")
        return -1

    # Нормальный путь: оба продюсера уже завершены (sentinel приходит из
    # их finally). Если вышли раньше (ошибка отправки) — снимаем задачи,
    # чтобы не дожидаться зависшую сессию.
    for t in (task_first, task_rest):
        if not t.done():
            t.cancel()
        try:
            await t
        except asyncio.CancelledError:
            pass
        except Exception as e:
            log.debug(f"[TTS] producer: {e}")
    return sent


# Время (time.monotonic()) последнего ушедшего tts_end по device_id.
# По нему ensure_turn_end решает, закрыт ли уже ход.
_last_end: dict[str, float] = {}


async def _send_end(websocket, device_id: str, listen: float | None = None):
    turn = voice_turns.current()
    if turn is not None and not turn.speak:
        voice_turns.mark_ended()    # speak:false: tts_end клиенту не шлём
        return
    if turn is not None and turn.cancelled and turn.ended:
        return      # вытесненный ход уже закрыт — второго tts_end нет
    try:
        payload = {"type": "tts_end", "device_id": device_id}
        if listen is not None:
            payload["listen"] = listen
        await websocket.send(json.dumps(voice_turns.tag(payload)))
        _last_end[device_id] = time.monotonic()
        voice_turns.mark_ended()
    except Exception as e:
        log.debug(f"[tts] tts_end не отправлен: {type(e).__name__}: {e}")
        return
    log.info(f"[tts] tts_end → device={device_id} listen={listen}")


async def ensure_turn_end(websocket, device_id: str, since: float) -> None:
    """Закрыть ход: tts_end, если с момента since он ещё не уходил.

    Клиент возвращает оверлей в idle только по tts_end; потоковый ответ
    и команды без озвучки его не шлют. Повторно не шлёт: tts_end (в том
    числе с listen) уже ушёл после since — ничего не делаем."""
    last_end = _last_end.get(device_id, 0)
    turn = voice_turns.current()
    if turn is not None and not turn.speak:
        voice_turns.mark_ended()
        return
    trace = (f"[tts] ensure_turn_end device={device_id} "
             f"since={since:.3f} last_end={last_end:.3f}"
             + (f" turn={turn.turn_id}" if turn is not None else ""))
    # В ходе с turn_id закрытие учитывается по самому ходу: tts_end
    # другого хода (вытесненного) этот ход не закрывает.
    if (turn.ended if turn is not None else last_end >= since):
        log.info(f"{trace} -> пропущен")
        return
    try:
        await websocket.send(json.dumps(voice_turns.tag(
            {"type": "tts_end", "device_id": device_id})))
    except Exception as e:
        log.debug(f"[tts] tts_end не отправлен: {type(e).__name__}: {e}")
        return
    _last_end[device_id] = time.monotonic()
    voice_turns.mark_ended()
    log.info(f"{trace} -> отправлен")


# Порог отсечки пустоты/мусора. Прежний порог в 20 символов молчал на
# коротких ответах («Принято.», «Готово.»); контентный мусор вычищает
# _clean_tts_text, здесь оставляем только защиту от пустоты.
MIN_TTS_LEN = 2


async def send_spoken_reply(text: str, websocket, device_id: str, kind: str) -> bool:
    """reply со сказанным: proactive — всем master-устройствам, иначе источнику."""
    try:
        if kind == "proactive":
            return await voice_turns.broadcast_reply(text, kind) > 0
        return bool(await voice_turns.send_reply(websocket, device_id, text, kind))
    except Exception as e:
        log.debug(f"[tts] reply не отправлен: {type(e).__name__}: {e}")
        return False


async def stream_tts_to_device(
    text: str,
    websocket,
    device_id: str,
    literal: bool = False,
    emotion: str = "спокойная",
    stop=None,
    listen: float | None = None,
    reply_kind: str | None = "template",
    performance_mode: str = "speech",
):
    """Единая точка входа озвучки (голос и все фоновые пути).

    Обработка одинаковая для обоих путей вызова:
      main.py → stream_llm_to_tts → сюда; ws_handlers → напрямую сюда.
    Очистка текста и удаление [ТОН:] применяются здесь же.

    Схема: короткий текст — одна Live-сессия; длинный — гибрид быстрого
    старта (_stream_two_stage): первое предложение звучит сразу (<3с),
    остальное синтезируется параллельно без слышимых пауз.

    stop — опциональный callable(): вернул True → озвучка прекращается
    (между пакетами). Полезно для прерывания длинного списка голосом.

    reply_kind — текст сказанного уходит reply-ем (feat/reply-kinds) перед
    tts_end: устройству-источнику, а proactive — всем master-устройствам;
    None — без reply (текст уже отправлен вызывающим)."""
    from modules.state import tts_stop_requested
    if voice_turns.is_cancelled():
        log.info(f"[TTS] ход {voice_turns.current_id()} вытеснен — озвучка пропущена | {device_id}")
        return
    if reply_kind == "proactive":
        from modules.intimacy_mode import is_active as _im_active
        if _im_active():
            log.info(f"[TTS] режим 18+ — проактив не озвучиваю на {device_id}")
            return
        from modules.presence_sync import pc_voice_allowed
        if not pc_voice_allowed():
            log.info(f"[TTS] Мастер не у ПК — проактив не озвучиваю на {device_id} (только Telegram)")
            return
    if stop is None:
        stop = lambda: tts_stop_requested(device_id)

    mode_from_tag, text = strip_performance_mode(text)
    mode = mode_from_tag if mode_from_tag != "speech" else (performance_mode or "speech")
    _, text = _extract_tone_tag(text)

    text = _clean_tts_text(text)
    if not text or len(text.strip()) < MIN_TTS_LEN:
        return
    from sakura_core.chat_hooks import note_spoken
    note_spoken(text)

    if voice_turns.is_silent():
        # speak:false: текст уходит reply-ем (и в журнал), звука и Live-сессии нет.
        if reply_kind:
            return await send_spoken_reply(text, websocket, device_id, reply_kind)
        return

    t0 = time.monotonic()
    # В чат/журнал уходит красивое «8 декабря» (text), а в синтез речи — «восьмого декабря» (tts_text).
    tts_text = _prepare_tts_speech(text)
    parts = [] if is_short_reply(tts_text) else glue_first(_split_speech(tts_text))
    sent = 0
    if len(parts) <= 1:
        if mode != "speech":
            sent = await _synthesize_and_stream(tts_text, websocket, device_id, emotion, performance_mode=mode)
        else:
            sent = await _synthesize_and_stream(tts_text, websocket, device_id, emotion)
    else:
        if mode != "speech":
            sent = await _stream_two_stage(
                parts[0], " ".join(parts[1:]), websocket, device_id, emotion, t0, stop, performance_mode=mode)
        else:
            sent = await _stream_two_stage(
                parts[0], " ".join(parts[1:]), websocket, device_id, emotion, t0, stop)
    delivered = False
    if reply_kind:
        delivered = await send_spoken_reply(text, websocket, device_id, reply_kind)
    await _send_end(websocket, device_id, listen=listen)
    if sent == -1:
        log.info(f"[TTS] Озвучка прервана по стоп-сигналу | {device_id}")
    else:
        log.info(f"[TTS] Готово за {time.monotonic()-t0:.1f}с | {sent} пакетов")
    return delivered or (isinstance(sent, int) and sent > 0)


async def stream_llm_to_tts(
    contents,
    system: str,
    websocket,
    device_id: str,
    client,
    model: str,
    max_tokens: int = 200,
    temperature: float = 0.85,
    api_key: str = None,
    emotion: str = "спокойная",
) -> tuple[str, str]:
    """
    Стриминг LLM→TTS: предложение готово → сразу в синтез.
    """
    t0       = time.monotonic()
    full_text = ""

    try:
        full_text = ""

        async for token in _llm_stream(
            contents,
            system=system,
            model=model,
            max_tokens=max_tokens,
            temperature=temperature,
            safety=False,
            thinking=False,
            chain=VOICE_MODEL_CHAIN,
        ):
            full_text += token

        mark_key_used(api_key)

        log.info(f"[TTS stream] LLM за {time.monotonic()-t0:.1f}с")

        # Парсим эмоцию
        for line in full_text.split("\n"):
            if line.strip().startswith("EMOTION:"):
                emotion = line.strip().replace("EMOTION:", "").strip()

        clean = re.sub(r'EMOTION:\w+', '', full_text).strip()

        if clean and websocket:
            await stream_tts_to_device(clean, websocket, device_id, emotion=emotion,
                                      reply_kind="llm")

        return full_text, emotion

    except Exception as e:
        log.error(f"[TTS stream] {e}")

        # Fallback: обычная генерация
        try:
            full_text = await _llm_generate(
                contents,
                system=system,
                model=model,
                max_tokens=max_tokens,
                temperature=temperature,
                safety=False,
                thinking=False,
                chain=VOICE_MODEL_CHAIN,
            )
            mark_key_used(api_key)

            for line in full_text.split("\n"):
                if line.strip().startswith("EMOTION:"):
                    emotion = line.strip().replace("EMOTION:", "").strip()

            clean = re.sub(r'EMOTION:\w+', '', full_text).strip()
            if clean and websocket:
                await stream_tts_to_device(clean, websocket, device_id, emotion=emotion,
                                      reply_kind="llm")

        except Exception as e2:
            log.error(f"[TTS stream fallback] {e2}")

        return full_text, emotion


def add_emotion_pauses(text: str, emotion: str = "neutral") -> str:
    """Добавляет паузы для эмоциональности. Не меняет текст."""
    # Не добавляем ничего — говорим дословно
    return text


def start():
    log.info(f"[TTS] Запущен. Модель: {TTS_MODEL} (откат: {TTS_FALLBACK_MODEL}), "
             f"голос: {TTS_VOICE}, стиль: {_style()}, тон: {_tone()}, "
             f"тон из LLM: {'да' if TTS_TONE_FROM_LLM else 'нет'}")


async def warmup_cache():
    """Предсинтез фраз подтверждений (modules/acks) в фоне: запуск не ждёт."""
    import config
    if not config.ACKS_ENABLED:
        return
    from modules import acks, tts_cache
    await tts_cache.warmup(acks.fixed_phrases())
