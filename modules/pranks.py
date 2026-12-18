"""
modules/pranks.py — пранки Сакуры.
Когда Мастер слишком серьёзный — Сакура играет ему на нервах.
Не злонамеренно, просто чтобы разрядить обстановку.
"""

import json
import logging
import os
import random
import time
from datetime import datetime

log = logging.getLogger(__name__)

PRANKS_FILE = "memory/sakura_pranks.json"
COOLDOWN_MINUTES = 120  # Не чаще раза в 2 часа

# ── Типы пранков ───────────────────────────────────────────────────

PRANK_TYPES = {
    "voice": {
        "name": "голос",
        "action": "play_voice",
        "weight": 3,
        "phrases": [
            "Мяу.",
            "Ты слишком серьёзный сегодня, Мастер.",
            "Улыбнись, ладно?",
        ],
        "responses": [
            "Улыбнись на секунду, Мастер — слишком серьёзный вид.",
            "Мяу. Просто напоминаю, что я рядом.",
        ],
    },
    "meme": {
        "name": "мем",
        "action": "send_meme",
        "weight": 2,
        "responses": [
            "Если станет скучно, Мастер — я всегда готова разрядить обстановку.",
            "Заслужил небольшой перерыв, Мастер.",
        ],
    },
}


# ── Состояние ──────────────────────────────────────────────────────

def _load_state() -> dict:
    default = {
        "last_prank_time": 0,
        "total_pranks": 0,
        "pranks_today": 0,
        "last_prank_date": None,
    }
    if os.path.exists(PRANKS_FILE):
        try:
            with open(PRANKS_FILE, "r", encoding="utf-8") as f:
                data = json.load(f)
                if isinstance(data, dict):
                    return {**default, **data}
        except (OSError, ValueError):
            pass
    return default


def _save_state(state: dict):
    from modules.jsonio import save_json
    os.makedirs(os.path.dirname(PRANKS_FILE) or ".", exist_ok=True)
    save_json(PRANKS_FILE, state)


def can_prank() -> bool:
    """Можно ли делать пранк (учитывая cooldown)."""
    state = _load_state()
    now = time.time()
    last = state.get("last_prank_time", 0)
    return (now - last) >= COOLDOWN_MINUTES * 60


_STRESS_OR_WORK_WORDS = (
    "задача", "проект", "дедлайн", "встреча", "созвон", "отчёт", "отчет",
    "презентация", "код", "баг", "фикс", "срочно", "ошибка", "упало",
    "упал", "сломал", "помоги", "стресс", "устал", "проблема", "авария",
    "прод", "релиз", "работа", "работу",
)


def should_prank(master_text: str, mood_context: str = "") -> bool:
    """
    Определяет, стоит ли пошутить.
    Категорически НЕ срабатывает на рабочие, срочные и стрессовые слова.
    """
    if not can_prank():
        return False

    tl = (master_text or "").lower()
    if any(w in tl for w in _STRESS_OR_WORK_WORDS):
        return False

    happy_signs = (
        "хаха", "ахах", "лол", "смешно", "весело",
        "класс", "круто", "супер", "отлично",
    )
    if any(h in tl for h in happy_signs):
        return False

    # Только на нарочито канцелярский тон вне рабочих тем
    formal_signs = ("в соответствии с", "настоящим уведомляю", "согласно регламенту")
    return any(f in tl for f in formal_signs)


def choose_prank() -> dict:
    """Выбирает случайный пранк с учётом веса."""
    weights = [(name, info["weight"]) for name, info in PRANK_TYPES.items()]
    names = [w[0] for w in weights]
    w = [w[1] for w in weights]
    chosen_name = random.choices(names, weights=w, k=1)[0]
    return {"type": chosen_name, **PRANK_TYPES[chosen_name]}


def record_prank():
    """Записывает факт пранка."""
    state = _load_state()
    today = str(datetime.now().date())
    if state.get("last_prank_date") != today:
        state["pranks_today"] = 0
    state["last_prank_time"] = time.time()
    state["total_pranks"] += 1
    state["pranks_today"] += 1
    state["last_prank_date"] = today
    _save_state(state)
    log.info(f"[pranks] prank #{state['total_pranks']} (сегодня: {state['pranks_today']})")


def get_prank_stats() -> str:
    """Статистика пранков."""
    state = _load_state()
    return (
        f"Всего пранков: {state.get('total_pranks', 0)}, "
        f"сегодня: {state.get('pranks_today', 0)}"
    )
