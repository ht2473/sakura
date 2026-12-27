"""Telegram-адаптер: bot, dp, send utilities, all TG handlers.

Stage 7D-2: bot, dp, cmd_*, handle_* перенесены из main.py.
"""

from __future__ import annotations

import asyncio
import inspect
import json
import logging
import os
import re
import subprocess
import tempfile
import time

import psutil
from aiogram import Bot, Dispatcher, F
from aiogram.filters import CommandStart, Command
from aiogram.types import Message, LinkPreviewOptions, InlineKeyboardMarkup, InlineKeyboardButton

from config import (
    TELEGRAM_TOKEN, MASTER_ID, GROUP_CHAT_ID,
    get_active_key, mark_key_used, MAIN_MODEL,
)
from personality import get_system_prompt
from modules.users import (
    get_role, is_master, is_himari,
    add_guest_message, format_master_notification, get_user_data,
    get_guest_summaries, add_vip, add_trusted, remove_user, block_user, list_users,
)
from modules.device_manager import get_device_status, parse_device_from_text, get_online_devices
from modules.device_commands import parse as device_parse
from modules.state import (
    connected_devices, check_confirmation,
)
import modules.state as _state_mod
from modules.tts_server import stream_tts_to_device
from modules.state_arbiter import get_current_emotion
from sakura_core.llm import (
    ask_gemini, ask_gemini_as_guest, _strip_tone,
    get_client, generate as _llm_generate, clean_reply,
)
from sakura_core.prompt import _get_reply_context
from sakura_core.memory_tasks import clean_slate
from modules.app_mapping import resolve_app, find_vip_by_name
from modules.proactive import update_master_status
from modules.rituals import mark_master_interaction
from modules.mood_vector import mark_interaction as mood_mark_interaction, update_master_mood
from modules.relationship import (
    increase_closeness, extract_topics_from_text, track_topic,
)
from modules.speech_style import track_message as track_speech
from modules.emotional_memory import (
    track_topic_reaction, detect_joke_about_sakura, save_joke,
)
from modules.autonomous import is_voice_note_request, save_voice_note
from modules.chains import parse_chain, run_chain
from modules.reactions import should_react, detect_reaction, get_random_gif
from modules.steam_integration import recommend_games, get_library, find_guide
from modules.guest_relations import detect_relation_from_text, set_relation
from memory.memory import add_to_history, clear_history, clear_session_summary
from memory.db import get_memory_context as db_get_memory_context
from modules.tasks import get_tasks_context
from adapters.voice import _get_active_ws
from modules.voice_info import is_info_action
# ws_handlers: lazy to avoid circular (ws_handlers → main → adapters.telegram)
# execute_critical_action and answer_voice_info imported lazily in handle_message

log = logging.getLogger("sakura.telegram")

_START = time.monotonic()

if not TELEGRAM_TOKEN:
    raise RuntimeError("TELEGRAM_TOKEN не задан в .env — Telegram-адаптер запустить нельзя.")
bot = Bot(token=TELEGRAM_TOKEN)
dp = Dispatcher()

from sakura_core.message_requests import set_tg_sender as _set_tg_sender
_set_tg_sender(lambda uid, txt: bot.send_message(uid, txt))

# ── Send utilities ─────────────────────────────────────────────

from sakura_core.send import (
    strip_payload_words, has_tg_trigger, voice_to_tg,
    send_to_master as _shared_send_to_master,
    send_telegram_text as _shared_send_telegram_text,
    send_safe as _shared_send_safe,
    send_as_conversation as _shared_send_as_conversation,
)


async def send_to_master(text: str, **kwargs):
    return await _shared_send_to_master(bot, MASTER_ID, text, **kwargs)


async def send_telegram_text(chat_id: int, text: str, **kwargs):
    return await _shared_send_telegram_text(bot, MASTER_ID, chat_id, text, **kwargs)


async def send_safe(chat_id: int, text: str, reply_markup=None):
    return await _shared_send_safe(bot, MASTER_ID, chat_id, text, reply_markup=reply_markup)


async def send_as_conversation(chat_id: int, text: str, reply_markup=None):
    return await _shared_send_as_conversation(bot, MASTER_ID, chat_id, text, reply_markup=reply_markup)


def _intimate_keyboard() -> InlineKeyboardMarkup:
    return InlineKeyboardMarkup(inline_keyboard=[[
        InlineKeyboardButton(text="🔥 Дальше", callback_data="intimate:continue"),
        InlineKeyboardButton(text="🔒 Спрятать", callback_data="intimate:hide"),
    ]])


async def _delete_tg_messages(chat_id: int, msg_ids: list[int]) -> int:
    deleted = 0
    for mid in msg_ids:
        if not mid:
            continue
        try:
            await bot.delete_message(chat_id=chat_id, message_id=mid)
            deleted += 1
        except Exception as err:
            log.debug("[18+] delete_message(%s): %s", mid, type(err).__name__)
    return deleted


async def _clear_prev_im_markup(chat_id: int, *, extra_msg_id: int | None = None) -> None:
    from modules.intimacy_mode import pop_last_markup_msg
    prev_id = pop_last_markup_msg(chat_id)
    targets = []
    if prev_id:
        targets.append(prev_id)
    if extra_msg_id and extra_msg_id not in targets:
        targets.append(extra_msg_id)
    for mid in targets:
        try:
            await bot.edit_message_reply_markup(
                chat_id=chat_id, message_id=mid, reply_markup=None,
            )
        except Exception as err:
            log.debug("[18+] edit_message_reply_markup(%s): %s", mid, type(err).__name__)


async def _cleanup_expired_im_vault() -> None:
    from modules.intimacy_mode import consume_expired_tg_messages
    expired = consume_expired_tg_messages()
    for cid, mids in expired.items():
        await _delete_tg_messages(cid, mids)


async def _send_im_reply(chat_id: int, text: str) -> list:
    from modules.intimacy_mode import track_tg_message, set_last_markup_msg
    await _clear_prev_im_markup(chat_id)
    sent_msgs = await send_as_conversation(chat_id, text, reply_markup=_intimate_keyboard()) or []
    last_mid = None
    for m in sent_msgs:
        mid = getattr(m, "message_id", None)
        if mid is not None:
            track_tg_message(chat_id, mid)
            last_mid = mid
    if last_mid is not None:
        set_last_markup_msg(chat_id, last_mid)
    return sent_msgs


async def cmd_vault_impl(message: Message) -> None:
    """/vault и /private — стелс-переключатель 18+ режима в личном чате."""
    from modules.intimacy_mode import is_active, mark, deactivate, pop_tg_messages
    await _cleanup_expired_im_vault()
    chat_id = message.chat.id
    cmd_mid = getattr(message, "message_id", None)
    was_active = is_active("tg_private")
    if cmd_mid:
        try:
            await message.delete()
        except Exception:
            pass
    if was_active:
        deactivate("tg_private")
        mids = pop_tg_messages(chat_id)
        await _delete_tg_messages(chat_id, mids)
        await bot.send_message(chat_id, "🔒 Обычный режим.")
    else:
        mark("режим 18+", "tg_private")
        await _send_im_reply(chat_id, "Я здесь, Мастер. Только мы вдвоём.")


def _master_only(impl, **extra_kw):
    async def _h(message: Message):
        if not is_master(message.from_user.id):
            return
        await impl(message, **extra_kw)
    return _h


# ── Command handlers ───────────────────────────────────────────

def _register_commands():
    """Register all TG command handlers as thin wrappers."""
    from adapters.commands import (
        cmd_help_impl, cmd_health_impl, cmd_restart_impl, cmd_start_impl,
        cmd_status_impl, cmd_budget_impl, cmd_diagnostics_impl, cmd_initiative_impl,
        cmd_memory_impl, cmd_tasks_impl, cmd_clear_impl,
        cmd_clean_slate_impl, cmd_guests_impl, cmd_vip_impl, cmd_trusted_impl,
        cmd_users_impl, cmd_unvip_impl, cmd_block_impl,
        cmd_pair_impl, cmd_devices_impl, cmd_revoke_impl,
        cmd_export_chat_impl, cmd_clear_chat_impl,
        cmd_forget_tasks_impl, cb_forget_tasks_impl,
    )
    dp.message(Command("помощь"))(_master_only(cmd_help_impl))
    dp.message(Command("health"))(_master_only(cmd_health_impl))
    dp.message(Command("restart"))(_master_only(cmd_restart_impl))
    dp.message(CommandStart())(_master_only(cmd_start_impl, ask_gemini=ask_gemini))
    dp.message(Command("budget"))(_master_only(cmd_budget_impl))
    dp.message(Command("initiative"))(_master_only(cmd_initiative_impl))
    dp.message(Command("diagnostics"))(_master_only(cmd_diagnostics_impl))
    dp.message(Command("status"))(_master_only(cmd_status_impl))
    dp.message(Command("memory"))(_master_only(cmd_memory_impl))
    dp.message(Command("tasks"))(_master_only(cmd_tasks_impl))
    dp.message(Command("clear"))(_master_only(cmd_clear_impl, ask_gemini=ask_gemini))
    dp.message(Command("чистыйлист"))(_master_only(cmd_clean_slate_impl, clean_slate_fn=clean_slate))
    dp.message(Command("гости", "guests", "общение"))(_master_only(cmd_guests_impl))
    dp.message(Command("vip"))(_master_only(cmd_vip_impl))
    dp.message(Command("trusted"))(_master_only(cmd_trusted_impl))
    dp.message(Command("users"))(_master_only(cmd_users_impl))
    dp.message(Command("unvip"))(_master_only(cmd_unvip_impl))
    dp.message(Command("block"))(_master_only(cmd_block_impl))
    dp.message(Command("pair"))(_master_only(cmd_pair_impl))
    dp.message(Command("devices"))(_master_only(cmd_devices_impl))
    dp.message(Command("revoke"))(_master_only(cmd_revoke_impl))
    dp.message(Command("export_chat"))(_master_only(cmd_export_chat_impl))
    dp.message(Command("clear_chat"))(_master_only(cmd_clear_chat_impl))
    dp.message(Command("забудь_задачи"))(_master_only(cmd_forget_tasks_impl))
    from adapters.persona_commands import cmd_persona_impl
    dp.message(Command("образ", "persona"))(_master_only(cmd_persona_impl, bot=bot))
    from adapters.persona_commands import cmd_intimate_kb_impl, cmd_figure_impl
    dp.message(Command("база", "kb"))(_master_only(cmd_intimate_kb_impl, bot=bot))
    dp.message(Command("фигура", "figure"))(_master_only(cmd_figure_impl, bot=bot))
    from adapters.persona_commands import callback_impl as _pdoc_cb_impl

    async def _pdoc_cb(callback):
        if is_master(callback.from_user.id):
            await _pdoc_cb_impl(callback)
    dp.callback_query(F.data.startswith("pdoc:"))(_pdoc_cb)

    from adapters.guest_commands import callback_impl as _gcfg_cb_impl

    async def _gcfg_cb(callback):
        if is_master(callback.from_user.id):
            await _gcfg_cb_impl(callback)
    dp.callback_query(F.data.startswith("gcfg:"))(_gcfg_cb)

    from sakura_core.message_requests import tg_callback_impl as _msend_cb_impl

    async def _msend_cb(callback):
        if is_master(callback.from_user.id):
            await _msend_cb_impl(callback, bot)
    dp.callback_query(F.data.startswith("msend:"))(_msend_cb)

    async def _errand_cb(callback):
        from sakura_core.errands import callback as handle_errand
        await handle_errand(callback, bot)
    dp.callback_query(F.data.startswith("errand:"))(_errand_cb)

    async def _hint_cb(callback):
        from sakura_core.personal_hints import callback as handle_hint
        await handle_hint(callback, bot)
    dp.callback_query(F.data.startswith("hint:"))(_hint_cb)

    async def _mine_cb(callback):
        from sakura_core import owner_memory
        await owner_memory.callback(callback, bot)
    dp.callback_query(F.data.startswith("mine:"))(_mine_cb)

    async def _autonomy_cb(callback):
        from sakura_core import owner_permissions
        await owner_permissions.callback(callback, bot)
    dp.callback_query(F.data.startswith("autonomy:"))(_autonomy_cb)

    async def _forget_tasks_cb(callback):
        if is_master(callback.from_user.id):
            await cb_forget_tasks_impl(callback)
    dp.callback_query(F.data.in_({"forget_tasks:yes", "forget_tasks:no"}))(_forget_tasks_cb)

    async def _power_cb(callback):
        if not is_master(callback.from_user.id):
            return
        from sakura_core import power_confirm
        _, verdict, pid = (callback.data or "power:no:").split(":", 2)
        reply = await power_confirm.resolve("confirm" if verdict == "yes" else "deny", pid)
        await callback.message.edit_text(reply or "Этот вопрос уже неактуален.")
        await callback.answer()
    dp.callback_query(F.data.startswith("power:"))(_power_cb)

    dp.message(Command("vault", "private"))(_master_only(cmd_vault_impl))

    async def _intimate_cb(callback):
        if not is_master(callback.from_user.id):
            return
        from config import CHAT_HISTORY_LIMIT
        from modules.intimacy_mode import is_active, mark, deactivate, pop_tg_messages
        data = callback.data or ""
        msg = callback.message
        chat_id = msg.chat.id if msg else MASTER_ID
        msg_id = getattr(msg, "message_id", None)
        if data == "intimate:hide":
            await callback.answer("Обычный режим")
            deactivate("tg_private")
            mids = pop_tg_messages(chat_id)
            if msg_id and msg_id not in mids:
                mids.append(msg_id)
            await _delete_tg_messages(chat_id, mids)
            return
        if data == "intimate:continue":
            await callback.answer()
            await _clear_prev_im_markup(chat_id, extra_msg_id=msg_id)
            if is_active("tg_private"):
                mark("продолжай", "tg_private")
            else:
                mark("режим 18+", "tg_private")
            reply = await ask_gemini(
                "продолжай",
                history_limit=CHAT_HISTORY_LIMIT,
                channel="tg_private",
                search=False,
            )
            if reply:
                await _send_im_reply(chat_id, reply)
            return
        await callback.answer()
    dp.callback_query(F.data.startswith("intimate:"))(_intimate_cb)

_register_commands()


# ── Журнал чата: входящие Мастера и исходящие в его чат ───────────
from sakura_core.chat_hooks import tg_incoming_middleware, tg_session_middleware
dp.message.outer_middleware(tg_incoming_middleware)
bot.session.middleware(tg_session_middleware())


# ── Device control ─────────────────────────────────────────────


@dp.message(Command("устройство"))
async def device_control(message: Message):
    if not is_master(message.from_user.id):
        return
    from adapters.commands import device_control_impl
    await device_control_impl(
        message, connected_devices=connected_devices,
        stream_tts_to_device=stream_tts_to_device,
        get_current_emotion=get_current_emotion,
    )


# ── Message handler (main) ─────────────────────────────────────

def _active_device_window(dev_id: str | None) -> str:
    """Последнее свежее active_window подключённого ПК-устройства для Telegram-пути."""
    if not dev_id:
        return ""
    try:
        from datetime import datetime
        from modules.device_manager import load_devices
        import modules.state as st
        if dev_id not in getattr(st, "connected_devices", {}):
            return ""
        dev = (load_devices().get("devices") or {}).get(dev_id) or {}
        if not dev.get("online"):
            return ""
        last_seen = dev.get("last_seen")
        if last_seen:
            age = (datetime.now() - datetime.strptime(last_seen, "%Y-%m-%d %H:%M:%S")).total_seconds()
            if age > 120.0:
                return ""
        return str(dev.get("active_window") or "")
    except Exception:
        return ""


@dp.message(F.text)
async def handle_message(message: Message):
    _TG_ROUTER_SKIP = {"привет", "приветик", "здравствуй", "здаров", "ладно",
                       "ок", "окей", "ага", "угу", "да", "нет", "спасибо",
                       "благодарю", "понял", "понятно", "класс", "круто",
                       "отлично", "давай", "хорошо", "доброе утро", "добрый вечер"}
    from modules.capsules import (is_capsule_request, parse_open_date,
        create_capsule, make_create_prompt)
    from modules.audio_control import handle_audio_command
    from sakura_core.executor import execute_critical_action
    from adapters.group_chat import (handle_group_message, handle_guest_private,
        handle_reply_to_notification, handle_device_command)

    # ── Групповой чат ─────────────────────────────────────────────
    if await handle_group_message(
        message, bot=bot, ask_gemini=ask_gemini,
        ask_gemini_as_guest=ask_gemini_as_guest,
        send_to_master=send_to_master,
        send_as_conversation=send_as_conversation,
        stream_tts_to_device=stream_tts_to_device,
        get_current_emotion=get_current_emotion,
        GROUP_CHAT_ID=GROUP_CHAT_ID, get_role=get_role, is_himari=is_himari,
        add_guest_message=add_guest_message,
        update_master_status=update_master_status,
        mark_master_interaction=mark_master_interaction,
        mood_mark_interaction=mood_mark_interaction,
        update_master_mood=update_master_mood,
        increase_closeness=increase_closeness,
        extract_topics_from_text=extract_topics_from_text,
        track_topic=track_topic, track_speech=track_speech,
        track_topic_reaction=track_topic_reaction,
        detect_joke_about_sakura=detect_joke_about_sakura,
        save_joke=save_joke,
        is_voice_note_request=is_voice_note_request,
        save_voice_note=save_voice_note,
        is_capsule_request=is_capsule_request,
        parse_open_date=parse_open_date,
        create_capsule=create_capsule,
        make_create_prompt=make_create_prompt,
        parse_chain=parse_chain, run_chain=run_chain,
        connected_devices=connected_devices,
        handle_audio_command=handle_audio_command,
    ):
        return

    # ── Личный чат: гость ──────────────────────────────────────────
    _user_role = get_role(message.from_user.id)
    if _user_role != "master":
        try:
            await handle_guest_private(
                message, bot=bot,
                ask_gemini_as_guest=ask_gemini_as_guest,
                ask_gemini=ask_gemini,
                send_to_master=send_to_master,
                send_as_conversation=send_as_conversation,
                get_role=get_role,
                format_master_notification=format_master_notification,
                get_user_data=get_user_data,
            )
        except Exception:
            log.exception("[tg] guest private handler failed")
        return

    # ── Мастер ────────────────────────────────────────────────────
    await _process_master_text(message, message.text, is_voice=False)


async def _process_master_text(message: Message, text: str, *, is_voice: bool = False) -> None:
    """Единый конвейер обработки текста и расшифрованного голоса Мастера в Telegram."""
    from modules.audio_control import handle_audio_command  # noqa: F401
    from sakura_core.executor import execute_critical_action
    from adapters.group_chat import handle_reply_to_notification, handle_device_command

    text = text or ""
    text_lower = text.lower()
    _text_raw = text
    # Ввод значения для /база, /фигура и /гости после нажатия кнопки — до детектора
    # режима и журнала: значение не включает режим и не пишется в лог.
    from adapters.persona_commands import pending_input_impl as _pdoc_input
    if await _pdoc_input(message):
        return
    from adapters.guest_commands import pending_input_impl as _gcfg_input
    if await _gcfg_input(message):
        return
    from sakura_core.message_requests import tg_pending_input_impl as _msend_input
    if await _msend_input(message, bot):
        return
    from sakura_core import errands, owner_memory, owner_permissions, personal_hints
    if await owner_permissions.telegram(message, text, bot):
        return
    if await owner_memory.telegram(message, text, bot):
        return
    if await personal_hints.telegram(message, text, bot):
        return
    if await errands.telegram(message, text, bot):
        return
    from modules.intimacy_mode import (
        mark as _im_mark,
        redact as _im_redact,
        is_active as _im_is_active,
        classify as _im_classify,
        _is_stop as _im_is_stop,
        track_tg_message as _im_track_msg,
        pop_tg_messages as _im_pop_msgs,
    )
    await _cleanup_expired_im_vault()
    _was_im_tg = _im_is_active("tg_private")
    _im_mark(text, "tg_private")
    _now_im_tg = _im_is_active("tg_private")
    if _was_im_tg and not _now_im_tg:
        _stop_mids = _im_pop_msgs(message.chat.id)
        if getattr(message, "message_id", None) is not None and message.message_id not in _stop_mids:
            _stop_mids.append(message.message_id)
        await _delete_tg_messages(message.chat.id, _stop_mids)
        await send_as_conversation(message.chat.id, "Хорошо, вернулись в обычный режим.")
        return
    if _now_im_tg:
        _im_track_msg(message.chat.id, getattr(message, "message_id", None))
    log.info(f"[{'голос' if is_voice else 'вход'}] {_im_redact(text[:300], 'tg_private')}")
    _tg_forwarded = any(getattr(message, attr, None) for attr in (
        "forward_date", "forward_from", "forward_from_chat", "forward_origin"))
    if not _tg_forwarded and not _now_im_tg and not _was_im_tg:
        await asyncio.to_thread(update_master_status, text)

    _explicit_sakura_cmd = bool(re.match(r"^\s*сакура\s*[,:]", text_lower))
    _skip_v3_for_im = (
        (_was_im_tg or _now_im_tg or _im_classify(text) in ("manual", "strong", "weak2") or _im_is_stop(text))
        and not _explicit_sakura_cmd
    )

    from sakura_core.tts_control import is_tts_stop
    if is_tts_stop(text_lower):
        replies = []
        try:
            from modules.state import tts_request_stop_anywhere
            if tts_request_stop_anywhere():
                replies.append("Хорошо, остановилась.")
        except Exception:
            pass
        try:
            from sakura_core.browser_step import stop_if_active as _stop_browser
            b_msg = await _stop_browser()
            if b_msg:
                replies.append(b_msg)
        except Exception:
            pass
        if replies:
            await bot.send_message(MASTER_ID, "\n".join(replies))
            return

    from sakura_core import power_confirm
    if await power_confirm.handle_answer(text, "telegram"):
        return

    from sakura_core.bridge import handle_v3_confirm, get_router as _v3_get_router
    from sakura_core.executor import execute_critical_action as _exec_crit
    from adapters.ws import _register_command

    def _tg_register_command(action: str, device: str) -> str:
        return _register_command(action, device, source="telegram", chat_id=message.chat.id)

    async def _v3_on_execute(action):
        ws, dev = _get_active_ws()
        if ws:
            await _exec_crit(action.replace(".", ":", 1), ws, dev, text, "", ask_gemini)
            await message.answer("Готово.")
        else:
            await message.answer("Устройство отключилось, не могу выполнить.")
    async def _v3_on_execute_decision(dec):
        from sakura_core.bridge import execute_decision
        decl = _v3_get_router()._by_id.get(dec.action)
        needs_agent = decl is None or decl.executor == "agent"
        ws, dev = _get_active_ws()
        if needs_agent and not ws:
            await message.answer("Устройство отключилось, не могу выполнить.")
            return
        ok, res = await execute_decision(
            dec, device_ws=ws, device_id=dev or "tg",
            register_command=_tg_register_command,
            text=text, source="telegram",
        )
        if isinstance(res, tuple) and len(res) == 2 and isinstance(res[0], str):
            if res[0]:
                await message.answer(res[0])
        elif ok:
            await message.answer("Отправила.")
    async def _v3_on_cancel():
        await message.answer("Хорошо, отменила.")
    if await handle_v3_confirm(text, source="telegram",
                               on_execute=_v3_on_execute, on_cancel=_v3_on_cancel,
                               on_execute_decision=_v3_on_execute_decision):
        return

    if "tg" in _state_mod._pending_system:
        _ps = _state_mod._pending_system["tg"]
        if __import__("time").monotonic() - _ps["ts"] < 60:
            _ps_result = check_confirmation(text_lower)
            if _ps_result == "confirm":
                del _state_mod._pending_system["tg"]
                laptop_ws, _active_dev = _get_active_ws()
                if laptop_ws:
                    await execute_critical_action(_ps["action"], laptop_ws, _active_dev, text, "", ask_gemini)
                    await message.answer("Готово.")
                else:
                    await message.answer("Устройство отключилось, не могу выполнить.")
                return
            elif _ps_result == "deny":
                del _state_mod._pending_system["tg"]
                await message.answer("Хорошо, отменила.")
                return
            else:
                del _state_mod._pending_system["tg"]
        else:
            del _state_mod._pending_system["tg"]

    from modules.voice_info import pending_forget_active as _pfa, memory_forget_confirm as _mfc
    if _pfa():
        _fg = _mfc(text)
        if _fg is not None:
            await message.answer(_fg[0])
            return

    if not _now_im_tg and message.chat.id == MASTER_ID and message.chat.type == "private":
        from sakura_core.work_requests import parse
        job = parse(text, strict=True)
        if job:
            from sakura_core.workflow import handle
            await message.answer(await handle(job, "telegram", bot), parse_mode=None)
            return

    from sakura_core.bridge import resolve_conv_reply

    async def _tg_resolve_reply(_r):
        from config import MODEL_CHAIN

        from sakura_core.message_requests import send_tg_draft_card
        await resolve_conv_reply(
            _r, text=text,
            deliver=lambda t: send_as_conversation(message.chat.id, t) if t else None,
            ask_gemini_fn=ask_gemini,
            get_active_ws_fn=_get_active_ws,
            clean_slate_fn=clean_slate,
            strip_tone_fn=_strip_tone,
            on_photo=lambda url: bot.send_photo(message.chat.id, photo=url),
            send_vip_fn=lambda vip_id, txt: bot.send_message(vip_id, txt),
            request_chain=MODEL_CHAIN,
            send_draft_card_fn=lambda draft_id: send_tg_draft_card(message, draft_id),
        )

    from sakura_core.dialog_context import DialogTurn
    dialog_turn = DialogTurn(private=_now_im_tg, forwarded=_tg_forwarded)
    if not _skip_v3_for_im:
        try:
            from sakura_core.bridge import v3_fast_path
            _laptop_ws, _laptop_dev = _get_active_ws()
            async def _v3_chat(chat_text: str):
                # Гибрид «команда + разговор»: команды исполнены, отвечаем на реплику;
                # о сделанном модель узнаёт из sakura_core/action_note.
                from config import CHAT_HISTORY_LIMIT
                _hybrid = await ask_gemini(chat_text, history_limit=CHAT_HISTORY_LIMIT,
                                           channel="tg_private", chat_id=message.chat.id,
                                           **({"situation": dialog_turn.situation} if dialog_turn.situation else {}))
                if _im_is_active("tg_private"):
                    await _send_im_reply(message.chat.id, _hybrid)
                else:
                    await send_as_conversation(message.chat.id, _hybrid)

            _tg_win = await asyncio.to_thread(_active_device_window, _laptop_dev)
            if await v3_fast_path(text, data={"active_window": _tg_win},
                                  device_ws=_laptop_ws, device_id=_laptop_dev,
                                  register_command=_tg_register_command, ack=message.answer,
                                  resolve_reply=_tg_resolve_reply, on_chat=_v3_chat,
                                  source="telegram", turn=dialog_turn):
                return
        except Exception as _v3_err:
            log.debug(f"[v3] быстрый путь: {type(_v3_err).__name__}: {_v3_err}")

    reply_ctx = _get_reply_context(message)

    if not dialog_turn.advisory and await handle_reply_to_notification(
        message, text, ask_gemini, send_as_conversation, bot,
        detect_relation_from_text=detect_relation_from_text,
        set_relation=set_relation,
    ):
        return

    from sakura_core.work_requests import wants_llm_orchestration as _wants_orch
    asked   = parse_device_from_text(text)
    dev_id  = asked or next(iter(get_online_devices()), None) or "laptop"
    if (not dialog_turn.advisory and not _skip_v3_for_im and not _wants_orch(text)
            and await handle_device_command(
        message, text, dev_id, connected_devices,
        stream_tts_to_device=stream_tts_to_device,
        get_current_emotion=get_current_emotion,
        parse_device_from_text=parse_device_from_text,
        get_online_devices=get_online_devices,
        resolve_app=resolve_app,
        device_parse=device_parse,
    )):
        return

    _t0 = __import__("time").monotonic()
    from config import CHAT_HISTORY_LIMIT, VOICE_HISTORY_LIMIT
    _hist_lim = VOICE_HISTORY_LIMIT if is_voice else CHAT_HISTORY_LIMIT
    reply = await ask_gemini(
        _text_raw + reply_ctx, history_limit=_hist_lim,
        channel="tg_private", chat_id=message.chat.id, is_forwarded=_tg_forwarded,
        **({"advisory": True} if dialog_turn.advisory else {}),
        **({"situation": dialog_turn.situation} if dialog_turn.situation else {}),
        **({"extra_system": dialog_turn.hint} if dialog_turn.hint else {}),
    )
    dialog_turn.remember(reply)
    log.info(f"[ответ] {__import__('time').monotonic()-_t0:.1f}с | {_im_redact(reply, 'tg_private')}")
    if _im_is_active("tg_private"):
        await _send_im_reply(message.chat.id, reply)
    else:
        await send_as_conversation(message.chat.id, reply)

        try:
            from sakura_core.reactions import get_mood_reaction, get_sticker_or_gif
            reaction = get_mood_reaction(text)
            if reaction:
                sticker, gif = get_sticker_or_gif(reaction["emotion"])
                if sticker:
                    try:
                        await bot.send_sticker(message.chat.id, sticker)
                    except Exception as e:
                        log.debug(f"[tg] reaction sticker: {type(e).__name__}: {e}")
                elif gif:
                    try:
                        await bot.send_animation(message.chat.id, gif)
                    except Exception as e:
                        log.debug(f"[tg] reaction gif: {type(e).__name__}: {e}")
        except Exception as e:
            log.debug(f"[tg] reaction: {type(e).__name__}: {e}")


# ── Voice / Photo / Video handlers ─────────────────────────────

# ── Media handlers ─────────────────────────────────────────────

def _media_handler(impl, **extra_kw):
    async def _h(message: Message):
        await impl(message, bot=bot, is_master=is_master,
                   get_active_key=get_active_key, get_client=get_client,
                   mark_key_used=mark_key_used, ask_gemini=ask_gemini,
                   send_as_conversation=send_as_conversation,
                   _get_reply_context=_get_reply_context,
                   get_system_prompt=get_system_prompt,
                   clean_reply=clean_reply, add_to_history=add_to_history,
                   log=log, **extra_kw)
    return _h


def _register_media():
    from adapters.media import (
        handle_voice_impl, handle_photo_impl,
        handle_video_impl, handle_video_note_impl,
        handle_document_impl, handle_sticker_impl,
    )
    dp.message(F.voice)(_media_handler(handle_voice_impl))
    dp.message(F.photo)(_media_handler(handle_photo_impl))
    dp.message(F.video)(_media_handler(handle_video_impl))
    dp.message(F.video_note)(_media_handler(handle_video_note_impl))
    dp.message(F.document)(_media_handler(handle_document_impl))
    dp.message(F.sticker)(_media_handler(handle_sticker_impl))

_register_media()
