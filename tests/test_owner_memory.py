import asyncio
import sqlite3
from datetime import datetime, timedelta
from types import SimpleNamespace
from unittest.mock import AsyncMock

import pytest
from aiogram.methods import SendMessage
from aiogram.types import InlineKeyboardButton, InlineKeyboardMarkup

import config
from memory import db
from modules import proactive as policy
from sakura_core import (
    chat_hooks,
    errands,
    job_devices,
    owner_habits,
    owner_memory,
    proactive,
)
from sakura_core.job_requests import MOSCOW, Request, for_history
from sakura_core.owner_profile import transact

OWNER = 784
NOW = datetime(2026, 12, 31, 8, 40, tzinfo=MOSCOW)


def connect(device, *actions):
    sock = SimpleNamespace(secure=True)
    job_devices.st.connected_devices[device] = sock
    job_devices.register(device, sock, list(actions))
    return sock


@pytest.fixture
def env(tmp_path, monkeypatch):
    monkeypatch.setattr(config, "MASTER_ID", OWNER)
    monkeypatch.setattr(db, "DB_PATH", tmp_path / "memory.db")
    monkeypatch.setattr(db, "write_gate_open", lambda: True)
    monkeypatch.setattr(errands, "blocked", lambda: False)
    monkeypatch.setattr(job_devices, "_peers", {})
    monkeypatch.setattr(job_devices, "is_master_device", lambda x: x.startswith(("pc", "ph")))
    monkeypatch.setattr(policy, "PROACTIVE_FILE", str(tmp_path / "proactive.json"))
    monkeypatch.setattr(owner_habits, "_pending", {})
    monkeypatch.setattr(owner_habits, "_retry_after", 0)
    monkeypatch.setattr(proactive, "optional_allowed", AsyncMock(return_value=True))
    monkeypatch.setattr(proactive, "_optional_lock", asyncio.Lock())
    owner = SimpleNamespace(id=OWNER)
    message = SimpleNamespace(message_id=7, chat=SimpleNamespace(type="private", id=OWNER),
                              from_user=owner, answer=AsyncMock())
    bot = SimpleNamespace(send_message=AsyncMock(return_value=message))
    call = SimpleNamespace(from_user=owner, message=message, answer=AsyncMock())
    data = SimpleNamespace(now=NOW, bot=bot, call=call, message=message, file=tmp_path / "memory.db.owner.db")
    clock = SimpleNamespace(now=lambda zone: data.now)
    monkeypatch.setattr(owner_memory, "datetime", clock)
    monkeypatch.setattr(owner_habits, "datetime", clock)
    return data


def command(env, text):
    env.message.answer.reset_mock()
    assert asyncio.run(owner_memory.telegram(env.message, text, env.bot))
    if env.message.answer.await_args:
        return env.message.answer.await_args.args[0]
    return ""


def test_project_checkpoints_survive_switch_and_forget(env):
    command(env, "/mine project диплом = солнечные панели")
    command(env, "запомни прогресс собраны данные")
    command(env, "запомни следующий шаг проверить расчёты")
    command(env, "запомни проект ремонт по теме замена окон")
    assert "данные" not in command(env, "/mine where")
    command(env, "вернись к проекту диплом")
    reply = command(env, "Сакура, на чём мы остановились?")
    assert "собраны данные" in reply and "проверить расчёты" in reply
    assert not transact(OWNER + 1).projects
    assert not transact(OWNER).days
    command(env, "/mine forget next")
    assert "проверить расчёты" not in command(env, "/mine where")
    command(env, "/mine pause")
    assert "данные" not in command(env, "/mine where")
    command(env, "забудь проект диплом")
    command(env, "/mine resume")
    assert not transact(OWNER).active and list(transact(OWNER).projects) == ["ремонт"]
    command(env, "/mine clear")
    assert not transact(OWNER).projects


def test_project_materials_are_query_only_and_require_single_connected_pc(env, monkeypatch):
    command(env, "/mine project диплом = энергия солнца")
    connect("pc1", "documents.search")
    connect("pc2", "documents.search")
    monkeypatch.setattr(errands, "handle", AsyncMock(return_value=("OK", [])))
    command(env, "/materials расчёты")
    command(env, "/mine pc @pc1")
    command(env, "/materials /send_doc отчёт")
    command(env, "/materials @pc2 расчёты")
    errands.handle.assert_not_awaited()
    assert command(env, "найди материалы проекта расчёты") == "OK"
    errands.handle.assert_awaited_once()
    assert errands.handle.await_args.args[0] == Request("search", "энергия солнца расчёты", "pc1")
    for text in ("/mine progress пароль 123456", "запомни прогресс C:/данные",
                 "запомни следующий шаг отправь документ", "/materials паспорт"):
        assert for_history(text) == "Личная настройка Сакуры"
        command(env, text)
    assert transact(OWNER).projects["диплом"] == {"topic": "энергия солнца"}


def test_project_suggestion_is_private_and_expires_on_switch(env):
    command(env, "/mine project диплом = финансовый анализ")
    command(env, "/mine learn")
    for day in range(3):
        env.now = NOW + timedelta(days=day)
        command(env, "/mine where")
    env.now = NOW + timedelta(days=3)
    assert asyncio.run(owner_habits.suggest(env.bot))
    message = env.bot.send_message.await_args
    assert "диплом" not in message.args[1] and "проект" in message.args[1]
    env.call.data = message.kwargs["reply_markup"].inline_keyboard[0][0].callback_data
    command(env, "/mine project поездка = билеты на поезд")
    asyncio.run(owner_memory.callback(env.call, env.bot))
    assert "изменились" in env.bot.send_message.await_args.args[1]
    command(env, "/mine stop")
    assert not transact(OWNER).days


def test_project_steps_have_order_and_do_not_advance_twice(env):
    command(env, "/mine project защита = диплом")
    command(env, "добавь шаг проекта собрать данные")
    command(env, "/mine step проверить расчёты")
    command(env, "/mine step подготовить слайды")
    revision = transact(OWNER).revision
    command(env, "/mine step подготовить слайды")
    command(env, "заверши шаг проекта проверить расчёты")
    assert transact(OWNER).revision == revision
    assert transact(OWNER).projects["защита"]["next"] == "собрать данные"
    for _ in range(2):
        command(env, "заверши шаг проекта собрать данные")
    p = transact(OWNER)
    assert p.projects["защита"]["next"] == "проверить расчёты"
    assert p.projects["защита"]["progress"] == "собрать данные"
    assert p.backlog["защита"] == ["подготовить слайды"]
    command(env, "/mine forget next")
    assert "Следующий шаг — подготовить слайды" in command(env, "/mine where")
    command(env, "/mine forget steps")
    assert "next" not in transact(OWNER).projects["защита"]
    assert not transact(OWNER).backlog


def test_project_due_before_habit_needs_no_learning_and_expires(env):
    command(env, "/mine project диплом = здоровье")
    command(env, "/mine step проверить таблицы")
    command(env, "/mine due 2026-02-31")
    command(env, "/mine due 2025-01-01")
    assert not transact(OWNER).due
    command(env, "срок проекта 2027-01-02")
    p = transact(OWNER)
    assert not p.learning and p.choices(NOW) == ["project"]
    assert p.choices(NOW + timedelta(days=4)) == []
    assert "осталось дней — 2" in command(env, "/mine where")
    assert "срок выбранного проекта" in command(env, "/mine why")
    assert asyncio.run(owner_habits.suggest(env.bot))
    message = env.bot.send_message.await_args
    assert "срок" in message.args[1] and "здоровье" not in message.args[1]
    env.call.data = message.kwargs["reply_markup"].inline_keyboard[0][0].callback_data
    command(env, "/mine forget project диплом")
    asyncio.run(owner_memory.callback(env.call, env.bot))
    assert "изменились" in env.bot.send_message.await_args.args[1]
    assert not transact(OWNER).due


def test_project_habit_beats_implicit_deadline_and_sensitive_input_is_hidden(env):
    command(env, "/mine project отчёт = расходы")
    command(env, "/mine due 2027-01-01")
    command(env, "/mine habit morning daily")
    assert transact(OWNER).choices(NOW) == ["daily"]
    for text in ("добавь шаг проекта пароль", "заверши шаг проекта позвони маме", "срок проекта 2027-01-02"):
        assert for_history(text) == "Личная настройка Сакуры"
        command(env, text)
    assert "next" not in transact(OWNER).projects["отчёт"]
    command(env, "/mine forget due")
    assert not transact(OWNER).due


def test_default_does_not_create_database_or_learn_without_permission(env):
    req = Request("pc.health")
    assert asyncio.run(owner_memory.resolve(req)) == req
    asyncio.run(owner_memory.observe(req))
    assert not asyncio.run(owner_habits.suggest(env.bot))
    assert not env.file.exists()
    assert "отключён" in command(env, "/mine show")
    assert not env.file.exists()
    command(env, "/mine app Telegram")
    asyncio.run(owner_memory.observe(req))
    assert not transact(OWNER).days


def test_secure_preferences_preserve_explicit_device_and_never_redirect_delivery(env):
    assert "Не вижу" in command(env, "/mine pc @pc")
    pc = connect("pc", "pc.health", "documents.search")
    connect("ph", "phone.app")
    assert "Не вижу" in command(env, "/mine phone @pc")
    command(env, "/mine pc @pc")
    command(env, "Запомни основной телефон @ph")
    for action, expected in [("search", "pc"), ("watch_doc", "pc"), ("phone.app", "ph")]:
        assert asyncio.run(owner_memory.resolve(Request(action, "что-то"))).target == expected
    for action in ("send_doc", "prepare_doc", "phone.message", "refine", "unknown"):
        req = Request(action, "аргумент")
        assert asyncio.run(owner_memory.resolve(req)) == req
    explicit = Request("search", "обзор", "other")
    assert asyncio.run(owner_memory.resolve(explicit)) == explicit
    pc.secure = False
    assert "Не вижу" in command(env, "/mine pc @pc")
    command(env, "/mine forget pc")
    assert not asyncio.run(owner_memory.resolve(Request("search", "обзор"))).target


def test_alias_only_triggers_search_on_one_authorized_pc_and_explicit_app(env, monkeypatch):
    monkeypatch.setattr(errands, "handle", AsyncMock(return_value=("Приняла", [])))
    connect("pc1", "documents.search")
    connect("pc2", "documents.search")
    connect("ph", "phone.app")
    command(env, "Запомни документ Курсовая как презентация по физике")
    command(env, "/mine app Telegram")
    assert "одно подключённое" in command(env, "/mydoc курсовая")
    errands.handle.assert_not_awaited()
    command(env, "/mine pc @pc2")
    command(env, "Найди по метке Курсовая")
    assert errands.handle.await_args.args == (Request("search", "презентация по физике", "pc2"),)
    command(env, "/myapp")
    assert errands.handle.await_args.args == (Request("phone.app", "Telegram", "ph"),)
    command(env, "/mine forget doc курсовая")
    assert "Не нашла" in command(env, "/mydoc курсовая")
    assert errands.handle.await_count == 2


@pytest.mark.parametrize("value", [
    "C:\\Private\\file.txt", "/send_doc secret", "Отправь документ маме", "file:///Users",
    "токен доступа", "мой пароль", "API-key xxxxx", "+79000000000", "1010 2020 3030 4040",
    "email@example.com", "клиент\n/phone_app Telegram", "Текст https://example.com",
])
def test_rejects_sensitive_parameters(env, value):
    text = "/mine doc архив = " + value
    assert value not in command(env, text)
    assert not transact(OWNER).docs
    assert value not in for_history(text)
    assert value not in for_history("Запомни документ архив как " + value)


def test_owner_isolation_pause_resume_and_clear(env, monkeypatch):
    command(env, "/mine doc учёба = лабораторная по химии")
    command(env, "/mine learn")
    command(env, "/mine pause")
    assert "паузе" in command(env, "/mine show")
    asyncio.run(owner_memory.observe(Request("pc.health")))
    assert not transact(OWNER).days
    assert "приостановлена" in command(env, "/mydoc учёба")
    with monkeypatch.context() as m:
        m.setattr(config, "MASTER_ID", 92)
        assert not asyncio.run(owner_memory.telegram(env.message, "/mine clear", env.bot))
        assert not asyncio.run(owner_memory.read()).docs
    command(env, "/mine resume")
    assert transact(OWNER).docs and not transact(OWNER).paused
    command(env, "/mine clear")
    assert not transact(OWNER).docs and not transact(OWNER).learning
    assert "лабораторная".encode() not in env.file.read_bytes()


def test_no_writes_from_forward_group_guest_or_stale_socket(env):
    env.message.forward_origin = object()
    assert command(env, "/mine learn") == ""
    env.message.forward_origin = None
    env.message.chat.type = "group"
    assert not asyncio.run(owner_memory.telegram(env.message, "/mine learn", env.bot))
    speak = AsyncMock()
    old = connect("pc", "pc.health")
    new = connect("pc", "pc.health")
    data = {"text": "учитывай частоту моих действий", "device_id": "pc"}
    assert asyncio.run(owner_memory.voice(old, data, speak))
    assert asyncio.run(owner_memory.voice(new, {**data, "_errand_source": ("pc", old)}, speak))
    assert not env.file.exists()
    assert asyncio.run(owner_memory.voice(new, data, speak))
    assert transact(OWNER).learning


def test_missing_or_unreadable_store_preserves_direct_commands_and_no_fallback_for_alias(env, monkeypatch):
    def broken(*args, **kwargs):
        raise sqlite3.DatabaseError("test")

    monkeypatch.setattr(owner_memory, "transact", broken)
    monkeypatch.setattr(errands, "handle", AsyncMock())
    req = Request("pc.health")
    assert asyncio.run(owner_memory.resolve(req)) == req
    asyncio.run(owner_memory.observe(req))
    assert "Не удалось" in command(env, "/mydoc отчёт")
    assert not asyncio.run(owner_habits.suggest(env.bot))
    errands.handle.assert_not_awaited()


def test_private_memory_responses_and_action_buttons_are_not_logged(env, monkeypatch):
    record = AsyncMock()
    monkeypatch.setattr(chat_hooks, "record", record)
    command(env, "/mine doc учёба = лабораторная по химии")

    async def answer(text, **kwargs):
        assert "лабораторная" in text
        await chat_hooks.on_tg_sent(SendMessage(chat_id=OWNER, text=text))

    async def case():
        env.message.answer = answer
        assert await owner_memory.telegram(env.message, "мои личные настройки", env.bot)
        for prefix in ("mine:", "autonomy:", "refine:"):
            button = InlineKeyboardButton(text="Да", callback_data=prefix + "demo")
            markup = InlineKeyboardMarkup(inline_keyboard=[[button]])
            await chat_hooks.on_tg_sent(SendMessage(chat_id=OWNER, text="Личный текст", reply_markup=markup))
        record.assert_not_awaited()
        await chat_hooks.on_tg_sent(SendMessage(chat_id=OWNER, text="Обычный ответ"))
        record.assert_awaited_once()

    asyncio.run(case())


def test_learning_requires_distinct_days_does_not_store_arguments_and_stops(env):
    command(env, "/mine learn")
    for req in (Request("phone.dial", "Мама"), Request("phone.message", "Секрет"),
                Request("daily", interval=86400), Request("send_doc", "Частное")):
        asyncio.run(owner_memory.observe(req))
    assert not transact(OWNER).days
    for day in range(3):
        env.now = NOW + timedelta(days=day)
        for _ in range(3):
            asyncio.run(owner_memory.observe(Request("daily", "Аргумент команды")))
        assert not asyncio.run(owner_habits.suggest(env.bot))
    env.now += timedelta(days=1)
    assert len(transact(OWNER).days["morning:daily"]) == 3
    assert asyncio.run(owner_habits.suggest(env.bot))
    assert "Аргумент команды".encode() not in env.file.read_bytes()
    assert "Секрет".encode() not in env.file.read_bytes()
    command(env, "/mine stop")
    assert not transact(OWNER).days


def test_favorite_app_and_document_frequency_are_category_only(env):
    command(env, "/mine learn")
    command(env, "/mine doc лекции = учебная презентация")
    command(env, "/mine app Календарь")
    asyncio.run(owner_memory.observe(Request("phone.app", "Другое")))
    assert not transact(OWNER).days
    for day in range(3):
        env.now = NOW + timedelta(days=day)
        asyncio.run(owner_memory.observe(Request("phone.app", "календарь")))
        asyncio.run(owner_memory.observe(Request("search", "содержимое файла")))
    profile = transact(OWNER)
    assert set(profile.days) == {"morning:app", "morning:docs"}
    assert not profile.choices(NOW + timedelta(days=20))
    assert "содержимое файла".encode() not in env.file.read_bytes()


def test_manual_document_offer_shows_only_labels_and_respects_pause_and_no_spam(env, monkeypatch):
    monkeypatch.setattr(errands, "handle", AsyncMock())
    command(env, "/mine doc лекции = учебная презентация")
    command(env, "/mine habit morning docs")
    policy.save_state({"preparation": {"owner": OWNER, "mode": "off"}})
    assert not asyncio.run(owner_habits.suggest(env.bot))
    policy.save_state({})
    assert asyncio.run(owner_habits.suggest(env.bot))
    assert "лекции" not in env.bot.send_message.await_args.args[1]
    markup = env.bot.send_message.await_args.kwargs["reply_markup"]
    env.call.data = markup.inline_keyboard[0][0].callback_data
    asyncio.run(owner_memory.callback(env.call, env.bot))
    assert "/mydoc лекции" in env.bot.send_message.await_args.args[1]
    assert "учебная презентация" not in env.bot.send_message.await_args.args[1]
    errands.handle.assert_not_awaited()
    monkeypatch.setattr(owner_habits, "_retry_after", 0)
    assert not asyncio.run(owner_habits.suggest(env.bot))


def test_malformed_profile_never_resolves_to_new_action(env, monkeypatch):
    monkeypatch.setattr(errands, "handle", AsyncMock())
    command(env, "/mine app Telegram")
    conn = sqlite3.connect(env.file)
    try:
        with conn:
            conn.execute("UPDATE profiles SET data=?", ('{"docs":{"лекции":"/send_doc текст"}}',))
    finally:
        conn.close()
    assert "Не удалось" in command(env, "/mydoc лекции")
    errands.handle.assert_not_awaited()
    command(env, "/mine clear")
    assert not transact(OWNER).docs


@pytest.mark.parametrize("reason", ["go", "expired", "reconnect", "pause", "private", "owner", "later"])
def test_manual_habit_is_only_a_suggestion_and_requires_live_consent(env, monkeypatch, reason):
    monkeypatch.setattr(errands, "handle", AsyncMock(return_value=("Приняла", [])))
    connect("pc", "pc.health")
    command(env, "По утрам предлагай проверить нагрузку на ПК")
    assert asyncio.run(owner_habits.suggest(env.bot))
    errands.handle.assert_not_awaited()
    markup = env.bot.send_message.await_args.kwargs["reply_markup"]
    env.call.data = markup.inline_keyboard[0][int(reason == "later")].callback_data
    if reason == "expired":
        env.now += timedelta(hours=5)
    if reason == "reconnect":
        connect("pc", "pc.health")
    if reason == "private":
        monkeypatch.setattr(errands, "blocked", lambda: True)
    if reason == "owner":
        env.call.from_user = SimpleNamespace(id=OWNER + 1)
    if reason == "pause":
        command(env, "/mine pause")
    asyncio.run(owner_memory.callback(env.call, env.bot))
    asyncio.run(owner_memory.callback(env.call, env.bot))
    if reason == "go":
        errands.handle.assert_awaited_once()
        assert errands.handle.await_args.args == (Request("pc.health", target="pc"),)
    else:
        errands.handle.assert_not_awaited()
    if reason == "later":
        assert not transact(OWNER).choices(env.now + timedelta(days=6))
        assert transact(OWNER).choices(env.now + timedelta(days=7)) == ["health"]
