import asyncio
from concurrent.futures import ThreadPoolExecutor
from types import SimpleNamespace as NS
from unittest.mock import AsyncMock, Mock

import pytest

from sakura_core import llm, spending as cost

MODEL = "gemini-3.5-flash-lite"


@pytest.fixture
def book(monkeypatch, tmp_path):
    ledger = cost.Ledger(tmp_path / "test.db")
    monkeypatch.setattr(cost, "ledger", ledger)
    monkeypatch.setattr(llm.config, "get_active_key", lambda: "offline")
    monkeypatch.setattr(llm, "_model_cooldown", {})
    monkeypatch.setattr(llm, "_mark_key_used_safe", lambda *a: None)
    yield ledger
    ledger.db.close()


def usage(n=20):
    return NS(prompt_token_count=100, candidates_token_count=n, thoughts_token_count=10,
              total_token_count=110+n)


def totals(book):
    return book.db.execute("SELECT SUM(amount),SUM(calls),SUM(pending) FROM charges").fetchone()


def test_reservations_atomic_across_connections_and_restart(book, tmp_path):
    # 289 micro-USD per reservation. Only three fit under 950.
    book.limit = 1000
    other = cost.Ledger(tmp_path / "test.db", limit=1000)
    try:
        def reserve(i):
            return (book if i % 2 else other).reserve(MODEL, "chat", "", 100)
        with ThreadPoolExecutor(8) as pool:
            assert sum(map(bool, pool.map(reserve, range(16)))) == 3
        assert totals(other) == (867, 3, 3)
    finally:
        other.db.close()
    reopened = cost.Ledger(tmp_path / "test.db", limit=1000)
    assert not reopened.reserve(MODEL, "chat", "", 100)
    reopened.db.close()


def test_month_boundary_opening_balance_and_background_priority(book, monkeypatch):
    book.opening_month = "2026-12"
    book.opening = 8_100_000
    monkeypatch.setattr(cost, "month", lambda: "2026-12")
    assert not cost.reserve(MODEL, "background", "секрет", 32)
    previous = cost.reserve(MODEL, "chat", "секрет", 32)
    assert previous and "секрет" not in book.report()
    monkeypatch.setattr(cost, "month", lambda: "2027-01")
    previous.observe(NS(usage_metadata=usage()))
    previous.settle()
    assert "0.000000 / 10.00" in book.report()
    assert cost.reserve(MODEL, "background", "секрет", 32)


def test_stream_cumulative_usage_includes_thinking(book, monkeypatch):
    async def stream(**kw):
        yield NS(text="а", usage_metadata=usage(1))
        yield NS(text="б", usage_metadata=usage())
    monkeypatch.setattr(llm, "get_client", lambda key: NS(aio=NS(models=NS(generate_content_stream=stream))))
    async def run():
        return [s async for s in llm.stream_tokens("запрос", chain=(MODEL,))]
    assert asyncio.run(run()) == ["а", "б"]
    assert totals(book) == (105, 1, 0)


def test_retry_retains_uncertain_attempt(book, monkeypatch):
    call = AsyncMock(side_effect=[RuntimeError("503 UNAVAILABLE"), NS(text="ok", usage_metadata=usage())])
    monkeypatch.setattr(llm, "get_client", lambda key: NS(aio=NS(models=NS(generate_content=call))))
    monkeypatch.setattr(llm.asyncio, "sleep", AsyncMock())
    assert asyncio.run(llm.generate("запрос", chain=(MODEL,))) == "ok"
    estimate, count, pending = totals(book)
    assert count == 2 and pending == 1 and estimate > 105


def test_cutoff_blocks_all_paid_transports_and_unknown_rates(book, monkeypatch):
    from memory import db
    book.limit = 0
    call = AsyncMock()
    embed = Mock()
    monkeypatch.setattr(llm, "get_client", lambda key: NS(aio=NS(models=NS(
        generate_content=call, generate_content_stream=call)), models=NS(embed_content=embed)))
    async def run():
        assert await llm.generate("тест", chain=(MODEL,)) == ""
        assert not [s async for s in llm.stream_tokens("тест", chain=(MODEL,))]
        with pytest.raises(RuntimeError, match="budget"):
            await llm.generate_raw(MODEL, "тест")
    asyncio.run(run())
    assert db._embed_remote("тест", "RETRIEVAL_QUERY") is None
    embed.assert_not_called()
    call.assert_not_called()
    assert cost.reserve("gemma-4-31b-it", "agent", "a")
    book.limit = 10_000_000
    assert not cost.reserve("unknown", "chat", "a")


def test_cancel_after_partial_usage_keeps_reservation(book):
    async def run():
        async with cost.meter(MODEL, "voice", "a", 100) as t:
            t.observe(NS(usage_metadata=usage()))
            raise asyncio.CancelledError
    with pytest.raises(asyncio.CancelledError):
        asyncio.run(run())
    assert totals(book) == (289, 1, 1)


def test_live_pcm_and_stop_before_sending(book):
    from modules import tts_server as tts
    async def receive():
        yield NS(data=b"x"*48000, server_content=NS(turn_complete=True))
    session = NS(send_client_content=AsyncMock(), receive=receive)
    packet = AsyncMock()
    def pump():
        return asyncio.run(tts._pump_session(session, "тест", "ok", packet, model="gemini-4-live"))
    assert pump() == 1
    assert totals(book)[0] >= 300 and totals(book)[2] == 0
    book.limit = 0
    with pytest.raises(tts._VoiceBudgetHold):
        pump()
    session.send_client_content.assert_awaited_once()
    packet.assert_awaited_once()


def test_raw_generation_reconciled(book, monkeypatch):
    response = NS(text="ok", usage_metadata=usage())
    call = AsyncMock(return_value=response)
    monkeypatch.setattr(llm, "get_client", lambda key: NS(aio=NS(models=NS(generate_content=call))))
    assert asyncio.run(llm.generate_raw(MODEL, "тест", max_output_tokens=40)) is response
    assert totals(book) == (105, 1, 0)


def test_budget_report_only_in_owner_dm(book, monkeypatch):
    from adapters import commands
    message = NS(chat=NS(type="group"), answer=AsyncMock())
    monkeypatch.setattr(commands, "_is_master", lambda _: True)
    asyncio.run(commands.cmd_budget_impl(message))
    message.chat.type = "private"
    monkeypatch.setattr(commands, "_is_master", lambda _: False)
    asyncio.run(commands.cmd_budget_impl(message))
    message.answer.assert_not_awaited()
    monkeypatch.setattr(commands, "_is_master", lambda _: True)
    asyncio.run(commands.cmd_budget_impl(message))
    assert "10.00 USD" in message.answer.await_args.args[0]


def test_zero_balance_skips_live_connection(book, monkeypatch):
    from modules import tts_server as tts
    book.limit = 0
    connect = Mock()
    monkeypatch.setattr(tts, "_open_session", connect)
    monkeypatch.setattr(tts, "_get_client", AsyncMock())
    monkeypatch.setattr(tts, "_tts_keys_to_try", lambda: ["offline"])
    assert not asyncio.run(tts.preconnect())
    assert asyncio.run(tts._live_synthesize("тест", "ok", AsyncMock())) == 0
    connect.assert_not_called()


def test_opening_balance_from_env(tmp_path, monkeypatch):
    monkeypatch.setattr(cost, "ledger", None)
    monkeypatch.setenv("SAKURA_API_DB", str(tmp_path / "demo.db"))
    monkeypatch.setenv("SAKURA_API_MONTHLY_USD", "10")
    monkeypatch.setenv("SAKURA_API_OPENING_MONTH", cost.month())
    monkeypatch.setenv("SAKURA_API_OPENING_USD", "9.50")
    ledger = cost.configure()
    try:
        assert not cost.reserve(MODEL, "chat", "test", 20)
        assert "9.500000 / 10.00" in ledger.report()
    finally:
        ledger.db.close()


def test_embedding_reconciles_using_statistics(book):
    t = cost.reserve("gemini-embedding-2", "embedding", "запрос")
    t.observe(NS(embeddings=[NS(statistics=NS(token_count=20))]))
    t.settle()
    assert totals(book) == (4, 1, 0)


def test_interrupted_audio_does_not_release_unused_reserve(book):
    t = cost.reserve("gemini-4-live", "tts", "голос", 500)
    t.observe(NS(data=b"x"*48000, server_content=NS(turn_complete=False)))
    t.settle()
    assert totals(book) == (t.reserved, 1, 1)

def test_duplicate_completion_does_not_consume_a_parallel_reservation(book):
    first = cost.reserve(MODEL, "chat", "", 100)
    second = cost.reserve(MODEL, "chat", "", 100)
    first.observe(NS(usage_metadata=usage()))
    with ThreadPoolExecutor(4) as pool:
        list(pool.map(lambda _: first.settle(), range(16)))
    assert totals(book) == (289 + 105, 2, 1)
    second.observe(NS(usage_metadata=usage()))
    second.settle()
    assert totals(book) == (210, 2, 0)


@pytest.mark.parametrize("invalid", [-10, "20", True, float("nan")])
def test_invalid_usage_keeps_conservative_reserve(book, invalid):
    t = cost.reserve(MODEL, "chat", "", 100)
    t.observe(NS(usage_metadata=NS(prompt_token_count=invalid, candidates_token_count=5)))
    t.settle()
    assert totals(book) == (289, 1, 1)
    t.observe(NS(usage_metadata=usage()))
    t.settle()
    assert totals(book) == (105, 1, 0)
