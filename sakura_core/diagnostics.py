"""Owner-only, on-demand summary. No prompts, device IDs or database contents."""
from __future__ import annotations

import asyncio
import math
import sqlite3
import statistics
import time
from collections import Counter
from contextlib import closing
from pathlib import Path


def _model():
    from config import MAIN_MODEL
    # Config overrides may contain a private endpoint or a credential.
    return MAIN_MODEL if MAIN_MODEL in {"gemini-3.5-flash-lite", "gemini-3.1-flash-lite",
                                         "gemini-2.5-flash", "gemini-2.5-flash-lite"} else "переопределена"


def _topics():
    from sakura_core import bridge
    router = bridge._router  # Never initialize a router or load weights for a report.
    search = getattr(router, "_topic_search", None)
    if router is None:
        return "роутер ещё не запущен"
    if search is None:
        return "E5 не установлена"
    status = "ошибка" if search._disabled else ("загружена" if search._model is not None else "ожидание")
    return (f"E5 {status}, Navec {'+' if search._nouns is not None else '−'}, "
            f"Taiga {'+' if search._concepts is not None else '−'}, "
            f"тайм-аутов с запуска {search.timeouts}")


def _audio():
    from sakura_core.turn_timing import recent_audio
    turns = list(recent_audio)
    values = sorted(ms for cancelled, ms in turns if not cancelled and ms is not None
                    and math.isfinite(ms) and ms >= 0)
    n = len(values)
    cancelled = sum(c for c, _ in turns)
    info = f"из {len(turns)} ходов с аудио {n}, отменено {cancelled}, без отметки {len(turns)-n-cancelled}"
    if n:
        info += f", первый пакет p50 {statistics.median(values):.0f} / p95 {values[math.ceil(.95*n)-1]:.0f} мс"
    return info


def _agents():
    from modules import state
    from sakura_core import proto_devices
    kinds = Counter(proto_devices._kind(d, proto_devices._devices.get(d, {}).get("kind"))
                    for d in tuple(state.connected_devices) if not proto_devices._bye(d))
    return (f"ПК {kinds['pc']}, телефоны {kinds['phone']}, часы {kinds['watch']}, "
            f"прочие {sum(kinds.values()) - kinds['pc'] - kinds['phone'] - kinds['watch']}")


def _commands():
    from modules import state
    now = time.monotonic()
    outcomes = Counter(c.get("plan_outcome", c.get("status")) for c in state._pending_commands.values()
                       if 0 <= now - c.get("ts", 0) <= 300)
    return (f"в буфере {sum(outcomes.values())}, ожидают {outcomes['sent']}, "
            f"ошибок {outcomes['failed']}, без подтверждения {outcomes['unknown']}")


def _memory():
    from memory import db
    path = Path(db.DB_PATH).resolve().as_uri() + "?mode=ro"
    with closing(sqlite3.connect(path, uri=True, timeout=.05)) as conn:
        total, indexed = conn.execute(
            "SELECT count(*), count(embedding_blob) FROM master_memory "
            "WHERE expires_at IS NULL OR julianday(expires_at)>julianday('now')").fetchone()
    return f"активных записей {total}, со встроенным вектором {indexed}"


def _budget():
    from sakura_core import spending
    if spending.ledger is None:
        return "учёт не запущен"
    amount, limit, calls, pending = spending.ledger.totals()
    return (f"оценка с резервами {amount/1e6:.4f} из {limit/1e6:.2f} USD, "
            f"вызовов {calls}, без сверки {pending}")


def _section(name, read):
    try:
        return f"{name} — {read()}"
    except Exception:
        # Even exception text can contain paths, credentials or message content.
        return f"{name} — данные недоступны"


async def report():
    lines = ["Сакура • диагностика", _section("Основная модель в настройках", _model),
             _section("Поиск темы", _topics),
             _section("Голос", _audio), _section("Прямые подключения", _agents),
             _section("Команды за 5 мин", _commands)]
    for name, read in (("Память", _memory), ("API за месяц UTC", _budget)):
        try:
            lines.append(await asyncio.wait_for(asyncio.to_thread(_section, name, read), timeout=1))
        except asyncio.TimeoutError:
            lines.append(f"{name} — нет ответа")
    return "\n".join(lines)
