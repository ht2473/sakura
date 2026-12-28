"""Ожидание свежих материалов с реальным обработчиком ПК, SQLite и подменой Telegram."""
import asyncio
import os
import time
from dataclasses import replace
from unittest.mock import AsyncMock

import pytest

import config
from sakura_core import errands, goal_files, goal_plan, job_devices
from sakura_core.autonomy import Queue
from sakura_core.job_requests import for_history, parse
from tests import test_goal_delivery, test_owner_autonomy

desktop_bridge = test_owner_autonomy.desktop_bridge
scenario = test_owner_autonomy.scenario


def register(s):
    peer, = job_devices.candidates("documents.search")
    job_devices.register(peer.device, peer.socket, [*peer.features, "documents.recent"])


def test_spoken_request_and_privacy():
    text = "Сакура, дождись нового файла по описанию смета, затем пришли его мне в Телегу"
    assert for_history(text) == "План поручения"
    task, = goal_plan._tasks(parse(text).arg)
    assert task["description"] and task["recent"] and task["deliver"] == "raw"
    with pytest.raises(ValueError):
        goal_plan._tasks("дождись обновления файла Смета")


@pytest.mark.parametrize("event", ["ok", "unsupported", "cancel", "future", "equal", "wrong"])
def test_new_version_only_and_reopen_queue(scenario, monkeypatch, event):
    s = scenario
    begin = int(time.time()) - 90
    os.utime(s.file, (begin - 60, begin - 60))
    if event != "unsupported":
        register(s)

    async def run():
        await test_owner_autonomy.enable("send")
        req = parse("/plan @pc дождись обновления файла Практика.txt, затем пришли его мне, потом напомни про доклад")
        await errands.handle(replace(req, run_at=begin))
        s.now[0] = begin
        first = await s.tick()
        if event == "unsupported":
            assert first.status == "failed" and "Обнови" in first.note and not s.sent
            return
        assert first.status == "waiting" and s.sent[0]["action"] == "documents.recent"
        s.bot.send_document.assert_not_awaited()
        s.now[0] += 200
        reopened = Queue(s.queue.path, clock=lambda: s.now[0])
        monkeypatch.setattr(errands, "queue", lambda: reopened)
        if event == "cancel":
            assert await reopened.cancel(config.MASTER_ID, first.id)
        path = s.file if event != "wrong" else s.file.with_name("Практика копия.txt")
        path.write_text("Новая версия", encoding="utf-8")
        modified = {"future": begin + 3600, "equal": begin}.get(event, begin + 20)
        os.utime(path, (modified, modified))
        job = await reopened.tick(lambda j, step: errands.execute(j, step, s.bot))
        if event == "ok":
            assert job.status == "queued"
            s.bot.send_document.assert_awaited_once()
            assert s.bot.send_document.await_args.args[1].data == path.read_bytes()
            assert (await s.tick()).status == "done"
        else:
            assert job is None if event == "cancel" else job.status == "waiting"
            s.bot.send_document.assert_not_awaited()

    asyncio.run(run())


def test_rank_only_new_and_never_auto_send_description(scenario, monkeypatch):
    s = scenario
    register(s)
    monkeypatch.setattr(goal_files, "_options", {})
    begin = int(time.time()) - 60
    for i in range(5):
        old = s.file.with_name(f"Экономика города {i}.txt")
        old.write_text("Экономика города", encoding="utf-8")
        os.utime(old, (begin - 10, begin - 10))
    s.file.write_text("Экономика города", encoding="utf-8")

    async def run():
        await test_owner_autonomy.enable("match")
        req = parse("/plan @pc дождись нового файла по описанию экономика города, затем пришли мне")
        s.now[0] = begin
        await errands.handle(replace(req, run_at=begin))
        assert (await s.tick()).status == "paused"
        message = s.bot.send_message.await_args.args[1]
        assert s.file.name in message and "города 0.txt" not in message
        s.bot.send_document.assert_not_awaited()
        await errands.callback(test_goal_delivery.choice(s), s.bot)
        assert (await s.tick()).status == "done"
        s.bot.send_document.assert_awaited_once()

    asyncio.run(run())


@pytest.mark.parametrize("event", ["old", "future", "no_exact", "renamed", "mixed"])
def test_server_rechecks_recent_offer_before_fetch(scenario, monkeypatch, event):
    s = scenario
    register(s)
    monkeypatch.setattr(goal_files, "_options", {})
    begin = int(time.time()) - 90
    item = {"name": s.file.name, "token": "a" * 32, "exact": True, "size": 20, "mtime": begin + 10}
    wrong = dict(item, token="b" * 32)
    if event == "no_exact":
        wrong.pop("exact")
    elif event == "renamed":
        wrong["name"] = "Подмена.txt"
    else:
        wrong["mtime"] = begin + 3600 if event == "future" else begin - 60
    files = [wrong, item] if event == "mixed" else [wrong]
    request = AsyncMock(return_value={"status": "done", "ok": True, "partial": False, "files": files})
    monkeypatch.setattr(job_devices, "request", request)

    async def run():
        s.now[0] = begin
        await test_owner_autonomy.enable("send")
        req = parse("/plan @pc дождись обновления файла Практика.txt, затем пришли мне")
        await errands.handle(replace(req, run_at=begin))
        assert (await s.tick()).status == ("paused" if event == "mixed" else "waiting")
        request.assert_awaited_once()
        assert request.await_args.args[1] == "documents.recent"
        s.bot.send_document.assert_not_awaited()

    asyncio.run(run())
