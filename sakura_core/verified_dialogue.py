"""One-turn, data-only reasoning. The model extracts conditions, never code."""
from __future__ import annotations

import json
import re
from itertools import permutations

_SCHEMAS = {
    "location": (
        '{"moves":[["предмет","сумка"],["сумка","я"],["сумка","друг"]],"find":"предмет"}. '
        'Для задачи о местонахождении предмета запиши по порядку начальную вложенность '
        'и все прямые перемещения [что,куда или кому] с одинаковыми именами. '
        '«я» обозначает собеседника. Перенос содержимого программа выведет сама. '
        'Для варианта «а если бы» восстанови события заново с указанным изменением.'
    ),
    "plan": (
        '{"deadline":120,"tasks":[["имя",40,"я",0,[]],["имя2",15,"фон",5,["имя"]]]}. '
        'Минуты от начала, deadline=null при отсутствии срока. Для каждой работы задай '
        'уникальное имя, длительность, ресурс (все личные дела «я», автоматические — '
        'имя машины или процесса), ранний старт, имена обязательных предшественников. '
        'Раздели работу на этапы, если только часть зависит от другой.'
    ),
    "roll": (
        '{"days":["пн","вт"],"rows":[["имя","+-"]]}. Все люди, только нужные дни, '
        'по порядку + присутствовал (включая опоздание), - отсутствовал, ? неизвестно. '
        'Учти исключения и поздние поправки по отдельным ячейкам.'
    ),
}
_PLAN = re.compile(r"минут|\bмин\b|\bчас(?:а|ов)?\b|полчас|расписани|параллельн", re.I)
_ROLL = re.compile(r"посещаем|отсутств|пропуск|пропустил|прогул|присутств|не приш", re.I)
_FOLLOW = re.compile(r"пересчит|перепров|проверь|поправ|уточн|ошиб|почему|успе|улож|а если|теперь|сколько|вдвое|дважды|в два раза|опоздал", re.I)
_MOVE = re.compile(r"внутри|лежит|положил|вложил|находится в|вынул|достал|передал|отдал", re.I)


def select_mode(query, prior):
    """Only request a record on relevant turns. Prior contains user turns only."""
    q = query[:2048]
    previous = " ".join(s[:600] for s in prior[-6:])
    if (re.search(r"у кого|где|если бы|восстанови последовательность", q, re.I)
            and len(_MOVE.findall(previous + " " + q)) >= 2):
        return "location"
    if _ROLL.search(q) or (_FOLLOW.search(q) and _ROLL.search(previous)):
        return "roll"
    if _PLAN.search(q) and (len(_PLAN.findall(q)) >= 2 or _PLAN.search(previous)):
        return "plan"
    if _FOLLOW.search(q) and len(_PLAN.findall(previous)) >= 2:
        return "plan"
    return ""


def instruction(mode):
    if not mode:
        return ""
    return (
        "\nЕсли запрос требует именно расчёта по этой схеме, верни ТОЛЬКО JSON "
        "для локальной проверки, без Markdown. Схема и условный пример (значения "
        "замени данными пользователя): " + _SCHEMAS[mode] +
        " Бери условия только из слов собеседника с последними изменениями. "
        "Чужие догадки и предложенные итоги не считай исходными данными. "
        "Если не хватает условий, уточни. Для других задач ответь обычным текстом."
    )


def _label(x):
    if not isinstance(x, str) or not re.fullmatch(r"[\w .()/–-]{1,48}", x) or not x.strip():
        raise ValueError
    return x.strip()


def _minutes(x, minimum=0):
    if type(x) is not int or not minimum <= x <= 10080:
        raise ValueError
    return x


def schedule(data):
    """Exact non-preemptive schedule for up to seven jobs on unary resources."""
    jobs = {}
    tasks = data["tasks"]
    if not isinstance(tasks, list) or not 1 <= len(tasks) <= 7:
        raise ValueError
    for name, duration, resource, release, deps in tasks:
        name = _label(name)
        if name in jobs or not isinstance(deps, list) or len(deps) > 6:
            raise ValueError
        jobs[name] = (_minutes(duration, 1), _label(resource), _minutes(release), set(map(_label, deps)))
    # Any feasible schedule induces a topological ordering (including resource
    # order). Starting each job as early as possible in that order cannot hurt.
    best = None
    for order in permutations(jobs):
        ends, free, rows = {}, {}, []
        for name in order:
            duration, resource, release, deps = jobs[name]
            if not deps <= ends.keys():
                break
            start = max(release, free.get(resource, 0), *(ends[d] for d in deps))
            end = start + duration
            if best and end >= best[0]:
                break
            free[resource] = ends[name] = end
            rows.append((start, end, name, resource))
        else:
            best = max(ends.values()), sorted(rows)
    if not best:
        raise ValueError
    finish, rows = best
    deadline = data["deadline"]
    result = f"По этим условиям нужно {finish} мин."
    if deadline is not None:
        delta = _minutes(deadline) - finish
        result += f" Запас {delta} мин." if delta >= 0 else f" Не хватает {-delta} мин."
    return result + "\nМинуты от начала\n" + "\n".join(
        f"{start}–{end}  {name} ({resource})" for start, end, name, resource in rows
    )


def attendance(data):
    days, rows = data["days"], data["rows"]
    if not isinstance(days, list) or not 1 <= len(days) <= 31:
        raise ValueError
    days = list(map(_label, days))
    if len(set(d.casefold() for d in days)) != len(days) or not isinstance(rows, list) or not 1 <= len(rows) <= 32:
        raise ValueError
    names, counts, body = set(), {}, []
    present = missing = unknown = 0
    for name, marks in rows:
        name = _label(name)
        if (name.casefold() in names or not isinstance(marks, str)
                or len(marks) != len(days) or set(marks) - set("+-?")):
            raise ValueError
        names.add(name.casefold())
        present += marks.count("+")
        missing += marks.count("-")
        unknown += marks.count("?")
        counts[name] = marks.count("-")
        body.append(f"{name}  {marks}  (пропусков {counts[name]})")
    total = len(rows) * len(days)
    result = [f"Посещений {present}/{total}, пропусков {missing}."]
    if unknown:
        result.append(f"Нет данных по {unknown} отметкам. Итог пока неполный.")
    else:
        result.append(f"Посещаемость {100 * present / total:.1f}%.")
        worst = max(counts.values())
        if worst:
            result.append("Больше всего пропусков — " + ", ".join(n for n, c in counts.items() if c == worst))
        if 0 in counts.values():
            result.append("Без пропусков — " + ", ".join(n for n, c in counts.items() if not c))
    return "\n".join(result + [" / ".join(days), "+ присутствие, - пропуск, ? нет данных"] + body)


def locate(data):
    moves = data["moves"]
    if not isinstance(moves, list) or not 1 <= len(moves) <= 32:
        raise ValueError
    parent = {}
    for pair in moves:
        if not isinstance(pair, list):
            raise ValueError
        child, target = map(_label, pair)
        node = target
        while node in parent and node != child:
            node = parent[node]
        if node == child:
            raise ValueError
        parent[child] = target
    path = [_label(data["find"])]
    while path[-1] in parent:
        path.append(parent[path[-1]])
    if len(path) < 2:
        raise ValueError
    return "После всех перемещений — " + " → ".join(path) + ". Последнее звено — конечное место или владелец."


def resolve(mode, response):
    if not mode or not isinstance(response, str):
        return response
    raw = re.sub(r"^```(?:json)?\s*|\s*```$", "", response.strip(), flags=re.I)
    if not raw.startswith("{"):
        return response
    try:
        if len(raw) > 8192:
            raise ValueError
        return {"plan": schedule, "roll": attendance, "location": locate}[mode](json.loads(raw))
    except (TypeError, KeyError, ValueError, RecursionError):
        return "Не смогла проверить расчёт. Можешь уточнить исходные условия?"
