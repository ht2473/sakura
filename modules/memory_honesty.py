"""
modules/memory_honesty.py — Честность памяти (бэклоги №6, №54).

№6: Ощутимое забывание — когда факт давно не запрашивался и
    имеет низкий hits, Сакура честно признаёт что «подзабыла».
    Это живость, а не баг.

№54: «Я не уверена» — когда в памяти есть противоречащие друг
     другу факты по одной теме, Сакура это замечает и не
     выбирает уверенно, а признаёт противоречие.

Интеграция:
  В personality.py / _build_system():
    from modules.memory_honesty import get_honesty_context
    honesty = get_honesty_context(query)
    if honesty:
        parts.append(honesty)

  В ask_gemini() при формировании memory_ctx:
    context = get_memory_context(query)
    honesty = get_honesty_context(query, context)
"""

import logging
import math
from datetime import date, datetime
from typing import Optional

log = logging.getLogger("sakura.memory_honesty")

# Факт считается «подзабытым» если:
FORGOTTEN_DAYS  = 60   # не запрашивался N дней
FORGOTTEN_HITS  = 3    # и у него мало обращений

# Порог противоречия: два факта по одной теме с косинусом > CONFLICT_COS
# считаются потенциально противоречивыми
CONFLICT_COS    = 0.85
CONFLICT_DELTA  = 30   # дней — факты созданы с разницей > N дней (обновление)


def _get_low_confidence_facts(vec: Optional[list[float]], limit: int = 3) -> list[dict]:
    """
    Находит факты которые Сакура могла «подзабыть»:
    давно не запрашивались и имеют мало hits.
    Только если они семантически близки к текущему запросу.

    Вектор запроса приходит готовым: эмбеддинг считается один раз
    в get_honesty_context() и переиспользуется обеими проверками.
    """
    if not vec:
        return []
    try:
        from memory.db import _semantic_search
        rows = _semantic_search(vec, 10)
        forgotten = []
        today = date.today()
        for row in rows:
            try:
                last = date.fromisoformat(row["last_access"][:10])
                days_ago = (today - last).days
            except Exception:
                days_ago = 0

            if days_ago >= FORGOTTEN_DAYS and row["hits"] <= FORGOTTEN_HITS:
                forgotten.append({
                    "text":     row["text"],
                    "category": row["category"],
                    "days_ago": days_ago,
                    "hits":     row["hits"],
                })

        return forgotten[:limit]

    except Exception as e:
        log.debug(f"[honesty] low_confidence: {e}")
        return []


def _detect_contradictions(vec: Optional[list[float]]) -> list[dict]:
    """
    Ищет пары фактов по одной теме, созданные в разное время
    (обновление информации = потенциальное противоречие).

    Вектор запроса приходит готовым — см. _get_low_confidence_facts().
    """
    if not vec:
        return []
    try:
        from memory.db import _semantic_search
        rows = _semantic_search(vec, 8, vectors=True)
        if len(rows) < 2:
            return []

        from sakura_core.object_memory import recalled_claims
        from sakura_core.reasoning import norm, scalar

        structured = [tuple(recalled_claims((row["text"],))) for row in rows]
        conflicts = []
        for i in range(len(rows)):
            for j in range(i + 1, len(rows)):
                a, b = rows[i], rows[j]
                if a["category"] != b["category"] or a["text"] == b["text"]:
                    continue
                # When both records identify their subject and attribute, similarity
                # and the calendar gap are weaker evidence than the actual values.
                explicit = bool(structured[i] and structured[j])
                if explicit and not any(
                    norm(x.name) == norm(y.name) and x.key == y.key and scalar(x.value) != scalar(y.value)
                    for x in structured[i] for y in structured[j]
                ):
                    continue
                if not explicit and float(a["vector"] @ b["vector"]) < CONFLICT_COS:
                    continue

                # Созданы в разное время (обновление)
                try:
                    date_a = datetime.fromisoformat(a["created_at"][:10]).date()
                    date_b = datetime.fromisoformat(b["created_at"][:10]).date()
                    if date_a > date_b:
                        a, b = b, a
                        date_a, date_b = date_b, date_a
                    delta = (date_b - date_a).days
                except Exception:
                    continue

                if explicit or delta >= CONFLICT_DELTA:
                    conflicts.append({
                        "older": {"text": a["text"], "date": str(date_a)},
                        "newer": {"text": b["text"], "date": str(date_b)},
                        "delta_days": delta,
                        "explicit": explicit,
                    })

        return conflicts[:2]   # максимум 2 пары

    except Exception as e:
        log.debug(f"[honesty] contradictions: {e}")
        return []


# ── Нужен ли вообще семантический поиск ──────────────────────────────
# «Честность памяти» полезна только для вопросов о том, что Сакура
# помнит или могла забыть. Для команд («Следующий трек», «Громче») она
# не даёт ничего, но стоила двух сетевых вызовов на каждый сбор промпта.
# Список намеренно широкий: лучше лишний раз поискать, чем потерять
# честное «помню смутно».

_RECALL_MARKERS = (
    "помн", "вспомн", "напомн", "запомн", "забыл", "не забуд",
    "обо мне", "про меня", "об себе", "мой ", "моя ", "мои ",
    "моей ", "моих ", "моё ", "мое ", "моему ",
    "мы говорили", "мы обсуждали", "говорили о", "обсуждали",
    "что было", "когда мы", "раньше", "в прошлый раз", "давно",
    "расскаж", "знаешь", "как меня зовут", "день рождения",
    "что я люблю", "что я говорил", "история",
)


def is_recall_query(query: str) -> bool:
    """Похож ли запрос на вопрос о памяти.

    Позитивный список: если запрос не про прошлое и не про самого
    Мастера — честности памяти в ответе взяться неоткуда.
    """
    q = (query or "").strip().lower()
    if not q:
        return False
    return any(m in q for m in _RECALL_MARKERS)


def get_honesty_context(query: str = "") -> str:
    """
    Возвращает блок для системного промпта — инструкции честности.
    Пустая строка если всё в порядке.

    Два случая:
      1. Подзабытые факты → Сакура должна признать неуверенность
      2. Противоречия → Сакура должна назвать оба варианта

    Зовём только для запросов о памяти: семантический поиск требует
    эмбеддинга (сеть, 0.4-1.5 с), и платить за него на «Громче» нечем.
    """
    if not query or len(query) < 5:
        return ""
    if not is_recall_query(query):
        log.debug(f"[honesty] не вопрос о памяти, пропускаю: {query[:40]!r}")
        return ""

    # Один эмбеддинг на обе проверки. Раньше их было два подряд —
    # с одним и тем же текстом и одним и тем же task_type.
    from memory.db import _embed
    vec = _embed(query, "RETRIEVAL_QUERY")
    if not vec:
        return ""

    lines = []

    # №6: Подзабытые факты
    forgotten = _get_low_confidence_facts(vec)
    if forgotten:
        texts = [f["text"][:60] for f in forgotten]
        lines.append(
            "ОСТОРОЖНО — СЛАБЫЕ ВОСПОМИНАНИЯ: следующие факты давно не всплывали "
            "и могут быть неточными. Если они нужны для ответа — признай что помнишь смутно, "
            "не выдавай за достоверное: " + "; ".join(texts)
        )

    # №54: Противоречия
    conflicts = _detect_contradictions(vec)
    if conflicts:
        for c in conflicts:
            label = "Разные значения свойства" if c.get("explicit") else "Похожие записи разных дат"
            lines.append(
                f"{label} в памяти. «{c['older']['text'][:50]}» ({c['older']['date']}) и "
                f"«{c['newer']['text'][:50]}» ({c['newer']['date']}). "
                "Сверь предмет, свойство, условия и период. Учти явную поправку пользователя. "
                "Уточни только если расхождение остаётся и влияет на ответ."
            )

    return "\n".join(lines) if lines else ""


def get_memory_confidence(fact_text: str) -> float:
    """
    Возвращает уверенность [0.0 .. 1.0] для конкретного факта.
    Используется для маркировки в get_memory_context().
    """
    try:
        from memory.db import _conn
        conn = _conn()
        row  = conn.execute("""
            SELECT hits, last_access FROM master_memory
            WHERE text = ? AND (expires_at IS NULL OR julianday(expires_at) > julianday('now'))
            LIMIT 1
        """, (fact_text,)).fetchone()

        if not row:
            return 0.5

        today    = date.today()
        last     = date.fromisoformat(row["last_access"][:10])
        days_ago = (today - last).days
        hits     = row["hits"]

        # Уверенность: много hits + недавно = высокая
        recency_score = math.exp(-days_ago / 30)
        hits_score    = min(1.0, hits / 20)
        return round((recency_score * 0.5 + hits_score * 0.5), 2)

    except Exception:
        return 0.5


# ── Патч get_memory_context для маркировки низкой уверенности ────────

def enrich_memory_context(raw_context: str, query: str = "") -> str:
    """
    Принимает обычный memory_context и добавляет маркер [?] к фактам
    с низкой уверенностью. Вызывать вместо get_memory_context() в промпте.

    Лёгкая версия: просто добавляет honesty_context в конец.
    """
    # При таймауте основного поиска не запускаем второй сетевой запрос.
    from memory.db import embedding_cached
    if not embedding_cached(query):
        return raw_context
    honesty = get_honesty_context(query)
    if not honesty:
        return raw_context
    return raw_context + "\n\n" + honesty if raw_context else honesty
