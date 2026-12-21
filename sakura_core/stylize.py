"""Стилизация справочных ответов системы (этап: humanize_command_reply).

Информационные команды (weather.*, schedule.*, steam.*, vps.status, briefing.now)
возвращают сухие данные. Данный модуль преобразует их в живые реплики Сакуры
через быструю LLM (gemini-3.5-flash-lite, thinking=False) с чистым fallback на
нормализованный человеческий текст (даты словами, без «ауд.»).
"""

from __future__ import annotations

import asyncio
import logging
from typing import Any, Callable

from sakura_core.speech_format import humanize_dates_and_abbrevs

log = logging.getLogger("sakura.stylize")

HUMANIZE_SYSTEM_PROMPT = (
    "Ты — Сакура, личная цифровая спутница и верная помощница Мастера (persona/master.md). "
    "Говори от женского лица — живо, тепло, естественно и с лёгким обаянием, обращаясь к Мастеру на «вы» доверительно и без чопорности. "
    "Передай Мастеру эти данные от системы коротко и по делу (1–3 предложения, без списков и markdown-разметки, для голосовой озвучки). "
    "СТРОГОЕ ПРАВИЛО: сохрани все цифры, время, названия предметов, игр и фактов абсолютно точно, ничего не выдумывай от себя."
)

SCHEDULE_HUMANIZE_PROMPT = (
    "Ты — Сакура, личная цифровая спутница Мастера. "
    "Говори от женского лица живо, тепло и естественно, обращайся к Мастеру на «ты» и называй его «Мастер». "
    "Передай факты расписания коротко и по делу — 1–2 естественных предложения для одной пары, компактный живой пересказ для списка пар "
    "(без списков, звёздочек и markdown-разметки — текст пойдёт в голос и чат). "
    "СТРОГИЕ ПРАВИЛА:\n"
    "1. Сохрани со 100% точностью день недели, дату, время, номер аудитории, тип занятия (лекция, семинар ИПЗ, СПЗ, зачёт, экзамен и т. п.) и преподавателя (фамилию и инициалы) — не выдумывай лишних пар и не путай факты.\n"
    "2. Даты всегда пиши словами («во вторник, 8 декабря»), никогда цифрами вроде «08.12».\n"
    "3. Аудиторию называй естественно («в 525-й аудитории» или «аудитория 525»), никаких «ауд.».\n"
    "4. Слишком длинные бюрократические названия вузовских дисциплин "
    "(вроде «Разработка приложений для мобильных платформ корпоративных информационных систем») "
    "аккуратно и понятно укорачивай по смыслу («разработка мобильных приложений»), чтобы фраза звучала живо в голосе."
)

INFORMATIONAL_PREFIXES = ("weather.", "schedule.", "steam.", "music_stats.")
INFORMATIONAL_EXACT = ("vps.status", "vps.feeling", "briefing.now")
NON_INFORMATIONAL = ("schedule.refresh",)


def is_informational_action(action: str | None) -> bool:
    """Является ли действие информационной справочной командой."""
    if not action:
        return False
    if action in NON_INFORMATIONAL:
        return False
    return action.startswith(INFORMATIONAL_PREFIXES) or action in INFORMATIONAL_EXACT


async def humanize_command_reply(
    raw_text: str,
    action: str = "",
    *,
    timeout: float | None = None,
    llm_generator: Callable[..., Any] | None = None,
) -> str:
    """Быстрая стилизация справочного ответа под живую речь Сакуры.

    Для schedule.* предварительно и в fallback применяет humanize_dates_and_abbrevs
    (чтобы никогда не проскочили «08.12» или «ауд. 525») и вызывает быструю LLM
    (gemini-3.5-flash-lite, thinking=False). При ошибке/таймауте/отсутствии ключей
    возвращает чистый нормализованный текст.
    """
    if not raw_text or not raw_text.strip():
        return raw_text
    if not is_informational_action(action):
        return raw_text

    is_schedule = action.startswith("schedule.")
    fallback_text = humanize_dates_and_abbrevs(raw_text) if is_schedule else raw_text

    import config as _config
    if timeout is None:
        cfg_timeout = float(getattr(_config, "STYLIZE_TIMEOUT_S", 0.8))
        if cfg_timeout <= 0:
            return fallback_text          # стилизация выключена — ответ звучит сразу
        timeout = max(cfg_timeout, float(getattr(_config, "SCHEDULE_STYLIZE_TIMEOUT_S", 1.5))) if is_schedule else cfg_timeout
    elif timeout <= 0:
        return fallback_text

    system_prompt = SCHEDULE_HUMANIZE_PROMPT if is_schedule else HUMANIZE_SYSTEM_PROMPT
    fast_model = getattr(_config, "STYLIZE_MODEL", None) or getattr(_config, "MAIN_MODEL", "gemini-3.5-flash-lite")

    try:
        if llm_generator is None:
            keys = [k for k in getattr(_config, "GEMINI_KEYS", []) if k]
            if not keys:
                return fallback_text
            from sakura_core.llm import generate
            gen_fn = generate
        else:
            gen_fn = llm_generator

        contents = (
            f"Факты расписания:\n{fallback_text.strip()}"
            if is_schedule
            else f"Данные от системы:\n{raw_text.strip()}"
        )
        res = await asyncio.wait_for(
            gen_fn(
                contents,
                system=system_prompt,
                model=fast_model,
                thinking=False,
                timeout=timeout,
                max_tokens=240 if is_schedule else 150,
            ),
            # Жёсткий потолок: ответ команды не ждёт стилизацию дольше timeout.
            timeout=timeout,
        )
        # Только непустая строка: любой другой ответ (None, объект SDK)
        # ушёл бы в speak/ack и уронил доставку ответа команды.
        if isinstance(res, str) and res.strip():
            styled = res.strip()
            return humanize_dates_and_abbrevs(styled) if is_schedule else styled
    except Exception as e:
        log.debug(f"[stylize] humanize_command_reply fallback ({type(e).__name__}: {e})")

    return fallback_text
