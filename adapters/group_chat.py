"""TG group chat + private guest handlers — extracted from handle_message.

Lines 494-672 of the original handle_message.
"""

from __future__ import annotations

import asyncio
import logging
from typing import TYPE_CHECKING
from sakura_core.tasks import spawn
from config import BACKGROUND_MODEL_CHAIN

if TYPE_CHECKING:
    from aiogram.types import Message
    from aiogram import Bot

log = logging.getLogger("sakura.group_chat")


async def handle_group_message(
    message: "Message",
    *,
    bot: "Bot",
    ask_gemini,
    ask_gemini_as_guest,
    send_to_master,
    send_as_conversation,
    stream_tts_to_device,
    get_current_emotion,
    GROUP_CHAT_ID: int,
    get_role,
    is_himari,
    add_guest_message,
    update_master_status,
    mark_master_interaction,
    mood_mark_interaction,
    update_master_mood,
    increase_closeness,
    extract_topics_from_text,
    track_topic,
    track_speech,
    track_topic_reaction,
    detect_joke_about_sakura,
    save_joke,
    is_voice_note_request,
    save_voice_note,
    is_capsule_request,
    parse_open_date,
    create_capsule,
    make_create_prompt,
    parse_chain,
    run_chain,
    connected_devices,
    handle_audio_command,
) -> bool:
    """Handle a group-chat message. Returns True if handled."""
    if not GROUP_CHAT_ID or message.chat.id != GROUP_CHAT_ID:
        return False

    user_id   = message.from_user.id
    user_name = message.from_user.full_name or "id=" + str(user_id)
    text      = message.text or ""
    role      = get_role(user_id)

    if message.from_user.is_bot and message.from_user.id == bot.id:
        return True

    if role == "himari" or (message.from_user.is_bot and is_himari(user_id)):
        from modules import guest_config
        if not guest_config.should_respond("himari", is_group=True):
            return True
        log.info("[группа/химари] " + text[:300])
        await asyncio.to_thread(add_guest_message, user_id, "user", text, name="Химари")
        reply = await ask_gemini_as_guest(user_id, text, "Химари", "himari")
        if reply:
            await message.reply(reply)

        notify_mode = guest_config.should_notify("himari", is_group=True)
        if notify_mode != "off":
            async def _notify_himari_opinion():
                try:
                    if notify_mode == "short":
                        notif = "[химари] Химари: " + text[:180] + "\n→ " + reply[:180]
                    else:
                        opinion_prompt = (
                            "В общем чате Химари написала: " + text[:200] + "\n"
                            "Ты ответила ей: " + reply[:200] + "\n\n"
                            "Поделись с Мастером своим наблюдением — одно предложение."
                        )
                        opinion = await ask_gemini(
                            opinion_prompt, save_history=False, chain=BACKGROUND_MODEL_CHAIN,
                        )
                        notif = "[химари] Химари: " + text[:120] + "\n\n" + opinion + "\n\n<- ответь чтобы обсудить"
                    await send_to_master(notif, disable_notification=True)
                except Exception as e:
                    log.error("Group himari notification error: " + str(e))

            spawn(_notify_himari_opinion(), name="group-himari-opinion")
        return True

    if role == "master":
        await asyncio.to_thread(update_master_status, text)
        # Режим 18+ в общем чате не включается (I1): только voice и tg_private.

        def _check_silence():
            from modules.relationship import check_silence_cooldown, decrease_closeness
            from modules.rituals import _load as _rituals_load
            _rit_state = _rituals_load()
            _last_int = _rit_state.get("last_interaction")
            _silence_delta = check_silence_cooldown(_last_int)
            if _silence_delta:
                decrease_closeness(_silence_delta, reason="молчание")

        try:
            await asyncio.to_thread(_check_silence)
        except Exception as e:
            log.debug(f"[tg] group: {type(e).__name__}: {e}")

        await asyncio.to_thread(mark_master_interaction)
        await asyncio.to_thread(mood_mark_interaction)

        async def _update_master_signals():
            try:
                await asyncio.to_thread(update_master_mood, text, "text")
            except Exception as e:
                log.debug(f"[tg] group mood: {type(e).__name__}: {e}")
            try:
                await asyncio.to_thread(increase_closeness, 0.003)
                topics = await asyncio.to_thread(extract_topics_from_text, text)
                for topic in topics:
                    await asyncio.to_thread(track_topic, topic)
            except Exception as e:
                log.debug(f"[tg] group topics: {type(e).__name__}: {e}")
            try:
                await asyncio.to_thread(track_speech, text)
            except Exception as e:
                log.debug(f"[tg] group speech: {type(e).__name__}: {e}")
            try:
                await asyncio.to_thread(track_topic_reaction, text)
            except Exception as e:
                log.debug(f"[tg] group reaction: {type(e).__name__}: {e}")
            try:
                if detect_joke_about_sakura(text):
                    await asyncio.to_thread(save_joke, text)
            except Exception as e:
                log.debug(f"[tg] group joke: {type(e).__name__}: {e}")

        spawn(_update_master_signals(), name="group-master-signals")

        if is_voice_note_request(text):
            confirm = await save_voice_note(text)
            await message.reply(confirm)
            return True

        try:
            if is_capsule_request(text):
                open_date = parse_open_date(text)
                if open_date:
                    await asyncio.to_thread(create_capsule, text, open_date)
                    await message.reply(make_create_prompt(open_date))
                    return True
        except Exception as e:
            log.debug(f"[tg] group: {type(e).__name__}: {e}")

        try:
            chain = parse_chain(text)
            if chain:
                dev_id = next(iter(connected_devices), None)
                if dev_id:
                    chain_reply = await run_chain(
                        chain, connected_devices, ask_gemini,
                        lambda text, ws, dev, literal=False: stream_tts_to_device(
                            text, ws, dev, literal=literal, emotion=get_current_emotion()),
                        device_id=dev_id
                    )
                    await send_as_conversation(message.chat.id, chain_reply)
                    return True
        except Exception as e:
            log.debug(f"[tg] group: {type(e).__name__}: {e}")

        if text.startswith("/устройств"):
            reply = await handle_audio_command(text, connected_devices)
            await message.reply(reply)
            return True

        log.info("[группа/мастер] " + text[:300])
        reply = await ask_gemini(text, channel="tg_group")
        await send_as_conversation(message.chat.id, reply)
        return True

    # Гости (guest / vip / trusted): НЕ мутируют состояние Мастера и НЕ запускают run_chain.
    if role == "blocked":
        log.info(f"[группа/blocked] игнорирую {user_name} (id={user_id})")
        return True
    guest_role = role if role in ("vip", "trusted", "guest") else "guest"
    from modules import guest_config
    if not guest_config.should_respond(guest_role, is_group=True):
        return True
    log.info(f"[группа/{guest_role}] " + user_name + ": " + text[:300])
    reply = await ask_gemini_as_guest(user_id, text, user_name, guest_role)
    if reply:
        await message.reply(reply)

    notify_mode = guest_config.should_notify(guest_role, is_group=True)
    if notify_mode != "off":
        async def _notify_guest_opinion():
            try:
                if notify_mode == "short":
                    notif = "[гость] " + user_name + " (id=" + str(user_id) + "): " + text[:180] + "\n→ " + reply[:180]
                else:
                    opinion_prompt = (
                        "В общем чате некий " + user_name + " написал: " + text[:200] + "\n"
                        "Ты ответила: " + reply[:200] + "\n\n"
                        "Поделись с Мастером своим мнением — одно предложение."
                    )
                    opinion = await ask_gemini(
                        opinion_prompt, save_history=False, chain=BACKGROUND_MODEL_CHAIN,
                    )
                    notif = "[гость] " + user_name + " (id=" + str(user_id) + "): " + text[:120] + "\n\n" + opinion + "\n\n<- ответь чтобы обсудить"
                await send_to_master(notif, disable_notification=True)
            except Exception as e:
                log.error("Group guest notification error: " + str(e))

        spawn(_notify_guest_opinion(), name="group-guest-opinion")
    return True


async def handle_guest_private(
    message: "Message",
    *,
    bot: "Bot",
    ask_gemini_as_guest,
    ask_gemini,
    send_to_master,
    send_as_conversation,
    get_role,
    format_master_notification,
    get_user_data,
) -> bool:
    """Handle a private-chat message from a non-master user. Returns True if handled."""
    user_id   = message.from_user.id
    role      = get_role(user_id)
    user_name = message.from_user.full_name or f"id={user_id}"

    if role == "master":
        return False

    if role == "blocked":
        log.info(f"[blocked] игнорирую ЛС от {user_name} (id={user_id})")
        return True

    from modules import guest_config
    if not guest_config.should_respond(role, is_group=False):
        log.info(f"[{role}] ЛС отключены настройками для {user_name} (id={user_id})")
        return True

    text = message.text
    log.info(f"[{role}] {user_name}: {text[:300]}")
    await bot.send_chat_action(message.chat.id, "typing")
    reply = await ask_gemini_as_guest(user_id, text, user_name, role)
    if reply:
        await send_as_conversation(message.chat.id, reply)

    notify_mode = guest_config.should_notify(role, is_group=False)
    if notify_mode == "off":
        return True

    notification = format_master_notification(user_id, user_name, text, role)

    async def _notify_private_opinion():
        try:
            tag = "[химари]" if role == "himari" else "[гость]"
            if notify_mode == "short":
                full_notification = f"{tag} {notification}\n→ {reply[:180]}"
            else:
                if role == "himari":
                    opinion_prompt = (
                        f"Пока тебя не было, Химари написала боту: «{text[:200]}»\n"
                        f"Ты ответила ей: «{reply[:200]}»\n\n"
                        "Поделись с Мастером своим наблюдением об этом разговоре с Химари — "
                        "что она за персонаж, что заметила, как тебе это общение. "
                        "Одно-два предложения, как будто рассказываешь со стороны."
                    )
                elif role in ("vip", "trusted"):
                    vdata = get_user_data(user_id)
                    who   = vdata.get("name", user_name)
                    note  = vdata.get("note", "")
                    opinion_prompt = (
                        f"Тебе написал {who} — это человек, которого Мастер отметил как близкого "
                        f"({'VIP' if role == 'vip' else 'доверенный'}{', ' + note if note else ''}).\n"
                        f"Он написал: «{text[:200]}»\nТы ответила: «{reply[:200]}»\n\n"
                        "Скажи Мастеру пару тёплых слов об этом — по-свойски, как о хорошем знакомом, "
                        "без оценок свысока. Одно предложение."
                    )
                else:
                    opinion_prompt = (
                        f"Боту написал гость ({user_name}): «{text[:200]}»\n"
                        f"Ты ответила: «{reply[:200]}»\n\n"
                        "Коротко поделись с Мастером наблюдением — что за человек, что хотел. "
                        "Спокойно и доброжелательно, без высокомерия и приговоров. Одно предложение."
                    )
                opinion = await ask_gemini(
                    opinion_prompt, save_history=False, chain=BACKGROUND_MODEL_CHAIN,
                )
                full_notification = (
                    f"{tag} {notification}\n\n"
                    f"💭 {opinion}\n\n"
                    f"_← ответь на это сообщение чтобы обсудить_"
                )
            await send_to_master(full_notification, disable_notification=True)
        except Exception as e:
            log.error(f"Master notification error: {e}")

    spawn(_notify_private_opinion(), name="private-guest-opinion")
    return True


async def handle_reply_to_notification(
    message: "Message",
    text: str,
    ask_gemini,
    send_as_conversation,
    bot,
    *,
    detect_relation_from_text,
    set_relation,
) -> bool:
    """Handle master's reply to a [гость] or [химари] notification. Returns True if handled."""
    if not message.reply_to_message:
        return False
    replied_text = (message.reply_to_message.text or "").strip()
    is_guest  = replied_text.startswith("[гость]")
    is_himari = replied_text.startswith("[химари]")
    if not is_guest and not is_himari:
        return False

    who = "Химари" if is_himari else "гостя"

    if is_guest and not is_himari:
        import re as _re
        id_match = _re.search(r'id=(\d+)', replied_text)
        if id_match:
            guest_uid = int(id_match.group(1))
            detected  = detect_relation_from_text(text)
            if detected is not None:
                set_relation(guest_uid, detected, note=text[:150])
            elif text.strip():
                from modules.guest_relations import get_relation as _gr
                current_level = _gr(guest_uid)["level"]
                set_relation(guest_uid, current_level, note=text[:150])

    discuss_prompt = (
        f"Мастер отвечает на твоё наблюдение о переписке с {who}.\n"
        f"Твоё наблюдение было: «{replied_text[:300]}»\n"
        f"Мастер говорит: «{text}»\n\n"
        f"Продолжи разговор с Мастером об этом — обсудите {who}, "
        f"его сообщение, ситуацию. Отвечай живо, как в обычном разговоре."
    )
    await bot.send_chat_action(message.chat.id, "typing")
    from config import CHAT_HISTORY_LIMIT
    reply = await ask_gemini(
        discuss_prompt, history_limit=CHAT_HISTORY_LIMIT
    )
    await send_as_conversation(message.chat.id, reply)
    return True


async def handle_device_command(
    message: "Message",
    text: str,
    dev_id: str,
    connected_devices: dict,
    *,
    stream_tts_to_device,
    get_current_emotion,
    parse_device_from_text,
    get_online_devices,
    resolve_app,
    device_parse,
) -> bool:
    """Handle device-parseable commands. Returns True if handled."""
    asked = parse_device_from_text(text)
    chosen = {"dev": dev_id}
    def _resolve(q):
        d, t = resolve_app(q, dev_id)
        if t and not asked:
            chosen["dev"] = d
        return t
    actions = device_parse(text, _resolve)
    if not actions:
        return False

    import asyncio, json
    dev   = chosen["dev"]
    ws    = connected_devices.get(dev)
    label = {"laptop": "ноут", "pc": "ПК", "phone": "телефон"}.get(dev, dev)
    if not ws:
        await message.answer(f"{label} не подключён, Мастер.")
        return True
    done = []
    for action, human in actions:
        if action.startswith("say:"):
            spawn(stream_tts_to_device(action[4:], ws, dev, literal=True, emotion=get_current_emotion()), name="group-tts")
        else:
            await ws.send(json.dumps({"type": "command", "action": action}))
        done.append(human)
        await asyncio.sleep(0.3)
    await message.answer(f"{label}: " + ", ".join(done))
    return True
