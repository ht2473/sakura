"""План продолжается только после доставки выбранного документа владельцу."""
import asyncio
from types import SimpleNamespace
from unittest.mock import AsyncMock

import pytest

import config
from sakura_core import errands, goal_files, goal_plan, job_search, owner_permissions
from sakura_core.autonomy import Queue
from sakura_core.job_requests import for_history, parse
from tests import test_owner_autonomy

desktop_bridge = test_owner_autonomy.desktop_bridge
scenario = test_owner_autonomy.scenario
enable = test_owner_autonomy.enable


@pytest.fixture(autouse=True)
def isolated(monkeypatch):
    monkeypatch.setattr(goal_files, "_options", {})


def choice(s):
    markup = s.bot.send_message.await_args.kwargs["reply_markup"]
    data = markup.inline_keyboard[0][0].callback_data
    return SimpleNamespace(message=SimpleNamespace(message_id=100, chat=s.private), answer=AsyncMock(),
                           from_user=s.msg.from_user, data=data)


@pytest.mark.parametrize("request_text", [
    "пришли мне", "сводка, затем пришли её мне", "найди диплом, затем отправь его Ивану",
    "найди смету, найди договор, затем отправь мне", "найди смету, потом пришли мне, потом скинь мне",
    "материалы проекта, затем пришли мне", "найди диплом, потом скинь мне в чат группы",
])
def test_delivery_needs_single_explicit_search(request_text):
    with pytest.raises(ValueError):
        goal_plan._tasks(request_text)


def test_spoken_chain_preserves_file_name_and_owner():
    text = "Сакура, найди таблицу по экономике и скинь её мне в Телегу, а потом напомни про доклад"
    req = errands.match(text)
    assert req.action == "goal" and for_history(text) == "План поручения"
    first, reminder = goal_plan._tasks(req.arg)
    assert first["query"] == "таблицу по экономике" and first["deliver"] == "raw"
    assert reminder["kind"] == "remind" and reminder["stage"] == 1
    with pytest.raises(ValueError):
        goal_plan._tasks("найди файл и пришли его Антону, затем сводка")


@pytest.mark.parametrize("state", ["ok", "revoked", "regranted", "unknown", "timeout", "new", "alternate"])
def test_delivery_permissions_and_receipt(scenario, state):
    s = scenario

    async def run():
        if state != "new":
            await enable("send")
        if state == "unknown":
            s.bot.send_document.return_value = None
        if state == "timeout":
            s.bot.send_document.side_effect = TimeoutError
        search = "найди Жираф.txt или Практика.txt" if state == "alternate" else "дождись файла Практика.txt"
        await errands.handle(parse(f"/plan @pc {search}, затем пришли его мне в Telegram, потом напомни про расчёты"))
        if state in ("regranted", "revoked"):
            await owner_permissions._handle(config.MASTER_ID, "reset")
        if state in ("regranted", "new"):
            await enable("send")
        if state == "alternate":
            assert (await s.tick()).status == "queued"
        job = await s.tick()
        if state in ("regranted", "revoked", "new"):
            assert job.status == "paused"
            s.bot.send_document.assert_not_awaited()
        else:
            s.bot.send_document.assert_awaited_once()
            if state in ("unknown", "timeout"):
                assert job.status == "unknown"
                s.bot.send_message.assert_not_awaited()
            else:
                assert job.status == "queued"
                assert (await s.tick()).status == "done"
                assert "про расчёты" in s.bot.send_message.await_args.args[1]
        assert await s.tick() is None

    asyncio.run(run())


@pytest.mark.parametrize("state", ["ok", "stale", "other", "restart", "cancel", "edited", "changed", "duplicate"])
def test_owner_choice_persists_only_opaque_reference(scenario, state):
    s = scenario

    async def run():
        await errands.handle(parse("/plan @pc найди инфляции, затем скинь мне в PDF, потом напомни про доклад"))
        job = await s.tick()
        assert job.status == "paused"
        call = choice(s)
        assert "Практика" not in repr(job)
        assert await s.tick() is None
        s.bot.send_document.assert_not_awaited()
        if state == "stale":
            call.message.message_id += 1
        if state == "other":
            call.from_user = SimpleNamespace(id=-1)
        if state == "cancel":
            await s.queue.cancel(config.MASTER_ID, job.id)
        if state == "edited":
            await errands.handle(parse(f"/plan_edit {job.id} 1 Практика.txt"))
        await errands.callback(call, s.bot)
        if state == "duplicate":
            await errands.callback(call, s.bot)
        if state in ("stale", "other", "cancel", "edited"):
            assert await s.tick() is None
            s.bot.send_document.assert_not_awaited()
            return
        if state == "restart":
            job_search.clear()
        if state == "changed":
            s.file.write_bytes("инфляции другая версия".encode())
        outcome = await s.tick()
        if state in ("restart", "changed"):
            assert outcome.status == "paused"
            s.bot.send_document.assert_not_awaited()
            return
        assert outcome.status == "queued"
        s.bot.send_document.assert_awaited_once()
        chat, file = s.bot.send_document.await_args.args
        assert chat == config.MASTER_ID and file.data.startswith(b"%PDF-")
        assert (await s.tick()).status == "done"
        assert "про доклад" in s.bot.send_message.await_args.args[1]

    asyncio.run(run())


def test_refine_after_empty_requires_selection_even_if_new_query_is_exact(scenario):
    s = scenario

    async def run():
        await enable("send")
        await errands.handle(parse("/plan @pc найди носорога, затем пришли мне"))
        job = await s.tick()
        assert job.status == "paused" and "/plan_edit" in s.bot.send_message.await_args.args[1]
        await errands.handle(parse(f"/plan_edit {job.id} 1 Практика.txt"))
        await s.queue.resume(config.MASTER_ID, job.id)
        assert (await s.tick()).status == "paused"
        s.bot.send_document.assert_not_awaited()
        await errands.callback(choice(s), s.bot)
        assert (await s.tick()).status == "done"
        s.bot.send_document.assert_awaited_once()

    asyncio.run(run())


def test_choose_one_of_two_and_reopen_queue_without_duplicate_delivery(scenario, monkeypatch):
    s = scenario
    other = s.file.with_name("Практика май.txt")
    other.write_text("Майский отчёт по практике", encoding="utf-8")

    async def run():
        await enable("match")
        await errands.handle(parse("/plan @pc найди практика, затем пришли мне, затем напомни про встречу"))
        job = await s.tick()
        assert job.status == "paused"
        offer = s.bot.send_message.await_args
        rows = offer.kwargs["reply_markup"].inline_keyboard
        assert len(rows) == 2
        expected = next(line for line in offer.args[1].splitlines() if other.name in line)
        call = choice(s)
        call.data = rows[int(expected[0]) - 1][0].callback_data
        queue = Queue(s.queue.path, clock=lambda: s.now[0])
        monkeypatch.setattr(errands, "queue", lambda: queue)
        await errands.callback(call, s.bot)
        call.data = rows[2 - int(expected[0])][0].callback_data
        await errands.callback(call, s.bot)
        execute = lambda job, step: errands.execute(job, step, s.bot)
        assert (await queue.tick(execute)).status == "queued"
        assert s.bot.send_document.await_args.args[1].data == other.read_bytes()
        job_search.clear()
        reopened = Queue(queue.path, clock=lambda: s.now[0])
        monkeypatch.setattr(errands, "queue", lambda: reopened)
        assert (await reopened.tick(execute)).status == "done"
        assert "про встречу" in s.bot.send_message.await_args.args[1]
        s.bot.send_document.assert_awaited_once()
        assert not any(step.args for step in (await reopened.get(config.MASTER_ID, job.id)).steps)

    asyncio.run(run())
