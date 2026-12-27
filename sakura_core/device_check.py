"""Проверка возможностей без запроса имён, снимков, файлов, звонков или управления ОС."""
from __future__ import annotations

import asyncio

import config
from sakura_core import job_devices, owner_memory

_CHECKS = {
    "pc.check": {"folder": "Разрешённая папка", "text": "Файлы модели E5",
                 "visual": "Файлы модели CLIP", "windows": "Управление окнами на ПК"},
    "phone.check": {"folder": "Сохранённый доступ к папке", "notifications": "Уведомления",
                    "calls": "Настройка и права для звонков", "handoff": "Передача в приложения"},
}


async def _check(action, device):
    peers = job_devices.candidates(action, device)
    if not peers:
        return None, "нет подключения или требуется обновить клиент"
    if len(peers) != 1:
        return None, "несколько устройств, укажи пару через /devices_check @pc @phone"
    peer, = peers
    reply = await job_devices.request(peer, action, "")
    if not job_devices.success(reply) or not job_devices.current(peer):
        return None, "нет подтверждения, проверь соединение и паузу управления"
    values = reply.get("diagnostics")
    if not isinstance(values, dict) or any(type(values.get(k)) is not bool for k in _CHECKS[action]):
        return None, "клиент вернул неполную проверку"
    lines = [label + (" — да" if values[k] else " — нет") for k, label in _CHECKS[action].items()]
    return peer, "\n".join(lines)


async def inspect_pair(req):
    from sakura_core.errands import blocked

    owner = config.MASTER_ID
    if not owner or blocked():
        return "Проверка устройств приостановлена."
    profile = await owner_memory.read()
    pc, phone = req.target, req.arg
    if not pc and not phone and profile and not profile.paused:
        pc, phone = profile.pc, profile.phone
    if blocked() or owner != config.MASTER_ID:
        return "Проверка остановлена."
    results = await asyncio.gather(_check("pc.check", pc), _check("phone.check", phone))
    if blocked() or owner != config.MASTER_ID:
        return "Проверка остановлена."
    lines = []
    for label, (peer, text) in zip(("ПК", "Android"), results, strict=True):
        if peer and not job_devices.current(peer):
            text = "подключение изменилось, повтори проверку"
        lines.append(label + "\n" + text)
    lines.append("Управление окнами на сервере — " + ("да" if config.COMPUTER_USE else "нет"))
    lines.append("Проверены настройки. Для проверки результата нужны пробный поиск и действия на устройствах.")
    return "\n\n".join(lines)
