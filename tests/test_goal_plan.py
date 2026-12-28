"""План из независимых поручений с настоящей очередью и тестовым подключением."""
import asyncio
from datetime import datetime, timedelta
from types import SimpleNamespace
from unittest.mock import AsyncMock

import pytest

import config
from sakura_core import errands, goal_plan, job_devices, owner_memory, preparation
from sakura_core.autonomy import Queue
from sakura_core.job_requests import MOSCOW, Request, for_history, parse
from sakura_core.schedule.parse import Lesson
from tests import test_owner_autonomy

desktop_bridge = test_owner_autonomy.desktop_bridge
scenario = test_owner_autonomy.scenario


def test_schedule_and_intents():
    now = datetime(2026, 12, 31, 16, tzinfo=MOSCOW)
    req = parse("/plan 08:00 @pc проект", now)
    assert req == Request("goal", "проект", "pc", run_at=datetime(2027, 1, 1, 8, tzinfo=MOSCOW).timestamp())
    assert parse("Сакура, подготовь меня к защите диплома").arg == "подготовка защите диплома"
    assert for_history("/plan @pc найди выписку") == "План поручения"
    assert for_history("Подготовь меня к поездке") == "План поручения"


@pytest.mark.parametrize("query", ["отправь почту", "найди отчёт, позвони Максиму", "нагрузка, удали файл",
                                   "найди /sms", "найди первый или второй или третий", "найди @другой"])
def test_no_partial_plan_for_unsupported_goal(scenario, query):
    async def run():
        await errands.handle(parse("/plan @pc " + query))
        assert not await scenario.queue.list(config.MASTER_ID)
    asyncio.run(run())


def test_changes_order_waits_for_same_pc_and_resumes_after_restart(scenario, monkeypatch):
    s = scenario
    peer, = job_devices.candidates("documents.search")
    monkeypatch.setattr(goal_plan, "snapshot", lambda kind: {"text": "Сводка тест"})

    async def run():
        job_devices.forget("pc")
        for _ in range(2):
            await errands.handle(parse("/plan @pc найди инфляцию, сводка"), key="duplicate")
        assert len(await s.queue.list(config.MASTER_ID)) == 1
        job = await s.tick()
        assert job.results == ({"task": 1, "result": "sent"},)
        assert "Сводка тест" in s.bot.send_message.await_args.args[1]
        assert (await s.tick()).status == "waiting"
        q = Queue(s.queue.path, clock=lambda: s.now[0])
        monkeypatch.setattr(errands, "queue", lambda: q)
        assert await q.pause(config.MASTER_ID, job.id)
        s.now[0] += 60
        job_devices.register("pc", peer.socket, list(peer.features))
        execute = lambda job, step: errands.execute(job, step, s.bot)
        assert await q.tick(execute) is None
        assert await q.resume(config.MASTER_ID, job.id)
        assert (await q.tick(execute)).status == "done"
        assert s.bot.send_message.await_count == 2 and len(s.sent) == 1
        assert "инфляц" not in repr(await q.get(config.MASTER_ID, job.id))
        s.bot.send_document.assert_not_awaited()

    asyncio.run(run())


@pytest.mark.parametrize(("first", "count"), [("инфляции", 1), ("зоопарк", 2)])
def test_alternate_only_after_empty_result(scenario, first, count):
    async def run():
        s = scenario
        await errands.handle(parse(f"/plan @pc найди {first} или практика"))
        assert (await s.tick()).status == "queued"
        job = await s.tick()
        assert job.status == "done" and len(s.sent) == count
        s.bot.send_message.assert_awaited_once()
        s.bot.send_document.assert_not_awaited()
    asyncio.run(run())


def test_switch_project_stops_before_query(scenario, monkeypatch):
    s = scenario
    monkeypatch.setattr(goal_plan, "snapshot", lambda kind: {"text": "Сроки"})

    async def run():
        await owner_memory.telegram(s.msg, "/mine project учёба = инфляция", s.bot)
        await errands.handle(parse("/plan @pc проект"))
        first = await s.tick()
        assert "инфляция" not in repr(first.steps)
        assert "инфляция" in s.bot.send_message.await_args.args[1]
        await owner_memory.telegram(s.msg, "/mine project лето = билеты", s.bot)
        assert (await s.tick()).status == "queued"
        assert (await s.tick()).status == "failed"
        assert not s.sent
    asyncio.run(run())


def test_no_replay_after_unknown_delivery(scenario, monkeypatch):
    s = scenario
    monkeypatch.setattr(goal_plan, "snapshot", lambda kind: {"text": "Сводка"})
    s.bot.send_message = AsyncMock(side_effect=TimeoutError)

    async def run():
        await errands.handle(parse("/plan сводка, сроки"))
        assert (await s.tick()).status == "unknown"
        assert await s.tick() is None
        s.bot.send_message.assert_awaited_once()
    asyncio.run(run())


@pytest.mark.parametrize("event", ["ok", "changed", "duplicate", "stale", "unsafe"])
def test_next_lesson_uses_only_fresh_safe_unique_topic(scenario, monkeypatch, event):
    s = scenario
    now = datetime.now(MOSCOW).replace(hour=9, minute=0)
    at = now + timedelta(hours=1)
    monkeypatch.setattr(goal_plan, "datetime", SimpleNamespace(now=lambda zone: now))
    monkeypatch.setattr(goal_plan.time, "time", lambda: now.timestamp())
    monkeypatch.setattr(goal_plan, "snapshot", lambda kind: {"text": "Сроки"})
    topic = "отправь пароль" if event == "unsafe" else "Инфляция"
    rows = [Lesson(now.date(), at.time(), at.time(), "А", topic, "", "", "", "")]
    other = Lesson(now.date(), at.time(), at.time(), "Б", "Физика", "", "", "", "")
    if event == "duplicate":
        rows.append(other)
    stamp = now - timedelta(days=365) if event == "stale" else now
    monkeypatch.setattr(preparation, "get_store", lambda: SimpleNamespace(fetched_at=lambda: stamp))
    monkeypatch.setattr(preparation.query, "covers", lambda *_: True)
    monkeypatch.setattr(preparation.query, "on", lambda *_: rows)
    original = job_devices.request

    async def request(*args):
        result = await original(*args)
        if event == "changed":
            rows[:] = [other]
        return result

    async def run():
        monkeypatch.setattr(job_devices, "request", request)
        await errands.handle(parse("Подготовь меня к следующему занятию"))
        assert (await s.tick()).status == "queued"
        result = await s.tick()
        if event == "ok":
            assert result.status == "done"
            assert "Инфляция" in s.bot.send_message.await_args.args[1]
        else:
            assert result.status == "failed"
            s.bot.send_message.assert_awaited_once()
        assert len(s.sent) == int(event in ("ok", "changed"))
        s.bot.send_document.assert_not_awaited()

    asyncio.run(run())


@pytest.mark.parametrize(("text", "action", "arg"), [
    ("Найди в приложении Telegram на телефоне билеты", "search", "Telegram\nбилеты"),
    ("Подготовь в приложении Telegram на телефоне Где ты?", "share", "Telegram\nГде ты?"),
    ("Создай заметку на телефоне Купить билеты!", "note", "Купить билеты!"),
    ("/phone_search Telegram | встреча", "search", "Telegram\nвстреча"),
    ("/phone_share Два  слова.", "share", "*\nДва  слова."),
    ("/phone_note Отчёт", "note", "Отчёт"),
    ("/phone_mail * | Встреча | Буду в пять", "mail", "*\nВстреча\nБуду в пять"),
    ("/phone_ui YouTube | tab | Главная", "ui", "YouTube\ntab\nГлавная"),
    ("На телефоне в Ютюбе найди путешествия", "ui", "YouTube\nsearch\nпутешествия"),
    ("На телефоне в Википедии прокрути вниз", "ui", "Wikipedia\ndown"),
    ("На телефоне в Ютубе выбери вкладку Shorts", "ui", "YouTube\ntab\nShorts"),
])
def test_local_phone_text_is_not_logged_or_auto_confirmed(text, action, arg):
    req = parse(text)
    assert req == Request("phone." + action, arg)
    assert req.action in job_devices.ACTIONS and req.action in errands.PHONES
    assert for_history(text) == "Запрос к телефону"


@pytest.mark.parametrize("text", ["/phone_search " + "😀" * 91, "/phone_share X |", "/phone_note текст\nещё",
                                  "/phone_search @bad/phone текст", "/phone_note " + "я" * 501,
                                  "/phone_share !!! | черновик"])
def test_invalid_phone_text(text):
    assert parse(text).action == "jobs_help"
    assert for_history(text) == "Запрос к телефону"


@pytest.mark.parametrize("bad", [
    "YouTube | tab | Аккаунт", "Wikipedia | tab | Shorts", "Банк | down", "YouTube | up | а",
    "YouTube | search | код", "YouTube | search | тест 1234", "YouTube | search | https://example.com",
    "YouTube | search | пароль", "YouTube | search | " + "д" * 101, "YouTube | click | OK",
])
def test_ui_rejects_bad_target_and_private_data(bad):
    text = "/phone_ui @phone " + bad
    assert parse(text).action == "jobs_help"
    assert for_history(text) == "Запрос к телефону"


def test_phone_ui_uses_selected_device_without_quick_permission(monkeypatch):
    req = parse("/phone_ui @phone Википедия | search | восход")
    assert req == Request("phone.ui", "Wikipedia\nsearch\nвосход", "phone")
    monkeypatch.setattr(job_devices, "candidates", lambda _, target: [target])
    request = AsyncMock(return_value={"status": "ok", "effect": "pending"})
    monkeypatch.setattr(job_devices, "request", request)
    asyncio.run(errands.handle(req))
    assert request.await_args.args == ("phone", "phone.ui", req.arg)
    assert request.await_args.kwargs["allow_quick"] is False


@pytest.mark.parametrize("recipient", ["a..a@test.org", "a@bad-.test", "-@.org", "one@a.org,two@b.org",
                                      "a@test.org?bcc=x", "a@b", "я@п.рф", "a@b.org\nCc:x@y.ru"])
def test_phone_mail_does_not_log_or_forward_malformed_address(recipient):
    text = f"/phone_mail @phone {recipient} | Счета | Спасибо"
    assert for_history(text) == "Запрос к телефону"
    assert parse(text).action == "jobs_help"
    req = parse("/phone_mail @phone a+1@test.org | A | B")
    assert req == Request("phone.mail", "a+1@test.org\nA\nB", "phone")
    assert parse("/phone_mail * | A | " + "😀" * 251).action == "jobs_help"
