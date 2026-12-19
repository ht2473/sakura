"""
capabilities.py — Динамический блок возможностей из живого статуса устройств.
"""

from datetime import datetime
from modules.device_manager import get_online_devices, load_devices, KNOWN_DEVICES

_STALE_SECONDS = 90


def _is_device_fresh(device_id: str, data=None) -> bool:
    if data is None:
        data = load_devices()
    dev = data["devices"].get(device_id)
    if not dev or not dev.get("online"):
        return False
    last_seen = dev.get("last_seen")
    if not last_seen:
        return False
    try:
        ts = datetime.strptime(last_seen, "%Y-%m-%d %H:%M:%S")
        return 0 <= (datetime.now() - ts).total_seconds() < _STALE_SECONDS
    except Exception:
        return False


def get_capabilities_block() -> str:
    try:
        from modules.presence_sync import get_active_device, is_pc
        snapshot = load_devices()
        online = [did for did in get_online_devices(snapshot) if _is_device_fresh(did, snapshot)]
        computers = [did for did in online if is_pc(did)]
        if online and not computers:
            return ("ЧТО ТЫ УМЕЕШЬ СЕЙЧАС\nМобильная связь доступна. "
                    "Руки ПК недоступны. Не обещай действий на компьютере.")
        if computers:
            active = get_active_device()
            device_id = active if active in computers else computers[0]
            device_name = KNOWN_DEVICES.get(device_id, {}).get("name", device_id)
            return (
                "ЧТО ТЫ УМЕЕШЬ СЕЙЧАС\n"
                f"Руки доступны: {device_name} ({device_id}) online.\n"
                "Можешь: запускать игры и приложения (Steam, Epic, Ubisoft Connect и ярлыки),\n"
                "открывать сайты, управлять музыкой (Яндекс Музыка), YouTube, браузером,\n"
                "громкостью, делать скриншоты.\n"
                "Не говори, что у тебя нет команды на запуск игр, когда ПК online.\n"
                "Команды выполняет отдельная система. О статусе действия говоришь только то,\n"
                "что указано в СТАТУС КОМАНДЫ — не выдумывай ни успех, ни отказ."
            )
        else:
            return (
                "ЧТО ТЫ УМЕЕШЬ СЕЙЧАС\n"
                "Руки недоступны: все устройства offline. "
                "Управлять компьютером сейчас не можешь — говоришь об этом честно, "
                "одним предложением, без извинений и без обещаний «попробую ещё раз»."
            )
    except Exception:
        return (
            "ЧТО ТЫ УМЕЕШЬ СЕЙЧАС\n"
            "Руки недоступны: все устройства offline. "
            "Управлять компьютером сейчас не можешь — говоришь об этом честно, "
            "одним предложением, без извинений и без обещаний «попробую ещё раз»."
        )
