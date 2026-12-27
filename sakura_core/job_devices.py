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

ACTIONS = {"documents.search", "documents.fetch", "phone.dial", "phone.navigate", "pc.health",
           "phone.alarm", "phone.message", "phone.photo", "process.check"}
MAX_FILE = 512 * 1024
EXTENSIONS = {"md", "txt", "docx", "xlsx", "pptx", "csv"}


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


async def request(peer, action, arg, *, confirmed=False, nonce=None):
    if (not current(peer) or action not in peer.features
            or (action == "documents.fetch") != confirmed):
        return None
    key = "job_" + (nonce or uuid.uuid4().hex)
    if key in _pending:
        return None
    future = asyncio.get_running_loop().create_future()
    _pending[key] = peer, action, future
    try:
        async with asyncio.timeout(25 if action == "documents.search" else 10):
            await peer.socket.send(json.dumps({"type": "command", "id": key, "action": action,
                                               "arg": arg, "confirmed": confirmed}, ensure_ascii=False))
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
            and type(item.get("mtime")) is int and 0 <= item["mtime"] <= 253402300000)


def unpack(item, reply):
    doc = reply.get("document") if success(reply) else None
    if (not isinstance(doc, dict) or doc.get("name") != item["name"]
            or doc.get("size") != item["size"] or not isinstance(doc.get("data"), str)
            or len(doc["data"]) > 4 * ((MAX_FILE + 2) // 3)):
        raise ValueError("Нет документа")
    raw = base64.b64decode(doc["data"], validate=True)
    if len(raw) != item["size"] or hashlib.sha256(raw).hexdigest() != doc.get("sha256"):
        raise ValueError("Данные не совпадают")
    return raw
