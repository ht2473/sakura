"""Изменения между выгрузками расписания.

Окно сравнения — (сегодня, последний день новой выгрузки]: сегодняшние пары
могли пропасть с сайта просто потому, что прошли, а дни за горизонтом сайт
ещё не показывает. Перенос — пара «отменена + добавлена» с той же
дисциплиной в пределах окна.
"""
from __future__ import annotations

from dataclasses import dataclass
from datetime import date

from sakura_core.schedule.parse import Lesson

_WD = ["пн", "вт", "ср", "чт", "пт", "сб", "вс"]


@dataclass(frozen=True)
class Change:
    kind: str                    # added | removed | moved | room_changed | teacher_changed | kind_changed | time_changed
    lesson: Lesson               # новая версия (для removed — отменённая)
    old: Lesson | None = None

    def when(self) -> date:
        return self.lesson.date

    def to_dict(self) -> dict:
        from sakura_core.schedule.store import lesson_to_dict
        d = {"kind": self.kind, "lesson": lesson_to_dict(self.lesson)}
        if self.old is not None:
            d["old"] = lesson_to_dict(self.old)
        return d

    def text(self) -> str:
        x, o = self.lesson, self.old
        day = f"{x.date:%d.%m} ({_WD[x.date.weekday()]})"
        subj = short_subject(x.subject)
        kl = kind_label(x.kind, x.kind_raw)
        kind_part = f", {kl}" if kl else ""
        if self.kind == "added":
            return end_dot(f"Новая пара {day} в {x.start:%H:%M}: {subj}{lesson_tail(x)}")
        if self.kind == "removed":
            t = short_teacher(x.teacher)
            t_part = f", {t}" if t else ""
            return end_dot(f"Отменили пару {day} в {x.start:%H:%M}: {subj}{kind_part}{t_part}")
        if self.kind == "moved" and o is not None:
            return end_dot(f"Перенесли {subj}: было {o.date:%d.%m} {o.start:%H:%M}, "
                           f"стало {day} {x.start:%H:%M}{lesson_tail(x)}")
        if self.kind == "room_changed" and o is not None:
            return f"{day} {subj}{kind_part} — другая аудитория: {x.room or 'не указана'} (была {o.room or '—'})."
        if self.kind == "time_changed" and o is not None:
            return f"{day} {subj}{kind_part} — теперь до {x.end:%H:%M} (было до {o.end:%H:%M})."
        if self.kind == "teacher_changed":
            new_t = short_teacher(x.teacher) or x.teacher
            if o is not None and o.teacher:
                return f"{day} {subj}{kind_part} — другой преподаватель: {new_t} (был {short_teacher(o.teacher)})."
            return end_dot(f"{day} {subj}{kind_part} — другой преподаватель: {new_t}")
        if self.kind == "kind_changed":
            new_k = kl or x.kind_raw or "не указан"
            old_k = (kind_label(o.kind, o.kind_raw) or o.kind_raw) if o is not None else ""
            if old_k:
                return f"{day} {subj} — другой тип занятия: {new_k} (было: {old_k})."
            return f"{day} {subj} — другой тип занятия: {new_k}."
        return f"Изменение в расписании {day}: {subj}."


_KIND_LABELS = {
    "lecture": "лекция",
    "seminar": "семинар",
    "lab": "лабораторная",
    "exam": "экзамен",
    "credit": "зачёт",
    "consult": "консультация",
}


def short_subject(subject: str) -> str:
    """Для речи и уведомлений: без уточнения в скобках."""
    import re
    s = re.sub(r"\s*\([^)]*\)", "", subject).strip()
    return s or subject


def short_teacher(teacher: str) -> str:
    """«Иванов Иван Иванович» → «Иванов И. И.»; «Иванов И.И.» → «Иванов И. И.»."""
    import re
    s = " ".join((teacher or "").split())
    if not s:
        return ""
    s = re.sub(r"([А-ЯЁA-Z])\.([А-ЯЁA-Z])\.", r"\1. \2.", s)
    parts = s.split()
    if len(parts) < 2:
        return s
    surname = parts[0]
    initials = [f"{p[0].upper()}." for p in parts[1:3] if p.rstrip(".")]
    return f"{surname} {' '.join(initials)}".strip()


def kind_label(kind: str, kind_raw: str = "") -> str:
    """Короткий вид занятия для речи и уведомлений."""
    raw = (kind_raw or "").strip()
    low = raw.lower()
    if "спз" in low:
        return "СПЗ"
    if "ипз" in low:
        return "семинар ИПЗ"
    if "диф" in low and "зач" in low:
        return "дифзачёт"
    if kind in _KIND_LABELS:
        return _KIND_LABELS[kind]
    return raw


def room_suffix(room: str) -> str:
    if not room:
        return ""
    return f", аудитория {room}" if room[:1].isdigit() else f", {room}"


def end_dot(text: str) -> str:
    """Добавить точку в конец, не дублируя её после инициалов («И. И.»)."""
    return text if text.endswith(".") else f"{text}."


def lesson_tail(x: Lesson) -> str:
    """Аудитория, вид занятия и преподаватель (фамилия и инициалы) через запятую."""
    parts = []
    if x.room:
        parts.append(f"аудитория {x.room}" if x.room[:1].isdigit() else x.room)
    kl = kind_label(x.kind, x.kind_raw)
    if kl:
        parts.append(kl)
    t = short_teacher(x.teacher)
    if t:
        parts.append(t)
    return (", " + ", ".join(parts)) if parts else ""


def diff(old: list[Lesson], new: list[Lesson], today: date) -> list[Change]:
    if not new:
        return []
    horizon = max(x.date for x in new)

    def window(xs):
        return {x.uid: x for x in xs if today < x.date <= horizon}

    o, n = window(old), window(new)
    changes: list[Change] = []
    added = [n[k] for k in n.keys() - o.keys()]
    removed = [o[k] for k in o.keys() - n.keys()]

    # Перенос: одна дисциплина ушла и появилась в окне — пара по ближайшей дате.
    for r in sorted(removed, key=lambda x: (x.date, x.start)):
        cands = [a for a in added if a.subject == r.subject and a.group == r.group]
        if not cands:
            continue
        best = min(cands, key=lambda a: abs((a.date - r.date).days))
        added.remove(best)
        removed = [x for x in removed if x is not r]
        changes.append(Change("moved", best, r))
    changes += [Change("added", a) for a in added]
    changes += [Change("removed", r) for r in removed]

    for k in n.keys() & o.keys():
        a, b = o[k], n[k]
        if a.room != b.room:
            changes.append(Change("room_changed", b, a))
        if a.end != b.end:
            changes.append(Change("time_changed", b, a))
        if a.teacher != b.teacher and a.teacher and b.teacher:
            changes.append(Change("teacher_changed", b, a))
        if a.kind_raw.strip().lower() != b.kind_raw.strip().lower() and (a.kind_raw or b.kind_raw):
            changes.append(Change("kind_changed", b, a))
    changes.sort(key=lambda c: (c.lesson.date, c.lesson.start, c.kind))
    return changes
