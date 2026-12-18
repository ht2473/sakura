"""TG media handlers: voice, photo, video, video_note — extracted from adapters/telegram.py.

These are self-contained @dp handlers that need bot, LLM, and send utilities.
"""

from __future__ import annotations

import asyncio
import base64
import logging
import os
import tempfile
from typing import TYPE_CHECKING

if TYPE_CHECKING:
    from aiogram.types import Message

log = logging.getLogger("sakura.media")


async def handle_voice_impl(message: "Message", *, bot, is_master, get_active_key,
                             get_client, mark_key_used, ask_gemini, send_as_conversation, **_):
    if not is_master(message.from_user.id):
        return
    await bot.send_chat_action(message.chat.id, "typing")
    file = await bot.get_file(message.voice.file_id)

    with tempfile.NamedTemporaryFile(suffix=".ogg", delete=False) as f:
        temp_ogg = f.name
    temp_wav = temp_ogg.replace(".ogg", ".wav")
    try:
        await bot.download_file(file.file_path, temp_ogg)

        def _convert_and_encode() -> str:
            from pydub import AudioSegment
            audio = AudioSegment.from_ogg(temp_ogg)
            audio.export(temp_wav, format="wav")
            with open(temp_wav, "rb") as wf:
                return base64.b64encode(wf.read()).decode()

        try:
            audio_b64 = await asyncio.to_thread(_convert_and_encode)
        except Exception as e:
            await message.answer(f"Ошибка конвертации: {e}")
            return
    finally:
        for _tmp in (temp_ogg, temp_wav):
            try:
                if os.path.exists(_tmp):
                    os.unlink(_tmp)
            except OSError:
                pass

    try:
        key = get_active_key()
        client = get_client(key)

        from config import MAIN_MODEL, VOICE_MODEL_CHAIN
        from sakura_core.llm import generate as _llm_generate
        from google.genai import types
        r = await _llm_generate(
            [types.Content(parts=[
                types.Part(inline_data=types.Blob(mime_type="audio/wav", data=audio_b64)),
                types.Part(text="Распознай речь, верни только текст."),
            ])],
            model=MAIN_MODEL,
            chain=VOICE_MODEL_CHAIN,
        )
        recognized = r
        mark_key_used(key)

        if not recognized:
            await message.answer("Не смогла разобрать.")
            return
        from config import VOICE_HISTORY_LIMIT
        from sakura_core.work_requests import parse
        job = parse(recognized)
        if job and message.chat.type == "private":
            from config import MASTER_ID
            from sakura_core.workflow import handle
            if message.chat.id == MASTER_ID and job.op != "erase":
                await message.answer(await handle(job, "telegram", bot), parse_mode=None)
            return
        reply = await ask_gemini(
            recognized, history_limit=VOICE_HISTORY_LIMIT
        )
        await send_as_conversation(message.chat.id, reply)
    except Exception as e:
        await message.answer(f"Ошибка: {e}")


async def _send_im_media_reply(bot, chat_id: int, reply: str, send_as_conversation) -> None:
    """Отправляет ответ в TG 18+: снимает кнопки с прошлого сообщения,
    крепит кнопки только на последнее сообщение и трекает все message_id."""
    import inspect
    from modules import intimacy_mode as im
    from adapters.telegram import _intimate_keyboard, _clear_prev_im_markup

    await _clear_prev_im_markup(chat_id)
    kb = _intimate_keyboard()
    sent_msgs = None
    try:
        sig = inspect.signature(send_as_conversation)
        has_varkw = any(p.kind == inspect.Parameter.VAR_KEYWORD for p in sig.parameters.values())
        if "reply_markup" in sig.parameters or has_varkw:
            sent_msgs = await send_as_conversation(chat_id, reply, reply_markup=kb)
        else:
            sent_msgs = await send_as_conversation(chat_id, reply)
    except (TypeError, ValueError):
        sent_msgs = await send_as_conversation(chat_id, reply)

    if sent_msgs:
        last_mid = None
        for m in sent_msgs:
            mid = getattr(m, "message_id", None)
            if mid is not None:
                im.track_tg_message(chat_id, mid)
                last_mid = mid
        if last_mid is not None:
            im.set_last_markup_msg(chat_id, last_mid)


def _call_get_system_prompt(get_system_prompt, is_intimate: bool) -> str:
    import inspect
    if is_intimate:
        try:
            sig = inspect.signature(get_system_prompt)
            has_varkw = any(p.kind == inspect.Parameter.VAR_KEYWORD for p in sig.parameters.values())
            if "mode" in sig.parameters or has_varkw:
                return get_system_prompt(mode="intimate")
        except (TypeError, ValueError):
            pass
    return get_system_prompt()


async def _process_visual_media(
    message: "Message",
    *,
    file_id: str,
    suffix: str,
    mime_type: str,
    default_prompt: str,
    history_prefix: str,
    default_max_tokens: int,
    temperature: float,
    chat_action: str,
    bot,
    get_active_key,
    mark_key_used,
    send_as_conversation,
    _get_reply_context,
    get_system_prompt,
    clean_reply,
    add_to_history,
    log,
) -> None:
    import config
    from google.genai import types
    from modules import intimacy_mode as im
    from sakura_core.llm import (
        _INTIMATE_MODEL_CHAIN,
        _call_generate_compat,
        _sampling_params,
        generate as _llm_generate,
        is_complex_or_knowledge_query,
    )

    try:
        from adapters.telegram import _cleanup_expired_im_vault
        await _cleanup_expired_im_vault()
    except Exception:
        pass

    await bot.send_chat_action(message.chat.id, chat_action)
    raw_caption = (getattr(message, "caption", None) or "").strip()
    if raw_caption:
        im.mark(raw_caption, "tg_private")
    is_intimate = im.is_active("tg_private")

    file = await bot.get_file(file_id)
    with tempfile.NamedTemporaryFile(suffix=suffix, delete=False) as f:
        tmp_path = f.name
    try:
        await bot.download_file(file.file_path, tmp_path)

        def _read_b64(p: str) -> str:
            with open(p, "rb") as mf:
                return base64.b64encode(mf.read()).decode()

        media_b64 = await asyncio.to_thread(_read_b64, tmp_path)
    finally:
        try:
            os.unlink(tmp_path)
        except Exception:
            pass

    prompt_text = raw_caption or default_prompt
    reply_ctx = _get_reply_context(message) if callable(_get_reply_context) else ""
    history_label = f"{history_prefix} {prompt_text}".strip() if raw_caption else history_prefix

    if is_intimate:
        chain = _INTIMATE_MODEL_CHAIN
        model_name = chain[0]
        max_tokens = getattr(config, "INTIMATE_MAX_TOKENS", 2500)
        use_thinking = False
    else:
        chain = getattr(config, "VISION_MODEL_CHAIN", ("gemini-3.5-flash-lite", "gemini-3.1-flash-lite", "gemma-4-31b-it"))
        model_name = getattr(config, "MAIN_MODEL", chain[0] if chain else "gemini-3.5-flash-lite")
        max_tokens = default_max_tokens
        use_thinking = True

    key = get_active_key()
    system_prompt = _call_get_system_prompt(get_system_prompt, is_intimate)
    is_complex = (not is_intimate) and is_complex_or_knowledge_query(prompt_text)
    req_temp, req_top_p = _sampling_params(is_intimate, is_complex)
    meta: dict = {}
    contents = [types.Content(parts=[
        types.Part(inline_data=types.Blob(mime_type=mime_type, data=media_b64)),
        types.Part(text=prompt_text + reply_ctx),
    ])]
    gen_kw = _call_generate_compat(
        _llm_generate,
        contents,
        system=system_prompt,
        model=model_name,
        chain=chain,
        max_tokens=max_tokens,
        temperature=req_temp,
        top_p=req_top_p,
        thinking=use_thinking,
        _meta_out=meta,
    )
    r = await _llm_generate(contents, **gen_kw)
    if mark_key_used and key:
        mark_key_used(key)
    reply = clean_reply(r)

    censored_fallback = (
        bool(meta.get("blocked_models"))
        and str(meta.get("model") or "").lower().startswith("gemma-")
    )
    if not is_intimate and (censored_fallback or im.is_intimate_content(reply)):
        im.mark("режим 18+", "tg_private")
        is_intimate = True

    if is_intimate:
        im.track_tg_message(message.chat.id, getattr(message, "message_id", None))
        im.remember_turn("tg_private", history_label, reply)
        im.set_last_reply("tg_private", reply)
        await _send_im_media_reply(bot, message.chat.id, reply, send_as_conversation)
        log.info("[media] 18+ %s ответ: %s", history_prefix, im.redact(reply, "tg_private"))
    else:
        add_to_history("user", history_label)
        add_to_history("model", reply)
        await send_as_conversation(message.chat.id, reply)


async def handle_photo_impl(message: "Message", *, bot, is_master, get_active_key,
                             get_client, mark_key_used, send_as_conversation,
                             _get_reply_context, get_system_prompt, clean_reply,
                             add_to_history, log=log, **_):
    if not is_master(message.from_user.id):
        return
    try:
        photo = message.photo[-1]
        await _process_visual_media(
            message,
            file_id=photo.file_id,
            suffix=".jpg",
            mime_type="image/jpeg",
            default_prompt="Опиши что на фото — коротко, в своём стиле.",
            history_prefix="[Фото]",
            default_max_tokens=600,
            temperature=0.85,
            chat_action="typing",
            bot=bot,
            get_active_key=get_active_key,
            mark_key_used=mark_key_used,
            send_as_conversation=send_as_conversation,
            _get_reply_context=_get_reply_context,
            get_system_prompt=get_system_prompt,
            clean_reply=clean_reply,
            add_to_history=add_to_history,
            log=log,
        )
    except Exception as e:
        await message.answer(f"Ошибка: {e}")


async def handle_video_impl(message: "Message", *, bot, is_master, get_active_key,
                             get_client, mark_key_used, send_as_conversation,
                             _get_reply_context, get_system_prompt, clean_reply,
                             add_to_history, log=log, **_):
    if not is_master(message.from_user.id):
        return
    video = message.video
    if video.file_size and video.file_size > 20 * 1024 * 1024:
        await message.reply("Видео слишком большое (>20MB). Обрежь до нужного фрагмента.")
        return

    from modules import intimacy_mode as im
    if not im.is_active("tg_private"):
        await message.reply("Смотрю...")

    try:
        await _process_visual_media(
            message,
            file_id=video.file_id,
            suffix=".mp4",
            mime_type="video/mp4",
            default_prompt="Посмотри это видео и расскажи что происходит — коротко, в своём стиле.",
            history_prefix="[Видео]",
            default_max_tokens=800,
            temperature=0.85,
            chat_action="upload_video",
            bot=bot,
            get_active_key=get_active_key,
            mark_key_used=mark_key_used,
            send_as_conversation=send_as_conversation,
            _get_reply_context=_get_reply_context,
            get_system_prompt=get_system_prompt,
            clean_reply=clean_reply,
            add_to_history=add_to_history,
            log=log,
        )
    except Exception as e:
        log.error(f"[video] {e}")
        await message.reply(f"Не смогла обработать видео: {e}")


async def handle_video_note_impl(message: "Message", *, bot, is_master, get_active_key,
                                  get_client, mark_key_used, send_as_conversation,
                                  get_system_prompt, clean_reply, add_to_history, log=log, **_):
    if not is_master(message.from_user.id):
        return
    try:
        await _process_visual_media(
            message,
            file_id=message.video_note.file_id,
            suffix=".mp4",
            mime_type="video/mp4",
            default_prompt="Это видео-кружочек от Мастера. Отреагируй на него в своём стиле.",
            history_prefix="[Видео-кружочек]",
            default_max_tokens=400,
            temperature=0.9,
            chat_action="typing",
            bot=bot,
            get_active_key=get_active_key,
            mark_key_used=mark_key_used,
            send_as_conversation=send_as_conversation,
            _get_reply_context=None,
            get_system_prompt=get_system_prompt,
            clean_reply=clean_reply,
            add_to_history=add_to_history,
            log=log,
        )
    except Exception as e:
        log.error(f"[video_note] {e}")


async def handle_document_impl(message: "Message", *, bot, is_master, get_active_key,
                               get_client, mark_key_used, send_as_conversation,
                               _get_reply_context, get_system_prompt, clean_reply,
                               add_to_history, log=log, **_):
    if not is_master(message.from_user.id):
        return
    doc = getattr(message, "document", None)
    mime = (getattr(doc, "mime_type", None) or "").lower()
    if doc and not mime.startswith("image/"):
        from sakura_core.workflow import receive
        await receive(message, bot)
        return
    if not doc:
        return
    ext = "." + mime.split("/", 1)[1].split(";")[0].replace("jpeg", "jpg")
    try:
        await _process_visual_media(
            message,
            file_id=doc.file_id,
            suffix=ext,
            mime_type=mime,
            default_prompt="Опиши что на картинке — коротко, в своём стиле.",
            history_prefix="[Изображение]",
            default_max_tokens=600,
            temperature=0.85,
            chat_action="typing",
            bot=bot,
            get_active_key=get_active_key,
            mark_key_used=mark_key_used,
            send_as_conversation=send_as_conversation,
            _get_reply_context=_get_reply_context,
            get_system_prompt=get_system_prompt,
            clean_reply=clean_reply,
            add_to_history=add_to_history,
            log=log,
        )
    except Exception as e:
        await message.answer(f"Ошибка: {e}")


async def handle_sticker_impl(message: "Message", *, bot, is_master, get_active_key,
                              get_client, mark_key_used, send_as_conversation,
                              _get_reply_context, get_system_prompt, clean_reply,
                              add_to_history, log=log, **_):
    if not is_master(message.from_user.id):
        return
    sticker = getattr(message, "sticker", None)
    if not sticker:
        return
    is_anim_or_vid = bool(getattr(sticker, "is_animated", False) or getattr(sticker, "is_video", False))
    thumb = getattr(sticker, "thumbnail", None)
    if is_anim_or_vid and thumb is not None:
        fid, suffix, mime = thumb.file_id, ".jpg", "image/jpeg"
    elif is_anim_or_vid:
        return
    else:
        fid, suffix, mime = sticker.file_id, ".webp", "image/webp"
    emoji = getattr(sticker, "emoji", "") or ""
    default_prompt = f"Мастер прислал стикер{(' ' + emoji) if emoji else ''}. Отреагируй естественно и в образе."
    try:
        await _process_visual_media(
            message,
            file_id=fid,
            suffix=suffix,
            mime_type=mime,
            default_prompt=default_prompt,
            history_prefix=f"[Стикер {emoji}]".strip(),
            default_max_tokens=400,
            temperature=0.9,
            chat_action="typing",
            bot=bot,
            get_active_key=get_active_key,
            mark_key_used=mark_key_used,
            send_as_conversation=send_as_conversation,
            _get_reply_context=_get_reply_context,
            get_system_prompt=get_system_prompt,
            clean_reply=clean_reply,
            add_to_history=add_to_history,
            log=log,
        )
    except Exception as e:
        log.error(f"[sticker] {e}")
