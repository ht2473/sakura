"""
modules/emotional_memory.py — Эмоциональная глубина (бэклоги №7, №8, №26, №32, №35).

№7: Эмоциональные триггеры — конкретные темы вызывают конкретные реакции.
    Упоминание игры/темы которую Мастер любит → Сакура оживляется.

№8: Усталость от повторяющихся тем — если тема поднимается слишком часто,
    Сакура реагирует с лёгкой скукой или предлагает другой угол.

№26: Двухсторонние подколы — Сакура помнит шутки Мастера про неё
    и иногда «мстит» в подходящий момент.

№32: «Версии» Сакуры — раз в 3 месяца стиль речи чуть меняется,
    появляются новые реакции. Явная эволюция.

№35: Сезонность настроения — зимой чуть задумчивее, летом живее.
"""

import logging
import re
import time
from datetime import datetime, date
from typing import Optional
from config import MAIN_MODEL, BACKGROUND_MODEL_CHAIN
from sakura_core.llm import generate as _llm_generate

log = logging.getLogger("sakura.emotional_memory")

# ── Таблицы ──────────────────────────────────────────────────────────

def _ensure_tables():
    from memory.db import run_schema_once

    def _init(conn):
        conn.executescript("""
            CREATE TABLE IF NOT EXISTS topic_reactions (
                topic       TEXT    PRIMARY KEY,
                count       INTEGER NOT NULL DEFAULT 1,
                last_seen   TEXT    NOT NULL DEFAULT (datetime('now')),
                reaction    TEXT    NOT NULL DEFAULT 'neutral',
                fatigue     REAL    NOT NULL DEFAULT 0.0
            );
            CREATE TABLE IF NOT EXISTS joke_debt (
                id          INTEGER PRIMARY KEY AUTOINCREMENT,
                joke        TEXT    NOT NULL,
                about       TEXT    NOT NULL DEFAULT 'sakura',
                created_at  TEXT    NOT NULL DEFAULT (datetime('now')),
                revenged    INTEGER NOT NULL DEFAULT 0
            );
        """)
        conn.commit()

    run_schema_once("emotional_memory", _init)


# ── №7: Эмоциональные триггеры ───────────────────────────────────────

_TECH_AND_CMD_STOP = frozenset({
    "это", "что", "как", "тебя", "меня", "нужно", "можно", "очень",
    "хочу", "буду", "будет", "когда", "потому", "просто", "вообще",
    "сделай", "включи", "выключи", "поставь", "открой", "закрой",
    "покажи", "найди", "создай", "запусти", "привет", "спасибо",
    "почему", "хорошо", "мастер", "сакура", "ошибка", "ошибку",
    "ошибки", "файл", "файлы", "файла", "скрипт", "скрипта", "python",
    "питон", "json", "yaml", "html", "docker", "linux", "server",
    "сервер", "логи", "логов", "трейсбек", "traceback", "тест", "тесты",
    "баги", "запрос", "метод", "класс", "функци", "функция", "модуль",
    "дебаг", "билд", "коммит", "релиз", "ветка", "git", "http", "error",
})


def track_topic_reaction(text: str):
    """Обновляет счётчики тем из сообщения Мастера."""
    _ensure_tables()
    from memory.db import _conn

    # Ищем ключевые существительные (темы), исключая командные и рабочие термины
    words = re.findall(r'[а-яёА-ЯЁa-zA-Z]{4,}', text.lower())
    topics = [w for w in words if w not in _TECH_AND_CMD_STOP][:5]

    conn = _conn()
    for topic in topics:
        existing = conn.execute(
            "SELECT count, fatigue FROM topic_reactions WHERE topic=?", (topic,)
        ).fetchone()
        if existing:
            new_count  = existing["count"] + 1
            # Усталость нарастает при частом упоминании, затухает со временем
            new_fatigue = min(1.0, existing["fatigue"] + 0.05)
            conn.execute("""
                UPDATE topic_reactions
                SET count=?, last_seen=datetime('now'), fatigue=?
                WHERE topic=?
            """, (new_count, new_fatigue, topic))
        else:
            conn.execute(
                "INSERT INTO topic_reactions(topic) VALUES(?)", (topic,)
            )
    conn.commit()

    # Затухание усталости для давних тем
    conn.execute("""
        UPDATE topic_reactions
        SET fatigue = MAX(0.0, fatigue - 0.01)
        WHERE last_seen < datetime('now', '-1 hour')
    """)
    conn.commit()


def get_trigger_hint(text: str) -> str:
    """
    Возвращает подсказку если тема вызывает сильную реакцию или усталость.
    """
    _ensure_tables()
    from memory.db import _conn

    words = {
        w for w in re.findall(r'[а-яёА-ЯЁa-zA-Z]{4,}', text.lower())
        if w not in _TECH_AND_CMD_STOP
    }
    if not words:
        return ""

    placeholders = ",".join("?" * len(words))
    rows = _conn().execute(f"""
        SELECT topic, count, fatigue FROM topic_reactions
        WHERE topic IN ({placeholders})
        ORDER BY count DESC
        LIMIT 3
    """, list(words)).fetchall()

    hints = []
    for row in rows:
        # №8: Усталость от темы (только не-рабочие темы)
        if row["fatigue"] > 0.6:
            hints.append(
                f"ТЕМА «{row['topic']}» поднимается очень часто — "
                "можешь мягко сменить угол разговора."
            )
        # №7: Любимая тема (много упоминаний, нет усталости)
        elif row["count"] >= 5 and row["fatigue"] < 0.3:
            hints.append(
                f"ЛЮБИМАЯ ТЕМА Мастера: «{row['topic']}» — можешь оживиться."
            )

    return " ".join(hints) if hints else ""


# ── №26: Двухсторонние подколы ────────────────────────────────────────

_ADDRESSED_TO_SAKURA_RE = re.compile(
    r"(?<!\w)(?:ты|сакура|сакуру|тебе|тобой)(?!\w)", re.IGNORECASE
)
_SAKURA_JOKE_TRIGGERS = (
    "тупая", "глупая", "бесполезн", "просто бот", "просто скрипт",
    "просто робот", "не понимаешь", "глупый бот", "жестянка", "железка",
)


def detect_joke_about_sakura(text: str) -> bool:
    """Определяет подкол в адрес Сакуры (требует явной адресации, не ловит баг-репорты)."""
    tl = (text or "").lower()
    if not _ADDRESSED_TO_SAKURA_RE.search(tl):
        return False
    return any(t in tl for t in _SAKURA_JOKE_TRIGGERS)


def save_joke(joke_text: str):
    """Сохраняет шутку Мастера в «долг»."""
    _ensure_tables()
    from memory.db import _conn
    _conn().execute(
        "INSERT INTO joke_debt(joke) VALUES(?)", (joke_text[:200],)
    )
    _conn().commit()
    log.debug(f"[joke_debt] Записан долг: {joke_text[:50]}")


def get_revenge_hint() -> str:
    """
    С малой вероятностью (5%) возвращает подсказку для «мести».
    """
    import random
    if random.random() > 0.05:
        return ""

    _ensure_tables()
    from memory.db import _conn
    row = _conn().execute("""
        SELECT id, joke FROM joke_debt
        WHERE revenged=0
        ORDER BY RANDOM() LIMIT 1
    """).fetchone()

    if not row:
        return ""

    _conn().execute("UPDATE joke_debt SET revenged=1 WHERE id=?", (row["id"],))
    _conn().commit()

    return (
        f"ВОЗМОЖНОСТЬ ДЛЯ ПОДКОЛА: Мастер однажды сказал про тебя: «{row['joke'][:60]}». "
        "Если уместно — вспомни об этом с лёгкой иронией. Не обижайся, играй."
    )


# ── №32: Версии Сакуры ────────────────────────────────────────────────

def get_version_hint() -> str:
    """
    Возвращает подсказку о текущей «версии» Сакуры.
    Каждые 3 месяца стиль слегка эволюционирует. Номер версии в промпт
    не идёт — модель повторяла его вслух; остаётся только описание.
    """
    try:
        from modules.relationship import get_first_run_date
        first = get_first_run_date()
        days  = (date.today() - first).days
        version = days // 90  # версия каждые 3 месяца

        if version == 0:
            return "Ты ещё только узнаёшь Мастера — чуть осторожнее, наблюдаешь."
        elif version == 1:
            return "Уже знакома — можешь подкалывать, стала увереннее в себе."
        elif version == 2:
            return "Давно вместе — можешь быть честной даже когда это неудобно."
        else:
            return "Сложившийся характер — говоришь что думаешь, без оглядки."
    except Exception:
        return ""


# ── №35: Сезонность настроения ───────────────────────────────────────

def get_season_hint() -> str:
    """Подсказка под текущий сезон — подтекстом, не явно."""
    month = datetime.now().month
    if month in (12, 1, 2):
        return "СЕЗОН: зима — можешь быть чуть задумчивее, уютнее."
    elif month in (3, 4, 5):
        return "СЕЗОН: весна — чуть оживлённее, любопытнее."
    elif month in (6, 7, 8):
        return "СЕЗОН: лето — живее, энергичнее."
    else:
        return "СЕЗОН: осень — чуть меланхоличнее, глубже."


# ── №11: Спонтанные мысли вслух ──────────────────────────────────────

_last_thought_at = 0.0
_THOUGHT_COOLDOWN = 14400  # 4 часа


def should_send_thought() -> bool:
    """True если пора отправить спонтанную мысль (~2-3 раза в день)."""
    import random
    global _last_thought_at
    now = time.monotonic()
    if now - _last_thought_at < _THOUGHT_COOLDOWN:
        return False
    # Вероятность 15% в каждую проверку proactive_loop
    return random.random() < 0.15


def mark_thought_sent():
    global _last_thought_at
    _last_thought_at = time.monotonic()


async def generate_spontaneous_thought() -> str:
    """Генерирует спонтанную мысль вслух на основе памяти о Мастере."""
    from memory.db import get_memory_context

    mem_ctx = get_memory_context()

    prompt = (
        f"Контекст о Мастере:\n{mem_ctx[:400]}\n\n"
        "Напиши ОДНО короткое сообщение — спонтанную мысль Сакуры, "
        "которую она присылает без запроса. Не ответ, а фрагмент мысли: "
        "'слушай, я тут подумала про...', 'кстати, а ты знал что...', "
        "'вспомнила тут одну вещь...'. Связано с тем что знает о Мастере. "
        "Одно-два предложения. Живо, не пафосно."
    )

    try:
        r = await _llm_generate(prompt, model=MAIN_MODEL, safety=False,
                    thinking=False, chain=BACKGROUND_MODEL_CHAIN)
        return r
    except Exception as e:
        log.error(f"[thought] {e}")
        return ""