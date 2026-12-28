"""Поручения только между текущими защищёнными соединениями владельца."""
from __future__ import annotations

import asyncio
import base64
import hashlib
import json
import re
import uuid
from dataclasses import dataclass, field

import modules.state as st
from modules.ws_auth import is_master_device

FETCH = {"documents.fetch", "documents.fetch_part"}
ACTIONS = FETCH | {"documents.search", "documents.semantic", "phone.dial", "phone.navigate", "pc.health", "pc.pair",
                   "pc.check", "phone.check", "documents.recent", "documents.source", "phone.event_place",
                   "phone.search", "phone.share", "phone.note", "phone.ui", "phone.mail", "phone.route", "phone.event",
                   "phone.alarm", "phone.message", "phone.photo", "process.check", "phone.app", "phone.sendfile",
                   "phone.volume", "phone.media", "phone.settings", "phone.timer", "phone.file", "phone.calendar"}
CHUNK_SIZE = 512 * 1024
MAX_FILE = 8 * 1024**2
IMAGES = {"png", "jpg", "jpeg", "webp"}
EXTENSIONS = IMAGES | {"md", "txt", "docx", "xlsx", "pptx", "csv", "pdf"}


@dataclass(frozen=True)
class Peer:
    device: str
    socket: object
    features: frozenset[str]
    session: str = field(default_factory=lambda: uuid.uuid4().hex)


_peers: dict[str, Peer] = {}
_pending: dict[str, tuple[Peer, str, asyncio.Future]] = {}


def trusted(device, socket):
    return (socket is not None and getattr(socket, "secure", False) is True
            and st.connected_devices.get(device) is socket and is_master_device(device))


def register(device, socket, features):
    forget(device)
    if trusted(device, socket) and isinstance(features, list):
        enabled = frozenset(f for f in features if isinstance(f, str) and f in ACTIONS)
        if enabled:
            _peers[device] = Peer(device, socket, enabled)


def forget(device):
    _peers.pop(device, None)


def current(peer):
    return _peers.get(peer.device) is peer and trusted(peer.device, peer.socket)


def candidates(action, device=None):
    return [p for p in _peers.values() if action in p.features and current(p)
            and (not device or device == p.device)]


def accept(socket, data):
    """Поздние ответы не должны попасть в общий журнал команд."""
    key = data.get("id")
    if not isinstance(key, str) or not key.startswith("job_"):
        return False
    if key in _pending:
        peer, action, future = _pending[key]
        if (socket is peer.socket and current(peer) and data.get("device_id") == peer.device
                and data.get("action") == action and not future.done()):
            future.set_result(data)
    return True


async def request(peer, action, arg, *, confirmed=False, nonce=None, allow_quick=False):
    if (not current(peer) or action not in peer.features
            or (action in FETCH) is not confirmed):
        return None
    key = "job_" + (nonce or uuid.uuid4().hex)
    if key in _pending:
        return None
    future = asyncio.get_running_loop().create_future()
    _pending[key] = peer, action, future
    try:
        async with asyncio.timeout({"documents.search": 30, "documents.recent": 30, "documents.source": 30,
                                    "documents.semantic": 60}.get(action, 10)):
            payload = {"type": "command", "id": key, "action": action, "arg": arg, "confirmed": confirmed}
            if allow_quick is True and action in ("phone.volume", "phone.media", "phone.app"):
                payload["allow_quick"] = True
            await peer.socket.send(json.dumps(payload, ensure_ascii=False))
            result = await future
            if current(peer):
                return result
    except Exception:  # noqa: BLE001 — разные реализации WebSocket, повторять нельзя
        # Не журналируем сообщения транспорта: в них бывает содержимое документа.
        return None
    finally:
        _pending.pop(key, None)


def success(data):
    return bool(data and data.get("status") == "done" and data.get("ok") is True)


def valid_offer(item):
    if not isinstance(item, dict):
        return False
    name = item.get("name")
    return (isinstance(name, str) and 1 < len(name) <= 160
            and name.rpartition(".")[2].lower() in EXTENSIONS
            and "." in name and not name.startswith(".")
            and name.isprintable() and not re.search(r"[\\/:]", name)
            and isinstance(item.get("token"), str)
            and re.fullmatch(r"[a-f0-9]{32}", item["token"]) is not None
            and type(item.get("size")) is int and 0 < item["size"] <= MAX_FILE
            and type(item.get("mtime")) is int and 0 <= item["mtime"] <= 253402300000
            and ("taken" not in item or (type(item["taken"]) is int and 0 <= item["taken"] <= 253402300000)))


def _decode(item, doc, offset):
    if (not isinstance(doc, dict) or doc.get("name") != item["name"]
            or type(doc.get("size")) is not int or doc["size"] != item["size"]
            or not isinstance(doc.get("data"), str)
            or len(doc["data"]) > 4 * ((CHUNK_SIZE + 2) // 3)):
        raise ValueError("Нет документа")
    if item["size"] > CHUNK_SIZE and (type(doc.get("offset")) is not int or doc["offset"] != offset):
        raise ValueError("Нарушена последовательность блоков")
    raw = base64.b64decode(doc["data"], validate=True)
    if len(raw) != min(CHUNK_SIZE, item["size"] - offset):
        raise ValueError("Неверная длина блока")
    return raw


async def download(peer, item, *, allowed, ocr=False):
    """Маленькие документы по старому протоколу. Каждый следующий блок запрашиваем отдельно."""
    split = item["size"] > CHUNK_SIZE
    action = "documents.fetch_part" if split else "documents.fetch"
    data = bytearray()
    digest = None
    for offset in range(0, item["size"], CHUNK_SIZE):
        if not allowed():
            raise ValueError("Передача остановлена")
        arg = item["token"] + (f":{offset}" if split else "")
        if ocr and not offset:
            arg += ":ocr"
        reply = await request(peer, action, arg, confirmed=True)
        if not allowed() or not success(reply):
            raise ValueError("Передача прервана")
        doc = reply.get("document")
        if ocr:
            if (not isinstance(doc, dict) or doc.get("name") != item["name"] or doc.get("size") != item["size"]
                    or "data" in doc or not isinstance(doc.get("preview_text"), str)):
                raise ValueError("Нет текста снимка")
            preview = doc["preview_text"]
            if (not 0 < len(preview) <= 10000 or not preview.strip()
                    or hashlib.sha256(preview.encode()).hexdigest() != doc.get("preview_sha256")):
                raise ValueError("Не удалось проверить текст")
            return preview.encode("utf-8-sig")
        data.extend(_decode(item, doc, offset))
        if not offset:
            digest = doc.get("sha256")
            if not isinstance(digest, str) or not re.fullmatch("[0-9a-f]{64}", digest):
                raise ValueError("Нет контрольной суммы")
        elif doc.get("sha256") != digest:
            raise ValueError("Файл изменился")
    if hashlib.sha256(data).hexdigest() != digest:
        raise ValueError("Данные не совпадают")
    return bytes(data)
