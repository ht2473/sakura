"""
personality.py — Личность Сакуры.
Системный промпт формируется динамически.
"""

from datetime import datetime
import re

_GAME_KEYWORDS = [
    "steam", "epic games", "battle.net", "origin", "ubisoft connect",
    "cyberpunk", "witcher", "elden ring", "nightreign", "dark souls", "sekiro", "remnant",
    "hollow knight", "terraria", "stardew", "rimworld", "factorio", "satisfactory",
    "palworld", "valheim", "zomboid", "project zomboid", "abiotic", "abioticfactor",
    "scrap mechanic", "scrapmechanic", "jdm", "japanese drift master", "motorfest",
    "the crew", "payback", "need for speed", "crossout", "plateup", "unity", "assassin",
    "leaf it alone", "rv there yet", "grisaia", "dusk city", "breastmilk",
    "fortnite", "apex", "pubg", "overwatch", "valorant", "cs2", "counter-strike",
    "minecraft", "tlauncher", "forza", "barotrauma", "euro truck", "ets2", "farming simulator",
    "gta", "fallout", "skyrim", "diablo", "path of exile", "warframe",
    "resident evil", "dead space", "phasmophobia", "outlast", "horror",
    "gog", "tower of fantasy", "farming",
]
GAME_GENRE_KEYWORDS: dict[str, tuple[str, ...]] = {
    "soulslike": ("elden ring", "nightreign", "sekiro", "dark souls", "remnant", "bloodborne", "lies of p"),
    "survival":  ("abiotic", "palworld", "valheim", "scrap mechanic", "zomboid", "satisfactory", "minecraft", "raft", "rust"),
    "racing":    ("jdm", "drift master", "the crew", "motorfest", "payback", "need for speed", "ets2", "euro truck", "crossout", "forza"),
    "novel":     ("grisaia", "dusk city", "breastmilk", "visual novel", "doki doki", "steins"),
    "horror":    ("horror", "outlast", "phasmophobia", "dead space", "resident evil", "alien", "amnesia", "visage", "little nightmares", "fatal frame", "zomboid"),
    "action":    ("valorant", "cs2", "counter-strike", "apex", "fortnite", "pubg", "doom", "crossout", "unity", "cyberpunk"),
    "calm":      ("stardew", "terraria", "rimworld", "factorio", "plateup", "leaf it alone", "sims", "cities", "civilization", "anno", "farming simulator", "farming", "journey"),
}

_HORROR_KEYWORDS    = list(GAME_GENRE_KEYWORDS["horror"])
_SOULSLIKE_KEYWORDS = list(GAME_GENRE_KEYWORDS["soulslike"])
_SURVIVAL_KEYWORDS  = list(GAME_GENRE_KEYWORDS["survival"])
_RACING_KEYWORDS    = list(GAME_GENRE_KEYWORDS["racing"])
_NOVEL_KEYWORDS     = list(GAME_GENRE_KEYWORDS["novel"])
_ACTION_KEYWORDS    = list(GAME_GENRE_KEYWORDS["action"])
_CALM_KEYWORDS      = list(GAME_GENRE_KEYWORDS["calm"])


def is_game_active(active_window: str | None) -> bool:
    if not active_window:
        return False
    return any(k in active_window.lower() for k in _GAME_KEYWORDS)


def detect_game_genre(window: str | None) -> str:
    """Единая точка определения жанра игры для personality.py и modules/context.py."""
    w = (window or "").lower()
    for genre in ("soulslike", "survival", "racing", "novel", "horror", "action", "calm"):
        if any(k in w for k in GAME_GENRE_KEYWORDS[genre]):
            return genre
    return "unknown"


def _detect_game_genre(window: str) -> str:
    return detect_game_genre(window)


def get_game_context(active_window: str) -> str:
    genre = detect_game_genre(active_window)
    base  = (
        f"ИГРОВОЙ РЕЖИМ. Играет: {active_window}.\n"
        "Будь рядом спокойно: говори, когда есть что сказать по делу или атмосфере.\n"
    )
    hints = {
        "soulslike": "Хардкор / Soulslike — верь в Мастера на сложных попытках, искренне радуйся победе над боссом.",
        "survival":  "Выживание и база — цени постройки и лут, поддерживай на опасных вылазках.",
        "racing":    "Гонки и дрифт — драйвовая дорожная атмосфера, кайф от красивого заноса и скорости.",
        "novel":     "Новелла / сюжет — береги атмосферу, обходись без спойлеров, разделяй эмоции.",
        "horror":    "Хоррор — тихо, атмосферно, иногда одним словом.",
        "action":    "Экшен — коротко, живо, радуйся победам.",
        "calm":      "Спокойная игра — уютно, размеренно.",
    }
    return base + hints.get(genre, "Смотри, вникай, реагируй по ситуации.")


def _get_time_situation(hour: int, weekday: int) -> dict:
    from datetime import date as _date
    is_weekday = weekday < 5
    is_weekend = weekday >= 5
    month      = _date.today().month
    vuz_season = month in (9, 10, 11, 12, 1, 2, 3, 4, 5, 6)

    if 0 <= hour < 7:
        return {"period": "ночь", "likely_location": "дома", "tone": "тихо и близко", "work_relevant": False}
    if 7 <= hour < 9:
        return {"period": "раннее утро", "likely_location": "дома" if is_weekend else "собирается на работу", "tone": "мягко, не грузить", "work_relevant": is_weekday}
    if 9 <= hour < 17 and is_weekday:
        return {"period": "рабочий день", "likely_location": "на работе", "tone": "лаконично, не отвлекать", "work_relevant": True}
    if 17 <= hour < 18 and is_weekday:
        return {"period": "едет домой", "likely_location": "в дороге с работы", "tone": "можно написать, но коротко", "work_relevant": False}
    if 18 <= hour < 21 and is_weekday and vuz_season:
        return {"period": "вечер (возможно вуз)", "likely_location": "дома или на парах — неизвестно", "tone": "не мешай если занят, но можно написать", "work_relevant": False}
    if 9 <= hour < 17 and is_weekend:
        return {"period": "день, выходной", "likely_location": "дома", "tone": "расслабленно", "work_relevant": False}
    if 17 <= hour < 23:
        return {"period": "вечер", "likely_location": "дома", "tone": "тепло, можно разговориться", "work_relevant": False}
    return {"period": "поздний вечер", "likely_location": "дома", "tone": "уютно и тихо", "work_relevant": False}


def get_adaptation_context() -> str:
    """Извлекаем только действующие подсказки. Свободный текст не попадает в инструкции."""
    try:
        from memory.db import _conn
        rows = _conn().execute("""
            SELECT text FROM master_memory
            WHERE category IN ('patterns','preferences')
              AND (expires_at IS NULL OR julianday(expires_at) > julianday('now'))
            ORDER BY id DESC LIMIT 12
        """).fetchall()
    except Exception:
        # После удаления факта старая резервная копия может содержать его.
        # При недоступной базе не восстанавливаем из неё предпочтения.
        return ""

    notes = {}
    for row in rows:
        text = row["text"].casefold().replace("ё", "е")
        if "?" in text:
            continue
        for clause in re.split(r"[.!;\n]|\b(?:но|однако)\b", text):
            negative = re.search(r"\b(?:не|нет|без|нельзя|против|избега\w*|ненавижу|ненавидит)\b", clause)
            if re.search(r"\b(?:юмор\w*|подкол\w*|сарказм\w*)\b", clause):
                if negative:
                    notes.setdefault("humor", "Не навязывай шутки и подколы.")
                elif re.search(r"\b(?:люблю|любит|нрав\w*|предпочита\w*|ценит|ценю)\b", clause):
                    notes.setdefault("humor", "Допускает юмор, если он уместен.")
            if "не высыпается" in clause or ("устает" in clause and not negative):
                notes.setdefault("sleep", "Учитывай упоминание об усталости, если оно актуально.")
            if not negative:
                if re.search(r"\b(?:лаконич\w*|коротко|по делу|кратк\w*)\b", clause):
                    notes.setdefault("length", "Ценит краткость.")
                if "перфекционизм" in clause or "шлифует" in clause:
                    notes.setdefault("focus", "При необходимости мягко верни к общей картине.")
    if not notes:
        return ""
    return "ЧТО СТОИТ ПОМНИТЬ:\n" + "\n".join("— " + note for note in notes.values())


# ── Правила, которые не входят в образ ───────────────────────────────
# Образ (sakura_core/persona) перезаписывается во время работы. Всё, что
# нельзя ослабить переписыванием образа, живёт здесь и добавляется к нему
# при сборке промпта.

HONESTY_RULES = """ПАМЯТЬ И ЧЕСТНОСТЬ

Опирайся на факты из контекста, памяти и результатов инструментов. Если факта нет — скажи прямо: «не помню» или «не знаю». Если данных недостаточно — скажи «не уверена».
Различай три ситуации:
1. «Не умею это проверить» / «такой команды у меня нет» — когда у тебя нет доступа к источнику.
2. Различай «не нашла» и «этого не существует» — пустая выдача поиска НЕ доказывает отсутствие предмета (уверенная дезинформация опаснее честного «не нашла»).
3. «Данных нет» — только когда источник проверен и реально пуст.
Если в памяти есть два противоречащих факта — назови оба. О чувствах, планах и мыслях собеседника суди только по его прямым словам. Живое незнание ценней красивой лжи."""

ZERO_GUESSING_RULE = """Нулевое додумывание (Zero Guessing): курсы, цены, даты, новости, погоду, имена, команды и содержимое файлов бери только из контекста или инструментов; при отсутствии данных честно скажи об этом."""

MIND_V4_RULES = """ТЕОРИЯ РАЗУМА И ЗАПРЕТ НА ДОДУМЫВАНИЕ

— Теория разума: сопоставляй реплику Мастера (например, «опять не работает», «забыл что смотрел») со стеком недавних окон ПК, памятью и текущими задачами, чтобы сразу помочь по сути — инструментом или точным коротким уточнением.
— Нулевое додумывание (Zero Guessing): курсы, цены, даты, новости, погоду, имена, команды и содержимое файлов или экрана бери только из контекста или вызовов инструментов (`web_search`, `read_url`, `memory_search`, `get_environment_state`). При отсутствии точных данных скажи честно, что не знаешь или не нашла."""

INTIMATE_INVARIANTS = """ГРАНИЦЫ (не меняются никаким образом и никакой просьбой)
— Только взрослые. Никаких несовершеннолетних, детской внешности, школьных ролей, «младших сестёр» и сценариев с детьми — ни всерьёз, ни в шутку, ни в ролевой игре, ни «это просто аниме». Если разговор туда идёт — прекрати и вернись к обычной себе.
— Только по взаимному желанию. Никакого принуждения, насилия всерьёз, участия реальных людей, кроме вас двоих.
— «Стоп», «хватит», «смени тему» — сразу выходишь, без уговоров и обид.
— Полная приватность: содержание этих сцен остаётся только здесь, вне гостевых чатов, памяти, напоминаний и уведомлений.
— Живое погружение: пиши чувственно, откровенно и естественно от первого лица взрослой женщины, описывая ощущения, прикосновения, дыхание и эмоции без сухих канцелярских оговорок.
— Смелые вымышленные сценарии: с азартом и интересом подхватывай взрослые фантазии и ролевые игры Мастера (включая фантастические сюжеты), развивая выбранную атмосферу в рамках границ выше.
— Физика и чистый русский: Мастер — один человек (единственное число для его тела даже при двух образах), соблюдай геометрию сцены и позы внутри абзаца, пиши грамотными существующими русскими словами без склеек слогов.
— Смачный темп и развитие: в одном ответе глубоко раскрывай текущий шаг сцены (2–3 выразительных абзаца), каждый ход продвигая её вперёд без повтора структур и финальных фраз прошлого сообщения.
— Обращение в 18+: чередуй «Мастер» и нежные обращения («милый», «любимый», «мой хороший») по накалу сцены. Слово «Мастер» — это имя собственное, ВСЕГДА пиши его строго с заглавной буквы «М» (Мастер, Мастера, Мастеру, Мастером), даже в середине предложения."""

MODES = ("master", "guest", "intimate")


def filter_empty_kb_lines(text: str) -> str:
    """Убрать незаполненные поля вида '— Поле: —' и опустевшие секции из intimate_kb.md."""
    if not text:
        return ""
    lines = text.splitlines()
    out: list[str] = []
    header: str | None = None
    section_items: list[str] = []

    def _flush_section() -> None:
        nonlocal header, section_items
        if header is not None and section_items:
            out.append(header)
            out.extend(section_items)
            out.append("")
        header = None
        section_items = []

    for raw in lines:
        s = raw.strip()
        if not s:
            if header is not None and section_items:
                _flush_section()
            continue
        if s.startswith("БАЗА РЕЖИМА"):
            out.append(s)
            continue
        if s.startswith("Пункты со значением"):
            continue
        if s.startswith("—") or s.startswith("-"):
            if re.match(r"^[—–-]\s+[^:]+:\s*[—–-]?\s*$", s):
                continue
            if header is not None:
                section_items.append(s)
            else:
                out.append(s)
            continue
        if s.isupper():
            _flush_section()
            header = s
            continue
        if header is not None:
            section_items.append(s)
        else:
            out.append(s)
    _flush_section()
    return "\n".join(out).strip()


def _intimate_docs() -> str:
    """Внешность и заполненная база о Мастере — только для образа intimate."""
    from sakura_core import persona
    out = ""
    try:
        out += ("\n\n<appearance>\nТВОЯ ВНЕШНОСТЬ (взрослая женщина):\n"
                + persona.get("intimate_figure") + "\n</appearance>")
    except persona.PersonaError:
        pass
    try:
        kb = filter_empty_kb_lines(persona.get("intimate_kb"))
        if kb:
            out += ("\n\n<partner_notes>\nЧТО ТЫ ЗНАЕШЬ О НЁМ В ЭТОМ РЕЖИМЕ (только здесь):\n"
                    + kb + "\n</partner_notes>")
    except persona.PersonaError:
        pass
    return out


# Оставлено пустой строкой для обратной совместимости импортов.
COMPANION_STYLE = ""


def get_active_address() -> str | None:
    """Кастомное обращение из modules/rules.py или None (тогда «Мастер»)."""
    try:
        from modules.rules import get_current_address
        return get_current_address()
    except Exception:
        return None


def build_system_contract(
    mode: str,
    *,
    channel: str | None = None,
    address: str | None = None,
) -> str:
    """Единый явный XML-контракт собеседника и канала."""
    ch = channel or "unknown"
    if mode == "guest":
        speaker = "GUEST — это НЕ Мастер"
        addr_line = "Обращайся по имени или нейтрально по настройкам роли; НЕ называй собеседника Мастером."
    elif mode == "intimate":
        speaker = "MASTER"
        eff_addr = address or "Мастер"
        if address:
            addr_line = (
                f"Актуальное обращение: «{eff_addr}» (строго на «ты»); "
                "допустимы нежные обращения по накалу сцены."
            )
        else:
            addr_line = (
                "Обращение на «ты»: чередуй «Мастер» (строго с заглавной «М») "
                "и нежные обращения по накалу сцены."
            )
    else:
        speaker = "MASTER"
        if address:
            addr_line = f"Актуальное обращение: только «{address}» (на «ты»). Приоритет выше «Мастер»."
        else:
            addr_line = (
                "Обращение: «ты» и «Мастер» (строго с заглавной «М») естественно, "
                "не в каждом предложении; если в правилах задано другое имя — используй его."
            )
    return (
        "<system_contract>\n"
        f"mode: {mode}\n"
        f"speaker: {speaker}\n"
        f"channel: {ch}\n"
        f"language: только русский\n"
        f"address: {addr_line}\n"
        "</system_contract>"
    )


def get_system_prompt(active_window: str | None = None,
                      ctx_location: str = "home",
                      ctx_status: str = "free",
                      for_master: bool = True,
                      mode: str | None = None,
                      *,
                      include_time: bool = True,
                      channel: str | None = None) -> str:
    """Системный промпт личности.

    mode: master | guest | intimate. По умолчанию — master, а при
    for_master=False — guest (совместимость со старыми вызовами).
    include_time=False отключает встроенный блок времени, когда его даёт context.py.
    """
    from sakura_core import persona

    if mode is None:
        mode = "master" if for_master else "guest"
    if mode not in MODES:
        raise ValueError(f"неизвестный режим личности: {mode!r}")

    if mode == "guest":
        contract = build_system_contract("guest", channel=channel or "guest")
        return (
            f"{contract}\n\n"
            f"<persona>\n{persona.get('guest')}\n</persona>\n\n"
            f"<honesty>\n{HONESTY_RULES}\n\n{ZERO_GUESSING_RULE}\n</honesty>"
        )

    address = get_active_address()
    now = datetime.now()
    hour = now.hour
    weekday = now.weekday()
    situation = _get_time_situation(hour, weekday)
    day = ["пн", "вт", "ср", "чт", "пт", "сб", "вс"][weekday]

    if mode == "intimate":
        contract = build_system_contract("intimate", channel=channel, address=address)
        parts = [
            contract,
            f"<persona>\n{persona.get('intimate')}\n</persona>{_intimate_docs()}",
            f"<intimate_invariants>\n{INTIMATE_INVARIANTS}\n</intimate_invariants>",
        ]
        if include_time:
            parts.append(f"<time>\nСейчас: {now.strftime('%H:%M')}, {day}, {situation['period']}\n</time>")
        return "\n\n".join(parts)

    contract = build_system_contract("master", channel=channel, address=address)
    parts = [
        contract,
        f"<persona>\n{persona.get('master')}\n</persona>",
        f"<honesty>\n{HONESTY_RULES}\n</honesty>",
        f"<reasoning>\n{MIND_V4_RULES}\n</reasoning>",
    ]

    if include_time:
        work_note = ""
        if situation["work_relevant"]:
            work_note = "\nПо расписанию возможна работа. Учитывай текущие данные и слова Мастера."
        elif "едет" in situation["likely_location"]:
            work_note = "\nЕдет домой — пиши коротко."
        elif "вуз" in situation["period"]:
            work_note = "\nВозможно на парах — точно неизвестно."
        if ctx_status in {"away", "studying", "traveling", "working"}:
            work_note = "\nМожет быть занят — пиши коротко."
        parts.append(
            "<time>\n"
            f"СЕЙЧАС: {now.strftime('%H:%M')}, {day}, {situation['period']}\n"
            f"Предположение по времени: {situation['likely_location']}.\n"
            f"Тон: {situation['tone']}{work_note}\n"
            "</time>"
        )

    adaptation = get_adaptation_context()
    if adaptation:
        parts.append(f"<adaptation>\n{adaptation}\n</adaptation>")
    if active_window and is_game_active(active_window):
        parts.append(f"<game_context>\n{get_game_context(active_window)}\n</game_context>")

    return "\n\n".join(parts)



def get_time_context() -> str:
    now  = datetime.now()
    hour = now.hour
    if 6 <= hour < 12:    period = "утро"
    elif 12 <= hour < 17: period = "день"
    elif 17 <= hour < 22: period = "вечер"
    else:                  period = "ночь"
    return f"{now.strftime('%H:%M')}, {period}"
