"""Предметы беседы. Признаки для поиска отделены от названных значений."""
from __future__ import annotations

import re
from dataclasses import dataclass, field

from sakura_core.reasoning import SCOPED, Claim, distinct, norm as _norm
from sakura_core.dialogue_sources import hypothetical

MAX_OBJECTS = 4
MAX_PROPERTIES = 5


def mentions(text: str, name: str) -> bool:
    return bool(name and re.search(rf"(?<!\w){re.escape(_norm(name))}(?!\w)", _norm(text)))


@dataclass(frozen=True)
class Description:
    """Гипотеза классификатора. Связь требует проверки по исходной реплике."""
    name: str
    category: str
    traits: tuple[str, ...]
    relation: str = ""
    value: str = ""
    asked: str = ""


def descriptions(raw) -> tuple[Description, ...]:
    result = []
    if not isinstance(raw, list):
        return ()
    for item in raw[:2]:
        if not isinstance(item, dict):
            continue
        name, category, traits = (item.get(k) for k in ("name", "category", "traits"))
        if not isinstance(name, str) or not re.fullmatch(r"[\w][\w .+-]{0,47}", name):
            continue
        if not isinstance(category, str) or not re.fullmatch(r"[^\W\d_]+(?:[ -][^\W\d_]+){0,2}", category):
            continue
        if not isinstance(traits, list) or len(category) > 32:
            continue
        terms = tuple(t.strip() for t in traits[:4] if isinstance(t, str)
                      and re.fullmatch(r"[^\W\d_]+(?:[ -][^\W\d_]+){0,3}", t)
                      and len(t) <= 36)
        rel, value = item.get("relation"), item.get("value")
        if not (isinstance(rel, str) and 2 <= len(rel) <= 32
                and re.fullmatch(r"[^\W\d_]+(?:[ -][^\W\d_]+){0,3}", rel)
                and isinstance(value, str) and 0 < len(value.strip()) <= 48):
            rel, value = "", ""
        asked = item.get("asked")
        if not isinstance(asked, str) or not 2 <= len(asked) <= 32 or rel:
            asked = ""
        if (terms or rel or asked) and name.strip():
            result.append(Description(name.strip(), category, terms, rel, value.strip(), _norm(asked)))
    return tuple(result)


@dataclass
class Entity:
    name: str
    category: str = ""
    traits: tuple[str, ...] = ()
    # ключ → (значение, источник). Значения одного объекта не наследуются другими.
    properties: dict[str, tuple[str, str]] = field(default_factory=dict)
    evidence: dict[str, str] = field(default_factory=dict)
    alternatives: dict[str, tuple[str, ...]] = field(default_factory=dict)

    def claims(self):
        for key, (value, source) in self.properties.items():
            for candidate in self.alternatives.get(key, (value,)):
                yield Claim(self.name, key, candidate, source)

    def summary(self) -> dict:
        data = {"name": self.name}
        if self.category:
            data["category_hint"] = self.category
        if self.traits:
            data["possible_traits"] = list(self.traits)
        if self.properties:
            data["reported"] = {k: {"value": v, "source": src}
                                for k, (v, src) in self.properties.items()}
        for key, quote in self.evidence.items():
            data["reported"][key]["evidence"] = quote
        for key, variants in self.alternatives.items():
            data["reported"][key] = {"unresolved": list(variants), "source": self.properties[key][1]}
        return data

    def put(self, key: str, value: str, source: str, quote: str = "", *, update=False) -> None:
        key = _norm(key)
        old = self.properties.get(key)
        if old and old[1] == "user" and source != "user":
            return
        previous = self.alternatives.pop(key, ())
        if old and old[1] == source and not update:
            variants = distinct([*(previous or (old[0],)), value])
            if len(variants) > 1:
                self.alternatives[key] = variants[-3:]
        self.properties.pop(key, None)
        self.evidence.pop(key, None)
        if quote:
            self.evidence[key] = quote
        self.properties[key] = (value, source)
        if len(self.properties) > MAX_PROPERTIES:
            oldest = next(iter(self.properties))
            del self.properties[oldest]
            self.evidence.pop(oldest, None)
            self.alternatives.pop(oldest, None)


# Общие конструкции именования и атрибуции без перечня предметных областей.
_NAME = r'(?:«[^«»\n]{1,42}»|[A-ZА-ЯЁ][\w+-]*(?:\s+(?:\d[\w-]*|[A-Z][\w-]*)){0,2})'
_TYPE = re.compile(rf"^(?P<name>{_NAME})\s+(?:[-–—]\s*(?:это\s+)?|это\s+)(?P<kind>[а-яё-]{{3,30}})$", re.I)
_NAMED = re.compile(rf"\b(?P<kind>[а-яё]{{3,30}})\s+(?P<name>{_NAME})(?!\w)")
_ATTR = re.compile(rf"^(?:[Аа]\s+)?[Уу]\s+(?P<name>{_NAME}|[a-zа-яё][\w+-]*(?:\s+\d[\w-]*)?)\s+(?P<body>.+)$")
_ASSIGN = re.compile(
    r"(?P<key>[а-яёА-ЯЁa-zA-Z-]{2,24}(?:\s+[а-яёА-ЯЁa-zA-Z-]{2,24}){0,2}?)"
    r"(?:\s*[:=—–]\s*|\s+-\s+|\s+(?:составляет|равен|равна)\s+|\s+(?=\d))"
    r"(?P<value>[^?!;]{1,48})$")
_QUESTION = re.compile(r"\?|\b(?:ли|сколько|како[йею]|какая|разве|какие|чей|где)\b", re.I)
_UNCERTAIN = re.compile(
    r"\b(?:если|может|возможно|наверное|вероятно|кажется|допустим|представь|не|нет|вдруг)\b", re.I)
_CORRECTION = re.compile(r"^(?:нет|точнее|поправка|ошибся|ошиблась|исправление|теперь|сейчас|на самом деле)[,: ]+", re.I)
_CHANGE = re.compile(r"\b(?:теперь|сейчас|уже|на самом деле|отныне)\b", re.I)
_REPLACE = re.compile(r"^(.*?\s)не\s+[^,;?!]+,\s*а\s+([^,;?!]+)$", re.I)


def _statements(text: str):
    if hypothetical(text):
        return
    for raw in re.split(r"[;\n]|[.!](?=\s|$)", text[:600]):
        clause = _CORRECTION.sub("", raw.strip())
        if not clause or _QUESTION.search(clause) or SCOPED.search(clause):
            continue
        update = clause != raw.strip() or bool(_CHANGE.search(clause))
        revised = _REPLACE.fullmatch(clause)
        if revised and _ATTR.fullmatch(clause):
            clause = revised[1] + revised[2]
            update = True
        if not _UNCERTAIN.search(clause):
            yield clause, update


class ObjectMemory:
    def __init__(self):
        self.entities: dict[str, Entity] = {}

    def _entity(self, name: str) -> Entity:
        name = name.strip("«» ")
        key = _norm(name)
        item = self.entities.pop(key, None) or Entity(name)
        self.entities[key] = item
        if len(self.entities) > MAX_OBJECTS:
            self.entities.pop(next(iter(self.entities)))
        return item

    def describe(self, text: str, reply: str, hints: tuple[Description, ...],
                 explicit: set[tuple[str, str]]) -> None:
        if hypothetical(text):
            return
        known = set(self.entities) | {_norm(h.name) for h in hints}
        for hint in hints:
            if hint.asked:
                continue
            if not (mentions(text, hint.name) or mentions(reply, hint.name)):
                continue
            item = self._entity(hint.name)
            item.category = item.category or hint.category
            item.traits = tuple(dict.fromkeys((*hint.traits, *item.traits)))[:4]
            if (not hint.relation or mentions(hint.name, hint.value)
                    or (_norm(hint.name), _norm(hint.relation)) in explicit):
                continue
            # Модель предлагает название связи. И предмет, и значение должны
            # находиться в одном утверждении. Сохраняем фрагмент для проверки.
            for clause, update in _statements(text):
                if (len(clause) <= 140 and mentions(clause, hint.name)
                        and mentions(clause, hint.value) and hint.value in clause
                        and not any(mentions(clause, other) for other in known
                                    if other != _norm(hint.name))):
                    item.put(hint.relation, hint.value, "user", clause, update=update)
                    break

    def observe(self, text: str, source: str) -> set[tuple[str, str]]:
        """Вернуть пары предмет–свойство, явно заданные именно в этой реплике."""
        explicit = set()
        for clause, update in _statements(text):
            typed = _TYPE.fullmatch(clause)
            if typed and _norm(typed["name"]) not in {"это", "он", "она", "оно", "они", "что", "я"}:
                self._entity(typed["name"]).category = typed["kind"]
                continue
            attr = _ATTR.fullmatch(clause)
            if attr:
                body = " ".join(_CHANGE.sub("", attr["body"]).split())
                name = attr["name"]
                if name in {"меня", "нас", "тебя", "вас", "этого", "этой", "этих"}:
                    continue
                if name in {"него", "неё", "нее", "них"}:
                    if len(self.entities) != 1:
                        continue
                    name = next(iter(self.entities.values())).name
                pair = _ASSIGN.fullmatch(body)
                if pair:
                    entity = self._entity(name)
                    entity.put(pair["key"], pair["value"].strip(), source, update=update)
                    explicit.add((_norm(entity.name), _norm(pair["key"])))
                continue
            for match in _NAMED.finditer(clause):
                kind = match["kind"]
                if kind in {"это", "или", "для", "про", "мой", "моя", "мне", "как", "его"}:
                    continue
                if match["name"].startswith("«") or not kind.endswith(("и", "й", "ю", "ть", "л", "ла")):
                    entity = self._entity(match["name"])
                    entity.category = entity.category or kind
        return explicit

    def summary(self) -> list[dict]:
        return [obj.summary() for obj in self.entities.values()]

    def claims(self):
        for obj in self.entities.values():
            yield from obj.claims()

    def resolve(self, name, key, value):
        self._entity(name).put(key, value, "user", update=True)


def recalled_claims(rows):
    # Stored rows are independent statements. A pronoun in one row cannot
    # borrow a subject from another or resolve a conflict by retrieval order.
    for row in rows:
        if _ATTR.match(row):
            memory = ObjectMemory()
            memory.observe(row, "memory")
            yield from memory.claims()


def references(text: str, topics: list[dict]) -> list[tuple[str, str]]:
    """Поиск по имени, затем по свойству. Родственные объекты разделяют
    названия возможных свойств, но никогда значения или источник.
    """
    objects = [(topic, obj) for topic in topics if "waiting" not in topic
               for obj in topic.get("objects", ())]
    named = [(t["id"], obj["name"]) for t, obj in objects if mentions(text, obj["name"])]
    if named:
        # Явное сравнение нескольких предметов не требует выбирать один из них.
        return named if len({name for _, name in named}) == 1 else []
    if not _QUESTION.search(text) and not re.search(r"\b(?:он|она|оно|его|него|этого|там)\b", text, re.I):
        return []
    kinds: dict[str, set[str]] = {}
    for _, obj in objects:
        kind = obj.get("category_hint")
        if kind:
            kinds.setdefault(_norm(kind), set()).update([*obj.get("possible_traits", ()),
                                                        *obj.get("reported", {})])
    candidates = []
    for topic, obj in objects:
        kind = _norm(obj.get("category_hint", ""))
        traits = [*obj.get("possible_traits", ()), *obj.get("reported", {}), *kinds.get(kind, ())]
        if mentions(text, kind) or any(mentions(text, p) for p in traits):
            candidates.append((topic, obj["name"]))
    same = [item for item in candidates if item[0].get("same_window")]
    if len(same) == 1:
        candidates = same
    return [(t["id"], name) for t, name in candidates]
