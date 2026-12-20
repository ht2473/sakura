"""Shared Telegram send utilities — extracted from adapters/telegram.py.

send_to_master, send_telegram_text, send_safe, send_as_conversation,
voice_to_tg, strip_payload_words, has_tg_trigger.
"""

from __future__ import annotations

import asyncio
import inspect
import logging
import re

log = logging.getLogger("sakura.send")

_SENT_SPLIT = re.compile(r'(?<=[.!?…])\s+')

_STRIP_WORDS = ("пришли", "прошли", "отправь", "скинь", "кинь", "сбрось",
                "напиши", "напишите", "передай", "сообщи", "скажи",
                "дай", "выдай", "подай", "мне", "пожалуйста", "сакура")
_STRIP_PHRASES = ("в тг", "в телеграм", "в телегу", "в телеге", "в личк",
                  "сообщением", "мне в чат")


def _strip_tone(text: str) -> str:
    from sakura_core.llm import _strip_tone as _st
    return _st(text)


def _split_into_parts(text: str) -> list[str]:
    paragraphs = [p.strip() for p in text.split('\n\n') if p.strip()]
    if len(paragraphs) >= 2:
        return paragraphs

    lines = [l.strip() for l in text.split('\n') if l.strip()]
    if len(lines) >= 3:
        parts, current = [], ""
        for line in lines:
            if len(current) + len(line) < 300:
                current = (current + " " + line).strip()
            else:
                if current:
                    parts.append(current)
                current = line
        if current:
            parts.append(current)
        if len(parts) >= 2:
            return parts

    sentences = _SENT_SPLIT.split(text)
    if len(sentences) <= 1:
        return [text]

    parts, current = [], ""
    for sent in sentences:
        if len(current) + len(sent) < 280:
            current = (current + " " + sent).strip()
        else:
            if current:
                parts.append(current)
            current = sent
    if current:
        parts.append(current)

    return parts if len(parts) >= 2 else [text]


async def send_to_master(bot, master_id, text: str, **kwargs):
    cleaned = _strip_tone(text)
    if not cleaned.strip():
        log.warning(f"[send_to_master] Пустой текст после strip_tone: {text!r}")
        return None
    kwargs = dict(kwargs)
    kwargs.setdefault("link_preview_options",
                       __import__("aiogram.types", fromlist=["LinkPreviewOptions"]).LinkPreviewOptions(is_disabled=True))
    result = bot.send_message(master_id, cleaned, **kwargs)
    if inspect.isawaitable(result):
        return await result
    return result


async def send_telegram_text(bot, master_id, chat_id: int, text: str, **kwargs):
    cleaned = _strip_tone(text)
    if not cleaned.strip():
        log.warning(f"[send_telegram_text] Пустой текст после strip_tone: {text!r}")
        return None
    if chat_id == master_id:
        return await send_to_master(bot, master_id, cleaned, **kwargs)
    result = bot.send_message(chat_id, cleaned, **kwargs)
    if inspect.isawaitable(result):
        return await result
    return result


async def send_safe(bot, master_id, chat_id: int, text: str, reply_markup=None) -> list:
    if not (text or "").strip():
        log.warning(f"[send_safe] Попытка отправить пустое сообщение в {chat_id}")
        return []
    limit = 4096
    chunks = [text] if len(text) <= limit else [text[i:i + limit] for i in range(0, len(text), limit)]
    sent = []
    for idx, chunk in enumerate(chunks):
        kw = {"reply_markup": reply_markup} if (reply_markup is not None and idx == len(chunks) - 1) else {}
        msg = await send_telegram_text(bot, master_id, chat_id, chunk, **kw)
        if msg is not None:
            sent.append(msg)
    return sent


async def send_as_conversation(bot, master_id, chat_id: int, text: str, reply_markup=None) -> list:
    is_intimate_tg = False
    if chat_id == master_id:
        try:
            from modules.intimacy_mode import is_active as _im_active
            is_intimate_tg = bool(_im_active("tg_private"))
        except Exception:
            pass
    # В 18+ и при наличии inline-кнопок не дробим ответ на пузыри — режем только по лимиту 4096.
    if is_intimate_tg or reply_markup is not None or len(text) <= 400 or len(re.findall(r'[.!?…]', text)) < 3:
        return await send_safe(bot, master_id, chat_id, text, reply_markup=reply_markup)

    parts = _split_into_parts(text)
    if len(parts) <= 1:
        return await send_safe(bot, master_id, chat_id, text, reply_markup=reply_markup)

    sent = []
    for i, part in enumerate(parts):
        if not part:
            continue
        if i > 0:
            delay = min(0.8 + len(parts[i - 1]) / 400, 2.5)
            await asyncio.sleep(delay)
            await bot.send_chat_action(chat_id, "typing")
            await asyncio.sleep(0.5)
        sent.extend(await send_safe(bot, master_id, chat_id, part))
    return sent


# «в телегу» с ошибками распознавания: «в ттелегу», «в телегуу», «в телеграмм»,
# «на телегу» — удвоенные буквы и предлог «на».
_TG_TARGET = re.compile(
    r"(?<!\w)(?:в|на)\s+(?:т+е+л+е+г+\w*|тг|tg|telegram\w*|личк\w*)(?!\w)"
    r"|(?<!\w)сообщением(?!\w)|(?<!\w)мне\s+в\s+чат(?!\w)",
    re.IGNORECASE)
_TG_VERB = re.compile(
    r"(?<!\w)(пришли|прошли|отправь|отправ\w+|скинь|скиньте|кинь|сбрось|напиши|дай|перешли)(?!\w)",
    re.IGNORECASE)


def strip_payload_words(s: str, extra=()) -> str:
    s = _TG_TARGET.sub(" ", s)
    for ph in _STRIP_PHRASES:
        s = re.sub(rf"(?<!\w){re.escape(ph)}(?!\w)", " ", s)
    for w in list(extra) + list(_STRIP_WORDS):
        s = re.sub(rf"(?<!\w){re.escape(w)}(?!\w)", " ", s)
    return " ".join(s.split()).strip(" ,.")


_SHARE_VERB = re.compile(
    r"(?<!\w)(пришли|прошли|отправь|скинь|скиньте|кинь|сбрось|перешли)(?!\w)", re.IGNORECASE)


def is_share_request(text: str) -> bool:
    """«Скинь/пришли/отправь в телегу …» — Мастеру в Telegram (tg_share). Не
    «напиши Пете в телеграм» и не «отправь/скинь Жендоусу в тг …» — это
    сообщение контакту (sakura_core/message_requests)."""
    t = (text or "").lower()
    if not (bool(_SHARE_VERB.search(t)) and bool(_TG_TARGET.search(t))):
        return False
    try:
        from sakura_core.message_requests import parse_send_request
        if parse_send_request(text) is not None:
            return False
    except Exception:
        pass
    return True


def has_tg_trigger(text_lower: str) -> bool:
    """Просьба прислать в Telegram: глагол отправки + «в телегу/тг/телеграм»
    (с удвоенными буквами распознавания: «в ттелегу»)."""
    return bool(_TG_VERB.search(text_lower or "")) and bool(_TG_TARGET.search(text_lower or ""))


async def voice_to_tg(text: str, text_lower: str, payload: str,
                       active_window: str, ask_gemini_fn, send_safe_fn,
                       search_image_fn, download_bytes_fn,
                       search_and_fetch_fn, needs_search_fn,
                       translate_en_fn, bot, master_id, device_id: str | None = None) -> None:
    from config import VOICE_MODEL_CHAIN

    if not payload:
        await send_safe_fn(master_id, "Что прислать в телеграм, Мастер?")
        return

    use_ctx = any(w in payload for w in
                  ("это", "этого", "на экране", "что вижу", "тут", "здесь", "по этому"))
    query = f"{payload} {active_window}".strip() if (use_ctx and active_window) else payload

    # «Найди картинку кота» — стоковое фото (Unsplash). Вопрос с картинками
    # («где взять хлопок … с картинками») — это ответ с картинками со страниц.
    _question = re.search(r"(?<!\w)(где|как|что|почему|зачем|какой|какая|какие|сколько|куда|откуда)(?!\w)",
                          payload)
    is_img = (not _question and len(payload.split()) <= 8 and any(w in payload for w in
              ("картинк", "фото", "изображени", "рисунок", "арт", "мем", "пикч", "нарисуй")))
    try:
        if is_img:
            q = query
            for w in ("найди", "поищи", "покажи", "картинку", "картинка", "картинки",
                      "фото", "фотку", "фотографию", "изображение", "изображени",
                      "рисунок", "арт", "мем", "пикчу", "пикч"):
                q = re.sub(rf"(?<!\w){re.escape(w)}(?!\w)", " ", q)
            q = " ".join(q.split()).strip()
            if callable(translate_en_fn):
                try:
                    q_en = await translate_en_fn(q)
                except Exception:
                    q_en = q
            else:
                q_en = q
            q_en = (q_en or q).strip()
            urls = await search_image_fn(q_en, count=1)
            img = await download_bytes_fn(urls[0]) if urls else None
            if img:
                from aiogram.types import BufferedInputFile
                await bot.send_photo(master_id,
                    photo=BufferedInputFile(img, "image.jpg"), caption=q)
            elif urls:
                await bot.send_message(master_id, urls[0])
        elif any(text_lower.lstrip().startswith(w) for w in
                 ("список", "текст", "заметку", "заметка", "запиши", "дословно")) \
             or any(w in text_lower for w in ("следующий список", "такой текст", "дословно")):
            await send_safe_fn(master_id, text)
        elif any(w in text_lower for w in
                 ("список", "по пунктам", "заметку", "заметка", "запиши", "перечень")):
            formatted = await ask_gemini_fn(
                "Оформи это как аккуратный нумерованный список (1. 2. 3.), "
                "сохрани смысл дословно, ничего не добавляй, не комментируй, "
                "не отвечай — только список:\n" + payload,
                save_history=False, chain=VOICE_MODEL_CHAIN)
            await send_safe_fn(master_id, formatted)
        else:
            # Ответ по теме: поиск, подробный текст, картинки со страниц,
            # скриншот по просьбе (sakura_core/tg_share.py).
            from sakura_core.tg_share import share
            await share(query, bot=bot, master_id=master_id, device_id=device_id,
                        ask_gemini_fn=ask_gemini_fn, send_safe_fn=send_safe_fn)
    except Exception as e:
        log.error(f"voice->tg: {e}")
        await send_safe_fn(master_id, "Не получилось, Мастер.")


def split_tg(text: str) -> list[str]:
    """Split long text into chunks for Telegram (≤4096 chars each)."""
    limit = 4096
    if len(text) <= limit:
        return [text]
    chunks = []
    cur = ""
    for line in text.split("\n"):
        if len(cur) + len(line) + 1 < limit:
            cur = (cur + "\n" + line).strip()
        else:
            if cur:
                chunks.append(cur)
            cur = line
    if cur:
        chunks.append(cur)
    return chunks
