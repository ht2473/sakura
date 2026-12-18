"""
modules/voice_info.py — информационные голосовые команды.

Связующий слой: роутер распознаёт намерение → отсюда берём ГОТОВЫЙ ФАКТ
из соответствующего модуля (steam_integration, vps_monitor, tasks, ...) →
ws_handlers озвучивает. Сами модули не переписываются.

Правило честности:
  handle() возвращает (текст, ok).
  ok=True  — данные получены (даже если их пусто: «новых ачивок нет»);
  ok=False — источник недоступен/модуль не смог: говорим это прямо,
             НЕ маскируя под «данных нет».
"""

import asyncio
import logging
import re
import time as _time
from datetime import date, datetime, timedelta

log = logging.getLogger("sakura.voice_info")

# Корни действий, которые обрабатываются здесь (для ws_handlers)
INFO_ROOTS = ("steam", "vps", "reminder", "task", "weather",
              "music_stats", "capsule", "memory")


def is_info_action(action: str) -> bool:
    """True если действие — информационная команда из этого модуля."""
    root = (action or "").split(":", 1)[0]
    return root in INFO_ROOTS


# ── Периоды («вчера», «сегодня», «на этой неделе», «за месяц») ────────

def parse_period(text: str):
    """Разбирает словесный период. Возвращает (start_date, end_date_exclusive)
    или None. Одна общая функция для всех обработчиков."""
    import re as _re
    tl = (text or "").lower()
    today = date.today()

    def has(*phrases):
        for p in phrases:
            if _re.search(rf"(?<!\w){_re.escape(p)}(?!\w)", tl):
                return True
        return False

    if has("вчера"):
        d = today - timedelta(days=1)
        return d, today
    if has("сегодня"):
        return today, today + timedelta(days=1)
    if has("на этой неделе", "эту неделю", "эта неделя"):
        week_start = today - timedelta(days=today.weekday())
        return week_start, today + timedelta(days=1)
    if has("за несколько дней", "несколько дней"):
        return today - timedelta(days=7), today + timedelta(days=1)
    if has("неделю", "недели", "неделя", "7 дней", "за неделю"):
        return today - timedelta(days=7), today + timedelta(days=1)
    if has("месяц", "месяца", "30 дней", "за месяц"):
        return today - timedelta(days=30), today + timedelta(days=1)
    return None


def _range_to_ts(period):
    """(start_date, end_date_exclusive) → (unix_start, unix_end)."""
    start_d, end_d = period
    start_ts = int(datetime(start_d.year, start_d.month, start_d.day).timestamp())
    end_ts = int(datetime(end_d.year, end_d.month, end_d.day).timestamp())
    return start_ts, end_ts


def _default_period_word(arg: str) -> str:
    """Нормализует слово периода из аргумента роутера.
    Шесть вариантов: сегодня / вчера / неделя / месяц / всё время / последняя.
    Без периода → по умолчанию неделя."""
    a = (arg or "").lower().strip()
    if re.search(r"(?<!\w)(?:последн|крайн)\w*", a) or "недавно" in a:
        return "последняя"
    if "вчер" in a:
        return "вчера"
    if "сегодн" in a or a in ("за день", "за сегодня"):
        return "сегодня"
    if any(k in a for k in ("месяц", "30 дней")):
        return "месяц"
    if any(k in a for k in ("всё время", "все время", "вообще", "всего",
                            "за всегда", "всё", "за все время", "за всё время")):
        return "всё"
    if "за день" in a:
        return "сегодня"
    return "неделя"


def _period_human(word: str) -> str:
    return {
        "вчера": "За вчера",
        "сегодня": "За сегодня",
        "месяц": "За последний месяц",
        "всё": "За всё время",
    }.get(word, "За эту неделю")


# ── Steam ─────────────────────────────────────────────────────────────

def _seen_unlocked_between(start_ts: int, end_ts: int) -> list[dict]:
    """Ачивки из steam_achievements_seen за диапазон.
    unlocked_at хранится СТРОКОЙ — приводим к int; мусор пропускаем молча
    (не выдумываем дату)."""
    from memory.db import _conn
    rows = _conn().execute(
        "SELECT appid, apiname, unlocked_at FROM steam_achievements_seen"
    ).fetchall()
    out = []
    for r in rows:
        raw = (r["unlocked_at"] or "").strip()
        if not raw:
            continue
        try:
            ts = int(float(raw))
        except (ValueError, TypeError):
            continue
        if start_ts <= ts < end_ts:
            out.append({"appid": r["appid"], "apiname": r["apiname"], "ts": ts})
    out.sort(key=lambda x: x["ts"])
    return out


# Кэш повторных вопросов по ачивкам (TTL ~15 минут)
_ACH_QUERY_TTL = 15 * 60
_ach_query_cache: dict[str, tuple[float, str, bool]] = {}


def _fmt_unlock_ts(ts: int) -> str:
    """«вчера в 22:14», «сегодня в 09:03», «12.05 в 18:40»."""
    from datetime import datetime as _dt
    dt = _dt.fromtimestamp(ts)
    today = date.today()
    d = dt.date()
    if d == today - timedelta(days=1):
        day = "вчера"
    elif d == today:
        day = "сегодня"
    else:
        day = dt.strftime("%d.%m")
    return f"{day} в {dt.strftime('%H:%M')}"


def _plural_ach(n: int) -> str:
    if n % 10 == 1 and n % 100 != 11:
        return "достижение"
    if n % 10 in (2, 3, 4) and n % 100 not in (12, 13, 14):
        return "достижения"
    return "достижений"


def _format_period_hits(word: str, found: list, total_count: int) -> str:
    """Дворецкий регистр: «За эту неделю: N достижений.» +
    по играм: Game — «Ачивка» (вчера в 22:14). Больше 10 → последние 5."""
    head = f"{_period_human(word)}: {total_count} {_plural_ach(total_count)}."
    LIMIT = 10
    lines = []
    shown = 0
    for game, items in found:
        for ts, name in items:
            if shown >= LIMIT:
                break
            lines.append(f"{game} — «{name}» ({_fmt_unlock_ts(ts)}).")
            shown += 1
        if shown >= LIMIT:
            break
    tail = f"\nИ ещё {total_count - LIMIT} более ранних." \
        if total_count > LIMIT else ""
    return head + "\n" + "\n".join(lines) + tail


async def steam_achievements(arg: str):
    """Ачивки за период. Основной источник — Steam API
    (GetPlayerAchievements); таблица seen — только кэш-фолбэк.
    Период «последняя» → одна последняя ачивка (steam_last).
    → (текст, ok)."""
    word = _default_period_word(arg)
    if word == "последняя":
        return await steam_last()

    cached = _ach_query_cache.get(word)
    if cached and _time.monotonic() - cached[0] < _ACH_QUERY_TTL:
        return cached[1], cached[2]

    text, ok = await _steam_achievements_uncached(word)
    if ok:
        _ach_query_cache[word] = (_time.monotonic(), text, ok)
    return text, ok


async def steam_achievements_read(arg: str, mode: str = "full") -> tuple[list[str], bool]:
    """Ачивки за период — для зачитывания вслух (TTS).
    mode: full/todo/done. Возвращает (список фраз, ok)."""
    word = _default_period_word(arg)
    if word == "последняя":
        text, ok = await steam_last()
        return [text] if ok else [], ok

    text, ok = await _steam_achievements_uncached(word)
    if not ok or not text:
        return [], ok
    parts = [line.strip() for line in text.splitlines() if line.strip()]
    return parts, True


_RU_MONTHS = ("января", "февраля", "марта", "апреля", "мая", "июня",
              "июля", "августа", "сентября", "октября", "ноября", "декабря")


async def steam_last() -> tuple:
    """Одна ПОСЛЕДНЯЯ ачивка (по unlocktime, без ограничения датой).
    Формат: «Последнее достижение: ИГРА — «Название» (24 августа в 22:44).»
    API недоступен → ok=False; ачивок нет → «Достижений пока нет»."""
    from modules.steam_integration import get_last_achievement
    game_name, ach, ok = await get_last_achievement()
    if not ok:
        return "Steam API сейчас не отвечает.", False
    if not ach:
        return "Достижений пока нет.", True
    name = ach.get("name") or ach.get("apiname") or "достижение"
    ts   = int(ach.get("unlocktime") or 0)
    if ts > 0:
        from datetime import datetime as _dt
        dt = _dt.fromtimestamp(ts)
        when = f"{dt.day} {_RU_MONTHS[dt.month - 1]} в {dt.strftime('%H:%M')}"
    else:
        when = "недавно"
    return f"Последнее достижение: {game_name} — «{name}» ({when}).", True


async def _candidate_games(word: str, start_date):
    """Игры-кандидаты по периоду — НЕ вся библиотека.
    сегодня/вчера/неделя → GetRecentlyPlayedGames; месяц → + игры из
    steam_games с playtime_2weeks>0 или свежим rtime_last_played."""
    from modules.steam_integration import (
        get_recently_played, load_library, get_library)

    ids: list = []
    names: dict = {}

    try:
        for g in (await get_recently_played(10) or []):
            appid = g.get("appid")
            if appid and appid not in ids:
                ids.append(appid)
                names[appid] = g.get("name", "")
    except Exception as e:
        log.debug(f"[voice_info] recently played: {e}")

    if word == "месяц":
        start_ts = int(datetime(start_date.year, start_date.month,
                                start_date.day).timestamp())
        try:
            def _load_month_games():
                from memory.db import _conn
                return [
                    (r["appid"], r["name"])
                    for r in _conn().execute(
                        "SELECT appid, name FROM steam_games "
                        "WHERE playtime_2weeks > 0 OR rtime_last_played >= ?",
                        (start_ts,)).fetchall()
                ]
            rows = await asyncio.to_thread(_load_month_games)
            for appid_r, name_r in rows:
                if appid_r not in ids:
                    ids.append(appid_r)
                    names[appid_r] = name_r
        except Exception as e:
            log.debug(f"[voice_info] steam_games месяц: {e}")

    # Имена из библиотеки (лениво грузим при пустом кэше)
    try:
        lib = await asyncio.to_thread(get_library) or []
        if not lib:
            await load_library()
            lib = await asyncio.to_thread(get_library) or []
        for g in lib:
            names.setdefault(g.get("appid"), g.get("name", ""))
    except Exception as e:
        log.debug(f"[voice_info] библиотека: {e}")

    return [(i, names.get(i, "")) for i in ids], names


def _plural_game(n: int) -> str:
    """Дательный падеж для фразы «статистика по N …»: по 1 игре / по 3 играм."""
    if n % 10 == 1 and n % 100 != 11:
        return "игре"
    return "играм"


def _achievements_all_time():
    """«За всё время» → сводка из локального журнала, БЕЗ десятков вызовов API."""
    from modules.steam_integration import get_library
    from memory.db import _conn

    rows = _conn().execute(
        "SELECT appid, COUNT(*) AS n FROM steam_achievements_seen "
        "GROUP BY appid ORDER BY n DESC").fetchall()

    lib = get_library() or []
    played_total = sum(1 for g in lib if (g.get("playtime_forever", 0) or 0) > 0)

    if not rows:
        return ("Локальный журнал достижений пока пуст — он наполняется "
                "по мере игры."), True

    total = sum(r["n"] for r in rows)
    games_n = len(rows)
    word_games = "игре" if games_n == 1 else "играх"
    head = f"Всего выбито {total} {_plural_ach(total)} в {games_n} {word_games}."
    lines = []
    for r in rows[:5]:
        appid = r["appid"]
        name = next((g.get("name", "") for g in lib if g.get("appid") == appid),
                    f"appid {appid}")
        lines.append(f"— {name}: {r['n']}")
    tail = ""
    if played_total > games_n:
        tail = (f"\nПолная статистика есть по {games_n} {_plural_game(games_n)} "
                f"из {played_total} — остальное собирается по мере игры.")
    return head + "\n" + "\n".join(lines) + tail, True


async def _steam_achievements_uncached(word: str):
    from modules.steam_integration import _fetch_achievements

    # Особый период: всё время → сводка из локального журнала
    if word == "всё":
        return await asyncio.to_thread(_achievements_all_time)

    period = parse_period(word)
    if not period:
        period = parse_period("неделя")
    start_d, end_d = period
    start_ts, end_ts = _range_to_ts(period)

    candidates, names = await _candidate_games(word, start_d)

    # Нет кандидатов вовсе (никто не играл за период) — не ставим ok=False
    if not candidates:
        hits_seen = await asyncio.to_thread(_seen_unlocked_between, start_ts, end_ts)
        if hits_seen:
            return _fallback_seen(word, hits_seen, names), True
        return f"{_period_human(word)} достижений нет.", True

    found: list = []
    api_ok = False

    batch = candidates[:12]

    async def _fetch_one(appid: int):
        try:
            return await _fetch_achievements(appid)
        except Exception as e:
            log.debug(f"[voice_info] ачивки {appid}: {e}")
            return (None, str(e))

    results = await asyncio.gather(*(_fetch_one(appid) for appid, _ in batch))

    for (appid, cname), (achs, _reason) in zip(batch, results):
        if achs is None:
            continue
        api_ok = True   # ответили данными для этой игры
        game = names.get(appid) or cname or f"appid {appid}"
        hits = []
        for a in achs:
            if a.get("achieved") != 1:
                continue
            ts = int(a.get("unlocktime", 0) or 0)
            if start_ts <= ts < end_ts:
                nm = a.get("name") or a.get("displayName") or a.get("apiname", "?")
                hits.append((ts, nm))
        if hits:
            hits.sort(key=lambda x: -x[0])
            found.append((game, hits))

    total = sum(len(items) for _, items in found)

    if total:
        return _format_period_hits(word, found, total), True

    # Ачивок не найдено: если хоть по одной игре API честно ответил (achieved=1
    # не было) — считаем, что достижений за период нет. Иначе — недоступен.
    if api_ok:
        return f"{_period_human(word)} достижений нет.", True

    # Steam недоступен → локальная таблица как кэш-фолбэк
    hits_seen = await asyncio.to_thread(_seen_unlocked_between, start_ts, end_ts)
    if hits_seen:
        return _fallback_seen(word, hits_seen, names), True
    return "Не смогла проверить, Steam недоступен.", False


def _fallback_seen(word: str, hits_seen, names: dict) -> str:
    """Оформление ответа из локального журнала при недоступном API."""
    by_app: dict = {}
    for h in hits_seen:
        by_app.setdefault(h["appid"], []).append((h["ts"], (h.get("name")
                        or h.get("displayName") or h.get("apiname", "?"))))
    found = [(names.get(a, f"appid {a}"), v) for a, v in by_app.items()]
    total = sum(len(v) for _, v in found)
    text = _format_period_hits(word, found, total)
    text += ("\n(по локальному журналу — данные могут быть неполными: "
             "Steam был недоступен)")
    return text


async def steam_current():
    """Что сейчас играю. → (текст, ok)."""
    from modules.steam_integration import get_session_context, _current_game
    parts = []
    try:
        ctx = get_session_context() or ""
        if ctx:
            parts.append(ctx)
    except Exception as e:
        log.debug(f"[voice_info] session ctx: {e}")
    if not parts:
        g = _current_game
        if g and g.get("name"):
            parts.append(f"Сейчас в библиотеке активна игра «{g['name']}»")
    if parts:
        return ". ".join(parts), True
    return "Сейчас не вижу запущенной игры.", True


async def steam_playtime(name: str):
    """Сколько наиграно: всего и за 2 недели — раздельно, не путать."""
    from modules.steam_integration import search_game
    game = await asyncio.to_thread(search_game, (name or "").strip())
    if not game:
        return f"Игру «{(name or '').strip()}» в библиотеке не нашла.", True
    forever_min = game.get("playtime_forever", 0) or 0
    recent_min  = game.get("playtime_2weeks", 0) or 0
    parts = [f"{game.get('name', 'игра')}: всего {forever_min // 60} ч"]
    if recent_min:
        parts.append(f"за две недели — {recent_min // 60} ч")
    else:
        parts.append("за две недели — не играл(а)")
    return ", ".join(parts) + ".", True


async def steam_progress(name: str):
    """Прогресс ачивок в игре: сколько из скольких. → (текст, ok)."""
    from modules.steam_integration import search_game, get_achievement_stats
    game = await asyncio.to_thread(search_game, (name or "").strip())
    if not game:
        return f"Игру «{(name or '').strip()}» в библиотеке не нашла.", True
    stats = await get_achievement_stats(game.get("appid"))
    if not stats:
        return (f"По «{game.get('name')}» Steam не ответил по ачивкам. "
                f"Это не значит, что прогресса нет — попробуй позже."), False
    return (f"{game.get('name')}: выбито {stats['unlocked']} из {stats['total']} "
            f"({stats['percent']}%)."), True


async def steam_achievements_game(name: str, text: str = ""):
    """Ачивки по КОНКРЕТНОЙ игре: сколько выбито из скольких +
    последние 5 с датами. Резолв названия — через search_game() (неточные
    названия и кириллица). Период из реплики («достижения в Remnant за месяц»)
    фильтрует даты разблокировки. → (текст, ok).
    Честность: игра не найдена в библиотеке ≠ «игра не существует»."""
    from modules.steam_integration import search_game, get_achievements, load_library

    q = re.sub(r"^(?:игру|игре|игра|игры)\s+", "", (name or "").strip()).strip()
    if not q:
        return "Не расслышала название игры.", False

    game = await asyncio.to_thread(search_game, q)
    if not game:
        try:
            await load_library()          # библиотека могла быть ещё не загружена
            game = await asyncio.to_thread(search_game, q)
        except Exception as e:
            log.debug(f"[voice_info] ach_game load_library: {e}")
    if not game:
        return f"Игру «{q}» в библиотеке не нашла.", True

    appid = game.get("appid")
    achievements = await get_achievements(appid) if appid else []
    if not achievements:
        return (f"По «{game.get('name')}» Steam не ответил по ачивкам. "
                f"Это не значит, что достижений нет — попробуй позже."), False

    total = len(achievements)
    unlocked = [a for a in achievements if a.get("achieved") == 1]

    # Период, упомянутый в реплике («... за месяц», «... вчера») — фильтр по unlocktime.
    period = parse_period(text) if text else None
    period_tail = ""
    if period:
        start_ts, end_ts = _range_to_ts(period)
        in_period = [a for a in unlocked
                     if start_ts <= int(a.get("unlocktime") or 0) < end_ts]
        if not in_period:
            return (f"В «{game.get('name')}» за этот период новых достижений нет "
                    f"(всего выбито {len(unlocked)} из {total})."), True
        unlocked = in_period
        period_tail = " за этот период"

    unlocked.sort(key=lambda a: int(a.get("unlocktime") or 0), reverse=True)

    if not unlocked:
        return f"В «{game.get('name')}» пока ничего не выбито (0 из {total}).", True

    pct = round(len(unlocked) / total * 100) if total else 0
    head = (f"{game.get('name')}: выбито {len(unlocked)} из {total} "
            f"({pct}%){period_tail}.")

    last = unlocked[:5]
    lines = [f"«{a.get('name') or a.get('apiname') or 'достижение'}» "
             f"({_fmt_unlock_ts(int(a.get('unlocktime') or 0))})" for a in last]
    more = len(unlocked) - len(last)
    tail = f"\nИ ещё {more} более ранних." if more > 0 else ""
    return head + "\n" + "\n".join(lines) + tail, True


async def steam_recent():
    """Во что играл недавно. → (текст, ok)."""
    from modules.steam_integration import get_recently_played
    games = await get_recently_played()
    if not games:
        return "Steam не вернул недавних игр.", True
    lines = []
    for g in games[:5]:
        h2w = (g.get("playtime_2weeks", 0) or 0) // 60
        suffix = f" — {h2w} ч за две недели" if h2w else ""
        lines.append(f"— {g.get('name', 'игра')}{suffix}")
    return "Недавно играл(а):\n" + "\n".join(lines), True


STEAM_NOT_CONFIGURED = "Steam не настроен: на сервере не заданы STEAM_KEY и STEAM_ID."


def _steam_configured() -> bool:
    import config
    return bool(getattr(config, "STEAM_KEY", "") and getattr(config, "STEAM_ID", ""))


async def briefing_now() -> tuple[str, bool]:
    """Сводка по запросу: факты из источников (погода, календарь, пары,
    задачи, годовщины). Подачу голосом делает стилизация ответа команды."""
    from modules.briefing import build_briefing_facts
    facts = (await build_briefing_facts()).strip()
    if "\n" not in facts:
        # Только строка времени — источники пусты или недоступны.
        return f"{facts} Событий, пар и задач на сегодня не вижу.", True
    return facts, True


# ── Единая точка входа ────────────────────────────────────────────────

def _vps_status_text() -> str:
    """Факты о сервере из vps_monitor (метрики текущего момента)."""
    from modules.vps_monitor import get_metrics
    m = get_metrics()
    if not m:
        return ""
    cpu, ram, disk = m.get("cpu", 0), m.get("ram", 0), m.get("disk", 0)
    free = m.get("disk_free")
    parts = [f"CPU {cpu:.0f}%", f"RAM {ram:.0f}%", f"диск {disk:.0f}%"]
    if free:
        parts.append(f"свободно {free} ГБ")
    uptime = m.get("uptime")
    if uptime:
        parts.append(f"аптайм {uptime}")
    return ", ".join(parts)


async def vps_status():
    """Как сервер / нагрузка. → (текст, ok)."""
    try:
        text = _vps_status_text()
    except Exception as e:
        log.debug(f"[voice_info] vps метрики: {e}")
        return "Метрики сервера сейчас не получаются.", False
    if not text:
        return ("Мониторинг ещё не собрал ни одной метрики — "
                "сервер запущен недавно."), False
    return f"Сервер: {text}.", True


async def vps_feeling():
    """«Как самочувствие» — сервер как тело Сакуры. → (текст, ok)."""
    from modules.vps_monitor import get_body_feeling
    feeling = get_body_feeling() or ""
    if feeling:
        return feeling, True
    # пусто = всё в норме — это тоже честный ответ
    return ("Чувствую себя спокойно: нагрузка в норме, "
            "ничего не давит."), True


# ── Напоминания ───────────────────────────────────────────────────────

async def reminders_add(text: str):
    """«Напомни через N минут X» / «таймер на N минут». → (текст, ok)."""
    from modules.reminders import parse_reminder, add_reminder
    parsed = parse_reminder(text or "")
    if not parsed:
        from modules.tasks import parse_due
        if parse_due(text or "")[0]:         # «напомни завтра в 10 …» — задача на дату
            return await tasks_add(text)
        return ("Не разобрала время. Скажи, например: "
                "напомни через 20 минут проверить чайник."), False
    entry = add_reminder(parsed["text"], parsed["delay"],
                         parsed.get("type", "reminder"))
    mins = max(1, round((entry["trigger_at"] - _now()) / 60))
    what = entry["text"] if entry["type"] != "timer" else "таймер"
    return f"Хорошо. Через {mins} мин напомню: {what}.", True


async def reminders_list():
    """Какие напоминания. → (текст, ok)."""
    from modules.reminders import format_reminders_list
    text = format_reminders_list()
    if not text:
        return "Список напоминаний пуст.", True
    return text, True


# ── Задачи ────────────────────────────────────────────────────────────

def _tasks_list_text() -> str:
    """Активные задачи с id — чтобы «выполнил задачу N» работал."""
    from modules.tasks import get_due_tasks, get_upcoming_tasks
    due = get_due_tasks() or []
    upcoming_ids = {t.get("id") for t in due}
    upcoming = [t for t in (get_upcoming_tasks(24) or [])
                if t.get("id") not in upcoming_ids]
    if not due and not upcoming:
        return ""
    lines = []
    if due:
        lines.append("На сегодня/просроченные:")
        for t in due[:8]:
            when = t.get("due_time") or t.get("due_date") or ""
            lines.append(f"— [{t['id']}] {t['text']}" + (f" ({when})" if when else ""))
    if upcoming:
        lines.append("Скоро:")
        for t in upcoming[:5]:
            lines.append(f"— [{t['id']}] {t['text']}")
    return "\n".join(lines)


async def tasks_list():
    """Какие задачи / что на сегодня. → (текст, ok)."""
    text = _tasks_list_text()
    if not text:
        return "Активных задач нет.", True
    return text, True


async def tasks_add(arg: str):
    """Добавить задачу. → (текст, ok)."""
    from modules.tasks import add_task, clean_task_text, parse_due
    name = (arg or "").strip()
    if not name:
        return "Не расслышала текст задачи.", False
    due_date, due_time = parse_due(name)
    if due_date or due_time:
        task = add_task(clean_task_text(name), due_date, due_time)
        when = " ".join(x for x in (due_date, due_time) if x)
        return f"Задача добавлена: {task['text']} ({when}).", True
    task = add_task(name)
    return f"Задача добавлена: {task['text']}.", True


async def tasks_done(arg: str):
    """Выполнил задачу N. → (текст, ok)."""
    import re as _re
    from modules import tasks as _tasks
    m = _re.search(r"\d+", arg or "")
    if not m:
        return "Назови номер задачи — номера есть в списке задач.", False
    task_id = int(m.group(0))
    exists = any(t.get("id") == task_id for t in (_tasks.load_tasks() or []))
    if not exists:
        return (f"Задачи номер {task_id} в списке нет. "
                f"Скажи «какие задачи» — покажу номера."), True
    _tasks.complete_task(task_id)
    return f"Отметила задачу {task_id} выполненной.", True


# ── Погода ────────────────────────────────────────────────────────────

async def weather_now(arg: str = "", text: str = ""):
    """Погода: сейчас или прогноз на день, дома или в названном городе.
    → (текст, ok).

    Город и день берутся из фразы («какая погода завтра в Питере») и из
    параметра LLM-разбора. Без них — как раньше: сейчас, по координатам Мастера.
    Факты собираем из словаря get_weather() (temp/desc/wind/daily);
    get_weather_context() — промптовый подтекст и на «ясно» пустой,
    для ответа Мастеру не годится."""
    from modules.weather import (DAY_LABELS, describe, geocode, get_weather,
                                 parse_weather_query)
    city, day = parse_weather_query(text, arg)
    place = ""
    coords = {}
    if city:
        found = await geocode(city)
        if not found:
            return f"Не нашла город «{city}» — прогноз для него дать не могу.", False
        coords = {"lat": found[0], "lon": found[1]}
        place = f" — {found[2]}"
    w = await get_weather(**coords)
    if not w:
        return ("Сервис погоды не ответил. Это не «данных нет» — "
                "он просто недоступен, попробуй позже."), False
    daily = w.get("daily") or []
    if day > 0:
        if len(daily) <= day:
            return "Прогноза на этот день у сервиса погоды нет.", False
        d = daily[day]
        parts = [f"{DAY_LABELS[day]}{place}: от {d.get('t_min')} до {d.get('t_max')}°C, "
                 f"{describe(d.get('weather', 'cloudy'))}"]
        pop = d.get("pop")
        if pop:
            parts.append(f"вероятность осадков {pop}%")
        return ". ".join(parts) + ".", True
    head = f"Сейчас{place}:" if place else "Сейчас"
    parts = [f"{head} {w.get('temp', '?')}°C, {w.get('desc') or w.get('category', '')}"]
    wind = w.get("wind")
    if wind is not None:
        parts.append(f"ветер {wind} м/с")
    if len(daily) >= 1:
        d0 = daily[0]
        try:
            parts.append(f"сегодня от {d0['t_min']} до {d0['t_max']}°C")
        except (KeyError, TypeError):
            pass
    return ". ".join(parts) + ".", True


# ── Музыкальная статистика ────────────────────────────────────────────

async def music_recent(arg: str):
    """Что я слушал за период. → (текст, ok)."""
    from modules.music_memory import format_recent
    word = _default_period_word(arg or "сегодня")
    hours = 48 if word == "вчера" else (24 if word == "сегодня" else 168)
    label = _period_human(word)
    text = await asyncio.to_thread(format_recent, hours=hours)
    if text.startswith("Нет данных"):
        return f"{label} прослушиваний нет.", True
    return f"{label} слушал(а):\n{text}", True


async def music_top(arg: str):
    """Кого слушаю чаще всего. → (текст, ok)."""
    from modules.music_memory import format_top
    word = _default_period_word(arg or "неделя")
    days = 30 if word in ("месяц", "за месяц") else 7
    text = await asyncio.to_thread(format_top, days=days)
    if text.startswith("Нет данных"):
        return "За этот период статистики прослушиваний нет.", True
    return text, True


# ── Капсулы ───────────────────────────────────────────────────────────

async def capsules_list():
    """Какие капсулы ждут. → (текст, ok)."""
    from modules.capsules import get_all_capsules
    caps = await asyncio.to_thread(get_all_capsules, include_opened=False) or []
    if not caps:
        return "Запечатанных капсул нет.", True
    n = len(caps)
    head = f"Ждут вскрытия {n}:" if n > 1 else "Одна капсула ждёт вскрытия:"
    lines = [f"— открыть {c.get('open_date', '?')}: "
             f"{str(c.get('text', ''))[:60]}" for c in caps[:8]]
    return head + "\n" + "\n".join(lines), True


def _now():
    import time as _t
    return _t.time()


# ── Забывание по запросу Мастера («забудь про Х») ─────────────────────

_pending_forget: dict | None = None   # {"ids": [...], "pattern": str, "ts": float}
_FORGET_TTL = 60  # секунд на подтверждение

_FORGET_CONFIRM = ("да", "давай", "подтверждаю", "точно", "ага", "угу", "удаляй")
_FORGET_DENY = ("нет", "отмена", "стоп", "не надо", "оставь")


def memory_forget(arg: str) -> tuple[str, bool]:
    """«Забудь про Х»: найти записи и спросить подтверждение.

    Сама НЕ удаляет — удаление только после «да» (memory_forget_confirm).
    """
    global _pending_forget
    pattern = (arg or "").strip()
    if not pattern:
        return "Уточните, что именно забыть: «забудь про …».", False

    from memory.db import find_memories
    rows = find_memories(pattern, limit=20)
    if not rows:
        return f"В памяти ничего про «{pattern}» не нашлось.", True

    _pending_forget = {
        "ids": [r["id"] for r in rows],
        "pattern": pattern,
        "ts": _now(),
    }
    lines = [f"Нашла {len(rows)} зап. про «{pattern}»:"]
    for r in rows[:5]:
        lines.append(f"— [{r['category']}] {r['text'][:50]}")
    if len(rows) > 5:
        lines.append(f"…и ещё {len(rows) - 5}.")
    lines.append("Удалить? («да» — удалить, «нет» — оставить).")
    return "\n".join(lines), True


def pending_forget_active() -> bool:
    """Активно ли ожидание подтверждения забывания (с учётом TTL)."""
    global _pending_forget
    if _pending_forget is None:
        return False
    if _now() - _pending_forget["ts"] > _FORGET_TTL:
        _pending_forget = None
        return False
    return True


def memory_forget_confirm(text: str) -> tuple[str, bool] | None:
    """Обработка «да/нет» после «забудь про Х». Возвращает (текст, ok)
    или None, если реплика не подтверждение (передать обычному пути).
    """
    global _pending_forget
    if not pending_forget_active():
        return None
    t = (text or "").lower().strip().rstrip(".!?,")
    ids = _pending_forget["ids"]
    pattern = _pending_forget["pattern"]
    if t in _FORGET_CONFIRM:
        from memory.db import delete_memory
        n = sum(1 for i in ids if delete_memory(i))
        _pending_forget = None
        return f"Забыла: удалено {n} зап. про «{pattern}».", True
    if t in _FORGET_DENY:
        _pending_forget = None
        return "Хорошо, оставила в памяти.", True
    _pending_forget = None  # сменил тему — отмена без ответа
    return None


# ── Единая точка входа ────────────────────────────────────────────────

async def handle(action: str, arg: str = "", text: str = ""):
    """Диспетчер информационных команд. Возвращает (текст, ok)."""
    action = action or ""
    arg = arg or ""
    if action.startswith("steam:") and not _steam_configured():
        # Без ключей Steam API молчит, и «не вижу игры» звучало бы как факт.
        return STEAM_NOT_CONFIGURED, False
    try:
        if action == "briefing:now":
            return await briefing_now()
        if action == "steam:achievements":
            return await steam_achievements(arg)
        if (action == "steam:achievements:game"
                or action.startswith("steam:achievements:game:")):
            game = arg.strip()
            if not game:  # вариант с названием в самом action: steam:achievements:game:Remnant
                game = action.split("steam:achievements:game:", 1)[1].strip()
            if not game:
                return "Не расслышала название игры.", False
            return await steam_achievements_game(game, text)
        if action == "memory:forget":
            return memory_forget(arg)
        if action == "steam:last":
            return await steam_last()
        if action == "steam:current":
            return await steam_current()
        if action == "steam:playtime":
            if not arg.strip():
                return "Не расслышала название игры.", False
            return await steam_playtime(arg)
        if action == "steam:progress":
            if not arg.strip():
                return "Не расслышала название игры.", False
            return await steam_progress(arg)
        if action == "steam:recent":
            return await steam_recent()
        if action == "vps:status":
            return await vps_status()
        if action == "vps:feeling":
            return await vps_feeling()
        if action == "reminder:add":
            return await reminders_add(text)
        if action == "reminder:list":
            return await reminders_list()
        if action == "task:add":
            return await tasks_add(arg)
        if action == "task:list":
            return await tasks_list()
        if action == "task:done":
            return await tasks_done(arg)
        if action == "weather:now":
            return await weather_now(arg, text)
        if action == "music_stats:recent":
            return await music_recent(arg)
        if action == "music_stats:top":
            return await music_top(arg)
        if action == "capsule:list":
            return await capsules_list()
    except Exception as e:
        log.error(f"[voice_info] {action}: {type(e).__name__}: {e}")
        return "Не смогла получить данные у источника — он недоступен.", False
    log.warning(f"[voice_info] неизвестное действие: {action!r}")
    return "Такой команды у меня пока нет.", False


# ── answer_voice_info (moved from adapters/voice.py) ──────────

import re as _re


async def answer_voice_info(action: str, arg: str, text: str,
                            ws_dev, device_id, ask_gemini, bot) -> None:
    """Информационные команды (steam:/vps:/reminder:/task:/weather:/music_stats:/
    capsule:/briefing:): факты берём из модуля-источника и озвучиваем/отправляем.

    Работает БЕЗ устройства. Честность: если источник недоступен или пуст —
    говорим это прямо (literal), НЕ пропуская через LLM-стилизацию."""
    from modules.tts_server import stream_tts_to_device as _stts, strip_tone as _st
    from config import MASTER_ID, VOICE_HISTORY_LIMIT, VOICE_MODEL_CHAIN

    try:
        if action == "briefing:now":
            from modules.briefing import build_briefing_prompt
            bp = await build_briefing_prompt()
            reply = await ask_gemini(
                bp + "\nОтветь Мастеру коротко: 3-4 самых важного пункта.",
                save_history=False,
                history_limit=VOICE_HISTORY_LIMIT,
                chain=VOICE_MODEL_CHAIN) if bp else ""
            if not reply:
                reply = "Брифинг сейчас собрать не удалось."
            ok = bool(reply and "не удалось" not in reply)
        else:
            reply, ok = await handle(action, arg, text)
    except Exception as e:
        log.error(f"[voice_info] {action}: {type(e).__name__}: {e}")
        reply, ok = "Не смогла получить данные — источник недоступен.", False

    if (isinstance(reply, str)
            and action in ("steam:achievements:full",
                           "steam:achievements:todo",
                           "steam:achievements:done")):
        from modules.state import tts_stop_requested
        mode = action.split(":")[-1]
        want_read = bool(_re.search(
            r"(?<!\w)(?:зачитай|прочитай|перечисли|назови\s+все|читай\s+вслух)\w*",
            (text or "").lower()))
        summary = (reply or "").strip().splitlines()
        summary = summary[0] if summary else reply
        if ws_dev and want_read:
            parts, ok_read = await steam_achievements_read(arg, mode)
            if ok_read:
                from modules.state import tts_reading_start, tts_reading_end
                tts_reading_start(device_id or "laptop")
                try:
                    for p in parts:
                        if tts_stop_requested(device_id or "laptop"):
                            break
                        await _stts(p, ws_dev, device_id or "laptop", literal=True)
                finally:
                    tts_reading_end(device_id or "laptop")
            return
        if ws_dev:
            await _stts(
                f"{summary}. Полный список отправила в Telegram.",
                ws_dev, device_id or "laptop", literal=True)
        tl = _st(reply)[1]
        from sakura_core.send import split_tg as _st_split
        for chunk in _st_split(tl):
            await bot.send_message(MASTER_ID, chunk)
        return

    if ok and reply:
        try:
            styled = await ask_gemini(
                f"Факты:\n{reply}\n\n"
                "Передай это Мастеру коротко и точно. НИЧЕГО не выдумывай, "
                "не добавляй и не меняй числа и названия. Если данных мало — "
                "скажи об этом прямо.",
                save_history=False,
                history_limit=VOICE_HISTORY_LIMIT,
                chain=VOICE_MODEL_CHAIN)
        except Exception as e:
            log.debug(f"[voice_info] стилизация не удалась: {e}")
            styled = None
        final = (styled or "").strip() or reply
    else:
        final = (reply or "").strip() or "Не нашла данных."

    if ws_dev:
        await _stts(final, ws_dev, device_id or "laptop", literal=True)
    else:
        await bot.send_message(MASTER_ID, _st(final)[1])