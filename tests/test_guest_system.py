"""tests/test_guest_system.py — выделенный API-ключ и глубокие настройки общения с другими."""

from __future__ import annotations

import asyncio
from types import SimpleNamespace
from unittest.mock import AsyncMock, MagicMock

import pytest


@pytest.fixture
def guest_env(tmp_path, monkeypatch):
    cfg_file = tmp_path / "guest_config.json"
    users_file = tmp_path / "users.json"
    rel_file = tmp_path / "guest_relations.json"
    guests_dir = tmp_path / "guests"
    monkeypatch.setenv("GUEST_CONFIG_PATH", str(cfg_file))
    monkeypatch.delenv("GUEST_API_KEY", raising=False)
    monkeypatch.delenv("TTS_API_KEY", raising=False)
    monkeypatch.delenv("GUEST_API_FALLBACK", raising=False)

    from modules import guest_config, guest_relations, users
    monkeypatch.setattr(users, "USERS_FILE", str(users_file))
    monkeypatch.setattr(users, "GUEST_HISTORY_DIR", str(guests_dir))
    monkeypatch.setattr(guest_relations, "RELATIONS_FILE", str(rel_file))

    from adapters import guest_commands
    guest_commands._clear_pending()

    return SimpleNamespace(
        cfg_file=cfg_file,
        users_file=users_file,
        rel_file=rel_file,
        guests_dir=guests_dir,
        gc=guest_config,
        gr=guest_relations,
        users=users,
        gcmd=guest_commands,
    )


# ── API-ключ и строгая изоляция ──────────────────────────────────────

def test_guest_key_uses_tts_key_and_override(guest_env, monkeypatch):
    import config

    monkeypatch.setattr(config, "get_active_key", lambda: "main-paid-key")

    # Без выделенных ключей — основной пул
    assert config.get_guest_key() == ("main-paid-key", "pool")

    # Задан ключ голоса — автоматически берётся он
    monkeypatch.setenv("TTS_API_KEY", "voice-free-key-xyz")
    assert config.get_guest_key() == ("voice-free-key-xyz", "TTS_API_KEY")
    ks = guest_env.gc.get_key_status()
    assert ks["source"] == "TTS_API_KEY"
    assert ks["dedicated_configured"] is True
    assert "voice-free-key-xyz" not in ks["label"]

    # Явный GUEST_API_KEY приоритетнее ключа голоса
    monkeypatch.setenv("GUEST_API_KEY", "dedicated-guest-key-abc")
    assert config.get_guest_key() == ("dedicated-guest-key-abc", "GUEST_API_KEY")

    # Ручной режим pool возвращает основной пул
    assert config.get_guest_key(api_key_mode="pool") == ("main-paid-key", "pool")


def test_generate_pin_key_never_leaks_to_main_pool(guest_env, monkeypatch):
    import config
    from sakura_core import llm

    monkeypatch.setattr(config, "GEMINI_KEYS", ["main-1", "main-2"])
    monkeypatch.setattr(config, "get_active_key", lambda: "main-1")
    monkeypatch.setenv("TTS_API_KEY", "voice-key")

    used_keys: list[str] = []
    rl_keys: list[str] = []
    monkeypatch.setattr(config, "mark_key_used", lambda k: used_keys.append(k))
    monkeypatch.setattr(config, "mark_key_rate_limited", lambda k: rl_keys.append(k))

    seen_keys: list[tuple[str, str]] = []

    class _FakeAioModels:
        async def generate_content(self, model, contents, config):
            seen_keys.append((self._key, model))
            if model == "model-a":
                raise RuntimeError("429 RESOURCE_EXHAUSTED quota")
            return SimpleNamespace(text="Ответ с voice-key", usage_metadata=None, candidates=[])

    def _fake_get_client(key):
        m = _FakeAioModels()
        m._key = key
        return SimpleNamespace(aio=SimpleNamespace(models=m))

    monkeypatch.setattr(llm, "get_client", _fake_get_client)
    monkeypatch.setattr(llm, "_model_cooldown", {})

    out = asyncio.run(llm.generate(
        "привет",
        chain=("model-a", "model-b"),
        api_key="voice-key",
        pin_key=True,
        audience="guest",
    ))
    assert out == "Ответ с voice-key"
    assert seen_keys == [("voice-key", "model-a"), ("voice-key", "model-b")]
    assert used_keys == []
    assert rl_keys == []
    assert llm._key_number("voice-key") == "guest"


def test_ask_gemini_as_guest_isolation_and_optional_fallback(guest_env, monkeypatch):
    import config
    from sakura_core import llm

    monkeypatch.setenv("TTS_API_KEY", "voice-key-123")
    monkeypatch.setattr(config, "get_active_key", lambda: "main-key-999")
    calls: list[dict] = []

    async def fake_generate(contents, **kw):
        calls.append(kw)
        if kw.get("pin_key"):
            return ""
        return "Резервный ответ"

    monkeypatch.setattr(llm, "generate", fake_generate)

    # По умолчанию строгая изоляция: на основной ключ НЕ откатывается
    meta: dict = {}
    reply = asyncio.run(llm.ask_gemini_as_guest(
        777, "привет", "Тест", "guest", save_history=False, _meta_out=meta,
    ))
    assert len(calls) == 1
    assert calls[0]["api_key"] == "voice-key-123"
    assert calls[0]["pin_key"] is True
    assert calls[0]["audience"] == "guest"
    assert meta["key_source"] == "TTS_API_KEY"
    assert "Не смогла" in reply
    assert guest_env.users.get_guest_history(777) == []

    # Включаем откат на основной ключ
    calls.clear()
    guest_env.gc.update(fallback_to_main_key=True)
    meta2: dict = {}
    reply2 = asyncio.run(llm.ask_gemini_as_guest(
        777, "привет", "Тест", "guest", save_history=False, _meta_out=meta2,
    ))
    assert len(calls) == 2
    assert calls[0]["api_key"] == "voice-key-123" and calls[0]["pin_key"] is True
    assert calls[1]["api_key"] == "main-key-999"
    assert meta2["key_source"] == "pool_fallback"
    assert reply2 == "Резервный ответ"


# ── Характер и иерархия настроек ─────────────────────────────────────

def test_guest_system_preserves_character_and_hierarchy(guest_env):
    from sakura_core.prompt import _build_guest_system

    guest_env.gc.update(
        character_mode="sarcastic",
        default_formality="vy",
        humor="light",
        reply_length="short",
        custom_rules="Не обсуждай работу Мастера.",
    )
    guest_env.gc.add_forbidden_topic("пароли")
    guest_env.gc.update_role_preset("vip", formality="ty", humor="witty", instructions="Можно шутить про игры.")

    guest_env.users.add_vip(101, "Саша", note="одногруппник", personality="Любит Dota 2")
    guest_env.users.set_user_field(101, "length", "full")
    guest_env.gr.set_relation(101, 2, note="хороший парень")

    prompt_guest = _build_guest_system("guest", "Незнакомец", 555)
    assert "Сакура" in prompt_guest
    assert "не обращайся к собеседнику как к мастеру" in prompt_guest.lower()
    assert "на «вы»" in prompt_guest
    assert "Не обсуждай работу Мастера." in prompt_guest
    assert "пароли" in prompt_guest

    prompt_vip = _build_guest_system("vip", "Саша", 101)
    assert "САША" in prompt_vip
    assert "одногруппник" in prompt_vip
    assert "Любит Dota 2" in prompt_vip
    assert "на «ты»" in prompt_vip
    assert "остроум" in prompt_vip.lower()
    assert "развёрнуто" in prompt_vip
    assert "Можно шутить про игры." in prompt_vip
    assert "дружески" in prompt_vip.lower()


def test_blocked_user_silently_ignored_in_tg(guest_env):
    from adapters.group_chat import handle_guest_private

    guest_env.users.block_user(999)
    ask_guest = AsyncMock()
    send_conv = AsyncMock()
    send_master = AsyncMock()
    msg = SimpleNamespace(
        from_user=SimpleNamespace(id=999, full_name="Спамер"),
        chat=SimpleNamespace(id=999),
        text="привет",
    )

    handled = asyncio.run(handle_guest_private(
        msg,
        bot=SimpleNamespace(send_chat_action=AsyncMock()),
        ask_gemini_as_guest=ask_guest,
        ask_gemini=AsyncMock(),
        send_to_master=send_master,
        send_as_conversation=send_conv,
        get_role=guest_env.users.get_role,
        format_master_notification=guest_env.users.format_master_notification,
        get_user_data=guest_env.users.get_user_data,
    ))
    assert handled is True
    ask_guest.assert_not_awaited()
    send_conv.assert_not_awaited()
    send_master.assert_not_awaited()


def test_should_respond_and_notify_matrix(guest_env):
    gc = guest_env.gc
    assert gc.should_respond("guest", is_group=False) is True
    assert gc.should_respond("blocked", is_group=False) is False

    gc.update(private_enabled=False)
    assert gc.should_respond("guest", is_group=False) is False
    assert gc.should_respond("vip", is_group=False) is True

    gc.update(group_enabled=False)
    assert gc.should_respond("vip", is_group=True) is False

    gc.update(enabled=False)
    assert gc.should_respond("vip", is_group=False) is False

    gc.update(notify_master="private_only")
    assert gc.should_notify("guest", is_group=True) == "off"
    assert gc.should_notify("guest", is_group=False) == "full"

    gc.update(notify_master="short")
    assert gc.should_notify("guest", is_group=True) == "short"


def test_discord_non_master_uses_guest_llm(guest_env, monkeypatch):
    from modules import discord_bot
    from sakura_core import llm

    guest_call = AsyncMock(return_value="Привет из гостевого режима")
    master_call = AsyncMock(return_value="Привет, Мастер")
    monkeypatch.setattr(llm, "ask_gemini_as_guest", guest_call)
    monkeypatch.setattr(llm, "ask_gemini", master_call)
    monkeypatch.setattr(discord_bot, "_MASTER_ID", 1)

    author_other = SimpleNamespace(id=222, display_name="Друг")
    res = asyncio.run(discord_bot._get_reply("привет", author_other, is_voice=False))
    assert res == "Привет из гостевого режима"
    guest_call.assert_awaited_once()
    master_call.assert_not_awaited()


# ── Интерактивная панель Telegram ────────────────────────────────────

def test_guest_commands_cards_and_callbacks(guest_env):
    gc = guest_env.gc
    gcmd = guest_env.gcmd

    # Все callback_data <= 64 байт
    for screen in ("main", "api", "roles", "role:guest", "role:vip", "ppl:0", "rules", "test"):
        text, rows = gcmd.render_screen(screen)
        assert text
        for row in rows:
            for _lbl, cb in row:
                assert len(cb.encode("utf-8")) <= 64

    # Переключатели главного экрана и API
    gcmd.handle_callback("gcfg:t:char")
    assert gc.load()["character_mode"] == "soft"
    gcmd.handle_callback("gcfg:t:emoji")
    assert gc.load()["emoji_allowed"] is True
    gcmd.handle_callback("gcfg:at:fb")
    assert gc.allow_main_key_fallback() is True
    gcmd.handle_callback("gcfg:at:mode")
    assert gc.load()["api_key_mode"] == "pool"

    # Добавление и редактирование человека
    r = gcmd.handle_callback("gcfg:padd")
    assert "ID" in r.text
    reply, test_req = gcmd.handle_pending_input("424242 Илья | коллега")
    assert test_req is None
    assert reply.screen == "person:424242"
    assert guest_env.users.get_user_data(424242)["name"] == "Илья"
    assert guest_env.users.get_user_data(424242)["note"] == "коллега"

    gcmd.handle_callback("gcfg:pr:424242:vip")
    assert guest_env.users.get_role(424242) == "vip"
    gcmd.handle_callback("gcfg:pw:424242:2")
    assert guest_env.gr.get_relation(424242)["level"] == 2
    gcmd.handle_callback("gcfg:pt:424242:form")
    assert guest_env.users.get_user_data(424242)["formality"] == "vy"

    # Карточка человека рендерится с валидными кнопками
    p_text, p_rows = gcmd.render_screen("person:424242")
    assert "Илья" in p_text and "VIP" in p_text
    for row in p_rows:
        for _lbl, cb in row:
            assert len(cb.encode("utf-8")) <= 64

    # Правила и запретные темы
    gcmd.handle_callback("gcfg:rset")
    gcmd.handle_pending_input("Без спойлеров")
    assert gc.load()["custom_rules"] == "Без спойлеров"
    gcmd.handle_callback("gcfg:tadd")
    gcmd.handle_pending_input("политика")
    assert gc.load()["forbidden_topics"] == ["политика"]
    gcmd.handle_callback("gcfg:tdel:0")
    assert gc.load()["forbidden_topics"] == []

    # Тестовый ввод и отмена
    gcmd.handle_callback("gcfg:tr:vip")
    r_cancel, t_cancel = gcmd.handle_pending_input("отмена")
    assert t_cancel is None and "Отменила" in r_cancel.text

    gcmd.handle_callback("gcfg:tr:vip")
    r_test, t_req = gcmd.handle_pending_input("Привет, как дела?")
    assert r_test is None and t_req == {"role": "vip", "text": "Привет, как дела?"}


def test_commands_parse_id_name_note():
    from adapters.commands import _parse_id_name_note
    assert _parse_id_name_note("12345") == (12345, "12345", "")
    assert _parse_id_name_note("12345 Саша") == (12345, "Саша", "")
    assert _parse_id_name_note("12345 Саша | друг") == (12345, "Саша", "друг")
    assert _parse_id_name_note("abc") == (None, "", "")
