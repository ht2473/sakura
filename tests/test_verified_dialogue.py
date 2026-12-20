import json
import pytest

from sakura_core import verified_dialogue as v


@pytest.mark.parametrize("release,finish", [(0, 90), (45, 105), (80, 140)])
def test_reschedule(release, finish):
    data = {"deadline": 120, "tasks": [
        ["ужин", 40, "я", 0, []], ["отчёт", 50, "я", 0, []],
        ["стирка", 60, "машина", release, []]]}
    text = v.resolve("plan", json.dumps(data))
    assert f"нужно {finish} мин" in text
    assert ("Не хватает" in text) == (finish > 120)


@pytest.mark.parametrize("delay,depends,end", [(50, False, 55), (50, True, 65), (100, True, 115)])
def test_partial_dependency(delay, depends, end):
    tasks = [["душ", 15, "я", 0, []], ["слайды", 25, "я", 0, []],
             ["архив", delay, "сеть", 0, []],
             ["графики", 15, "я", 0, ["слайды", "архив"] if depends else ["слайды"]]]
    assert f"нужно {end} мин" in v.schedule({"deadline": 90, "tasks": tasks})


def test_order_may_require_waiting_for_a_critical_job():
    tasks = [["А", 50, "я", 0, []], ["Б", 5, "я", 5, []], ["В", 50, "печь", 0, ["Б"]]]
    assert "нужно 60 мин" in v.schedule({"deadline": None, "tasks": tasks})


@pytest.mark.parametrize("record", [
    {"deadline": 120, "tasks": [["я", 1, "я", 0, ["я"]]]},
    {"deadline": 120, "tasks": [["я", True, "я", 0, []]]},
    {"deadline": 120, "tasks": [["я", 20, "я", 0, ["x"]]]},
    {"deadline": 120, "tasks": [["x", 20, "я", 0, []]] * 8},
])
def test_bad_plan(record):
    assert "уточнить" in v.resolve("plan", json.dumps(record))


def test_absences_are_counted_per_person_after_update():
    data = {"days": ["пн", "вт", "ср"], "rows": [
        ["Сергей", "-+-"], ["Ольга", "-+-"], ["Виктор", "+++"],
        ["Антон", "+--"], ["Мария", "+++"], ["Дмитрий", "+++"]]}
    assert "пропусков 6" in v.attendance(data)
    data["rows"][0][1] = "-++"
    data["rows"][2][1] = "+-+"
    result = v.resolve("roll", json.dumps(data))
    assert "12/18, пропусков 6" in result and "66.7%" in result
    assert "— Ольга, Антон" in result and "— Мария, Дмитрий" in result
    data["rows"][2][1] = "?-+"
    assert "%" not in v.attendance(data)
    data["rows"].append(["антон", "+++"])
    assert "уточнить" in v.resolve("roll", json.dumps(data))


def test_activation_and_clarification():
    earlier = ["Стирка за час, уборка за 15 минут."]
    assert v.select_mode("А если через 45 минут?", earlier) == "plan"
    assert v.select_mode("Пересчитай", ["Какая посещаемость?"]) == "roll"
    assert v.select_mode("Привет", earlier) == ""
    assert v.resolve("plan", "Сколько минут?") == "Сколько минут?"
    assert "уточнить" in v.resolve("plan", '{"tasks":')
