"""Startup callbacks — extracted from main.py."""

import logging
from modules.state_arbiter import get_current_emotion
from config import VOICE_MODEL_CHAIN

log = logging.getLogger("sakura.callbacks")


async def make_reminder_cb(_get_active_ws, stream_tts_to_device, send_to_master,
                            get_current_emotion):
    """Reminder callback factory."""
    async def _reminder_cb(msg):
        # Telegram is the durable destination. Optional voice cannot veto its receipt.
        receipt = await send_to_master(msg)
        if not receipt:
            return False
        try:
            ws, dev = _get_active_ws()
            if ws:
                await stream_tts_to_device(msg, ws, dev or "laptop",
                                           literal=True, emotion=get_current_emotion(),
                                           reply_kind="proactive")
        except Exception as exc:
            log.warning("Reminder audio unavailable (%s)", type(exc).__name__)
        return True
    return _reminder_cb


async def make_tg_notif_cb(_get_active_ws, stream_tts_to_device, ask_gemini):
    """Telegram notification callback factory."""
    async def _tg_notif_cb(chat_name, sender, text, urgent):
        from modules.notification_tracker import add_notification
        add_notification("telegram", f"{sender} в {chat_name}", text)
        if urgent:
            ws, dev = _get_active_ws()
            if ws:
                prompt = (
                    f"Поступило важное сообщение в Telegram от {sender} в {chat_name}: «{text[:80]}». "
                    "Скажи Мастеру одной короткой фразой обратить внимание."
                )
                reply = await ask_gemini(
                    prompt, save_history=False, chain=VOICE_MODEL_CHAIN,
                    search=False,
                )
                if reply:
                    await stream_tts_to_device(reply, ws, dev or "laptop",
                                               literal=True, emotion=get_current_emotion(),
                                               reply_kind="proactive")
    return _tg_notif_cb


async def make_achievement_cb(MASTER_ID, send_telegram_text, mark_sent):
    """Achievement callback factory."""
    async def _achievement_cb(game_name, ach):
        ach_name = ach.get("name") or ach.get("apiname") or "достижение"
        text = f"Выбито достижение: {ach_name} ({game_name})."
        if not await send_telegram_text(MASTER_ID, text):
            return
        mark_sent(topic="achievement", text=text)
        from sakura_core.voice_turns import broadcast_reply
        await broadcast_reply(text, "proactive")
    return _achievement_cb