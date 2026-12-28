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


def _next_steps(action, peer, values):
    """Используем объявленные функции того же сеанса. Ничего пробного не запускаем."""
    if action == "pc.check":
        if not values["folder"]:
            yield "Для поиска выбери доступную папку на ПК и переподключи Сакуру."
        elif not {"documents.recent", "documents.search", "documents.fetch"} <= peer.features:
            yield "Для ожидания свежей версии обнови и переподключи клиент ПК."
        else:
            yield "ПК поддерживает ожидание свежей версии файла."
        if not config.COMPUTER_USE or not values["windows"]:
            where = "на сервере" if not config.COMPUTER_USE else "в клиенте ПК"
            yield f"Для поиска вкладок проверь разрешение управления окнами {where}."
        return
    available = [label for key, label in (("phone.route", "маршруты"), ("phone.event", "черновики событий"),
                                          ("phone.ui", "шаги в приложениях")) if key in peer.features]
    if available:
        yield "Клиент поддерживает команды — " + ", ".join(available) + "."
    if not values["notifications"]:
        yield "Проверь уведомления и в Сакуре, и в настройках Android."
    elif values["calls"]:
        yield "Проба без набора — «Доверенные контакты» → «Проверить голос без звонка» в обновлённом приложении."
    if not {"phone.route", "phone.event"} <= peer.features:
        yield "Если команды нет в списке, проверь версию приложения и Android, затем переподключи телефон."


_PHONE_DETAILS = {
    "calendar": "Приложение календаря", "maps": "Приложение карт", "browser": "Браузер",
    "ui": "Служба и кнопка «Шаг Сакуры»", "voice": "Условия для голосового подтверждения",
}


async def _check(action, device, *, detailed=False):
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
    if detailed and action == "phone.check":
        for key, label in _PHONE_DETAILS.items():
            state = values.get(key)
            lines.append(label + (" — да" if state is True else " — нет" if state is False else " — нет данных"))
        if "phone.sendfile" in peer.features:
            lines.append("Доступна подготовка файла в приложении через /phone_sendfile.")
    if detailed and action == "pc.check" and "documents.source" in peer.features:
        for key, label in (("mail", "Сохранённые письма"), ("sync", "Локальные копии из облака")):
            state = values.get(key)
            if state is True:
                lines.append(f"{label} — папки доступны, попробуй /find_in {key} смета.")
            elif state is False:
                lines.append(f"{label} — проверь пути и права доступа в SAKURA_{key.upper()}_ROOTS.")
            else:
                lines.append(f"{label} — нет данных для /find_in {key}.")
    lines.extend(_next_steps(action, peer, values))
    return peer, "\n".join(lines)


async def inspect_pair(req, *, detailed=False):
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
    results = await asyncio.gather(_check("pc.check", pc, detailed=detailed),
                                   _check("phone.check", phone, detailed=detailed))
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
