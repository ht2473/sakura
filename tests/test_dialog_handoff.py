"""Independent sessions, handoff and recovery without an LLM or network."""
import asyncio
import time
from dataclasses import replace
from unittest.mock import AsyncMock

import pytest

from sakura_core import bridge, experience
from sakura_core.dialog_context import DialogTurn, vague_reference
from sakura_core.router import Router
from sakura_core.topic_concepts import select


@pytest.fixture
def router(monkeypatch):
    monkeypatch.setattr(experience, "is_master_device", lambda s: s in {"pc", "phone"})
    monkeypatch.setattr(experience, "commit", AsyncMock(return_value=True))
    return Router(bridge._declarations, llm_parse=AsyncMock(side_effect=AssertionError("remote call")))


def say(router, source, text, answer="", **kw):
    turn = DialogTurn(**kw)
    result = asyncio.run(router.route(text, turn=turn, source=source))
    assert not result.actions
    if answer:
        turn.remember(answer)
    return result.reply


def offer(router):
    say(router, "pc", "Составь план поездки", "1. Найти билеты\n2. Проверить паспорт\n3. Выбрать отель")
    say(router, "pc", "Первый шаг готов")
    assert "двух минут" in say(router, "pc", "Передай план")


def test_handoff_only_moves_one_plan_and_never_issues_commands(router):
    offer(router)
    memory = router.session.dialog
    old = memory.current("pc")
    old.history.append(("sensitive-history", "sensitive-reply"))
    assert "Нет входящей" in say(router, "pc", "Прими план")
    assert "Проверить паспорт" in say(router, "phone", "Сакура, прими план")
    assert old.plan is None
    moved = memory.current("phone")
    assert "sensitive" not in moved.hint()
    assert moved.plan.items[0].state == "reported_done"
    assert "Нет входящей" in say(router, "telegram", "Прими план")
    assert "Выбрать отель" in say(router, "phone", "Шаг 2 готов")
    assert "двух минут" in say(router, "phone", "Передай текущий план")
    assert "Выбрать отель" in say(router, "telegram", "Прими план")
    router._parse.assert_not_awaited()


@pytest.mark.parametrize("source,options", [
    ("guest", {}), ("phone", {"private": True}), ("telegram", {"forwarded": True}),
])
def test_untrusted_or_private_cannot_consume(router, source, options):
    offer(router)
    assert "владельца" in say(router, source, "Прими план", **options)
    assert "Проверить паспорт" in say(router, "telegram", "Прими план")


@pytest.mark.parametrize("reason", ["edit", "expiry", "cancel", "revoke", "removed"])
def test_stale_transfer_is_never_delivered(monkeypatch, router, reason):
    offer(router)
    mem = router.session.dialog
    if reason == "edit":
        say(router, "pc", "Шаг 2 готов")
    if reason == "expiry":
        mem.transfer = replace(mem.transfer, until=time.monotonic() - 1)
    if reason == "cancel":
        assert "отменена" in say(router, "pc", "Отмени передачу плана")
    if reason == "revoke":
        monkeypatch.setattr(experience, "is_master_device", lambda s: s == "phone")
    if reason == "removed":
        mem.remove("pc", mem.current("pc"))
    assert "паспорт" not in say(router, "phone", "Прими план")
    assert not mem.topics("phone")
    assert not mem.transfer


@pytest.mark.parametrize("selection", ["первый", "телескоп"])
def test_pending_selection_is_not_overwritten(router, selection):
    mem = router.session.dialog
    offer(router)
    for title in ("Открываю кофейню", "Собираю телескоп"):
        mem.chat("phone", title, "new", DialogTurn())
    mem.offer("phone", mem.topics("phone"), "А что с этим?")
    assert "уточнение" in say(router, "phone", "Прими план")
    mem.topics("phone")[0].advance("Новая информация")
    assert mem.choose("phone", selection)[0] is None
    assert "Проверить паспорт" in say(router, "phone", "Прими план")
    assert len(mem.topics("phone")) == 3


def test_forwarded_text_does_not_change_existing_plan(router):
    offer(router)
    say(router, "pc", "Шаг 2 готов", forwarded=True)
    assert "Проверить паспорт" in say(router, "phone", "Прими план")


def test_transfer_through_bridge_does_not_execute_steps(router, monkeypatch):
    monkeypatch.setattr(bridge, "_router", router)
    offer(router)
    ack = AsyncMock()
    command = AsyncMock(side_effect=AssertionError("unexpected execution"))
    monkeypatch.setattr(bridge, "execute_decision", command)
    assert asyncio.run(bridge.v3_fast_path("Прими план", source="telegram", data={}, device_ws=None,
                                         device_id="pc", turn=DialogTurn(), register_command=None, ack=ack))
    assert "Проверить паспорт" in ack.await_args.args[0]
    command.assert_not_awaited()


@pytest.mark.parametrize("text", ["Ну и что теперь с этим?", "А что насчёт этого?", "Что там с этими?"])
def test_ellipsis_without_named_object(text):
    assert vague_reference(text)
    assert not vague_reference("Что с этим проектором?")
    assert not vague_reference("Что это такое?")


def test_weak_incompatible_role_cannot_override_new_topic():
    evidence = {"a": (.32, .33, .28, .34, .25), "b": (.15,) * 5}
    assert select(evidence, {"a": .80, "b": .75}, "a", incompatible={"a"}) is None
    assert select(evidence, {"a": .85, "b": .75}, "a", incompatible={"a"}) == "a"
    assert select(evidence, {"a": .80, "b": .75}, "a", incompatible={"b"}) == "a"


def test_long_parallel_dialogues_do_not_leak_or_replay(router):
    async def run():
        sources = ("phone", "telegram", "pc")
        async def message(source, text):
            turn = DialogTurn()
            result = await router.route(text, turn=turn, source=source)
            assert not result.actions
            return result.reply, turn
        async def session(source):
            _, turn = await message(source, "Составь план поездки")
            turn.remember(f"1. Найти билеты {source}\n2. Сверить даты {source}\n3. Передать отчёт {source}")
            for idx in range(40):
                await asyncio.sleep(0)
                reply, _ = await message(source, "Первый шаг готов" if idx % 2 == 0 else "Статус плана")
                assert f"Сверить даты {source}" in reply
                assert all(other not in reply for other in sources if other != source)
        await asyncio.gather(*(session(source) for source in sources))
    asyncio.run(run())
    router._parse.assert_not_awaited()
