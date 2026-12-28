"""Возврат к открытой задаче или проекту по явному согласию владельца."""
import asyncio
from datetime import datetime, timedelta
from unittest.mock import AsyncMock

import pytest

import config
from sakura_core import day_brief, errands, job_devices, owner_habits, owner_memory
from sakura_core.autonomy import Queue
from tests import test_goal_stages, test_owner_memory

env = test_owner_memory.env
command = test_owner_memory.command
connect = test_owner_memory.connect
NOW = test_owner_memory.NOW


@pytest.mark.parametrize("event", ["ok", "done", "stale", "private", "tomorrow", "urgent", "no_schedule"])
def test_open_task_only_when_free(env, monkeypatch, event):
    _, items = test_goal_stages.facts(monkeypatch, "16:00")
    task = items[0]
    task["due_date"] = str(NOW.date() - timedelta(days=1))
    if event == "done":
        task["done"] = True
    if event == "stale":
        task["due_time"] = "07:00"
    if event == "private":
        task["text"] = "Мой пароль"
    if event == "tomorrow":
        task["due_date"] = str(NOW.date() + timedelta(days=1))
    if event == "urgent":
        items.append({"text": "Расчёты", "due_date": str(NOW.date()), "due_time": "09:40"})
    if event == "no_schedule":
        monkeypatch.setattr(day_brief.preparation, "day_lessons", lambda _: None)
    assert day_brief.collect(NOW).signal != "return"
    command(env, "/mine context on")
    brief = day_brief.collect(NOW, asyncio.run(owner_memory.read()))
    if event == "ok":
        assert brief.signal == "return" and brief.focus == NOW + timedelta(minutes=5)
        assert "30.12 в 16:00" in brief.subject
    else:
        assert brief.signal != "return" and "пароль" not in brief.text


@pytest.mark.parametrize("event", ["ok", "completed", "renamed"])
def test_check_yesterday_again_at_reminder(env, monkeypatch, tmp_path, event):
    _, items = test_goal_stages.facts(monkeypatch, "16:00")
    items[0]["due_date"] = str(NOW.date() - timedelta(days=1))
    monkeypatch.setattr(owner_habits.datetime, "fromtimestamp", datetime.fromtimestamp, raising=False)
    monkeypatch.setattr(errands, "queue", lambda: Queue(tmp_path / "restart.db", clock=lambda: env.now.timestamp()))
    command(env, "/mine context on")

    async def run():
        assert await owner_habits.suggest(env.bot)
        offer = env.bot.send_message.await_args
        assert "расчёты" not in str(offer)
        env.call.data = offer.kwargs["reply_markup"].inline_keyboard[1][0].callback_data
        await owner_memory.callback(env.call, env.bot)
        env.now = NOW + timedelta(minutes=5)
        if event == "completed":
            items[0]["done"] = True
        if event == "renamed":
            items[0]["text"] = "Другие материалы"
        env.bot.send_message.reset_mock()
        job = await errands.queue().tick(lambda j, step: errands.execute(j, step, env.bot))
        assert job.status == "done"
        if event == "ok":
            assert "расчёты" in env.bot.send_message.await_args.args[1]
        else:
            env.bot.send_message.assert_not_awaited()

    asyncio.run(run())


@pytest.mark.parametrize("event", ["ok", "done", "other", "disconnect", "reconnect", "muted", "two"])
def test_project_search_bound_to_hint_and_session(env, monkeypatch, event):
    _, items = test_goal_stages.facts(monkeypatch)
    items.clear()
    connect("pc1", "documents.search")
    command(env, "/mine project ремонт = материалы для кухни")
    command(env, "/mine next выбрать плитку")
    command(env, "/mine context on")
    if event == "two":
        connect("pc2", "documents.search")
    request = AsyncMock(return_value={"ok": False, "status": "failed", "files": [], "partial": False})
    monkeypatch.setattr(job_devices, "request", request)

    async def run():
        assert await owner_habits.suggest(env.bot)
        offer = env.bot.send_message.await_args
        assert "следующий шаг" in offer.args[1] and "кухни" not in str(offer)
        buttons = [row[0].callback_data for row in offer.kwargs["reply_markup"].inline_keyboard]
        request.assert_not_awaited()
        if event == "two":
            assert not any(b.endswith(":materials") for b in buttons)
            return
        env.call.data = next(b for b in buttons if b.endswith(":materials"))
        if event == "done":
            await owner_memory.telegram(env.message, "/mine done выбрать плитку", env.bot)
        if event == "other":
            await owner_memory.telegram(env.message, "/mine project театр = билеты", env.bot)
        if event == "disconnect":
            connect("pc1", "documents.search")
        if event == "muted":
            owner_habits.policy.save_state({"muted_by_owner": True})
        await owner_memory.callback(env.call, env.bot)
        await owner_memory.callback(env.call, env.bot)
        jobs = await errands.queue().list(config.MASTER_ID)
        if event not in ("ok", "reconnect"):
            assert jobs == []
            return
        assert len(jobs) == 1 and "кухни" not in repr(jobs)
        if event == "reconnect":
            connect("pc1", "documents.search")
        await errands.queue().tick(lambda j, step: errands.execute(j, step, env.bot))
        if event == "ok":
            request.assert_awaited_once()
            assert request.await_args.args[1:] == ("documents.search", "материалы для кухни")
        else:
            request.assert_not_awaited()

    asyncio.run(run())
