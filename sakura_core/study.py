"""Strictly read-only Moodle inventory. Never delegate a missing observation to the solver."""

from __future__ import annotations

import asyncio
import logging
import re
import sqlite3
import time
from urllib.parse import parse_qs, urlsplit

import config
from memory import worklog

HOME = "https://e.muiv.ru/my/"
_PATHS = {"course": "/course/view.php", "quiz_view": "/mod/quiz/view.php"}
log = logging.getLogger("sakura.study")


def url_for(page, raw):
    if not isinstance(raw, str) or len(raw) > 300:
        return None
    if page == "dashboard":
        return HOME if raw.rstrip("/") == HOME.rstrip("/") else None
    path = _PATHS.get(page)
    if path:
        m = re.fullmatch(
            r"https://e\.muiv\.ru" + re.escape(path) + r"\?id=([1-9][0-9]{0,15})", raw
        )
        if m:
            return f"https://e.muiv.ru{path}?id={m[1]}"
    return None


def label(value):
    return " ".join(str(value or "").split())[:160]


def _account(info):
    value = str(info.get("account_id") or "")
    return value if re.fullmatch("[1-9][0-9]{0,15}", value) else None


def card(url, course, title, info=None):
    row = {
        "quiz": url,
        "course": label(course),
        "title": label(title),
        "score": None,
        "used": None,
        "maximum": None,
        "remaining": None,
        "status": "Закрыт",
    }
    if info is None:
        return row
    used = info.get("attempts_done")
    maximum = info.get("attempts_max")
    score = info.get("best_pct")
    if type(score) in (float, int) and 0 <= score <= 100:
        row["score"] = round(score, 2)
    if type(used) is int and 0 <= used <= 10000 and (used or info.get("can_attempt")):
        row["used"] = used
    if type(maximum) is int and maximum > 0:
        row["maximum"] = maximum
        if (
            row["used"] is not None
            and maximum >= used
            and not info.get("has_in_progress")
        ):
            row["remaining"] = maximum - used
    if info.get("has_in_progress"):
        row["status"] = "В процессе"
    elif row["score"] is not None:
        row["status"] = "Есть оценка"
    elif row["used"]:
        row["status"] = "Без оценки"
    elif info.get("can_attempt"):
        row["status"] = "Доступен"
    else:
        row["status"] = "Нет данных"
    return row


def _attempt(raw, page):
    url = urlsplit(raw or "")
    if (
        url.scheme == "https"
        and url.netloc == "e.muiv.ru"
        and url.path == f"/mod/quiz/{page}.php"
    ):
        value = parse_qs(url.query).get("attempt", [""])[0]
        if re.fullmatch("[0-9]{1,16}", value):
            return value


def track_submit(task, obs, action):
    info = obs["moodle"]
    summary = info.get("summary_info") or {}
    args = action.get("args") or {}
    account = _account(info)
    attempt = _attempt(obs.get("url"), "summary")
    if (
        attempt
        and account
        and action["tool"] == "page_act"
        and args.get("action") == "click"
        and args.get("ref")
        and args["ref"] in (summary.get("submit_ref"), summary.get("confirm_ref"))
    ):
        task.campaign["submission"] = [account, attempt]


async def observe_card(obs, task):
    """Also retain confirmed observations from ordinary browser sessions."""
    info = obs.get("moodle")
    if not isinstance(info, dict) or info.get("page") not in (
        "quiz_view",
        "quiz_review",
    ):
        return
    if not await asyncio.to_thread(worklog.enabled):
        return
    account = _account(info)
    if info.get("page") == "quiz_review":
        attempt = _attempt(obs.get("url"), "review")
        review = info.get("review_info") or {}
        q = task.campaign.get("current_quiz") or {}
        url = url_for("quiz_view", q.get("url") or review.get("back_url"))
        if (
            url
            and account
            and attempt
            and task.campaign.get("submission") == [account, attempt]
        ):
            score = review.get("score_pct")
            row = card(
                url,
                q.get("course_name") or info.get("course_title"),
                q.get("name") or info.get("quiz_title"),
                {},
            )
            row.update(
                status="Отправлено Сакурой",
                agent_attempt=attempt,
                agent_stamp=int(time.time()),
                agent_score=score
                if type(score) in (float, int) and 0 <= score <= 100
                else None,
            )
            await asyncio.to_thread(
                worklog.observe, str(config.MASTER_ID), account, [row]
            )
            task.campaign.pop("submission", None)
        return
    if info.get("page") != "quiz_view":
        return
    url = url_for("quiz_view", obs.get("url"))
    qi = info.get("quiz_info")
    if account and url and isinstance(qi, dict):
        row = card(url, info.get("course_title"), info.get("quiz_title"), qi)
        if row["status"] != "Нет данных":
            await asyncio.to_thread(
                worklog.observe, str(config.MASTER_ID), account, [row]
            )


async def advance(state, obs):
    """State is persisted inside BrowserTask.campaign, including the read-only flag."""
    info = obs.get("moodle") or {}
    page = info.get("page")
    current = state.get("next", {"url": HOME})
    url = url_for(page, obs.get("url"))
    account = _account(info)
    if (
        not account
        or not url
        or url != current["url"]
        or account != state.setdefault("account", account)
    ):
        raise ValueError(
            "Проверь вход в e.muiv.ru, профиль и версию расширения. Обход остановлен."
        )
    queue = state.setdefault("queue", [])
    seen = set(state.get("seen", []))
    rows = []
    if page == "quiz_view":
        if not isinstance(info.get("quiz_info"), dict):
            raise ValueError("Не удалось прочитать карточку теста.")
        rows.append(card(url, current["course"], current["title"], info["quiz_info"]))
    else:
        dashboard = page == "dashboard"
        links = info.get("courses" if dashboard else "quizzes") or []
        if dashboard and not links:
            raise ValueError(
                "Список курсов не загрузился. Предыдущие данные сохранены."
            )
        for item in links:
            target = url_for("course" if dashboard else "quiz_view", item.get("url"))
            if not target or target in seen:
                continue
            if len(seen) >= 500:
                raise ValueError("Слишком много ссылок. Проверена лишь часть кабинета.")
            seen.add(target)
            title = label(item.get("name"))
            course = title if dashboard else current["title"]
            if not dashboard and item.get("locked"):
                rows.append(card(target, course, title))
            else:
                queue.append({"url": target, "course": course, "title": title})
    if rows:
        if not await asyncio.to_thread(worklog.enabled):
            raise ValueError("Запись на паузе.")
        await asyncio.to_thread(worklog.observe, str(config.MASTER_ID), account, rows)
    state["seen"] = sorted(seen)
    state["count"] = state.get("count", 0) + len(rows)
    if not queue:
        return None
    state["next"] = queue.pop(0)
    target = state["next"]["url"]
    if not (url_for("course", target) or url_for("quiz_view", target)):
        raise ValueError("Неизвестный адрес карточки.")
    return {"tool": "tabs_navigate", "args": {"url": target}}


async def remember(task, outcome):
    """Only store a bounded task description and outcome, never the page or answers."""
    try:
        audit = task.campaign.get("read_only")
        if not await asyncio.to_thread(worklog.enabled):
            return
        title = "Сверка МУИВ" if audit else "Работа в браузере"
        detail = (
            outcome
            if audit
            else f"Шагов {task.step}, тестов {len(task.campaign.get('results', []))}"
        )
        await asyncio.to_thread(
            worklog.record,
            str(config.MASTER_ID),
            "study" if audit else "browser",
            task.device_id,
            title,
            detail,
            state=task.state,
        )
    except (OSError, sqlite3.Error, ValueError) as exc:
        log.warning(
            "Не удалось записать итог браузерной задачи: %s", type(exc).__name__
        )
