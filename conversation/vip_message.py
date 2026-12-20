"""Написать контакту (пересобрано поверх sakura_core/message_requests.py).

Сохраняет совместимость со старыми именами (_clear_pending_vip, _get_pending_vip,
_name_matches, _find_vip, try_handle) и делегирует всю логику в единый модуль
sakura_core.message_requests.
"""

from __future__ import annotations

import json

from sakura_core import message_requests as _mr


def _clear_pending_vip() -> None:
    _mr.clear_pending()


def _get_pending_vip():
    return _mr.get_pending()


def _name_matches(token: str, vip_name: str) -> bool:
    return _mr.name_match_score(token, vip_name) >= 2


def _find_vip(tokens: list[str]):
    """Совместимый поиск контакта по списку токенов. Возвращает (chat_id, name) или None."""
    try:
        from modules.users import USERS_FILE
        with open(USERS_FILE, encoding="utf-8") as fh:
            vips = json.load(fh).get("vip", {})
    except Exception:
        vips = {}
    if vips:
        contacts = [
            {"user_id": int(cid), "name": info.get("name", ""), "role": "vip", "note": info.get("note", "")}
            for cid, info in vips.items() if str(cid).isdigit() and info.get("name")
        ]
    else:
        contacts = _mr._load_contacts()
    cands, _ = _mr._match_contact_in_text(" ".join(tokens), contacts)
    if not cands:
        return None
    return str(cands[0]["user_id"]), cands[0]["name"].lower()


def try_handle(text: str, ctx: dict):
    return _mr.try_handle_message_request(text, surface=(ctx or {}).get("surface"))
