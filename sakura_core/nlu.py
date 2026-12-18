"""Локальный разбор фразы для роутера: без сети и без LLM.

Здесь только работа с текстом:
  split_units      — фраза → части по союзам («и», «а потом», «затем», «,»);
  UnitGuard        — является ли часть фразы явной командой для данного
                     триггера (а не рассказом, жалобой или чужим глаголом);
  find_delay       — отложенное время («через час», «в 23:00»);
  implied_context  — контекст, который создаёт предыдущий шаг плана.

Решения (что исполнять) принимает sakura_core/router.py.
"""

from __future__ import annotations

import re
from dataclasses import dataclass
from typing import Iterable, Optional

from sakura_core.registry import Declaration, unquoted
from sakura_core.object_memory import Description
from sakura_core.causality import Proposal

# ── контракт LLM-разбора ────────────────────────────────────────────────


class LlmUnavailable(RuntimeError):
    """LLM-разбор не состоялся: сеть, таймаут, ключи, пустой ответ.

    Это не вердикт «разговор»: роутер обязан попробовать локальный разбор."""


@dataclass(frozen=True)
class IntentParse:
    """Результат структурированного разбора намерений.

    actions    — действия по порядку: ((id, параметр | None), …); пусто — команд нет.
    chat       — во фразе есть разговорная часть, на которую нужно ответить.
    confidence — уверенность модели [0.0 .. 1.0]; по умолчанию 1.0.
    """

    actions: tuple[tuple[str, Optional[str]], ...] = ()
    chat: bool = False
    confidence: float = 1.0
    topic: str | None = None  # id темы, new или ambiguous
    answer: bool = False  # текущая реплика целиком отвечает на уточнение
    objects: tuple[Description, ...] = ()
    purpose: Proposal | None = None


# ── разбиение на части ──────────────────────────────────────────────────

# Порядок важен: длинные связки раньше коротких.
_SPLIT_RE = re.compile(
    r"\s*(?:"
    r"[,;]\s*(?:а\s+|и\s+)?(?:(?:потом|затем|после\s+этого|ещё|еще|также)\s+)?"
    r"|\s+(?:а\s+)?(?:потом|затем|после\s+этого)\s+"
    r"|\s+и\s+(?:(?:потом|затем|ещё|еще|также)\s+)?"
    r"|\s+плюс\s+"
    r"|\s+а\s+также\s+"
    r")\s*",
    re.IGNORECASE,
)
MAX_UNITS = 4

_REPAIR = re.compile(
    r"(?<!\w)(?:хотя\s+нет|а\s+нет|нет(?:\s+лучше)?|вернее|точнее|"
    r"лучше\s+вместо\s+этого|вместо\s+этого|ой\s+нет|я\s+передумал[аи]?)(?!\w)",
    re.IGNORECASE,
)
_CANCEL = re.compile(
    r"(?:ну\s+)?(?:вс[её]\s+)?(?:отмен[аи]|отставить|отбой|не\s+(?:надо|нужно|стоит)|"
    r"(?:я\s+)?передумал[аи]?|ничего\s+не\s+(?:делай|меняй)|"
    r"оставь\s+(?:вс[её]\s+)?как\s+(?:есть|было)|забудь\s+об\s+этом)"
    r"(?:[,\s]+пожалуйста)?", re.IGNORECASE,
)
_CANCEL_END = re.compile(r"(?<!\w)" + _CANCEL.pattern + r"$", re.IGNORECASE)
_PUNCT = " \t\n.,;:!?…—–-"


def is_cancellation(text: str) -> bool:
    clean = text.strip(_PUNCT)
    return clean.lower() in {"нет", "стоп"} or bool(_CANCEL.fullmatch(clean))


@dataclass(frozen=True)
class Revision:
    original: str
    replacement: str
    # Без паузы одиночное «нет» двусмысленно. Нужна вторая команда.
    weak: bool = False


def revision_parts(text: str) -> Revision | None:
    """Граница исправления и замена. Пустая замена означает отзыв просьбы.

    Само наличие «нет» не доказывает коррекцию («добавь задачу проверить,
    есть билет или нет»). Роутер проверяет левую часть по реестру.
    """
    visible = unquoted(text)
    if _SPLIT_BLOCK_HEAD_RE.match(strip_polite(visible).strip()):
        return None
    for cue in reversed(list(_REPAIR.finditer(visible))):
        left = text[:cue.start()].rstrip(_PUNCT)
        if not left:
            continue
        right = text[cue.end():].strip(_PUNCT)
        weak = (cue[0].lower() == "нет"
                and not visible[:cue.start()].rstrip().endswith((",", "—", ".", ";"))
                and not visible[cue.end():].lstrip().startswith((",", "—")))
        if is_cancellation(right):
            return Revision(left, "")
        return Revision(left, right, weak)
    # Отмена без вводной связки, в том числе в расшифровке без пунктуации.
    cancel = _CANCEL_END.search(visible.rstrip(_PUNCT))
    if cancel:
        left = text[:cancel.start()].rstrip(_PUNCT)
        if left:
            return Revision(left, "")
    return None


_SPLIT_BLOCK_HEAD_RE = re.compile(
    r"^(?:(?:ну|да|кстати|слушай)\s+)*(?:"
    r"вчера|позавчера|прикинь|представь|если|помнишь\s+как"
    r"|он\s+(?:сказал|попросил|написал)|она\s+(?:сказала|попросила|написала)"
    r")(?!\w)",
    re.IGNORECASE,
)


def split_units(text: str) -> list[tuple[str, str]]:
    """Фраза → [(часть, связка_перед_ней)]. Связка первой части — пустая.

    Одна часть — фразу делить не на что. Больше MAX_UNITS частей —
    это перечисление или рассказ, а не план: возвращается целая фраза.
    Если начало фразы содержит маркер пересказа/условия/прошлого — фраза не режется.
    """
    s = (text or "").strip()
    if not s:
        return []
    if _SPLIT_BLOCK_HEAD_RE.match(strip_polite(s).strip()):
        return [(s, "")]
    units: list[tuple[str, str]] = []
    pos, sep = 0, ""
    for m in _SPLIT_RE.finditer(unquoted(s)):
        if m.start() == 0 or m.end() >= len(s):
            continue
        part = s[pos:m.start()].strip(" ,.;!?")
        if part:
            units.append((part, sep))
        sep = m.group(0)
        pos = m.end()
    tail = s[pos:].strip(" ,.;!?")
    if tail:
        units.append((tail, sep))
    if len(units) <= 1 or len(units) > MAX_UNITS:
        return [(s, "")]
    # «следующий трек, пожалуйста», «ну и погода» — часть из одних служебных
    # слов самостоятельной частью не является: фраза остаётся целой.
    if any(all(w in FILLERS for w in words(part)) for part, _ in units):
        return [(s, "")]
    return units


# ── допустимые слова вокруг триггера ────────────────────────────────────

# Вежливые обороты убираются целиком до проверки слов: в них есть «не»,
# которое вне оборота означает отрицание команды.
_POLITE_RE = re.compile(
    r"(?<!\w)(?:"
    r"если\s+(?:тебе\s+|вам\s+)?(?:не\s+)?(?:сложно|трудно|затруднит|можно)"
    r"|будь(?:те)?\s+(?:так\s+)?(?:добр[аы]?|любезн[аы]?|друг(?:ом)?|лапочкой)"
    r"|не\s+мог(?:ла)?\s+бы\s+(?:ты\s+)?"
    r"|(?:ты\s+)?не\s+могла\s+бы"
    r"|мог(?:ла)?\s+бы\s+(?:ты\s+)?"
    r"|можешь\s+(?:ли\s+)?(?:ты\s+)?"
    r"|я\s+(?:бы\s+)?(?:хочу|хотел|хотела)(?:\s+бы)?"
    r"|мне\s+(?:бы\s+)?(?:нужно|надо|хочется)"
    r")(?!\w)",
    re.IGNORECASE,
)

FILLERS = frozenset("""
пожалуйста плиз пж сакура слушай ну а и да давай давай-ка ка мне нам сейчас
быстренько быстро немного немножко чуть чуть-чуть чуточку ещё еще там тут это
эту этот кстати так вот теперь тогда уже снова опять на в во до к по для с
мою мой моё свою весь всю всё все же ж ли бы ты прошу будь-добра срочно просто
какая какой какие какое каков сколько есть у меня мои моя за как что где
""".split())

# Глаголы-носители: сами действия не называют («сделай потише»).
CARRIERS = frozenset("""
сделай сделайте поставь включи запусти давай покажи скажи расскажи дай
можешь можно хочу надо нужно
""".split())

SLOT_WORDS = frozenset("""
сегодня сейчас процент процента процентов градус градуса
градусов минут минуты минуту секунд секунды час часа часов раз раза
""".split())

# Временные слова будущего/суток разрешены только доменам расписания/погоды/напоминаний.
_TIME_SLOT_WORDS = frozenset({
    "завтра", "послезавтра", "утром", "вечером", "днём", "днем", "ночью",
})
_TIME_SLOT_DOMAINS = frozenset({
    "weather", "calendar", "schedule", "reminder", "alarm", "timer", "briefing", "task",
})

# Слова и фразы, после которых триггер — уже не просьба (отрицание, чужая речь, планы).
NEGATIONS = frozenset({
    "не", "нельзя", "никогда", "ни", "перестань", "хватит", "прекрати", "отставить",
})
_NEGATION_PHRASES_RE = re.compile(
    r"(?<!\w)(?:не\s+надо|не\s+стоит|лучше\s+не|ни\s+за\s+что)(?!\w)",
    re.IGNORECASE,
)
SELF_FUTURE_VERBS = frozenset("""
поставлю включу выключу закрою открою перезагружу усыплю удалю
забуду закоммичу собираюсь планирую буду будем придётся придется
""".split())
_PLAN_PHRASES_RE = re.compile(
    r"(?<!\w)(?:надо\s+будет|нужно\s+будет|хочу\s+потом|стоит\s+потом"
    r"|потом\s+(?:поставлю|включу|открою|закрою|сделаю))(?!\w)",
    re.IGNORECASE,
)
_CONDITIONAL_RE = re.compile(
    r"(?<!\w)(?:если|допустим|представь|вдруг|в\s+шутку|шучу|как\s+будто"
    r"|разве\s+что|а\s+что\s+если)(?!\w)",
    re.IGNORECASE,
)
_META_QUESTION_RE = re.compile(
    r"(?<!\w)(?:а\s+ты\s+умеешь|ты\s+умеешь|как\s+работает|как\s+работают"
    r"|зачем\s+нуж(?:ен|на|но|ны)|что\s+делает\s+(?!агент\b)|расскажи\s+про)(?!\w)",
    re.IGNORECASE,
)
NARRATIVE = frozenset("""
вчера позавчера когда-то раньше сказал сказала сказали говорил говорила
попросил попросила написал написала помнишь думал думала хотел хотела был
была были было прикинь
""".split())

# Слоты домена после триггера: «погода завтра в Питере» — город и «будет»
# относятся к запросу; «поставь чайник на кухне/на плиту» — бытовое место.
_DOMAIN_SLOTS = {
    "weather": re.compile(
        r"(?<!\w)(?:(?:в|во)\s+[a-zа-яё\-]+|будет|ожидается|обещают|ждать)(?!\w)",
        re.IGNORECASE),
    "kettle": re.compile(
        r"(?<!\w)(?:на\s+(?:кухне|работе|плит[уе]|даче)|дома)(?!\w)",
        re.IGNORECASE),
}

# Окончания повелительного наклонения: «скинь», «отправь», «перешли», «покажите».
_IMPERATIVE_RE = re.compile(r"(?:[ьй]|[^аеёиоуыэюя]и|ите|йте|ьте)$")

_WORD_RE = re.compile(r"[a-zа-яё0-9][a-zа-яё0-9\-]*", re.IGNORECASE)


def words(text: str) -> list[str]:
    return [w.lower() for w in _WORD_RE.findall(text or "")]


def _stem(word: str) -> str:
    """Грубая основа: без окончания, чтобы «музыку» узнала «музыка»."""
    return word[:4] if len(word) >= 5 else word


def strip_polite(text: str) -> str:
    return _POLITE_RE.sub(" ", text or "")


class UnitGuard:
    """Проверка «часть фразы — явная команда» для сработавшего триггера.

    Словарь домена строится из самого реестра: слова триггеров и описаний
    всех действий с тем же префиксом id («music.» — музыку, трек, песню…).
    Ручной список на каждое действие не нужен.
    """

    def __init__(self, declarations: Iterable[Declaration],
                 free_tail: Iterable[str] = ()):
        self._vocab: dict[str, set[str]] = {}
        self._literal: dict[str, set[str]] = {}
        self._free_tail = set(free_tail)
        for d in declarations:
            vocab = self._vocab.setdefault(self.domain(d.id), set())
            literal = self._literal.setdefault(self.domain(d.id), set())
            for chunk in (*d.triggers, d.desc):
                for w in words(chunk):
                    if len(w) >= 3:
                        vocab.add(_stem(w))
                        literal.add(w)
            if d.param is not None:
                self._free_tail.add(d.id)

    @staticmethod
    def domain(action_id: str) -> str:
        return (action_id or "").partition(".")[0]

    def takes_free_tail(self, action_id: str) -> bool:
        """После триггера идёт свободный текст (название, задача, запрос)."""
        return action_id in self._free_tail

    def _allowed(self, word: str, domain: str) -> bool:
        if word in _TIME_SLOT_WORDS:
            return domain in _TIME_SLOT_DOMAINS
        if word in FILLERS or word in CARRIERS or word in SLOT_WORDS:
            return True
        if word.isdigit() or re.fullmatch(r"\d+[%°]?", word):
            return True
        # У потенциального глагола мало первых четырёх букв («пере…»).
        if _IMPERATIVE_RE.search(word):
            return word in self._literal.get(domain, ())
        return _stem(word) in self._vocab.get(domain, ())

    def _span(self, text: str, trigger: str,
              decl: Optional[Declaration] = None) -> Optional[tuple[str, str]]:
        """Текст до и после команды. Командой считается триггер вместе с
        совпадением шаблона параметра: в «разверни хром на весь экран»
        слово «хром» — аргумент, а не посторонний текст."""
        m = re.search(rf"(?<!\w){re.escape(trigger)}(?!\w)", text, re.IGNORECASE)
        if not m:
            return None
        start, end = m.start(), m.end()
        if decl is not None and decl.param is not None:
            pm = re.search(decl.param.pattern, text, re.IGNORECASE)
            if pm:
                start, end = min(start, pm.start()), max(end, pm.end())
        after = text[end:]
        slots = _DOMAIN_SLOTS.get(self.domain(decl.id)) if decl is not None else None
        if slots is not None:
            after = slots.sub(" ", after)
        if decl is not None and decl.id in ("system.shutdown", "system.restart", "power.sleep"):
            # Отложенное время вырезается из хвоста, чтобы фраза дошла до _hold_deferred
            # и выдала честный отказ registry_deferred («по таймеру не умею»).
            after = _DELAY_RE.sub(" ", after)
        return text[:start], after

    def is_blocked_talk(self, text: str) -> bool:
        """Мета-вопросы, условные/шуточные маркеры и 1-е лицо планов о будущем."""
        clean = strip_polite(text)
        if _META_QUESTION_RE.search(clean):
            return True
        if _CONDITIONAL_RE.search(clean):
            return True
        if _NEGATION_PHRASES_RE.search(clean):
            return True
        return False

    def _rejects_future_or_neg(self, before: str, after: str, decl: Declaration,
                               clean_text: str) -> bool:
        domain = self.domain(decl.id)
        free = self.takes_free_tail(decl.id)
        prefix = words(before)
        suffix = words(after)
        if any(w in NEGATIONS or w in NARRATIVE for w in prefix):
            return True
        if not free and any(w in NEGATIONS for w in suffix):
            return True
        if _NEGATION_PHRASES_RE.search(before) or (not free and _NEGATION_PHRASES_RE.search(after)):
            return True
        if _CONDITIONAL_RE.search(before) or (not free and _CONDITIONAL_RE.search(after)):
            return True
        if _META_QUESTION_RE.search(clean_text) and not (
                decl.id == "companion.husk_status" and "агент" in clean_text.lower()):
            return True
        if domain not in _TIME_SLOT_DOMAINS:
            if any(w in SELF_FUTURE_VERBS for w in prefix) or (not free and any(w in SELF_FUTURE_VERBS for w in suffix)):
                return True
            if _PLAN_PHRASES_RE.search(before) or (not free and _PLAN_PHRASES_RE.search(after)):
                return True
        return False

    def is_command(self, text: str, trigger: str, decl: Declaration) -> bool:
        """Строгая проверка быстрого пути (без LLM).

        До триггера — только обращения, вежливые слова, глаголы-носители
        и слова домена (или одно «я»/«мы»: «я выполнил задачу 5»).
        После триггера:
          • действие со свободным хвостом — что угодно (это его аргумент);
          • любое беспараметрическое действие (в т.ч. многословный триггер) —
            только допустимые филлеры/носители/слова домена: посторонний хвост
            отклоняется в LLM/разговор.
        """
        clean_text = strip_polite(text)
        span = self._span(clean_text, trigger, decl)
        if span is None:
            # Триггер попал внутрь вежливого оборота — проверяем исходный текст.
            clean_text = text
            span = self._span(text, trigger, decl)
            if span is None:
                return False
        before, after = span
        domain = self.domain(decl.id)
        if self._rejects_future_or_neg(before, after, decl, clean_text):
            return False
        prefix = words(before)
        single = " " not in trigger.strip()
        if single and prefix[:2] == ["ну", "и"]:
            return False        # «ну и погода» — восклицание, не просьба
        if prefix not in (["я"], ["мы"]) and not all(self._allowed(w, domain) for w in prefix):
            return False
        if self.takes_free_tail(decl.id):
            return True
        return all(self._allowed(w, domain) for w in words(after))

    def is_plausible(self, text: str, trigger: str, decl: Declaration) -> bool:
        """Мягкая проверка — запасной путь, когда LLM недоступен."""
        if " " not in trigger.strip() and not self.takes_free_tail(decl.id):
            return self.is_command(text, trigger, decl)
        clean_text = strip_polite(text)
        span = self._span(clean_text, trigger, decl)
        if span is None:
            clean_text = text
            span = self._span(text, trigger, decl)
            if span is None:
                return False
        before, after = span
        if self._rejects_future_or_neg(before, after, decl, clean_text):
            return False
        prefix = words(before)
        if len(prefix) > 4:
            return False
        # Чужой глагол в повелительном наклонении перед триггером («скинь
        # следующий трек другу») — просьба о другом, не эта команда.
        domain = self.domain(decl.id)
        # При перестановке слов чужой глагол может быть и после объекта.
        # _span already removed supported place and time slots. An
        # unconsumed qualifier must not silently turn into the default
        # location or target just because the classifier is offline.
        if (domain in _DOMAIN_SLOTS and not self.takes_free_tail(decl.id)
                and any(not self._allowed(w, domain) for w in words(after))):
            return False
        outside = prefix if self.takes_free_tail(decl.id) else prefix + words(after)
        return not any(len(w) >= 4 and _IMPERATIVE_RE.search(w)
                       and not w.endswith("-нибудь") and not self._allowed(w, domain)
                       for w in outside)


# ── отложенное время ────────────────────────────────────────────────────

_DELAY_RE = re.compile(
    r"(?<!\w)(?:"
    r"через\s+(?:\d+\s*)?(?:пол\s*часа|полчаса|час(?:а|ов)?|минут[уы]?|мин|секунд[уы]?|"
    r"пару\s+\w+|несколько\s+\w+|[а-яё]+\s+(?:час(?:а|ов)?|минут[уы]?))"
    r"|в\s+\d{1,2}(?:[:.]\d{2})"
    r"|в\s+\d{1,2}\s+(?:час(?:а|ов)?|утра|вечера|ночи|дня)"
    r"|(?:после|до)\s+\d{1,2}(?:[:.]\d{2})?"
    r"|в\s+(?:полночь|полдень)"
    r"|(?:ближе\s+к\s+)?(?:вечером|утром|ночью|попозже|позже|потом)"
    r"|когда\s+\w+"
    r")(?!\w)",
    re.IGNORECASE,
)


def find_delay(text: str) -> Optional[str]:
    """«через час», «в 23:00», «вечером» → найденный оборот, иначе None."""
    m = _DELAY_RE.search(text or "")
    return m.group(0).strip() if m else None


# ── контекст следующего шага ────────────────────────────────────────────

_IMPLIED = {"music": "playing:music", "youtube": "window:youtube",
            "browser": "window:browser"}


def implied_context(action_id: str, param: Optional[str] = None) -> Optional[str]:
    """Что станет верным после шага: «включи музыку» → играет музыка,
    поэтому следующее «сделай погромче» относится к ней."""
    domain = UnitGuard.domain(action_id)
    if domain == "open":
        p = (param or "").lower()
        return "playing:music" if not p or "музык" in p else None
    return _IMPLIED.get(domain)
