"""tests/test_message_requests.py — пересобранная система просьб об отправке сообщений."""

from __future__ import annotations

import asyncio
from types import SimpleNamespace
from unittest.mock import AsyncMock

import pytest


@pytest.fixture
def msg_env(tmp_path, monkeypatch):
    users_file = tmp_path / "users.json"
    rel_file = tmp_path / "guest_relations.json"
    guests_dir = tmp_path / "guests"
    cfg_file = tmp_path / "guest_config.json"

    from modules import guest_config, guest_relations, users
    from sakura_core import message_requests as mr

    monkeypatch.setenv("GUEST_CONFIG_PATH", str(cfg_file))
    monkeypatch.setattr(users, "USERS_FILE", str(users_file))
    monkeypatch.setattr(users, "GUEST_HISTORY_DIR", str(guests_dir))
    monkeypatch.setattr(guest_relations, "RELATIONS_FILE", str(rel_file))
    mr.clear_pending()

    # Тестовые контакты разных ролей
    users.add_vip(1001, "Жендоус", note="друг")
    users.add_trusted(1002, "Дима", note="одногруппник")
    users.add_vip(1003, "Саша Иванов", note="")
    users.add_guest_message(1004, "user", "привет", name="Олег")
    users.block_user(1005)
    users.set_user_field(1005, "name", "Спамер")

    yield SimpleNamespace(mr=mr, users=users, gc=guest_config)
    mr.clear_pending()


# ── Разбор русских формулировок ──────────────────────────────────────

@pytest.mark.parametrize("phrase,expected_name,expected_text,expected_mode", [
    ("Напиши Жендоусу привет", "Жендоус", "привет", "sakura"),
    ("Напиши Жендоусу: привет, как дела?", "Жендоус", "привет, как дела?", "sakura"),
    ("Сакура, можешь написать в тг Жендоусу, что я скоро буду", "Жендоус", "я скоро буду", "sakura"),
    ("Передай привет Жендоусу", "Жендоус", "привет", "sakura"),
    ("Передай Жендоусу «я уже вышел»", "Жендоус", "я уже вышел", "sakura"),
    ("Жендоусу напиши привет", "Жендоус", "привет", "sakura"),
    ("Отправь Жендоусу дословно: тест 123", "Жендоус", "Тест 123", "literal"),
    ("Напиши от себя Жендоусу, что я занят", "Жендоус", "я занят", "sakura"),
    ("Напиши Диме в телеграм что опоздаю на пару", "Дима", "опоздаю на пару", "sakura"),
    ("Напиши Саше Иванову привет", "Саша Иванов", "привет", "sakura"),
    ("Напиши Олегу добрый вечер", "Олег", "добрый вечер", "sakura"),
])
def test_parse_send_request_variants(msg_env, phrase, expected_name, expected_text, expected_mode):
    parsed = msg_env.mr.parse_send_request(phrase)
    assert parsed is not None, f"не распозналась фраза: {phrase!r}"
    assert len(parsed["candidates"]) == 1
    assert parsed["candidates"][0]["name"] == expected_name
    assert parsed["text"] == expected_text
    assert parsed["mode"] == expected_mode


@pytest.mark.parametrize("phrase", [
    "напиши код на python",
    "напиши модуль парсера",
    "скинь в телегу рецепт борща",
    "ты написала Жендоусу?",
    "привет, как дела?",
    "напиши Спамеру привет",
])
def test_parse_send_request_ignores_non_contact_or_blocked(msg_env, phrase):
    assert msg_env.mr.parse_send_request(phrase) is None


# ── Полный цикл черновика и подтверждений ────────────────────────────

def test_awaiting_text_inline_edit_and_exact_confirm(msg_env):
    mr = msg_env.mr
    msg_env.gc.update(default_send_mode="literal", send_confirm=True)

    # Без текста → ждём следующее сообщение
    r1 = mr.try_handle_message_request("Напиши Жендоусу", surface="telegram")
    assert r1 is not None and r1.send_draft_id
    d = mr.get_pending(r1.send_draft_id)
    assert d.state == "awaiting_text"

    # Следующее сообщение становится точным черновиком
    r2 = mr.try_handle_message_request("задерживаюсь на 10 минут", surface="telegram")
    assert r2.send_draft_id == d.id
    assert d.state == "confirm"
    assert d.draft_text == "Задерживаюсь на 10 минут"

    # Правка текста на лету
    r3 = mr.try_handle_message_request("измени: буду через 15 минут", surface="telegram")
    assert r3.send_draft_id == d.id
    assert d.draft_text == "Буду через 15 минут"

    # Подтверждение отправляет ТОЧНО то, что показано в предпросмотре (никакого prompt!)
    r4 = mr.try_handle_message_request("отправляй", surface="telegram")
    assert r4.prompt is None
    assert r4.send_tg == (1001, "Буду через 15 минут", "Жендоус")
    assert mr.get_pending() is None


def test_ambiguous_recipient_choice(msg_env):
    msg_env.gc.update(default_send_mode="literal", send_confirm=True)
    msg_env.users.add_vip(2001, "Алексей", note="")
    msg_env.users.add_vip(2002, "Алексей Петров", note="")
    mr = msg_env.mr

    # Оба с точным словом Алексей — берём первого с совпадением полного имени или уточняем
    msg_env.users.add_vip(2003, "Илья", note="")
    msg_env.users.add_vip(2004, "Илья", note="")
    r1 = mr.try_handle_message_request("Напиши Илье привет", surface="telegram")
    d = mr.get_pending(r1.send_draft_id)
    assert d.state == "choose_recipient"
    assert len(d.candidates) == 2

    text, rows = mr.render_draft_card(d)
    assert "Кому именно" in text
    assert all(len(cb.encode("utf-8")) <= 64 for row in rows for _lbl, cb in row)

    r2 = mr.try_handle_message_request("2", surface="telegram")
    assert r2.send_draft_id == d.id
    assert d.state == "confirm"
    assert d.recipient_id == 2004
    assert d.draft_text == "Привет"


def test_tg_callback_buttons_send_and_record_history(msg_env):
    mr = msg_env.mr
    msg_env.gc.update(default_send_mode="literal", send_confirm=True)
    r1 = mr.try_handle_message_request("Напиши Жендоусу привет", surface="telegram")
    draft = mr.get_pending(r1.send_draft_id)
    text, rows = mr.render_draft_card(draft)
    assert "«Привет»" in text and "Жендоусу" not in text.split("«")[1]
    assert all(len(cb.encode("utf-8")) <= 64 for row in rows for _lbl, cb in row)

    # Устаревший id кнопки ничего не отправляет
    bot = SimpleNamespace(send_message=AsyncMock())
    stale_cb = SimpleNamespace(
        data="msend:ok:deadbf",
        answer=AsyncMock(),
        message=SimpleNamespace(edit_text=AsyncMock(), edit_reply_markup=AsyncMock(), answer=AsyncMock()),
    )
    asyncio.run(mr.tg_callback_impl(stale_cb, bot))
    bot.send_message.assert_not_awaited()
    assert mr.get_pending(draft.id) is not None

    # Настоящее подтверждение отправляет и пишет в историю собеседника
    ok_cb = SimpleNamespace(
        data=f"msend:ok:{draft.id}",
        answer=AsyncMock(),
        message=SimpleNamespace(edit_text=AsyncMock(), edit_reply_markup=AsyncMock(), answer=AsyncMock()),
    )
    asyncio.run(mr.tg_callback_impl(ok_cb, bot))
    bot.send_message.assert_awaited_once_with(1001, "Привет")
    hist = msg_env.users.get_guest_history(1001)
    assert hist and hist[-1]["role"] == "model" and hist[-1]["text"] == "Привет"


def test_rewrite_draft_uses_guest_api_key(msg_env, monkeypatch):
    import config
    from sakura_core import llm

    msg_env.gc.update(send_confirm=True)
    monkeypatch.setenv("TTS_API_KEY", "voice-free-key")
    monkeypatch.setattr(config, "get_active_key", lambda: "main-paid-key")
    seen: dict = {}

    async def fake_generate(prompt, **kw):
        seen.update(kw)
        return "Привет, Мастер просил передать, что он сейчас занят."

    monkeypatch.setattr(llm, "generate", fake_generate)

    mr = msg_env.mr
    r = mr.try_handle_message_request("Напиши от себя Жендоусу, что я занят", surface="telegram")
    assert r.actions == (("msg_rewrite_draft", mr.get_pending().id),)
    out = asyncio.run(mr.rewrite_draft_as_sakura(mr.get_pending()))
    assert "занят" in out
    assert seen["api_key"] == "voice-free-key"
    assert seen["pin_key"] is True
    assert seen["audience"] == "guest"


def test_resolve_conv_reply_delivers_voice_and_saves_history(msg_env):
    from sakura_core.bridge import resolve_conv_reply

    msg_env.gc.update(default_send_mode="literal", send_confirm=True)
    mr = msg_env.mr
    mr.try_handle_message_request("Напиши Жендоусу привет", surface="voice")
    confirm_reply = mr.try_handle_message_request("да", surface="voice")

    sent = []
    delivered = []

    async def _send_vip(uid, txt):
        sent.append((uid, txt))

    async def _deliver(txt):
        delivered.append(txt)

    asyncio.run(resolve_conv_reply(
        confirm_reply,
        text="да",
        deliver=_deliver,
        ask_gemini_fn=AsyncMock(),
        get_active_ws_fn=lambda: (None, None),
        clean_slate_fn=AsyncMock(),
        send_vip_fn=_send_vip,
    ))
    assert sent == [(1001, "Привет")]
    assert delivered and "Привет" in delivered[0]
    hist = msg_env.users.get_guest_history(1001)
    assert hist and hist[-1]["text"] == "Привет"


def test_default_send_mode_sakura_and_variation(msg_env, monkeypatch):
    from adapters import guest_commands
    from sakura_core import llm

    assert msg_env.gc.load()["default_send_mode"] == "sakura"
    assert msg_env.gc.load()["send_confirm"] is False
    msg_env.gc.update(send_confirm=True)
    monkeypatch.setenv("TTS_API_KEY", "voice-free-key")
    prompts: list[str] = []

    async def fake_generate(prompt, **kw):
        prompts.append(prompt)
        return "Привет, Мастер просил передать, что скоро подойдёт." if len(prompts) == 1 else "Забегу сказать: Мастер уже почти на месте!"

    monkeypatch.setattr(llm, "generate", fake_generate)

    mr = msg_env.mr
    r = mr.try_handle_message_request("Напиши Жендоусу, что скоро буду", surface="telegram")
    d = mr.get_pending()
    assert r.actions == (("msg_rewrite_draft", d.id),)

    d.draft_text = asyncio.run(mr.rewrite_draft_as_sakura(d))
    text, rows = mr.render_draft_card(d)
    assert "в стиле Сакуры" in text
    assert any(cb == f"msend:rw2:{d.id}" for row in rows for _lbl, cb in row)
    assert any(cb == f"msend:lit:{d.id}" for row in rows for _lbl, cb in row)

    # «Другой» передаёт предыдущий вариант, чтобы не повторяться
    cb_rw2 = SimpleNamespace(
        data=f"msend:rw2:{d.id}",
        answer=AsyncMock(),
        message=SimpleNamespace(edit_text=AsyncMock(), answer=AsyncMock()),
    )
    asyncio.run(mr.tg_callback_impl(cb_rw2, SimpleNamespace(send_message=AsyncMock())))
    assert "Предыдущий вариант был:" in prompts[1]
    assert d.draft_text == "Забегу сказать: Мастер уже почти на месте!"

    # Переключатель в /гости работает
    guest_commands.handle_callback("gcfg:t:sendmode")
    assert msg_env.gc.load()["default_send_mode"] == "literal"
    guest_commands.handle_callback("gcfg:t:sendmode")
    assert msg_env.gc.load()["default_send_mode"] == "sakura"


def test_auto_send_without_confirmation_and_force_confirm(msg_env, monkeypatch):
    from adapters import guest_commands
    from sakura_core import llm
    from sakura_core.bridge import resolve_conv_reply

    monkeypatch.setenv("TTS_API_KEY", "voice-free-key")

    async def fake_generate(prompt, **kw):
        return "Привет, Мастер передал тебе привет!"

    monkeypatch.setattr(llm, "generate", fake_generate)

    mr = msg_env.mr
    r = mr.try_handle_message_request("Напиши Жендоусу привет", surface="telegram")
    d = mr.get_pending()
    assert r.actions == (("msg_auto_send", d.id),)

    sent = []
    delivered = []
    asyncio.run(resolve_conv_reply(
        r,
        text="Напиши Жендоусу привет",
        deliver=lambda t: _async_append(delivered, t),
        ask_gemini_fn=AsyncMock(),
        get_active_ws_fn=lambda: (None, None),
        clean_slate_fn=AsyncMock(),
        send_vip_fn=lambda uid, txt: _async_append(sent, (uid, txt)),
    ))
    assert sent == [(1001, "Привет, Мастер передал тебе привет!")]
    assert delivered and "Отправила Жендоус" in delivered[0]
    assert mr.get_pending() is None
    assert msg_env.users.get_guest_history(1001)[-1]["text"] == "Привет, Мастер передал тебе привет!"

    # На агенте (голос) отчёт короткий — без зачитывания всего текста сообщения
    delivered_short = []
    r_short = mr.try_handle_message_request("Напиши Жендоусу длинный текст для проверки", surface="voice")
    asyncio.run(resolve_conv_reply(
        r_short,
        text="Напиши Жендоусу длинный текст для проверки",
        deliver=lambda t: _async_append(delivered_short, t),
        ask_gemini_fn=AsyncMock(),
        get_active_ws_fn=lambda: (None, None),
        clean_slate_fn=AsyncMock(),
        send_vip_fn=lambda uid, txt: _async_append(sent, (uid, txt)),
        short_send_ack=True,
    ))
    assert delivered_short == ["Отправила."]

    # Явное «с черновиком» / «покажи сначала» включает подтверждение на один раз
    r_chk = mr.try_handle_message_request("Напиши Жендоусу с черновиком, что опоздаю", surface="telegram")
    assert r_chk.actions == (("msg_rewrite_draft", mr.get_pending().id),)

    # Переключатель в /гости работает
    guest_commands.handle_callback("gcfg:t:sendconfirm")
    assert msg_env.gc.load()["send_confirm"] is True
    guest_commands.handle_callback("gcfg:t:sendconfirm")
    assert msg_env.gc.load()["send_confirm"] is False


async def _async_append(lst, val):
    lst.append(val)


def test_share_request_skips_known_contact(msg_env):
    from sakura_core.send import is_share_request

    # Просьба скинуть самому Мастеру — по-прежнему share_request
    assert is_share_request("Скинь в телегу, где найти хлопок.") is True
    assert is_share_request("Отправь в тг рецепт борща") is True

    # Просьба с известным контактом — НЕ share_request, а сообщение этому контакту
    assert is_share_request("Отправь Жендоусу в тг привет") is False
    assert is_share_request("Скинь Диме в телеграм, что опоздаю") is False
    assert is_share_request("Кинь Жене в телегу") is True  # Жени нет среди контактов
    assert is_share_request("Кинь Олегу в телегу добрый вечер") is False


def test_wants_llm_orchestration_allows_long_contact_message(msg_env):
    from sakura_core.work_requests import wants_llm_orchestration

    long_msg = (
        "Напиши Жендоусу в тг привет и что я сейчсас проверяю "
        "как он Сакура отправляет сообщения и колибрую часы для жестов"
    )
    assert msg_env.mr.parse_send_request(long_msg) is not None
    assert wants_llm_orchestration(long_msg) is False


@pytest.mark.parametrize("phrase,expected_name,expected_verb,expected_text", [
    ("спроси у Жендоуса, когда он будет", "Жендоус", "спроси", "когда он будет"),
    ("черкани Жендоусу, что я опоздаю", "Жендоус", "черкани", "я опоздаю"),
    ("чиркни Диме пару слов, что скоро буду", "Дима", "чиркни", "скоро буду"),
    ("маякни Диме, что вышел", "Дима", "маякни", "вышел"),
    ("уточни у Олега во сколько встреча", "Олег", "уточни", "во сколько встреча"),
    ("предупреди Жендоуса что задерживаюсь", "Жендоус", "предупреди", "задерживаюсь"),
    ("поздоровайся с Жендоусом", "Жендоус", "поздоровайся", "поздоровайся тепло от имени Мастера"),
    ("поблагодари Диму", "Дима", "поблагодари", "поблагодари от имени Мастера"),
])
def test_broad_natural_phrasings(msg_env, phrase, expected_name, expected_verb, expected_text):
    parsed = msg_env.mr.parse_send_request(phrase)
    assert parsed is not None, f"не распозналась фраза: {phrase!r}"
    assert parsed["candidates"][0]["name"] == expected_name
    assert parsed["action_verb"] == expected_verb
    assert parsed["text"] == expected_text


@pytest.mark.parametrize("phrase", [
    "узнай погоду на завтра",
    "поздоровайся",
    "ты спросила Жендоуса?",
    "спроси у себя",
])
def test_broad_verbs_ignore_non_contact_phrases(msg_env, phrase):
    assert msg_env.mr.parse_send_request(phrase) is None


def test_rewrite_prompt_fixes_master_pov_and_name(msg_env, monkeypatch):
    from sakura_core import llm

    monkeypatch.setenv("TTS_API_KEY", "voice-free-key")
    seen_prompt = {}

    async def fake_generate(prompt, **kw):
        seen_prompt["text"] = prompt
        return "Привет! Мастер сейчас проверяет, как я отправляю сообщения, и калибрует часы."

    monkeypatch.setattr(llm, "generate", fake_generate)
    mr = msg_env.mr
    mr.try_handle_message_request("спроси у Жендоуса, когда он будет", surface="telegram")
    draft = mr.get_pending()
    asyncio.run(mr.rewrite_draft_as_sakura(draft))
    assert "третье лицо о Мастере" in seen_prompt["text"]
    assert "НЕ называй себя словом «Сакура»" in seen_prompt["text"]
    assert "(спроси)" in seen_prompt["text"]


def test_send_contact_message_tool_end_to_end(msg_env, monkeypatch):
    from sakura_core import llm

    monkeypatch.setenv("TTS_API_KEY", "voice-free-key")

    async def fake_generate(prompt, **kw):
        return "Привет, подскажи, ты скоро будешь?"

    monkeypatch.setattr(llm, "generate", fake_generate)
    sent = []

    async def _send(uid, txt):
        sent.append((uid, txt))

    msg_env.mr.set_tg_sender(_send)
    try:
        # Успешная автоотправка
        out = asyncio.run(msg_env.mr.send_contact_message_tool("Жендоусу", "ты скоро будешь?", intent="спроси"))
        assert "отправлено" in out.lower()
        assert sent == [(1001, "Привет, подскажи, ты скоро будешь?")]
        assert msg_env.users.get_guest_history(1001)[-1]["text"] == "Привет, подскажи, ты скоро будешь?"

        # Неизвестный и заблокированный контакты отклоняются
        assert "не найден" in asyncio.run(msg_env.mr.send_contact_message_tool("Несуществующему", "привет"))
        assert "не найден" in asyncio.run(msg_env.mr.send_contact_message_tool("Спамеру", "привет"))

        # При send_confirm=True создаётся черновик, сообщение НЕ уходит сразу
        sent.clear()
        msg_env.gc.update(send_confirm=True)
        out2 = asyncio.run(msg_env.mr.send_contact_message_tool("Диме", "скоро буду", intent="предупреди"))
        assert "подтверждение" in out2.lower()
        assert sent == []
        assert msg_env.mr.get_pending() is not None
    finally:
        msg_env.mr.set_tg_sender(None)


def test_stt_typo_in_contact_name_and_early_gate(msg_env):
    from sakura_core.early_gate import opens_early

    phrase = "Спроси у жендоса как у него там обстоят дела с астрой."
    parsed = msg_env.mr.parse_send_request(phrase)
    assert parsed is not None
    assert parsed["candidates"][0]["name"] == "Жендоус"
    assert parsed["action_verb"] == "спроси"
    assert parsed["text"] == "как у него там обстоят дела с астрой"
    assert opens_early(phrase) is False

    # Гласные ошибки STT: «жандоса» / «жиндос» ↔ «Жендоус» (единый согласный скелет «жндс»)
    for variant in ("жендоса", "жандоса", "жиндосу", "жендоусу"):
        p = msg_env.mr.parse_send_request(f"Спроси у {variant} как дела")
        assert p is not None and p["candidates"][0]["name"] == "Жендоус", variant

    # Короткие посторонние слова НЕ должны ложно совпадать
    assert msg_env.mr.name_match_score("дом", "Дым") == 0
    assert msg_env.mr.name_match_score("кот", "Код") == 0
    assert msg_env.mr.name_match_score("маша", "Миша") == 0


def test_vip_message_compat_wrapper(msg_env):
    from conversation import vip_message
    assert vip_message._name_matches("Жендоусу", "Жендоус") is True
    assert vip_message._find_vip(["Жендоусу"]) == ("1001", "жендоус")
    assert vip_message.try_handle("Напиши Жендоусу привет", {"surface": "tg"}) is not None
    vip_message._clear_pending_vip()
    assert vip_message._get_pending_vip() is None
