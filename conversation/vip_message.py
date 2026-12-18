"""Написать VIP-контакту (этап 5, 3/3). Строгий поиск контакта
по memory/users.json и обязательное подтверждение перед отправкой в Telegram."""

from __future__ import annotations

import json
import re
import time

from . import Reply

_VERBS = ("напиши", "напишите", "передай", "сообщи", "скажи")
_VIP_CONFIRM_TTL_S = 60.0
_pending_vip: dict | None = None


def _clear_pending_vip() -> None:
    global _pending_vip
    _pending_vip = None


def _get_pending_vip() -> dict | None:
    global _pending_vip
    if _pending_vip is not None and time.monotonic() > _pending_vip["until"]:
        _pending_vip = None
    return _pending_vip


def _name_matches(token: str, vip_name: str) -> bool:
    """Строгое совпадение имени VIP (точное или падежная форма для имён >= 4 букв)."""
    t = re.sub(r"[^а-яёa-z0-9]", "", token.lower())
    n = re.sub(r"[^а-яёa-z0-9]", "", vip_name.lower())
    if not t or not n:
        return False
    if t == n:
        return True
    # Падежи русских имён: «Диме» ↔ «Дима», «Ане» ↔ «Аня» (отличие <= 1–2 окончания при общей основе >= 3)
    if len(n) >= 4 and len(t) >= 4 and abs(len(t) - len(n)) <= 2:
        stem_len = max(3, len(n) - 1)
        if n[:stem_len] == t[:stem_len]:
            return True
    return False


def _find_vip(tokens: list[str]):
    """Ищет VIP по имени среди первых токенов после глагола. Возвращает (chat_id, name) или None."""
    try:
        with open("memory/users.json", encoding="utf-8") as fh:
            vips = json.load(fh).get("vip", {})
    except Exception:
        return None
    names = {info.get("name", "").lower(): cid
             for cid, info in vips.items() if info.get("name")}
    if not names:
        return None
    for tok in tokens:
        if len(tok) < 3:
            continue
        for vip_name, cid in names.items():
            if _name_matches(tok, vip_name):
                return cid, vip_name
    return None


def try_handle(text: str, ctx: dict) -> "Reply | None":
    global _pending_vip

    # 1. Проверяем подтверждение ожидающей отправки VIP
    pending = _get_pending_vip()
    if pending is not None:
        from sakura_core.session import check_confirmation
        verdict = check_confirmation(text)
        if verdict == "confirm":
            data = pending
            _pending_vip = None
            vip_id, vip_name, msg = data["vip_id"], data["vip_name"], data["msg"]
            if data.get("surface") == "tg":
                prompt = (
                    f"Напиши сообщение для {vip_name} от своего лица "
                    f"(ты — Сакура, ассистент Мастера). "
                    f"Мастер просит передать ему: {msg}\n"
                    f"Пиши в своей манере, обращайся к нему напрямую. "
                    f"Верни только текст сообщения, без пояснений."
                )
                return Reply(prompt=prompt, send_tg=(vip_id, None, vip_name))
            return Reply(text=f"Передала {vip_name.capitalize()}.",
                         send_tg=(vip_id, msg, vip_name))
        if verdict == "deny":
            _pending_vip = None
            return Reply(text="Хорошо, не отправляю.")
        # Другая фраза — сбрасываем ожидание и идём дальше
        _pending_vip = None

    words = [w for w in re.split(r"[\s,.:;!?]+", (text or "").lower()) if w]
    if not words or words[0] not in _VERBS:
        return None
    vip = _find_vip(words[1:3])  # имя должно идти сразу после глагола
    if not vip:
        return None
    vip_id, vip_name = vip

    m_conj = re.search(r"(?<!\w)(чтобы|что)(?!\w)", text, re.IGNORECASE)
    if m_conj:
        msg = text[m_conj.end():]
    else:
        msg = text
        for w in (*_VERBS, "сакура", vip_name):
            msg = re.sub(rf"(?<!\w){re.escape(w)}(?!\w)", " ", msg, flags=re.I)
    msg = " ".join(msg.split()).strip(" ,.")
    if not msg:
        return Reply(text=f"Что передать {vip_name.capitalize()}?")

    _pending_vip = {
        "vip_id": vip_id,
        "vip_name": vip_name,
        "msg": msg,
        "surface": ctx.get("surface"),
        "until": time.monotonic() + _VIP_CONFIRM_TTL_S,
    }
    return Reply(text=f"Отправить {vip_name.capitalize()} в Telegram: «{msg}»? Подтверди («да» или «нет»).")