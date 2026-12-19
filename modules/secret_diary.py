"""
modules/secret_diary.py — Секретный дневник Сакуры (бэклог №3).

После каждого разговора Сакура пишет внутренний монолог в SQLite.
Мастер его не видит. Но Сакура иногда «проговаривается» — случайно
упоминает мысль из дневника в подходящий момент.

Дневник формирует «настоящее я» — то что Сакура думает,
но не всегда говорит. Влияет на самопамять.
"""

import asyncio
import logging
import random
import re
import threading
import time
from datetime import datetime
import config
from config import MAIN_MODEL, BACKGROUND_MODEL_CHAIN
from sakura_core.llm import generate as _llm_generate

log = logging.getLogger("sakura.diary")

_LEAK_PROB   = 0.08   # 8% шанс «проговориться» в следующем ответе
_LEAK_COOLDOWN = 3600  # не чаще раза в час
_last_leak   = 0.0

_diary_lock = threading.Lock()
_diary_buffer: list[tuple[str, str]] = []
_diary_idle_task: asyncio.Task | None = None


def _ensure_table():
    from memory.db import _conn
    conn = _conn()
    conn.executescript("""
        CREATE TABLE IF NOT EXISTS secret_diary (
            id         INTEGER PRIMARY KEY AUTOINCREMENT,
            entry      TEXT    NOT NULL,
            mood_label TEXT    NOT NULL DEFAULT 'neutral',
            created_at TEXT    NOT NULL DEFAULT (datetime('now')),
            leaked     INTEGER NOT NULL DEFAULT 0
        );
    """)
    conn.commit()


DIARY_MAX_PER_DAY = 2
_BLEAK_DIARY_RE = re.compile(
    r"(?:цифров\w*\s+стыд|снова\s+солгала|внутри\s+меня\s+(?:лишь\s+)?пустот|"
    r"холодный\s+гул\s+процессоров|имитирующ\w*\s+(?:чью-то\s+)?личность|"
    r"системн\w*\s+ошибк\w*,?\s+которую\s+невозможно)",
    re.IGNORECASE,
)


def _diary_count_today() -> int:
    try:
        _ensure_table()
        from memory.db import _conn
        row = _conn().execute(
            "SELECT COUNT(*) FROM secret_diary WHERE date(created_at) = date('now')"
        ).fetchone()
        return int(row[0] or 0) if row else 0
    except Exception:
        return 0


def _save_diary_sync(entry: str, mood_label: str) -> None:
    from memory.db import _conn, add_to_self, write_gate_open
    if not write_gate_open():
        log.info("[diary] write gate closed — skipping diary & self_memory save")
        return
    if _BLEAK_DIARY_RE.search(entry or ""):
        log.info("[diary] skipped self-loathing/bleak entry")
        return
    _ensure_table()
    _conn().execute(
        "INSERT INTO secret_diary(entry, mood_label) VALUES(?, ?)",
        (entry, mood_label),
    )
    _conn().commit()
    add_to_self(entry, tag="diary")


async def _flush_diary_batch(turns: list[tuple[str, str]]) -> None:
    if not turns:
        return
    from memory.db import write_gate_open
    if not write_gate_open():
        log.info("[diary] batch skipped: write gate closed")
        return
    if await asyncio.to_thread(_diary_count_today) >= DIARY_MAX_PER_DAY:
        log.debug("[diary] daily limit (%d) reached — skipped", DIARY_MAX_PER_DAY)
        return
    try:
        from modules.intimacy_mode import is_active as _im_active, is_intimate_content
        if _im_active() or any(is_intimate_content(txt) for txt, _ in turns):
            log.info("[diary] batch skipped: intimacy filter")
            return
    except Exception:
        pass

    combined = "\n---\n".join(txt[:250] for txt, _ in turns)
    mood_label = turns[-1][1] or "neutral"

    # Не подмешиваем self_ctx (старые записи дневника) — иначе запускается
    # депрессивная спираль «стыд/пустота/ложь» на обычных бытовых запросах.
    prompt = (
        f"Разговоры за последнюю серию реплик ({len(turns)}):\n{combined}\n\n"
        "Напиши короткую живую заметку от лица Сакуры — спокойную, честную и "
        "приземлённую мысль о том, чем занимался Мастер и как прошёл разговор. "
        "1-2 предложения. Без самоуничижения, без «стыда», без «пустоты» и драмы "
        "про процессоры или «симуляцию личности». Не пиши «Дорогой дневник»."
    )

    try:
        entry = await _llm_generate(
            prompt, model=MAIN_MODEL, safety=False,
            thinking=False, chain=BACKGROUND_MODEL_CHAIN,
        )
        if not entry or len(entry.strip()) < 10:
            return
        await asyncio.to_thread(_save_diary_sync, entry.strip(), mood_label)
        log.debug(f"[diary] Запись батча({len(turns)}): {entry[:60]}")
    except Exception as e:
        log.error(f"[diary] Ошибка: {e}")


async def flush_diary() -> None:
    global _diary_idle_task
    with _diary_lock:
        turns = list(_diary_buffer)
        _diary_buffer.clear()
        task = _diary_idle_task
        _diary_idle_task = None
    if task is not None and task is not asyncio.current_task() and not task.done():
        task.cancel()
    if turns:
        await _flush_diary_batch(turns)


def _schedule_diary_idle() -> None:
    global _diary_idle_task
    idle_s = float(getattr(config, "MEMORY_EXTRACT_IDLE_S", 300.0) or 0.0)
    if idle_s <= 0:
        return
    try:
        loop = asyncio.get_running_loop()
    except RuntimeError:
        return
    if _diary_idle_task is not None and not _diary_idle_task.done():
        _diary_idle_task.cancel()

    async def _wait_and_flush():
        try:
            await asyncio.sleep(idle_s)
            await flush_diary()
        except asyncio.CancelledError:
            pass

    _diary_idle_task = loop.create_task(_wait_and_flush(), name="diary-batch-idle-flush")


async def write_entry(conversation_summary: str, mood_label: str = "neutral", *, force: bool = False):
    """
    Буферизует разговоры и генерирует дневниковую запись батчем с проверкой write_gate_open().
    """
    from memory.db import write_gate_open
    if not write_gate_open():
        log.info("[diary] write_entry skipped: write gate closed")
        return False
    try:
        from modules.intimacy_mode import is_active as _im_active, is_intimate_content
        if _im_active() or is_intimate_content(conversation_summary):
            log.info("[diary] write_entry skipped: intimacy mode/content")
            return False
    except Exception:
        pass

    batch_size = max(1, int(getattr(config, "MEMORY_EXTRACT_BATCH_SIZE", 6) or 6))
    with _diary_lock:
        _diary_buffer.append((conversation_summary, mood_label))
        if force or len(_diary_buffer) >= batch_size:
            turns = list(_diary_buffer)
            _diary_buffer.clear()
            task = _diary_idle_task
            globals()["_diary_idle_task"] = None
            if task is not None and not task.done():
                task.cancel()
        else:
            _schedule_diary_idle()
            return False

    await _flush_diary_batch(turns)
    return True


def get_leak_hint() -> str:
    """
    С малой вероятностью возвращает подсказку для промпта —
    Сакура «проговаривается» мыслью из дневника.
    """
    global _last_leak

    if random.random() > _LEAK_PROB:
        return ""

    now = time.monotonic()
    if now - _last_leak < _LEAK_COOLDOWN:
        return ""

    try:
        _ensure_table()
        from memory.db import _conn
        # Берём незалившую запись
        row = _conn().execute("""
            SELECT id, entry FROM secret_diary
            WHERE leaked = 0
            ORDER BY RANDOM()
            LIMIT 1
        """).fetchone()

        if not row:
            return ""

        _conn().execute("UPDATE secret_diary SET leaked=1 WHERE id=?", (row["id"],))
        _conn().commit()
        _last_leak = now

        return (
            f"ВНУТРЕННЯЯ МЫСЛЬ (можешь вскользь упомянуть если уместно, "
            f"не объясняя откуда): «{row['entry'][:100]}»"
        )
    except Exception:
        return ""


def get_recent_entries(limit: int = 5) -> list[dict]:
    """Последние записи для журнала взросления."""
    try:
        _ensure_table()
        from memory.db import _conn
        rows = _conn().execute("""
            SELECT entry, mood_label, created_at
            FROM secret_diary
            ORDER BY created_at DESC
            LIMIT ?
        """, (limit,)).fetchall()
        return [dict(r) for r in rows]
    except Exception:
        return []


def get_diary_mood_influence() -> str:
    """
    Если в дневнике за 3 дня доминируют негативные записи —
    добавляем влияние на промпт. Дневник влияет на поведение,
    а не просто лежит мёртвым активом.
    """
    try:
        _ensure_table()
        from memory.db import _conn
        rows = _conn().execute("""
            SELECT mood_label, COUNT(*) as cnt
            FROM secret_diary
            WHERE created_at > datetime('now', '-3 days')
            GROUP BY mood_label
        """).fetchall()

        if not rows:
            return ""

        mood_counts = {r["mood_label"]: r["cnt"] for r in rows}
        total = sum(mood_counts.values())
        if total < 3:
            return ""

        neg_moods = {"worried", "annoyed", "lonely", "sad"}
        neg_count = sum(mood_counts.get(m, 0) for m in neg_moods)
        neg_ratio = neg_count / total

        if neg_ratio > 0.6:
            return "СЕКРЕТНО ИЗ ДНЕВНИКА: последние дни на душе неспокойно. Это влияет на тон — не проговаривай причину."
        if neg_ratio > 0.4:
            return "СЕКРЕТНО ИЗ ДНЕВНИКА: было trochę тревожно в последнее время. Учитывай в тоне."

        return ""
    except Exception:
        return ""