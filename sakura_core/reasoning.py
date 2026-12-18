"""Bounded evidence review. No I/O, model calls, action selection or durable writes."""
from __future__ import annotations

import re
from dataclasses import dataclass
from decimal import Decimal


def norm(text: str) -> str:
    return " ".join(text.casefold().replace("ё", "е").split())


# Only dimensions for which exact conversion is unambiguous. Never compare
# unknown units by the numeric part alone (e.g. ambiguous "м" vs "мин").
_UNITS = {
    "мм": ("length", 1), "см": ("length", 10), "м": ("length", 1000), "км": ("length", 1000000),
    "г": ("mass", 1), "кг": ("mass", 1000), "мг": ("mass", Decimal("0.001")),
    "мл": ("volume", 1), "л": ("volume", 1000),
    "сек": ("time", 1), "мин": ("time", 60), "ч": ("time", 3600),
    "процента": ("%", 1), "процентов": ("%", 1), "процент": ("%", 1),
}
# Одинаковые размерности в диктовке и в сокращённых записях.
for _symbol, _forms in {
    "мм": "миллиметр миллиметра миллиметров", "см": "сантиметр сантиметра сантиметров",
    "м": "метр метра метров", "км": "километр километра километров",
    "г": "грамм грамма граммов", "кг": "килограмм килограмма килограммов",
    "мг": "миллиграмм миллиграмма миллиграммов", "мл": "миллилитр миллилитра миллилитров",
    "л": "литр литра литров", "сек": "секунда секунды секунд",
    "мин": "минута минуты минут", "ч": "час часа часов",
}.items():
    _UNITS.update(dict.fromkeys(_forms.split(), _UNITS[_symbol]))

_NUMBER = re.compile(r"([+-]?\d{1,15}(?:[.,]\d{1,8})?)\s*([а-яёa-z%₽°]{0,16})")
_QUERY = re.compile(r"\?|\b(?:сколько|како[йею]|какая|какие|чей|где|кто|когда|сравни|напомни|скажи|назови)\b", re.I)
SCOPED = re.compile(
    r"\b(?:раньше|был[аио]?|вчера|позавчера|прежде|будет|завтра|планируется|когда-то|в прошлом|"
    r"если|допустим|представь|при|после|до того|по состоянию на|"
    r"в понедельник|во вторник|в среду|в четверг|в пятницу|в субботу|в воскресенье|"
    r"\d{1,2}[./]\d{1,2}[./]\d{2,4}|\d{1,2}\s+(?:января|февраля|марта|апреля|мая|июня|июля|"
    r"августа|сентября|октября|ноября|декабря)|в \d{4} году)\b", re.I)
_PAST = re.compile(r"\b(?:истори[июя]|изменил\w*|менял\w*)\b", re.I)
_COMPARE = re.compile(r"\bсравни(?:те)?\b", re.I)


def scalar(text: str):
    value = norm(text).rstrip(".")
    match = _NUMBER.fullmatch(value)
    if not match:
        return "text", value
    unit, scale = _UNITS.get(match[2], (match[2], 1))
    return unit, Decimal(match[1].replace(",", ".")) * scale


def distinct(values):
    result = {}
    for value in values:
        result.setdefault(scalar(value), value)
    return tuple(result.values())


@dataclass(frozen=True)
class Claim:
    name: str
    key: str
    value: str
    source: str


@dataclass(frozen=True)
class Conflict:
    name: str
    key: str
    values: tuple[str, ...]
    source: str

    def question(self):
        options = " или ".join(f"«{v}»" for v in self.values)
        return f"Хочу уточнить про «{self.name}». {self.key.capitalize()} — {options}?"


@dataclass(frozen=True)
class Review:
    facts: tuple[Claim, ...] = ()
    conflict: Conflict | None = None
    comparison: str = ""

    def context(self):
        if not self.facts:
            return {}
        data = {"facts": [vars(f) for f in self.facts]}
        if self.comparison:
            data["comparison"] = self.comparison
        return data


def _comparison(facts):
    if len(facts) != 2:
        return ""
    a, b = facts
    if a.key != b.key or a.name == b.name or "assistant" in (a.source, b.source):
        return ""
    unit, left = scalar(a.value)
    other, right = scalar(b.value)
    if unit != other or not isinstance(left, Decimal) or not isinstance(right, Decimal):
        return ""
    sign = "=" if left == right else ">" if left > right else "<"
    return f"{a.key}: {a.name} {sign} {b.name}"


def _word(term):
    return re.compile(rf"(?<!\w){re.escape(term)}(?!\w)")


def _requested(text, key):
    if _word(key).search(text):
        return True
    # Dative case after "по". Never infer the dimension of a comparison
    # solely from the fact that both objects have one known property.
    if re.fullmatch(r"[а-я]{3,}[ая]", key):
        return bool(_word("по " + key[:-1] + "е").search(text))
    if re.fullmatch(r"[а-я]{3,}[бвгджзклмнпрстфхцчшщ]", key):
        return bool(_word("по " + key + "у").search(text))
    return False


def review(query, claims, *, referent="", asked=()):
    """Use only the requested attributes of subjects in scope. Never mix sources
    as votes. Current user reports outrank recalled text and model replies.
    """
    if not claims or (not _QUERY.search(query) and not asked) or _PAST.search(query) or SCOPED.search(query):
        return Review()
    text = norm(query)
    named = {norm(c.name) for c in claims if _word(norm(c.name)).search(text)}
    if not named and referent:
        named = {norm(referent)}
    grouped = {}
    for claim in claims:
        subject = norm(claim.name)
        if subject in named:
            grouped.setdefault((subject, claim.key), []).append(claim)
    targets = {slot for slot in grouped if _requested(text, slot[1])}
    if not targets:
        targets = {slot for slot in grouped if slot in asked}
    if not targets and len(named) > 1 and _COMPARE.search(text):
        common = {key for _, key in grouped if all((subject, key) in grouped for subject in named)}
        rest = _COMPARE.sub("", text)
        for name in named:
            rest = _word(name).sub("", rest)
        if len(common) == 1 and not re.sub(r"\b(?:и|с|со|пожалуйста)\b|[\s,.!?]", "", rest):
            targets = {(name, key) for name in named for key in common}
    result = []
    for slot, group in grouped.items():
        if slot not in targets:
            continue
        for source in ("user", "memory", "assistant"):
            candidates = [c for c in group if c.source == source]
            if candidates:
                break
        if not candidates:
            continue
        first = candidates[0]
        values = distinct(c.value for c in candidates)
        if len(values) > 1:
            if source != "assistant":
                return Review(conflict=Conflict(first.name, first.key, values[:3], source))
            continue
        result.append(first)
    return Review(tuple(result[:6]), comparison=_comparison(result))
