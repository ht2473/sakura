import asyncio
from unittest.mock import AsyncMock

import pytest

from sakura_core.autonomy import Outcome, Queue, Step


@pytest.fixture
def queue(tmp_path):
    return Queue(tmp_path / "jobs.db", timeout=5, clock=lambda: 100)


def test_plan_device_wait_and_restart(queue):
    async def exercise():
        path = queue.path
        find = Step("files.find", {"query": "личное"}, replayable=True)
        send = Step("send")
        job = await queue.submit(11, "Документ", [find, send], run_at=110)
        worker = AsyncMock(side_effect=[
            Outcome.wait("Нет подключения", delay=10),
            Outcome.done({"id": 9}),
            Outcome.done(note="Доставлено"),
        ])
        notify = AsyncMock()
        assert await queue.tick(worker) is None
        queue.clock = lambda: 110
        assert (await queue.tick(worker)).status == "waiting"
        assert await queue.tick(worker) is None
        queue.clock = lambda: 120
        assert (await queue.tick(worker)).index == 1
        resumed = Queue(path, clock=lambda: 125)
        report = await resumed.tick(worker, notify)
        assert worker.await_args.args[1] == send
        assert worker.await_args.args[0].results == ({"id": 9},)
        notify.assert_awaited_once_with(report)
        stored = await resumed.get(11, job.id)
        assert stored.status == "done" and stored.index == 2
        assert stored.steps[0].args == {}
        assert stored.note == "Доставлено"
        assert await resumed.tick(worker) is None

    asyncio.run(exercise())


def test_concurrent_submission_and_owner_boundaries(queue):
    async def exercise():
        async def submit(owner):
            return await queue.submit(owner, "Сводка", [Step("daily")], key="msg:1")

        one, same, other = await asyncio.gather(submit(1), submit(1), submit(2))
        assert one == same and one.id != other.id
        assert not await queue.get(1, other.id)
        assert not await queue.cancel(1, other.id)
        assert not await queue.pause(1, other.id)
        assert await queue.list(1) == [one]
        worker = AsyncMock(return_value=Outcome.done())
        second = Queue(queue.path, clock=queue.clock)
        await asyncio.gather(queue.tick(worker, owner=1), second.tick(worker, owner=1))
        worker.assert_awaited_once()
        assert (await queue.get(2, other.id)).status == "queued"
        assert (await submit(1)).status == "done"
        assert await queue.purge(1) == 1
        assert await queue.purge(2) == 0
        assert await queue.list(2) == [other]
        assert await queue.purge(2, active=True) == 1

    asyncio.run(exercise())


def test_periodic_no_catchup_and_previous_snapshot(queue):
    async def exercise():
        job = await queue.submit(4, "Расписание", [Step("schedule")], interval=60)
        queue.clock = lambda: 255
        worker = AsyncMock(return_value=Outcome.done({"fingerprint": "a"}))
        notify = AsyncMock(side_effect=RuntimeError("offline"))
        report = await queue.tick(worker, notify)
        assert report.status == "done" and report.previous == ()
        stored = await queue.get(4, job.id)
        assert stored.status == "queued" and stored.run_at == 280
        assert stored.results == () and stored.previous == report.results
        assert await queue.tick(worker) is None
        queue.clock = lambda: 280
        worker.return_value = Outcome.fail("Нет данных")
        assert (await queue.tick(worker)).status == "failed"
        assert worker.await_args.args[0].previous == report.results
        queue.clock = lambda: 360
        assert await queue.tick(worker) is None
        assert not await queue.resume(4, job.id)

    asyncio.run(exercise())


def test_pause_cancel_and_late_reply(queue):
    async def exercise():
        async def pause(job, step):
            assert await queue.pause(1, job.id)
            assert (await queue.get(1, job.id)).pause_requested
            return Outcome.done()

        async def cancel(job, step):
            assert await queue.cancel(1, job.id)
            return Outcome.done()

        job = await queue.submit(1, "Отчёт", [Step("read", {"text": "query"}), Step("notify")])
        assert await queue.pause(1, job.id)
        assert await queue.tick(pause) is None
        assert await queue.resume(1, job.id)
        paused = await queue.tick(pause)
        assert paused.status == "paused" and paused.index == 1
        assert await queue.tick(cancel) is None and await queue.resume(1, job.id)
        assert await queue.tick(cancel) is None
        final = await queue.get(1, job.id)
        assert final.status == "cancelled" and final.index == 1
        assert final.steps[0].args == {}
        assert not await queue.resume(1, job.id)

    asyncio.run(exercise())


@pytest.mark.parametrize("replay", [False, True])
def test_lease_after_process_crash(queue, replay):
    async def exercise():
        job = await queue.submit(1, "Проверка", [Step("action", replayable=replay)])
        _, old_ticket = queue._claim("1")  # имитация SIGKILL сразу после выдачи шага
        other = Queue(queue.path, clock=lambda: 119)
        worker = AsyncMock(return_value=Outcome.done())
        assert await other.tick(worker) is None
        other.clock = lambda: 121
        result = await other.tick(worker)
        assert result.status == ("waiting" if replay else "unknown")
        assert queue._finish(job.id, old_ticket, Outcome.done()) is None
        other.clock = lambda: 130
        if replay:
            assert (await other.tick(worker)).status == "done"
        else:
            assert await other.tick(worker) is None
            worker.assert_not_awaited()

    asyncio.run(exercise())


@pytest.mark.parametrize("bad", [None, Outcome("bad"), Outcome.done({"file": "x" * 17000}),
                                  Outcome.done({"file": b"bytes"}), Outcome.wait(delay=0),
                                  Outcome.unknown("Таймаут")])
def test_result_must_be_verified(queue, bad):
    async def exercise():
        await queue.submit(1, "Поручение", [Step("send"), Step("continue")])
        worker = AsyncMock(return_value=bad)
        assert (await queue.tick(worker)).status == "unknown"
        assert await queue.tick(worker) is None
        worker.assert_awaited_once()

    asyncio.run(exercise())


def test_retry_limit(queue):
    async def exercise():
        await queue.submit(1, "Статус", [Step("read", replayable=True)])
        worker = AsyncMock(side_effect=TimeoutError)
        assert (await queue.tick(worker)).status == "waiting"
        queue.clock = lambda: 105
        assert (await queue.tick(worker)).status == "waiting"
        queue.clock = lambda: 115
        assert (await queue.tick(worker)).status == "failed"
        assert await queue.tick(worker) is None
        assert worker.await_count == 3

    asyncio.run(exercise())


def test_service_shutdown_during_effect(queue):
    async def exercise():
        started = asyncio.Event()

        async def execute(job, step):
            started.set()
            await asyncio.Future()

        job = await queue.submit(1, "Уведомление", [Step("send")])
        worker = asyncio.create_task(queue.run(execute))
        await asyncio.wait_for(started.wait(), timeout=5)
        worker.cancel()
        with pytest.raises(asyncio.CancelledError):
            await worker
        assert (await queue.get(1, job.id)).status == "unknown"
        assert await queue.tick(execute) is None

    asyncio.run(exercise())
