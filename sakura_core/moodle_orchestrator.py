"""moodle_orchestrator — детерминированный обход ЛК Moodle (e.muiv.ru) и мульти-тест.

Решает три задачи без расхода LLM-квот Gemma на рутинную навигацию:
1. Изоляция попыток (sync_attempt): смена attempt_id сбрасывает task.answers/quiz
   в архив task.quiz_history — второй тест/пересдача не пропускает вопросы 1..N.
2. Конечный автомат кампании ЛК: /my/ → /course/view.php → /mod/quiz/view.php →
   attempt.php → summary.php → review.php → проверка целевого балла (85%+) →
   автопересдача (если < 85% и остались попытки) → следующий тест/курс.
3. Слепая пересдача (attempt_memory): запоминает по хэшу вопроса прошлый ответ,
   уверенность и согласие моделей (31b ↔ 26b); если Moodle не показывает ошибки
   и тест набрал < 85%, на следующей попытке подсвечивает решателю именно
   неуверенные/спорные вопросы.
"""

from __future__ import annotations

import hashlib
import logging
import re
from urllib.parse import parse_qs, urlparse

import config
from sakura_core import browser_task as bt

log = logging.getLogger("sakura.moodle_orch")

_TARGET_RE = re.compile(r"(?:на|до|>=|≥|от|минимум)\s*(\d{2,3})\s*(?:\+|%|балл|проц)?", re.IGNORECASE)
_LK_SCOPE_RE = re.compile(
    r"(?:весь\s+лк|всему\s+лк|в\s+лк|личн\w*\s+кабинет|все\s+курс|всем\s+курсам|"
    r"эиос|e\.muiv|все\s+тест)",
    re.IGNORECASE,
)
_COURSE_SCOPE_RE = re.compile(
    r"все\s+тест\w*\s+(?:в|по|на|из)\s+(?:этом\s+|данном\s+)?курс",
    re.IGNORECASE,
)
_FINISH_RE = re.compile(
    r"заверш|закончить|finish|сдать|отправить\s+(?:тест|ответ)|"
    r"submit\s+(?:test|quiz|answers)|end\s+(?:test|quiz)",
    re.IGNORECASE,
)


def detect_campaign_spec(goal: str) -> dict | None:
    """Определить параметры кампании обхода ЛК по цели Мастера, иначе None."""
    text = (goal or "").strip()
    if not text:
        return None
    m_target = _TARGET_RE.search(text)
    target = float(config.QUIZ_TARGET_SCORE)
    if m_target:
        val = float(m_target.group(1))
        if 10.0 <= val <= 100.0:
            target = val
    if _COURSE_SCOPE_RE.search(text):
        return {"scope": "course", "target_score": target}
    if _LK_SCOPE_RE.search(text):
        return {"scope": "lk", "target_score": target}
    if m_target and re.search(r"тест|quiz|попыт|пересда", text, re.IGNORECASE):
        return {"scope": "quiz", "target_score": target}
    return None


def attempt_key(url: str) -> str:
    """Ключ попытки Moodle: attempt=<id> (единый для всех страниц попытки)."""
    if not url:
        return ""
    try:
        p = urlparse(url)
        qs = parse_qs(p.query)
        if qs.get("attempt"):
            return f"attempt:{qs['attempt'][0]}"
        if qs.get("cmid"):
            return f"cmid:{qs['cmid'][0]}"
        if qs.get("id"):
            return f"{p.path}?id={qs['id'][0]}"
        return f"{p.netloc}{p.path}"
    except Exception:
        return url


def canonical_url(url: str) -> str:
    """Нормализованный URL курса/теста без якоря и лишних параметров."""
    if not url:
        return ""
    try:
        p = urlparse(url)
        qs = parse_qs(p.query)
        if p.path.endswith(("/course/view.php", "/mod/quiz/view.php")) and qs.get("id"):
            return f"{p.scheme}://{p.netloc}{p.path}?id={qs['id'][0]}"
        return f"{p.scheme}://{p.netloc}{p.path}" + (f"?{p.query}" if p.query else "")
    except Exception:
        return url


def _norm(text: str) -> str:
    return " ".join(str(text or "").lower().split())


def question_hash(question: dict) -> str:
    """Устойчивый к перемешиванию хэш вопроса (текст + отсортированные варианты/строки)."""
    qtext = _norm(question.get("text") or "")
    opts = sorted(_norm(o.get("text") or o.get("name") or "") for o in question.get("options") or [] if isinstance(o, dict))
    rows = sorted(_norm(r.get("text") or r.get("name") or "") for r in question.get("rows") or [] if isinstance(r, dict))
    fields = sorted(_norm(f.get("label") or "") for f in question.get("fields") or [] if isinstance(f, dict))
    payload = "|".join([str(question.get("kind") or ""), qtext, ";".join(opts), ";".join(rows), ";".join(fields)])
    return hashlib.sha1(payload.encode("utf-8")).hexdigest()[:12]


# ── изоляция мульти-тестов (всегда активна) ──────────────────────────

def sync_attempt(task: bt.BrowserTask, cur_url: str) -> bool:
    """Сбросить буфер ответов при переходе к новому тесту или новой попытке.

    Предотвращает коллизию индексов 1..N между разными тестами/попытками в одной задаче.
    """
    if "/mod/quiz/attempt.php" not in (cur_url or ""):
        return False
    key = attempt_key(cur_url)
    prev = task.quiz.get("attempt_key")
    if not key or not prev or key == prev:
        if key and not prev and task.quiz:
            task.quiz["attempt_key"] = key
        return False
    # Новый attempt_id — архивируем прошлую попытку и очищаем текущее состояние теста
    if task.answers:
        task.quiz_history.append({
            "attempt_key": prev,
            "url": task.quiz.get("url") or "",
            "answers": list(task.answers),
            "labels": dict(task.quiz.get("labels") or {}),
        })
        # Ограничим архив 100 попытками, чтобы чекпоинт не раздувался
        del task.quiz_history[:-100]
    task.answers = []
    task.reasoning.clear()
    task.quiz = {"attempt_key": key, "labels": {}}
    for k in ("finish_checked", "finish_action", "final_check",
              "scrolled_bottom", "waited_next", "waited_next_cnt", "waited_next_url",
              "reloaded_url", "reloaded_cnt", "stale_reloads", "stale_url"):
        task.pending.pop(k, None)
    log.info("[moodle] %s: новая попытка %s (архивирована %s)", task.task_id, key, prev)
    return True


# ── память попыток для слепой пересдачи ──────────────────────────────

def _current_quiz_url(task: bt.BrowserTask) -> str:
    cur = (task.campaign or {}).get("current_quiz")
    if isinstance(cur, dict) and cur.get("url"):
        return cur["url"]
    return canonical_url(task.pending.get("moodle_quiz_url") or "")


def record_attempt_memory(task: bt.BrowserTask, question: dict, solve_result: dict,
                          label: str) -> None:
    """Сохранить метаданные ответа решателя для возможной слепой пересдачи."""
    camp = task.campaign
    if not camp or not camp.get("active"):
        return
    qurl = _current_quiz_url(task)
    if not qurl:
        return
    mem = camp.setdefault("attempt_memory", {}).setdefault(qurl, {})
    qh = question_hash(question)
    akey = task.quiz.get("attempt_key") or ""
    entry = mem.get(qh) or {"history": []}
    rec = {
        "attempt_key": akey,
        "label": (label or "")[:200],
        "confidence": int(solve_result.get("confidence", 80) or 80),
        "agreed": bool(solve_result.get("agreed", True)),
        "alt_label": str(solve_result.get("alt_label") or "")[:200],
        "score_pct": None,
    }
    # Обновляем запись для этой же попытки или добавляем новую
    hist = [h for h in entry.get("history") or [] if h.get("attempt_key") != akey]
    hist.append(rec)
    entry["history"] = hist[-5:]
    mem[qh] = entry


def mark_attempt_score(task: bt.BrowserTask, quiz_url: str, score_pct: float | None) -> None:
    """Проставить итоговый балл попытки всем записям этой попытки в attempt_memory."""
    if score_pct is None or not task.campaign:
        return
    mem = (task.campaign.get("attempt_memory") or {}).get(quiz_url)
    if not isinstance(mem, dict):
        return
    for entry in mem.values():
        for h in entry.get("history") or []:
            if h.get("score_pct") is None:
                h["score_pct"] = round(float(score_pct), 2)


def build_retry_hint(task: bt.BrowserTask, question: dict) -> dict | None:
    """Подсказка для слепой пересдачи (когда ошибки не показывают).

    Возвращает данные для промпта только если вопрос уже встречался в попытке
    с баллом ниже target_score И имел низкую уверенность или разногласие моделей.
    """
    camp = task.campaign
    if not camp or not camp.get("active"):
        return None
    qurl = _current_quiz_url(task)
    if not qurl:
        return None
    entry = ((camp.get("attempt_memory") or {}).get(qurl) or {}).get(question_hash(question))
    if not entry:
        return None
    target = float(camp.get("target_score", config.QUIZ_TARGET_SCORE))
    cur_key = task.quiz.get("attempt_key") or ""
    past = [h for h in entry.get("history") or [] if h.get("attempt_key") != cur_key]
    if not past:
        return None
    last = past[-1]
    score = last.get("score_pct")
    if score is not None and score >= target:
        return None
    conf = int(last.get("confidence", 80) or 80)
    agreed = bool(last.get("agreed", True))
    kind = str(question.get("kind") or "").lower()
    # На слепой пересдаче (при score < target) бережём только железный консенсус;
    # спорные и точные текстовые/сопоставления с conf < 95 перепроверяем с глубоким веб-поиском.
    safe_conf = 95 if kind in ("text", "blanks", "match", "order") else 92
    if agreed and conf >= safe_conf:
        return None
    return {
        "prev_score": score,
        "target_score": target,
        "prev_answers": [h.get("label") for h in past if h.get("label")],
        "prev_confidence": conf,
        "prev_agreed": agreed,
        "prev_alt": last.get("alt_label") or "",
    }


def quiz_context(task: bt.BrowserTask) -> dict:
    """Текущий контекст дисциплины и теста для передачи в quiz_solver."""
    ctx = dict(task.pending.get("moodle_ctx") or {})
    cur = (task.campaign or {}).get("current_quiz") or {}
    if cur.get("course_name") and not ctx.get("course"):
        ctx["course"] = cur["course_name"]
    if cur.get("name") and not ctx.get("quiz"):
        ctx["quiz"] = cur["name"]
    return {k: v for k, v in ctx.items() if v}


# ── управление кампанией ЛК ──────────────────────────────────────────

def ensure_campaign(task: bt.BrowserTask, obs: dict) -> dict | None:
    """Активировать кампанию обхода ЛК, если цель этого требует."""
    if task.campaign.get("active"):
        return task.campaign
    spec = detect_campaign_spec(task.goal)
    if spec is None:
        return None
    moodle = obs.get("moodle") if isinstance(obs.get("moodle"), dict) else None
    cur_url = str(obs.get("url") or "")
    if moodle is None and not any(x in cur_url for x in ("/mod/quiz/", "/course/view.php", "/my/", "e.muiv.ru")):
        return None
    task.campaign = {
        "active": True,
        "scope": spec["scope"],
        "target_score": spec["target_score"],
        "course_queue": [],
        "courses_done": [],
        "quiz_queue": [],
        "quizzes_done": [],
        "current_course": None,
        "current_quiz": None,
        "results": [],
        "attempt_memory": {},
        "root_url": cur_url,
    }
    log.info("[moodle] %s: старт кампании scope=%s target=%.0f%%",
             task.task_id, spec["scope"], spec["target_score"])
    return task.campaign


def _record_result(camp: dict, *, course: str, quiz: str, url: str,
                   score_pct: float | None, status: str, attempts: int) -> None:
    """Записать итог по тесту (обновляет существующую запись по URL)."""
    res = camp.setdefault("results", [])
    item = {
        "course": course or "—",
        "quiz": quiz or "Тест",
        "url": url,
        "score_pct": round(score_pct, 1) if score_pct is not None else None,
        "status": status,
        "attempts": attempts,
    }
    for i, r in enumerate(res):
        if r.get("url") == url:
            res[i] = item
            break
    else:
        res.append(item)
    if url and url not in camp.setdefault("quizzes_done", []):
        camp["quizzes_done"].append(url)


def format_campaign_summary(task: bt.BrowserTask) -> str:
    """Краткий человеческий отчёт по всем тестам кампании."""
    camp = task.campaign or {}
    results = camp.get("results") or []
    target = camp.get("target_score", config.QUIZ_TARGET_SCORE)
    if not results:
        return f"Обход ЛК завершён (цель {target:.0f}%+): доступных тестов не найдено."
    passed = [r for r in results if r["status"] in ("passed", "already_passed")]
    newly = [r for r in results if r["status"] == "passed"]
    below = [r for r in results if r["status"] == "exhausted"]
    locked = [r for r in results if r["status"] == "locked"]
    lines = [
        f"Обход ЛК завершён (цель {target:.0f}%+): "
        f"всего {len(results)}, ≥{target:.0f}% — {len(passed)} (решено сейчас: {len(newly)}), "
        f"ниже цели / попытки кончились — {len(below)}, закрыто — {len(locked)}."
    ]
    icons = {"passed": "✅", "already_passed": "☑️", "exhausted": "⚠️", "locked": "🔒", "failed": "❌"}
    for r in results[:40]:
        sc = f"{r['score_pct']}%" if r["score_pct"] is not None else "—"
        ic = icons.get(r["status"], "•")
        lines.append(f"{ic} [{r['course'][:35]}] {r['quiz'][:55]}: {sc} ({r['status']})")
    if len(results) > 40:
        lines.append(f"… и ещё {len(results) - 40} тестов")
    return "\n".join(lines)


def _goto_action(task: bt.BrowserTask, obs: dict, url: str, note: str) -> dict:
    """Перейти на URL в текущей вкладке (не открывая новых вкладок)."""
    return {"tool": "tabs_navigate", "args": {"url": url}, "note": note[:bt.NOTE_MAX]}


def _hard_reload_once(task: bt.BrowserTask, cur_url: str, note: str, *, max_reloads: int = 1) -> dict | None:
    """Сделать Ctrl+F5 (bypass_cache=True) на текущей вкладке до max_reloads раз на URL."""
    prev_url = task.pending.get("hard_reload_url")
    cnt = int(task.pending.get("hard_reload_cnt", 0)) if prev_url == cur_url else 0
    if cnt >= max_reloads:
        return None
    task.pending["hard_reload_url"] = cur_url
    task.pending["hard_reload_cnt"] = cnt + 1
    return {"tool": "tabs_reload", "args": {"bypass_cache": True}, "note": note[:bt.NOTE_MAX]}


def _enqueue_quizzes(camp: dict, raw_quizzes: list, *, default_course: str, target: float) -> int:
    """Добавить тесты в quiz_queue, сразу отсеяв закрытые, с 0 попыток и уже сданные >= target."""
    known_q = set(camp.get("quizzes_done") or []) | {
        q.get("url") for q in camp.get("quiz_queue") or []
    }
    added = 0
    for q in raw_quizzes or []:
        u = canonical_url(q.get("url") or "")
        if not u or u in known_q:
            continue
        c_name = q.get("course_name") or default_course or "Курс"
        q_name = q.get("name") or "Тест"
        score = q.get("score_pct")
        left = q.get("attempts_left")
        if score is not None and float(score) >= target:
            _record_result(camp, course=c_name, quiz=q_name, url=u,
                           score_pct=float(score), status="already_passed", attempts=1)
            known_q.add(u)
            continue
        if left is not None and int(left) <= 0:
            _record_result(camp, course=c_name, quiz=q_name, url=u,
                           score_pct=float(score) if score is not None else None,
                           status="exhausted", attempts=1)
            known_q.add(u)
            continue
        if q.get("locked"):
            _record_result(camp, course=c_name, quiz=q_name, url=u,
                           score_pct=None, status="locked", attempts=0)
            known_q.add(u)
            continue
        camp.setdefault("quiz_queue", []).append({"url": u, "name": q_name, "course_name": c_name})
        known_q.add(u)
        added += 1
    return added


def _next_target(task: bt.BrowserTask, obs: dict) -> dict:
    """Следующий тест из очереди, иначе следующий курс, иначе done."""
    camp = task.campaign
    camp["current_quiz"] = None
    # 1. Следующий тест текущего курса / дашборда
    while camp.get("quiz_queue"):
        nxt = camp["quiz_queue"].pop(0)
        url = canonical_url(nxt.get("url") or "")
        if not url or url in camp.get("quizzes_done", []):
            continue
        camp["current_quiz"] = {
            "url": url,
            "name": nxt.get("name") or "Тест",
            "course_name": nxt.get("course_name") or (camp.get("current_course") or {}).get("name") or "",
            "attempts_tried": 0,
            "best_pct": None,
            "last_pct": None,
        }
        return _goto_action(task, obs, url, f"Открываю тест: {camp['current_quiz']['name'][:80]}")
    # 2. Следующий курс (только в scope == "lk")
    if camp.get("scope") == "lk":
        while camp.get("course_queue"):
            crs = camp["course_queue"].pop(0)
            url = canonical_url(crs.get("url") or "")
            if not url or url in camp.get("courses_done", []):
                continue
            camp["current_course"] = {"url": url, "name": crs.get("name") or "Курс"}
            return _goto_action(task, obs, url, f"Открываю курс: {camp['current_course']['name'][:80]}")
    # 2b. Если кампания стартовала прямо изнутри теста — вернёмся на курс (или /my/) собрать остальные
    fb_course = camp.pop("fallback_course_url", None)
    if fb_course and fb_course not in camp.get("courses_done", []) and camp.get("scope") in ("course", "lk"):
        return _goto_action(task, obs, fb_course, "Перехожу в курс за остальными тестами")
    fb_root = camp.pop("fallback_lk_url", None)
    if fb_root and camp.get("scope") == "lk" and not camp.get("dashboard_scanned"):
        return _goto_action(task, obs, fb_root, "Перехожу в ЛК (/my/) за остальными курсами и тестами")
    # 3. Всё пройдено!
    summary = format_campaign_summary(task)
    return {"tool": "done", "args": {"summary": summary}, "note": "Обход ЛК завершён"}


# ── шаг автомата ─────────────────────────────────────────────────────

def _attempt_fast_action(task: bt.BrowserTask, obs: dict, cur_url: str,
                         quiz_solved: bool, moodle: dict | None,
                         auto_finish: bool) -> dict | None:
    """Детерминированный шаг на /mod/quiz/attempt.php (0 LLM на чтение/переходы)."""
    if "/mod/quiz/attempt.php" not in cur_url:
        return None
    ai = (moodle or {}).get("attempt_info") or {}
    if ai.get("confirm_ref"):
        return {"tool": "page_act", "args": {"ref": ai["confirm_ref"], "action": "click"},
                "note": "Подтверждаю диалог на странице теста"}
    last_tool = task.steps[-1].get("tool") if task.steps else None
    if task.quiz.get("url") != cur_url and last_tool != "page_questions":
        return {"tool": "page_questions", "args": {}, "note": "Читаю вопросы со страницы"}
    if not quiz_solved:
        return None
    # 1. Кнопка «Следующая страница» (из moodle.attempt_info или из elements)
    if ai.get("next_ref"):
        return {"tool": "page_act", "args": {"ref": ai["next_ref"], "action": "click"},
                "note": "Перехожу на следующую страницу"}
    els = [e for e in obs.get("elements") or [] if isinstance(e, dict)]
    next_any = next((e for e in els
                     if " ".join(str(e.get("name") or "").lower().split())
                     in ("следующая страница", "next page")), None)
    if next_any and next_any.get("enabled") is not False and next_any.get("ref"):
        return {"tool": "page_act", "args": {"ref": next_any["ref"], "action": "click"},
                "note": "Перехожу на следующую страницу"}
    # 2. Кнопка «Закончить попытку» (в кампании жмём автоматически, 0 LLM; вне кампании — отдаём навигатору без Ctrl+F5)
    if next_any is None:
        if ai.get("finish_ref"):
            if auto_finish:
                return {"tool": "page_act", "args": {"ref": ai["finish_ref"], "action": "click"},
                        "note": "Завершаю попытку теста"}
            return None
        finish_el = next((e for e in els
                          if e.get("role") == "button"
                          and e.get("enabled") is not False and e.get("ref")
                          and _FINISH_RE.search(str(e.get("name") or ""))), None)
        if finish_el:
            if auto_finish:
                return {"tool": "page_act", "args": {"ref": finish_el["ref"], "action": "click"},
                        "note": "Завершаю попытку теста"}
            return None
        if task.pending.get("scrolled_bottom") != cur_url:
            task.pending["scrolled_bottom"] = cur_url
            return {"tool": "page_scroll", "args": {"direction": "bottom"},
                    "note": "Прокручиваю страницу вниз в поисках кнопки перехода"}
    page_idxs = set(task.quiz.get("page_idxs") or ())
    has_failed = any(a.get("status") == "failed" for a in task.answers if a.get("index") in page_idxs)
    if not has_failed and next_any is not None:
        w_cnt = int(task.pending.get("waited_next_cnt", 0)) if task.pending.get("waited_next_url") == cur_url else 0
        if w_cnt < 4:
            task.pending["waited_next_url"] = cur_url
            task.pending["waited_next_cnt"] = w_cnt + 1
            if w_cnt in (0, 2):
                return {"_wait": 2 if w_cnt == 0 else 3}
            return {"tool": "page_observe", "args": {},
                    "note": "Проверяю разблокировку кнопки перехода после паузы"}
    if not has_failed:
        prev_url = task.pending.get("reloaded_url")
        cnt = int(task.pending.get("reloaded_cnt", 0)) if prev_url == cur_url else 0
        if cnt < 2:
            task.pending["reloaded_url"] = cur_url
            task.pending["reloaded_cnt"] = cnt + 1
            task.pending.pop("waited_next_cnt", None)
            if page_idxs:
                task.answers = [a for a in task.answers if a.get("index") not in page_idxs]
            task.quiz.pop("url", None)
            return {"tool": "tabs_reload", "args": {"bypass_cache": True},
                    "note": f"Делаю Ctrl+F5 ({cnt + 1}/2): кнопка перехода пропала или недоступна"}
    return None


def step(task: bt.BrowserTask, obs: dict, cur_url: str, quiz_solved: bool) -> dict | None:
    """Главный шаг Moodle-оркестратора. Возвращает action, {_pause: ...}, или None (дальше навигатор)."""
    moodle = obs.get("moodle") if isinstance(obs.get("moodle"), dict) else None
    if moodle:
        ctx = task.pending.setdefault("moodle_ctx", {})
        if moodle.get("course_title"):
            ctx["course"] = moodle["course_title"]
        if moodle.get("quiz_title"):
            ctx["quiz"] = moodle["quiz_title"]
        if moodle.get("page") == "quiz_view":
            task.pending["moodle_quiz_url"] = canonical_url(cur_url)

    camp = ensure_campaign(task, obs)
    if not camp or not camp.get("active"):
        return _attempt_fast_action(task, obs, cur_url, quiz_solved, moodle, auto_finish=False)

    if not moodle:
        # Fallback на attempt.php даже если расширение старое (без obs.moodle)
        return _attempt_fast_action(task, obs, cur_url, quiz_solved, None, auto_finish=True)

    page = moodle.get("page")
    target = float(camp.get("target_score", config.QUIZ_TARGET_SCORE))

    # 1. Страница входа — пауза, чтобы Мастер залогинился
    if page == "login":
        return {"_pause": ("auth", "Нужен вход в ЛК вуза. Войди в браузере и скажи «готово» — продолжу обход.")}

    # 2. Дашборд / список курсов (/my/)
    if page in ("dashboard", "other"):
        if camp.get("scope") == "lk":
            camp["dashboard_scanned"] = True
            direct_q = moodle.get("quizzes") or []
            if direct_q:
                added_q = _enqueue_quizzes(camp, direct_q, default_course="", target=target)
                log.info("[moodle] %s: прямо на /my/ найдено тестов %d (в очередь добавлено %d)",
                         task.task_id, len(direct_q), added_q)
            else:
                known_courses = set(camp.get("courses_done") or []) | {
                    c.get("url") for c in camp.get("course_queue") or []
                }
                added = 0
                for c in moodle.get("courses") or []:
                    u = canonical_url(c.get("url") or "")
                    if u and u not in known_courses:
                        camp["course_queue"].append({"url": u, "name": c.get("name") or "Курс"})
                        known_courses.add(u)
                        added += 1
                if added:
                    log.info("[moodle] %s: найдено курсов %d (в очереди %d)",
                             task.task_id, added, len(camp["course_queue"]))
            if camp["course_queue"] or camp["quiz_queue"] or direct_q:
                return _next_target(task, obs)
        return None  # на незнакомой странице (или если курсы не прогрузились) — дадим слово навигатору

    # 3. Страница курса (/course/view.php)
    if page == "course":
        c_url = canonical_url(cur_url)
        c_name = moodle.get("course_title") or (camp.get("current_course") or {}).get("name") or "Курс"
        if c_url and c_url not in camp.setdefault("courses_done", []):
            camp["courses_done"].append(c_url)
        camp["current_course"] = {"url": c_url, "name": c_name}
        added = _enqueue_quizzes(camp, moodle.get("quizzes") or [], default_course=c_name, target=target)
        log.info("[moodle] %s: курс «%s» — добавлено тестов %d", task.task_id, c_name[:50], added)
        return _next_target(task, obs)

    # 4. Карточка теста (/mod/quiz/view.php)
    if page == "quiz_view":
        if moodle.get("course_url") and not camp.get("courses_done") and not camp.get("dashboard_scanned"):
            camp.setdefault("fallback_course_url", canonical_url(moodle["course_url"]))
        if camp.get("scope") == "lk" and not camp.get("dashboard_scanned") and cur_url:
            p = urlparse(cur_url)
            if p.scheme and p.netloc:
                camp.setdefault("fallback_lk_url", f"{p.scheme}://{p.netloc}/my/")
        q_url = canonical_url(cur_url)
        qi = moodle.get("quiz_info") or {}
        if qi.get("confirm_ref"):
            return {"tool": "page_act", "args": {"ref": qi["confirm_ref"], "action": "click"},
                    "note": "Подтверждаю начало попытки теста"}
        cur_q = camp.get("current_quiz")
        if not cur_q or canonical_url(cur_q.get("url") or "") != q_url:
            cur_q = {
                "url": q_url,
                "name": moodle.get("quiz_title") or "Тест",
                "course_name": moodle.get("course_title") or (camp.get("current_course") or {}).get("name") or "",
                "attempts_tried": 0,
                "best_pct": None,
                "last_pct": None,
            }
            camp["current_quiz"] = cur_q
        else:
            if moodle.get("quiz_title"):
                cur_q["name"] = moodle["quiz_title"]
            if moodle.get("course_title") and not cur_q.get("course_name"):
                cur_q["course_name"] = moodle["course_title"]

        best = qi.get("best_pct")
        if best is not None:
            cur_q["best_pct"] = max(best, cur_q["best_pct"]) if cur_q.get("best_pct") is not None else best
            # Если на review.php балл не был показан, но на view.php он появился — проставим в память
            mark_attempt_score(task, q_url, best)

        # Продолжаем незавершённую попытку, если она уже открыта
        if qi.get("has_in_progress") and qi.get("action_ref"):
            return {"tool": "page_act", "args": {"ref": qi["action_ref"], "action": "click"},
                    "note": f"Продолжаю попытку: {cur_q['name'][:60]}"}

        # Целевой балл уже достигнут!
        if cur_q.get("best_pct") is not None and cur_q["best_pct"] >= target:
            st = "passed" if cur_q.get("attempts_tried", 0) > 0 else "already_passed"
            _record_result(camp, course=cur_q.get("course_name", ""), quiz=cur_q["name"],
                           url=q_url, score_pct=cur_q["best_pct"], status=st,
                           attempts=max(cur_q.get("attempts_tried", 0), qi.get("attempts_done", 0)))
            if camp.get("scope") == "quiz":
                return {"tool": "done", "args": {"summary": format_campaign_summary(task)},
                        "note": f"Тест сдан на {cur_q['best_pct']}%"}
            return _next_target(task, obs)

        # Нужно проходить или пересдавать
        max_retries = max(1, int(getattr(config, "QUIZ_MAX_RETRIES", 5)))
        if qi.get("can_attempt") and qi.get("action_ref") and cur_q.get("attempts_tried", 0) < max_retries:
            cur_q["attempts_tried"] = cur_q.get("attempts_tried", 0) + 1
            n_try = cur_q["attempts_tried"]
            return {"tool": "page_act", "args": {"ref": qi["action_ref"], "action": "click"},
                    "note": f"Начинаю попытку #{n_try}: {cur_q['name'][:60]}"}

        # Если кнопки старта нет, но лимит попыток ещё не исчерпан — 1 раз делаем Ctrl+F5 (кнопка могла пропасть)
        max_allowed = qi.get("attempts_max")
        done_now = qi.get("attempts_done", 0)
        if not qi.get("can_attempt") and (max_allowed is None or done_now < max_allowed):
            reload_act = _hard_reload_once(task, q_url, "Делаю Ctrl+F5: кнопка начала теста не отобразилась")
            if reload_act is not None:
                return reload_act

        # Попытки исчерпаны или тест недоступен
        done_cnt = max(cur_q.get("attempts_tried", 0), done_now)
        st = "exhausted" if done_cnt > 0 else "locked"
        _record_result(camp, course=cur_q.get("course_name", ""), quiz=cur_q["name"],
                       url=q_url, score_pct=cur_q.get("best_pct"), status=st, attempts=done_cnt)
        if camp.get("scope") == "quiz":
            return {"tool": "done", "args": {"summary": format_campaign_summary(task)},
                    "note": "Попытки теста исчерпаны"}
        return _next_target(task, obs)

    # 5. Страница вопросов (/mod/quiz/attempt.php)
    if page == "quiz_attempt":
        return _attempt_fast_action(task, obs, cur_url, quiz_solved, moodle, auto_finish=True)

    # 6. Сводка попытки (/mod/quiz/summary.php) — отправка и подтверждение модалки
    if page == "quiz_summary":
        si = moodle.get("summary_info") or {}
        if si.get("confirm_ref"):
            return {"tool": "page_act", "args": {"ref": si["confirm_ref"], "action": "click"},
                    "note": "Подтверждаю отправку теста"}
        if si.get("submit_ref"):
            return {"tool": "page_act", "args": {"ref": si["submit_ref"], "action": "click"},
                    "note": "Отправляю тест на проверку"}
        return _hard_reload_once(task, cur_url, "Делаю Ctrl+F5: кнопка отправки теста не отобразилась")

    # 7. Обзор / итог попытки (/mod/quiz/review.php)
    if page == "quiz_review":
        ri = moodle.get("review_info") or {}
        score = ri.get("score_pct")
        cur_q = camp.get("current_quiz") or {}
        q_url = cur_q.get("url") or canonical_url(ri.get("back_url") or "")
        if score is not None:
            cur_q["last_pct"] = score
            cur_q["best_pct"] = max(score, cur_q["best_pct"]) if cur_q.get("best_pct") is not None else score
            if q_url:
                mark_attempt_score(task, q_url, score)
            status_txt = f"✅ ≥{target:.0f}%" if score >= target else f"🔄 <{target:.0f}%, проверю пересдачу"
            task.pending["campaign_notify"] = (
                f"📝 [{cur_q.get('course_name') or 'Курс'}] {cur_q.get('name') or 'Тест'}: "
                f"{score:.1f}% ({status_txt})"
            )
        back = q_url or ri.get("back_url") or moodle.get("course_url")
        if back:
            return _goto_action(task, obs, back, "Возвращаюсь к карточке теста для проверки оценки и попыток")
        return _next_target(task, obs)

    return None
