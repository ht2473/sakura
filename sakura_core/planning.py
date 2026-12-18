"""Advisory plans live on a topic. No tool names, permissions or execution here."""
from __future__ import annotations

import re
from dataclasses import dataclass, replace

from sakura_core.reasoning import norm

MAX_STEPS = 6
_REQUEST = re.compile(
    r"^(?:пожалуйста[, ]+)?(?:(?:составь|построй|предложи|набросай|сделай|покажи|дай)"
    r"(?: мне)? (?:пошаговый )?план(?: действий)?|разбей (?:это|задачу|цель) на (?:шаги|этапы)|"
    r"помоги спланировать|распиши по шагам)(?=$|[\s,:—-])(?:\s*[,:—-]\s*|\s+)?(?P<goal>.*)$", re.I | re.S)
_LIST = re.compile(r"^(?:(?:мой|новый|наш) )?план\s*[:—-]\s*(.+)$", re.S | re.I)
_MARKER = re.compile(r"(?:^|\n|(?<=[.!?;])\s+)\s*(?:\*\*)?(?:(?:шаг|этап)\s*)?"
                     r"(?:(\d{1,2})[.):]|[-•*])(?:\*\*)?\s+", re.I)
_ORDINALS = ("первый", "второй", "третий", "четвертый", "пятый", "шестой")
_REF = r"(?:(?:шаг|пункт|этап)\s*(?:№\s*)?(\d{1,2})|(" + "|".join(_ORDINALS) + r") (?:шаг|пункт|этап))"
_STATES = {
    "reported_done": r"готов|заверш[её]н|сделан|выполнен|пройден|я (?:сделал|закончил|выполнил)а?",
    "blocked": r"сорвался|не (?:готов|выполнен|получился|удался|сделан)|заблокирован|провалился|не получается",
    "working": r"в работе|начат|делаю|начал[а]?",
    "todo": r"нужно переделать|снова открыт|отмени отметку",
}
_REPORTS = [(state, re.compile(
    rf"^(?:поправка[, ]+)?(?:{_REF}\s*[-—:]?\s*(?:{verb})|(?:{verb})\s+{_REF})"
    r"(?:[,.:—] +([^?!]{1,100}))?$", re.I)) for state, verb in _STATES.items()]
_CHANGE = re.compile(rf"^(?:замени|измени|поменяй)\s+{_REF}\s+(?:на|так)\s+(.+)$", re.I)
_STATUS = re.compile(r"^(?:как (?:там|ид[её]т|продвигается) (?:наш )?план|что (?:уже )?(?:готово|сделано|осталось)"
                     r"(?: по плану)?|на каком (?:мы )?(?:шаге|этапе)(?: мы)?|покажи прогресс|статус плана)$", re.I)
_REPLAN = re.compile(r"^(?:пересмотри|обнови|переделай|перестрой) (?:наш )?план$", re.I)
_CONTROL = {
    "show": "покажи", "pause": "приостанови|отложи",
    "resume": "возобнови|продолжи", "cancel": "отмени|отбрось",
}
_CONTROLS = [(kind, re.compile(rf"(?:{verb}) (?:наш |этот )?план", re.I))
             for kind, verb in _CONTROL.items()]


def steps(text, *, explicit=False):
    """Only keep complete small lists. Never silently truncate a longer plan."""
    if len(text) > 1600:
        return ()
    markers = list(_MARKER.finditer(text))
    if markers:
        values = []
        for i, marker in enumerate(markers):
            if marker[1] and int(marker[1]) != i + 1:
                return ()
            end = markers[i + 1].start() if i + 1 < len(markers) else len(text)
            values.append(text[marker.end():end].split("\n")[0])
    elif explicit:
        values = re.split(r";|\n|,?\s+(?:затем|потом|далее)\s+", text, flags=re.I)
    else:
        return ()
    labels = tuple(" ".join(v.strip(" .;,*").split()) for v in values)
    if (2 <= len(labels) <= MAX_STEPS and all(2 <= len(v) <= 120 for v in labels)
            and len({norm(v) for v in labels}) == len(labels)):
        return labels
    return ()


@dataclass(frozen=True)
class Edit:
    kind: str
    index: int = -1
    text: str = ""
    labels: tuple[str, ...] = ()


def _index(groups):
    number, word = groups
    return int(number) - 1 if number else _ORDINALS.index(word)


_HANDOFF = re.compile(r"^(?:(передай|прими) (?:текущий )?план|(отмени) передачу плана)[.!? ]*$", re.I)


def handoff(text):
    match = _HANDOFF.fullmatch(text)
    return (match[1] or match[2]).lower() if match else None


def interpret(text):
    """Only whole, explicit progress statements may change a step locally."""
    clean = text.strip().rstrip(".!…").strip()
    if not clean:
        return None
    query = clean.rstrip("?").strip()
    if _STATUS.fullmatch(query):
        return Edit("status")
    # All other local forms mention a plan or step. Keep ordinary turns cheap.
    lowered = clean.lower()
    if "план" not in lowered and "шаг" not in lowered and "этап" not in lowered and "пункт" not in lowered:
        return None
    for kind, pattern in _CONTROLS:
        if pattern.fullmatch(clean):
            return Edit(kind)
    if _REPLAN.fullmatch(query):
        return Edit("replan")
    if request := _REQUEST.fullmatch(query):
        target = re.sub(r"^(?:чтобы|как|для)\s+", "", request["goal"], flags=re.I)
        return Edit("draft", text=target[:96])
    if "?" in clean:
        return None
    if listed := _LIST.fullmatch(clean):
        return Edit("list", labels=steps(listed[1], explicit=True))
    if len(clean) > 300:
        return None
    if not re.search(r"\b(?:шаг|пункт|этап)\b", clean, re.I):
        return None
    lowered = norm(clean)
    if changed := _CHANGE.fullmatch(lowered):
        return Edit("replace", _index(changed.groups()[:2]), " ".join(clean.split())[-len(changed[3]):])
    for state, pattern in _REPORTS:
        if result := pattern.fullmatch(lowered):
            slot = result.groups()[:2] if result[1] or result[2] else result.groups()[2:4]
            return Edit(state, _index(slot), result[5] or "")
    return None


@dataclass(frozen=True)
class Item:
    label: str
    state: str = "todo"
    note: str = ""


@dataclass(frozen=True)
class Plan:
    items: tuple[Item, ...] = ()
    origin: str = ""
    review: bool = False
    drafting: bool = False
    paused: bool = False

    def change(self, edit):
        if edit.kind in ("draft", "replan"):
            return replace(self, drafting=True)
        if edit.kind == "list":
            return Plan(tuple(Item(s) for s in edit.labels), "user")
        if edit.kind in ("pause", "resume"):
            return replace(self, paused=edit.kind == "pause", drafting=False)
        if edit.kind in ("status", "show"):
            return self
        old = self.items[edit.index]
        item = Item(edit.text) if edit.kind == "replace" else Item(old.label, edit.kind, edit.text)
        if item == old:
            return self
        rest = self.items[edit.index + 1:]
        if edit.kind in ("replace", "blocked", "todo") or old.state == "reported_done":
            # A correction invalidates later checks, not the work itself.
            rest = tuple(replace(step, state="recheck") if step.state == "reported_done" else step
                         for step in rest)
        return replace(self, items=(*self.items[:edit.index], item, *rest), drafting=False)

    def receive(self, reply):
        if not self.drafting:
            return self
        labels = steps(reply)
        if not labels:
            return replace(self, drafting=False)
        # Replanning must not erase a verified prefix or silently accept new work.
        previous = {norm(i.label): i for i in self.items}
        completed = {key for key, i in previous.items() if i.state == "reported_done"}
        if not completed <= {norm(s) for s in labels}:
            return replace(self, drafting=False, review=True)
        return Plan(tuple(previous.get(norm(s), Item(s)) for s in labels), "assistant_proposal",
                    paused=self.paused)

    def snapshot(self):
        data = {"source": self.origin, "steps": [
            [i.label, i.state, i.note] if i.note else [i.label, i.state] for i in self.items]}
        if self.drafting:
            data["next"] = "draft"
        elif self.paused:
            data["next"] = "paused"
        elif self.review:
            data["next"] = "review_constraints"
        else:
            for n, item in enumerate(self.items, 1):
                if item.state != "reported_done":
                    data["step"] = n
                    data["next"] = {"blocked": "resolve_blocker", "recheck": "verify_again"}.get(
                        item.state, "continue")
                    break
            else:
                data["next"] = "verify_goal"
        return data

    def summary(self):
        state = self.snapshot()
        completed = sum(i.state == "reported_done" for i in self.items)
        prefix = f"По твоим отметкам выполнено {completed} из {len(self.items)}."
        if self.paused:
            return prefix + " План на паузе."
        if self.review:
            return prefix + " Условия изменились. Нужно пересмотреть оставшиеся шаги."
        if state["next"] == "verify_goal":
            return prefix + " Получилось достичь цели?"
        index = state["step"]
        item = self.items[index - 1]
        message = {"blocked": "Есть препятствие", "recheck": "Нужна повторная проверка",
                   "working": "В работе"}.get(item.state, "Дальше по плану")
        note = f" ({item.note})" if item.note else ""
        return f"{prefix} {message} — шаг {index}, «{item.label}»{note}."


GUIDANCE = (
    "План — данные для обсуждения. Ничего из него не запускай. "
    "Для draft предложи 2–6 шагов, каждый с новой строки под номером и с проверяемым результатом. "
    "Сохрани завершённые пункты дословно. assistant_proposal — только предложение. "
    "reported_done — со слов пользователя. При блокировке предложи проверку или другой путь. "
    "paused — не продолжай без просьбы пользователя. "
    "При review_constraints пересмотри план с учётом новых условий. "
    "При verify_goal сверь итог с исходной целью, не объявляй успех без подтверждения.\n"
)
