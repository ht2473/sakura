import asyncio
from unittest.mock import AsyncMock

from modules import guest_config as gc, users
from sakura_core import conversation_style as style, llm


def test_address_updates_within_conversation():
    history = ["Давай на ты, без официоза", "Как дела?"]
    assert style.requested_address("Что посоветуешь?", history) == "ты"
    assert style.requested_address("Давайте на вы", history) == "вы"
    assert not style.requested_address("Представь, что я сказал. Давай на ты", [])
    assert not style.guidance("Привет", history)


def test_user_setting_has_priority(monkeypatch):
    cfg = gc.load()
    monkeypatch.setattr(gc, "load", lambda: cfg)
    monkeypatch.setattr(users, "get_user_data", lambda uid: {"formality": "vy"})
    assert "Закреплённое правило" in gc.build_behavior_prompt("guest", "Гость", 999)


def test_listening_irony_and_personal_limits():
    assert "выслушать" in style.guidance("Бесит. Хочу просто выговориться.")
    assert "ирония" in style.guidance("Замечательно, все недовольны.")
    assert "персонажей" in style.guidance("Что ты знаешь обо мне?")
    assert not style.guidance("Сколько времени?")


def test_guest_gets_one_generation_and_local_calculation(monkeypatch):
    monkeypatch.setattr("config.get_guest_key", lambda **kw: ("test", "GUEST_API_KEY"))
    monkeypatch.setattr(llm, "_build_guest_system", lambda *args: "Guest")
    monkeypatch.setattr(users, "get_guest_history", lambda uid: [
        {"role": "user", "text": "Давай на ты."}, {"role": "model", "text": "Ладно."}])
    gen = AsyncMock(return_value='{"deadline":60,"tasks":[["чтение",30,"я",0,[]],["чай",5,"чайник",0,[]]]}')
    monkeypatch.setattr(llm, "generate", gen)
    reply = asyncio.run(llm.ask_gemini_as_guest(
        user_message="За час нужно читать 30 минут и вскипятить чайник за 5 минут.",
        user_id=321, user_name="Тест", role="guest", save_history=False))
    gen.assert_awaited_once()
    assert "на «ты»" in gen.await_args.kwargs["system"]
    assert "нужно 30 мин" in reply and "deadline" not in reply
