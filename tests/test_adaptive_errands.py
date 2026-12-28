"""Запасной шаг, время повтора и предложение вернуться к плану."""
import asyncio
import time
from types import SimpleNamespace
from unittest.mock import AsyncMock

import pytest

import config
from sakura_core import (
    errands,
    goal_plan,
    job_devices,
    owner_habits,
    owner_memory,
    proto_devices,
)
from sakura_core.autonomy import Outcome
from sakura_core.job_requests import parse
from tests import test_goal_stages, test_owner_autonomy, test_owner_memory

desktop_bridge = test_owner_autonomy.desktop_bridge
scenario = test_owner_autonomy.scenario
env = test_owner_memory.env


@pytest.mark.parametrize("event", ["match", "empty", "partial", "offline"])
def test_only_definite_miss_triggers_reminder(scenario, monkeypatch, event):
    s = scenario
    if event == "partial":
        response = {"ok": False, "status": "failed", "files": [], "partial": True}
        monkeypatch.setattr(job_devices, "request", AsyncMock(return_value=response))
    if event == "offline":
        monkeypatch.setattr(job_devices, "_peers", {})

    async def run():
        name = "Практика.txt" if event == "match" else "Смета.txt"
        await errands.handle(parse(f"/plan @pc найди {name}, если не найдёшь, напомни мне спросить Антона"))
        first = await s.tick()
        if event in ("match", "empty"):
            assert first.status == "queued"
            assert (await s.tick()).status == "done"
        else:
            assert first.status == ("paused" if event == "partial" else "waiting")
        assert ("спросить Антона" in str(s.bot.send_message.await_args_list)) == (event == "empty")

    asyncio.run(run())


def test_retry_delay_from_empty_result(scenario, monkeypatch):
    s = scenario
    s.now[0] = time.time()
    monkeypatch.setattr(goal_plan, "time", SimpleNamespace(time=lambda: s.now[0]))

    async def run():
        await errands.handle(parse("/plan @pc найди Смета.txt, если не найдёшь, повтори через две минуты"))
        s.now[0] += 60
        assert (await s.tick()).status == "queued"
        assert (await s.tick()).status == "waiting"
        (s.file.parent / "Смета.txt").write_text("Расчёт", encoding="utf-8")
        s.now[0] += 119
        assert await s.tick() is None
        assert len(s.sent) == 1
        s.now[0] += 1
        assert (await s.tick()).status == "done"
        assert len(s.sent) == 2
        assert "Смета.txt" in s.bot.send_message.await_args.args[1]

    asyncio.run(run())


@pytest.mark.parametrize("event", ["show", "cancel", "playing", "old", "call"])
def test_paused_plan_hint(env, monkeypatch, event):
    _, items = test_goal_stages.facts(monkeypatch)
    items.clear()
    test_owner_memory.command(env, "/mine context on")
    test_owner_memory.connect("pc1", "pc.check")
    info = {"last_seen": time.time(), "stats_at": time.time() - (91 if event == "old" else 0),
            "stats": {"media_playing": event in ("playing", "old")}}
    if event == "call":
        info.update(window_at=time.time(), window="Zoom Meeting")
    monkeypatch.setattr(proto_devices, "_devices", {"pc1": info})

    async def run():
        queue = errands.queue()
        steps = await goal_plan.build(parse("/plan @pc1 найди смету, затем пришли мне"))
        job = await queue.submit(config.MASTER_ID, "План", steps)
        await queue.tick(AsyncMock(return_value=Outcome("paused", note="Уточни запрос или продолжи")))
        if event in ("playing", "call"):
            assert not await owner_habits.suggest(env.bot)
            env.bot.send_message.assert_not_awaited()
            return
        assert await owner_habits.suggest(env.bot)
        offer = env.bot.send_message.await_args
        assert "План ждёт" in offer.args[1] and "смету" not in str(offer)
        env.call.data = offer.kwargs["reply_markup"].inline_keyboard[0][0].callback_data
        if event == "cancel":
            await queue.cancel(config.MASTER_ID, job.id)
        await owner_memory.callback(env.call, env.bot)
        if event == "cancel":
            assert "Ничего не запускала" in env.bot.send_message.await_args.args[1]
        else:
            assert "на паузе" in env.bot.send_message.await_args.args[1]
            assert (await queue.get(config.MASTER_ID, job.id)).status == "paused"

    asyncio.run(run())
