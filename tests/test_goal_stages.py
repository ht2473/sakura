"""Переходы между этапами, проверка фактов и правки через команды владельца."""
import asyncio
from datetime import datetime, timedelta
from types import SimpleNamespace
from unittest.mock import AsyncMock

import pytest

import config
from sakura_core import (
    day_brief,
    errands,
    goal_plan,
    owner_habits,
    owner_memory,
    preparation,
)
from sakura_core.autonomy import Queue
from sakura_core.job_requests import for_history, parse
from sakura_core.schedule.parse import Lesson
from tests import test_owner_autonomy, test_owner_memory

desktop_bridge = test_owner_autonomy.desktop_bridge
scenario = test_owner_autonomy.scenario
env = test_owner_memory.env
command = test_owner_memory.command
NOW = test_owner_memory.NOW


@pytest.mark.parametrize("plan", [
    "дождись файла ../Счёт.pdf", "дождись файла скрипт.exe", "подожди 120 минут, потом сводка",
    "на 25 часов сроки", "найди отпуск, потом позвони домой", "подожди 0 минут",
    " затем ".join(["сводка"] * 9),
])
def test_bad_plan_saves_nothing(scenario, plan):
    asyncio.run(errands.handle(parse("/plan @pc " + plan)))
    assert not asyncio.run(scenario.queue.list(config.MASTER_ID))


def test_edit_paused_search_no_replay_and_exact_match(scenario, monkeypatch):
    s = scenario
    monkeypatch.setattr(goal_plan, "snapshot", lambda _: {"text": "Сводка"})

    async def run():
        await errands.handle(parse("/plan @pc на 8 часов сводка, затем дождись файла Май.txt, потом напомни про сбор"))
        job = await s.tick()
        assert job.status == "queued" and "2. ожидание" in goal_plan.progress(job)
        assert (await s.tick()).status == "waiting"
        change = f"/plan_edit {job.id} 2 Практика.txt"
        assert "Практика" not in for_history(change)
        assert "Изменила" not in (await errands.handle(parse(change)))[0]
        assert await s.queue.pause(config.MASTER_ID, job.id)
        assert not await s.queue.revise(-2, job.id, lambda _: True)
        for bad in ["1 практика", "2 A.exe", "3 расчёты", "4 план"]:
            assert "Изменила" not in (await errands.handle(parse(f"/plan_edit {job.id} {bad}")))[0]
        assert "Изменила" in (await errands.handle(parse(change)))[0]
        s.now[0] += 200
        assert await s.tick() is None
        assert await s.queue.resume(config.MASTER_ID, job.id)
        assert (await s.tick()).status == "queued"
        assert (await s.tick()).status == "done"
        assert s.bot.send_message.await_count == 3
        assert "про сбор" in s.bot.send_message.await_args.args[1]
        s.bot.send_document.assert_not_awaited()

    asyncio.run(run())


def test_stop_after_failed_group_and_only_fallback_on_empty(scenario, monkeypatch):
    s = scenario
    monkeypatch.setattr(goal_plan, "snapshot", lambda _: {"text": "Сроки"})

    async def run():
        await errands.handle(parse("/plan @pc сроки, затем найди дождь или снег, потом напомни о лете"))
        assert (await s.tick()).status == "queued"
        assert (await s.tick()).status == "queued"
        assert (await s.tick()).status == "failed"
        assert len(s.sent) == 2 and await s.tick() is None
        s.bot.send_message.assert_awaited_once()

    asyncio.run(run())


@pytest.mark.parametrize("plan", [
    "сроки, затем подожди 5 минут, затем напомни про отчёт",
    "покажи сроки и потом через 5 минут напомни про отчёт",
    "покажи сроки и потом через пять минут напомни про отчёт",
    "сроки, после этого через 5 минут, напомни про отчёт",
])
def test_delay_starts_at_previous_completion(scenario, monkeypatch, plan):
    s = scenario
    monkeypatch.setattr(goal_plan, "time", SimpleNamespace(time=lambda: s.now[0]))
    monkeypatch.setattr(goal_plan, "snapshot", lambda _: {"text": "Сроки"})

    async def run():
        await errands.handle(parse("/plan " + plan))
        s.now[0] += 200
        assert (await s.tick()).status == "queued"
        assert (await s.tick()).status == "waiting"
        s.now[0] += 299
        assert await s.tick() is None
        s.now[0] += 1
        assert (await s.tick()).status == "queued"
        assert (await s.tick()).status == "done"
        assert "про отчёт" in s.bot.send_message.await_args.args[1]

    asyncio.run(run())


def test_project_and_brief_in_same_plan():
    timed = goal_plan._tasks("через двадцать пять минут напомни про пять встреч")
    assert timed[0]["seconds"] == 1500 and timed[1]["text"] == "про пять встреч"
    tasks = goal_plan._tasks("проект, затем подготовь мне сводку дня в PDF")
    assert [t["kind"] for t in tasks] == ["project", "deadlines", "materials", "daily"]
    assert [t["stage"] for t in tasks] == [0, 0, 0, 1]
    assert tasks[-1]["pdf"]


def facts(monkeypatch, when="10:20"):
    rows = [Lesson(NOW.date(), NOW.replace(hour=10, minute=0).time(), NOW.replace(hour=11).time(),
                   "А", "Теория вероятностей", "", "", "", "")]
    items = [{"text": "Проверить расчёты", "due_date": str(NOW.date()), "due_time": when}]
    monkeypatch.setattr(preparation, "day_lessons", lambda _: rows)
    monkeypatch.setattr(day_brief, "read_collection", lambda *_: items)
    return rows, items


@pytest.mark.parametrize("action", ["go", "changed", "off", "later"])
def test_context_private_consent_and_revalidation(env, monkeypatch, action):
    _, items = facts(monkeypatch)
    assert not asyncio.run(owner_habits.suggest(env.bot))
    assert "Включила" in command(env, "/mine context on")
    assert "сверяю" in command(env, "/mine why")
    assert asyncio.run(owner_habits.suggest(env.bot))
    offer = env.bot.send_message.await_args
    assert "приходится" in offer.args[1] and "расчёты" not in str(offer)
    env.call.data = offer.kwargs["reply_markup"].inline_keyboard[0][int(action == "later")].callback_data
    if action == "changed":
        items[0]["text"] = "Закончить статью"
    if action == "off":
        command(env, "/mine context off")
    asyncio.run(owner_memory.callback(env.call, env.bot))
    result = env.bot.send_message.await_args.args[1]
    if action == "go":
        assert "08:45–09:10" in result and "расчёты" in result
    elif action == "later":
        assert "на неделю" in result and "дней до следующей" in command(env, "/mine show")
        assert not asyncio.run(owner_habits._pick(asyncio.run(owner_memory.read()), NOW))[0]
    else:
        assert "изменились" in result and "расчёты" not in result


def test_silence_prevents_context_reading(env, monkeypatch):
    command(env, "/mine context on")
    monkeypatch.setattr(owner_habits.policy, "load_state", lambda: {"muted_by_owner": True})
    monkeypatch.setattr(day_brief, "collect", lambda *_: pytest.fail("unnecessary access to tasks"))
    assert not asyncio.run(owner_habits.suggest(env.bot))
    env.bot.send_message.assert_not_awaited()


@pytest.mark.parametrize("event", ["ok", "completed", "mute", "changed", "off", "missed", "late_click"])
def test_context_focus_window_is_rechecked_after_restart(env, monkeypatch, tmp_path, event):
    _, items = facts(monkeypatch)
    monkeypatch.setattr(owner_habits.datetime, "fromtimestamp", datetime.fromtimestamp, raising=False)
    path = tmp_path / "focus.db"
    monkeypatch.setattr(errands, "queue", lambda: Queue(path, clock=lambda: env.now.timestamp()))
    command(env, "/mine context on")

    async def run():
        assert await owner_habits.suggest(env.bot)
        markup = env.bot.send_message.await_args.kwargs["reply_markup"]
        button = markup.inline_keyboard[1][0]
        assert "08:45" in button.text
        env.call.data = button.callback_data
        env.now = NOW + timedelta(minutes=6 if event == "late_click" else 1)
        await owner_memory.callback(env.call, env.bot)
        await owner_memory.callback(env.call, env.bot)
        jobs = await errands.queue().list(config.MASTER_ID)
        if event == "late_click":
            assert jobs == []
            return
        assert len(jobs) == 1 and "расчёты" not in repr(jobs)
        env.now = NOW + timedelta(minutes=10 if event == "missed" else 5)
        if event == "completed":
            items[0]["done"] = True
        if event == "mute":
            owner_habits.policy.save_state({"muted_by_owner": True})
        if event == "changed":
            items[0]["due_time"] = "12:00"
        if event == "off":
            await owner_memory.telegram(env.message, "/mine context off", env.bot)
        execute = lambda job, step: errands.execute(job, step, env.bot)
        env.bot.send_message.reset_mock()
        job = await errands.queue().tick(execute)
        assert job.status == "done"
        if event == "ok":
            env.bot.send_message.assert_awaited_once()
            assert "расчёты" in env.bot.send_message.await_args.args[1]
        else:
            assert job.results == ({"skipped": True},)
            env.bot.send_message.assert_not_awaited()
        assert await errands.queue().tick(execute) is None

    asyncio.run(run())


def test_schedule_multiple_deadlines_around_classes(monkeypatch):
    _, items = facts(monkeypatch, "10:00")
    items.append({"text": "Подготовить главы", "due_date": str(NOW.date()), "due_time": "12:30"})
    items.append({"text": "Дополнить список", "due_date": str(NOW.date()), "due_time": "13:45"})
    brief = day_brief.collect(NOW)
    assert "08:45–09:10" in brief.text and "09:15–09:40" in brief.text and "11:45–12:10" in brief.text


def test_overlap_project_and_incomplete_day(env, monkeypatch):
    rows, _ = facts(monkeypatch, "14:00")
    command(env, "/mine project теория = теория вероятностей")
    profile = asyncio.run(owner_memory.read())
    brief = day_brief.collect(NOW, profile)
    assert brief.signal == "project" and "Теория" in brief.project and "расчёты" not in brief.project
    rows.append(Lesson(NOW.date(), NOW.replace(hour=11, minute=0).time(), NOW.replace(hour=12).time(),
                       "А", "пароль от сайта", "", "", "", ""))
    brief = day_brief.collect(NOW, profile)
    assert brief.signal == "overlap" and "пароль" not in brief.text
    monkeypatch.setattr(preparation, "day_lessons", lambda _: None)
    brief = day_brief.collect(NOW, profile)
    assert not brief.signal and "выделить" not in brief.text and "свежего" in brief.text


@pytest.mark.parametrize("result", ["ok", "unknown", "bad_pdf"])
def test_project_pdf_delivery(scenario, monkeypatch, result):
    s = scenario
    facts(monkeypatch)
    monkeypatch.setattr(goal_plan, "datetime", SimpleNamespace(now=lambda zone: NOW))
    if result == "unknown":
        s.bot.send_document = AsyncMock(return_value=None)
    if result == "bad_pdf":
        monkeypatch.setattr(goal_plan.job_delivery, "as_pdf", lambda *_: 1 / 0)

    async def run():
        await owner_memory.telegram(s.msg, "/mine project диплом = теория вероятностей", s.bot)
        await errands.handle(parse("/plan отчёт проекта в PDF"))
        job = await s.tick()
        assert job.status == {"ok": "done", "unknown": "unknown", "bad_pdf": "failed"}[result], job
        assert await s.tick() is None
        if result == "bad_pdf":
            s.bot.send_document.assert_not_awaited()
        else:
            s.bot.send_document.assert_awaited_once()
            assert s.bot.send_document.await_args.args[1].data.startswith(b"%PDF-")

    asyncio.run(run())
