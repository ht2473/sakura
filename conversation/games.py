"""Steam-механики (этап 5, 3/3): «во что поиграть» и гайды. Данные берутся
асинхронно (recommend_games / find_guide) и прогоняются через LLM — модуль
только распознаёт запрос и отдаёт действие адаптеру."""

from __future__ import annotations

import re

from . import Reply

_RECOMMEND_RE = re.compile(
    r"(?<!\w)(?:во\s+что\s+поиграть|что\s+поиграть|порекомендуй\s+игру|выбери\s+игру|"
    r"посоветуй\s+игру|из\s+избранного|любимые\s+игры|топ\s+игр|лучшие\s+игры|"
    r"мои\s+игры|во\s+что\s+сыграть)(?!\w)",
    re.IGNORECASE,
)

_GUIDE_RE = re.compile(
    r"(?<!\w)(?:гайд|как\s+играть|как\s+пройти|подскажи\s+по\s+игре|совет\s+по\s+игре)(?!\w)",
    re.IGNORECASE,
)


def try_handle(text: str, ctx: dict) -> "Reply | None":
    t = text or ""
    if _RECOMMEND_RE.search(t):
        return Reply(actions=(("steam_recommend",),))
    if _GUIDE_RE.search(t):
        return Reply(actions=(("steam_guide", text),))
    return None