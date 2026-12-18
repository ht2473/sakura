"""quiz_search — быстрый веб-поиск фактов и точных терминов для решателя тестов.

Использует уже настроенные поставщики поиска Сакуры (SearXNG на VPS + Parallel):
- Строит 2 целевых запроса без траты LLM-квот:
  1) очищенная точная формулировка вопроса (для поиска дословных методичек/тестов);
  2) предмет + ключевые слова вопроса + характерные варианты/строки.
- Ранжирует сниппеты по совпадению слов с вопросом и приоритету учебных источников.
- При необходимости (text/blanks/пересдача) дочитывает лучший источник (pages.read)
  и вырезает окно вокруг совпавших терминов.
- Кэширует результаты по question_hash в памяти процесса.
"""

from __future__ import annotations

import asyncio
import hashlib
import logging
import re
from urllib.parse import urlparse

import config

log = logging.getLogger("sakura.quiz_search")

SEARCH_TIMEOUT_S = 6.0
READ_TIMEOUT_S = 3.5
MAX_SNIPPETS = 6
MAX_CONTEXT_CHARS = 2400
_CACHE_MAX = 300
_cache: dict[str, dict] = {}

_NOISE_PREFIX_RE = re.compile(
    r"^(?:вопрос\s*№?\s*\d+[.:)]?\s*|задание\s*№?\s*\d+[.:)]?\s*|"
    r"выберите\s+(?:один|все|правильн\w+|верн\w+)(?:\s+ответ\w*|\s+вариант\w*)*[.:]?\s*|"
    r"установите\s+соответстви\w*(?:\s+между[^.:]*)?[.:]?\s*|"
    r"расположите\s+в\s+(?:правильном\s+)?порядк\w*[^.:]*[.:]?\s*|"
    r"вставьте\s+пропущенн\w*\s+слов\w*[.:]?\s*|"
    r"дополните\s+(?:предложение|утверждение|фразу)[.:]?\s*|"
    r"укажите\s+(?:все\s+)?(?:верн\w+|правильн\w+)\s+(?:ответ\w*|утвержден\w*)[.:]?\s*)+",
    re.IGNORECASE,
)
_BLANK_RE = re.compile(r"\[___\d+___\]|_{2,}|\.{3,}|…")
_WORD_RE = re.compile(r"[а-яёa-z0-9]{3,}", re.IGNORECASE)
_STOP_WORDS = frozenset({
    "это", "как", "что", "или", "для", "при", "его", "она", "они", "все", "всех",
    "какой", "какая", "какие", "какое", "который", "которая", "которые", "между",
    "является", "называется", "относится", "выберите", "укажите", "вставьте",
    "соответствие", "порядке", "правильный", "верный", "ответ", "вопрос", "метод",
    "методы", "система", "системы", "данных", "анализа", "модель", "модели",
})
_EDU_DOMAINS = (
    "studopedia", "studfile", "infopedia", "studwood", "spravochnick",
    "cyberleninka", "wikipedia.org", "lektsii", "vuzlit", "znanium",
    "megalektsii", "helpiks", "refdb", "studme", "economy-ru", "grandars",
    "muiv", "eios", "test", "otvet",
)


def _norm_ru(text: str) -> str:
    return " ".join(str(text or "").lower().replace("ё", "е").split())


def _words(text: str) -> set[str]:
    return {w for w in _WORD_RE.findall(_norm_ru(text)) if w not in _STOP_WORDS}


def _clean_question_text(text: str) -> str:
    s = " ".join(str(text or "").split())
    s = _NOISE_PREFIX_RE.sub("", s).strip()
    s = _BLANK_RE.sub(" ", s)
    return " ".join(s.split())


def _cache_key(question: dict, deep: bool) -> str:
    raw = "|".join([
        str(question.get("kind") or ""),
        _norm_ru(question.get("text") or "")[:400],
        "deep" if deep else "fast",
    ])
    return hashlib.sha1(raw.encode("utf-8")).hexdigest()[:16]


def build_queries(question: dict, context: dict | None = None) -> list[str]:
    """Построить 1–2 точных поисковых запроса по вопросу теста без вызова LLM."""
    qtext = _clean_question_text(question.get("text") or "")
    kind = str(question.get("kind") or "").lower()
    course = ""
    if isinstance(context, dict) and context.get("course"):
        # Убираем служебные хвосты вроде "/Магистр [77179]"
        course = re.sub(r"[/\[(\d].*$", "", str(context["course"])).strip()[:70]

    # Характерные строки/варианты (особенно полезны для match/order с коротким заголовком)
    extras: list[str] = []
    for r in (question.get("rows") or [])[:4]:
        if isinstance(r, dict):
            t = str(r.get("text") or r.get("name") or "").strip()
            if t and not re.match(r"^пропуск\s+\d+$", t, re.I):
                extras.append(t[:70])
    if not extras:
        for o in (question.get("options") or [])[:4]:
            if isinstance(o, dict):
                t = str(o.get("text") or o.get("name") or "").strip()
                # Числовые варианты не тащим в текстовый поиск
                if t and len(t) >= 4 and not re.fullmatch(r"[-−+\d.,\s%]+", t):
                    extras.append(t[:60])

    queries: list[str] = []
    if len(qtext) >= 18:
        # Запрос 1: максимально близкая к оригиналу формулировка вопроса
        q1 = qtext[:160]
        queries.append(q1)
    elif extras:
        queries.append(" ".join([qtext, *extras[:3]]).strip()[:160])

    # Запрос 2: предмет/ключевые термины + характерные строки/варианты
    if kind in ("match", "order") and extras:
        q2_parts = [p for p in (qtext[:80], " ".join(extras[:3])) if p]
        q2 = " ".join(q2_parts).strip()[:170]
        if q2 and q2 not in queries:
            queries.append(q2)
    elif course and qtext:
        q2 = f"{qtext[:110]} {course}".strip()[:170]
        if q2 not in queries:
            queries.append(q2)
    elif extras and qtext:
        q2 = f"{qtext[:100]} {extras[0]}".strip()[:170]
        if q2 not in queries:
            queries.append(q2)

    return [q for q in queries if len(q) >= 8][:2]


def _score_item(item: dict, q_words: set[str], opt_words: set[str]) -> float:
    blob = f"{item.get('title') or ''} {item.get('text') or ''}"
    bw = _words(blob)
    if not bw:
        return 0.0
    q_hit = len(q_words & bw) / max(1, len(q_words)) if q_words else 0.0
    o_hit = len(opt_words & bw) / max(1, min(len(opt_words), 8)) if opt_words else 0.0
    host = urlparse(str(item.get("url") or "")).netloc.lower()
    edu_bonus = 0.18 if any(d in host for d in _EDU_DOMAINS) else 0.0
    return q_hit * 1.4 + o_hit * 0.6 + edu_bonus


def _extract_window(full_text: str, q_words: set[str], *, limit: int = 900) -> str:
    """Вырезать наиболее релевантный фрагмент дочитанной страницы вокруг ключевых слов."""
    if not full_text:
        return ""
    if len(full_text) <= limit:
        return full_text
    low = _norm_ru(full_text)
    best_pos, best_score = 0, -1
    step = 200
    for pos in range(0, max(1, len(low) - limit + 1), step):
        chunk = low[pos:pos + limit]
        score = sum(1 for w in q_words if w in chunk)
        if score > best_score:
            best_score = score
            best_pos = pos
    return full_text[best_pos:best_pos + limit].strip()


async def search_for_question(question: dict, *, context: dict | None = None,
                              deep: bool = False, timeout: float = SEARCH_TIMEOUT_S) -> str:
    """Найти справочные выдержки по вопросу теста через SearXNG / Parallel.

    Возвращает компактный текст справки (или пустую строку при отключённом/пустом поиске).
    Никогда не бросает исключений наружу — сбой поиска не мешает решателю.
    """
    if not getattr(config, "QUIZ_WEB_SEARCH", True):
        return ""
    queries = build_queries(question, context=context)
    if not queries:
        return ""

    ck = _cache_key(question, deep)
    if ck in _cache:
        return _cache[ck]["text"]

    from sakura_core.search import pages, providers

    # Приоритетно опрашиваем SearXNG (быстрый локальный на VPS); если подключён Parallel — тоже в пуле
    t_lim = float(getattr(config, "QUIZ_SEARCH_TIMEOUT", timeout) or timeout)
    try:
        items = await providers.fetch_all(queries, objective=queries[0], timeout=t_lim)
    except Exception as e:  # noqa: BLE001 — сбой поиска не ломает тест
        log.info(f"[quiz-search] вопрос {question.get('index')}: сбой поиска ({type(e).__name__})")
        return ""
    if not items:
        return ""

    q_words = _words(_clean_question_text(question.get("text") or ""))
    opt_parts = [str(o.get("text") or o.get("name") or "") for o in (question.get("options") or []) if isinstance(o, dict)]
    opt_parts += [str(r.get("text") or r.get("name") or "") for r in (question.get("rows") or []) if isinstance(r, dict)]
    opt_words = _words(" ".join(opt_parts))

    scored = sorted(
        ((_score_item(it, q_words, opt_words), it) for it in items),
        key=lambda x: x[0], reverse=True,
    )
    top = [it for sc, it in scored[:MAX_SNIPPETS] if sc > 0.05] or [it for _, it in scored[:3]]

    # Дочитываем лучшую страницу для text/blanks/deep (чтобы увидеть точный термин в контексте!)
    page_excerpt = ""
    kind = str(question.get("kind") or "").lower()
    want_read = deep or kind in ("text", "blanks", "match", "order")
    if want_read and top:
        best_url = top[0].get("url") or ""
        if best_url and not best_url.lower().endswith((".pdf", ".doc", ".docx", ".ppt", ".pptx")):
            try:
                raw_txt, _ = await asyncio.wait_for(pages.read(best_url), timeout=READ_TIMEOUT_S)
                if raw_txt:
                    page_excerpt = _extract_window(raw_txt, q_words | opt_words, limit=950)
            except Exception:  # noqa: BLE001 — дочитка опциональна
                pass

    lines = []
    for it in top[:MAX_SNIPPETS]:
        title = str(it.get("title") or "").strip()[:90]
        snippet = str(it.get("text") or "").strip()[:320]
        if snippet:
            lines.append(f"- [{title}] {snippet}" if title else f"- {snippet}")
    if page_excerpt:
        lines.append(f"- [Выдержка из лучшего источника] {page_excerpt}")

    out = "\n".join(lines)[:MAX_CONTEXT_CHARS]
    if len(_cache) >= _CACHE_MAX:
        _cache.clear()
    _cache[ck] = {"text": out}
    log.info(f"[quiz-search] вопрос {question.get('index')}: найдено {len(top)} ист., "
             f"справка {len(out)} симв" + (" (+страница)" if page_excerpt else ""))
    return out


def clear_cache() -> None:
    _cache.clear()
