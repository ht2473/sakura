"""Реестр устройств и маршрутизатор кросс-девайсной доставки файлов.

Опирается на существующие modules/device_manager.py, modules/state.py (connected_devices),
sakura_core/proto_devices.py и adapters/telegram.py.

Ключевые гарантии:
- Одноразовый download_token выпускается строго в момент фактической отправки
  (direct send или flush_pending_for_device), а не при постановке в Offline Queue.
- При реконнекте подбираются как pending, так и зависшие sending (старше 3 мин).
- handle_ack проверяет, что delivery_id действительно адресован device_id отправителя.
- Для файлов <= ARTIFACTS_INLINE_MAX_BYTES при пустом ARTIFACTS_PUBLIC_URL используется
  inline base64 fallback, чтобы доставка на ПК работала и без настроенного Caddy.
"""

from __future__ import annotations

import asyncio
import base64
import io
import json
import logging
import zipfile
from dataclasses import dataclass
from typing import Any, Callable, Optional

import config
from sakura_core.artifact_store import ArtifactRecord, ArtifactStore, DeliveryRecord, get_store

log = logging.getLogger("sakura.delivery")

ALLOWED_FOLDERS = frozenset({"downloads", "desktop", "documents"})
_FOLDER_ALIASES = {
    "загрузки": "downloads",
    "downloads": "downloads",
    "рабочий стол": "desktop",
    "desktop": "desktop",
    "документы": "documents",
    "documents": "documents",
}

_TG_ALIASES = frozenset({"telegram", "tg", "телеграм", "тг", "current_chat"})
_PC_ALIASES = frozenset({"pc", "windows", "пк", "комп", "компьютер", "desktop"})
_ALL_ALIASES = frozenset({"all", "все", "оба", "везде"})


@dataclass(frozen=True)
class DeviceEntry:
    device_id: str
    device_type: str
    name: str
    aliases: tuple[str, ...]
    is_online: bool
    last_seen: str | None = None

    def to_dict(self) -> dict[str, Any]:
        return {
            "device_id": self.device_id,
            "device_type": self.device_type,
            "name": self.name,
            "aliases": list(self.aliases),
            "is_online": self.is_online,
            "last_seen": self.last_seen,
        }


def normalize_folder(folder: str | None) -> str:
    key = (folder or "downloads").strip().lower()
    mapped = _FOLDER_ALIASES.get(key, key)
    return mapped if mapped in ALLOWED_FOLDERS else "downloads"


def _default_connected() -> dict[str, Any]:
    from modules.state import connected_devices

    return connected_devices


def _default_list_devices(connected: dict[str, Any]) -> list[DeviceEntry]:
    from modules.device_manager import KNOWN_DEVICES, load_devices

    entries: list[DeviceEntry] = [
        DeviceEntry(
            device_id="telegram",
            device_type="telegram",
            name="Telegram",
            aliases=("tg", "current_chat", "телеграм", "тг"),
            is_online=True,
        )
    ]
    try:
        data = load_devices()
        dev_map = data.get("devices") or {}
    except Exception:
        dev_map = {}

    seen: set[str] = {"telegram"}
    all_ids = list(KNOWN_DEVICES.keys()) + [k for k in dev_map.keys() if k not in KNOWN_DEVICES]
    for k in connected.keys():
        if k not in all_ids:
            all_ids.append(k)

    for did in all_ids:
        if did in seen:
            continue
        seen.add(did)
        meta = KNOWN_DEVICES.get(did) or {}
        state = dev_map.get(did) or {}
        dtype = str(meta.get("type") or "pc")
        name = str(meta.get("name") or did)
        aliases: list[str] = []
        if did == "pc":
            aliases.extend(("windows", "пк", "комп", "компьютер"))
        elif did == "laptop":
            aliases.extend(("ноут", "ноутбук"))
        elif did == "mostech":
            aliases.extend(("рабочий ноутбук", "мос тех", "мостех"))
        elif did == "phone":
            aliases.extend(("телефон", "android"))
        is_online = did in connected or (dtype == "telegram")
        entries.append(DeviceEntry(
            device_id=did,
            device_type=dtype,
            name=name,
            aliases=tuple(aliases),
            is_online=is_online,
            last_seen=state.get("last_seen"),
        ))
    return entries


class DeliveryRouter:
    def __init__(
        self,
        *,
        store: Optional[ArtifactStore] = None,
        connected_fn: Optional[Callable[[], dict[str, Any]]] = None,
        devices_fn: Optional[Callable[[dict[str, Any]], list[DeviceEntry]]] = None,
        bot_provider: Optional[Callable[[], Any]] = None,
        public_url: Optional[str] = None,
        inline_max_bytes: Optional[int] = None,
        tg_max_bytes: Optional[int] = None,
        token_ttl_s: Optional[int] = None,
    ) -> None:
        self._store = store
        self._connected_fn = connected_fn or _default_connected
        self._devices_fn = devices_fn or _default_list_devices
        self._bot_provider = bot_provider
        self._public_url = public_url
        self._inline_max_bytes = inline_max_bytes
        self._tg_max_bytes = tg_max_bytes
        self._token_ttl_s = token_ttl_s

    @property
    def store(self) -> ArtifactStore:
        return self._store if self._store is not None else get_store()

    def _get_public_url(self) -> str:
        val = self._public_url if self._public_url is not None else getattr(config, "ARTIFACTS_PUBLIC_URL", "")
        return (val or "").strip().rstrip("/")

    def _get_inline_max(self) -> int:
        if self._inline_max_bytes is not None:
            return int(self._inline_max_bytes)
        return int(getattr(config, "ARTIFACTS_INLINE_MAX_BYTES", 2 * 1024 * 1024))

    def _get_tg_max(self) -> int:
        if self._tg_max_bytes is not None:
            return int(self._tg_max_bytes)
        return int(getattr(config, "TELEGRAM_MAX_DOC_BYTES", 50 * 1024 * 1024))

    def _get_bot(self):
        if self._bot_provider is not None:
            return self._bot_provider()
        from adapters.telegram import bot

        return bot

    def list_devices(self) -> list[DeviceEntry]:
        return self._devices_fn(self._connected_fn())

    def _resolve_targets(self, targets: str | list[str] | tuple[str, ...]) -> list[str]:
        if isinstance(targets, str):
            raw_list = [targets]
        else:
            raw_list = [str(t) for t in targets if t]
        if not raw_list:
            return ["telegram"]

        devices = self.list_devices()
        by_id = {d.device_id.lower(): d for d in devices}
        resolved: list[str] = []

        def _add(did: str) -> None:
            if did not in resolved:
                resolved.append(did)

        for raw in raw_list:
            key = raw.strip().lower()
            if not key:
                continue
            if key in _TG_ALIASES:
                _add("telegram")
                continue
            if key in _ALL_ALIASES:
                _add("telegram")
                pcs = [d for d in devices if d.device_type in ("pc", "laptop")]
                online_pcs = [d for d in pcs if d.is_online]
                if online_pcs:
                    for d in online_pcs:
                        _add(d.device_id)
                elif pcs:
                    _add(pcs[0].device_id)
                continue
            if key in _PC_ALIASES:
                # Предпочитаем онлайн pc/laptop; если все оффлайн — ставим в очередь на 'pc' (или первый pc/laptop).
                pcs = [d for d in devices if d.device_type in ("pc", "laptop")]
                online_pcs = [d for d in pcs if d.is_online]
                if key == "pc" and "pc" in by_id and by_id["pc"].is_online:
                    _add("pc")
                elif online_pcs:
                    _add(online_pcs[0].device_id)
                elif "pc" in by_id:
                    _add("pc")
                elif pcs:
                    _add(pcs[0].device_id)
                else:
                    _add("pc")
                continue
            if key in by_id:
                _add(by_id[key].device_id)
                continue
            matched = next((d for d in devices if key in {a.lower() for a in d.aliases}), None)
            if matched is not None:
                _add(matched.device_id)
            else:
                _add(raw.strip())
        return resolved or ["telegram"]

    async def deliver(
        self,
        artifact: ArtifactRecord,
        targets: str | list[str] | tuple[str, ...],
        *,
        chat_id: str | int | None = None,
        target_folder: str = "downloads",
        open_after_save: bool = False,
        caption: str | None = None,
    ) -> dict[str, dict[str, Any]]:
        norm_folder = normalize_folder(target_folder)
        target_ids = self._resolve_targets(targets)
        tasks = [
            self._deliver_one(
                artifact,
                tid,
                chat_id=chat_id,
                target_folder=norm_folder,
                open_after_save=open_after_save,
                caption=caption,
            )
            for tid in target_ids
        ]
        results = await asyncio.gather(*tasks, return_exceptions=True)
        out: dict[str, dict[str, Any]] = {}
        for tid, res in zip(target_ids, results):
            if isinstance(res, Exception):
                log.warning("[delivery] %s -> %s error: %s", artifact.file_id, tid, res)
                out[tid] = {"status": "failed", "error": f"{type(res).__name__}: {res}"}
            else:
                out[tid] = res
        return out

    async def _deliver_one(
        self,
        artifact: ArtifactRecord,
        target_device: str,
        *,
        chat_id: str | int | None = None,
        target_folder: str = "downloads",
        open_after_save: bool = False,
        caption: str | None = None,
    ) -> dict[str, Any]:
        if target_device == "telegram":
            return await self._deliver_telegram(artifact, chat_id=chat_id, caption=caption)
        return await self._deliver_device(
            artifact,
            target_device,
            target_folder=target_folder,
            open_after_save=open_after_save,
        )

    async def _deliver_telegram(
        self,
        artifact: ArtifactRecord,
        *,
        chat_id: str | int | None = None,
        caption: str | None = None,
    ) -> dict[str, Any]:
        target_chat = int(chat_id) if chat_id is not None and str(chat_id).lstrip("-").isdigit() else int(config.MASTER_ID)
        bot = self._get_bot()
        max_bytes = self._get_tg_max()
        raw = await asyncio.to_thread(self.store.read_bytes, artifact)
        send_bytes = raw
        send_name = artifact.filename
        note = caption or (artifact.description[:900] if artifact.description else None)

        if len(send_bytes) > max_bytes:
            # Пробуем сжать в ZIP, если ещё не архив
            if artifact.fmt != "zip":
                zbuf = io.BytesIO()
                with zipfile.ZipFile(zbuf, "w", compression=zipfile.ZIP_DEFLATED) as zf:
                    zf.writestr(artifact.filename, raw)
                compressed = zbuf.getvalue()
                if len(compressed) <= max_bytes:
                    send_bytes = compressed
                    send_name = f"{artifact.filename}.zip"
                    note = (f"{note}\n" if note else "") + "Упаковано в ZIP для лимита Telegram (50 МБ)."
                else:
                    return await self._telegram_fallback_link(bot, target_chat, artifact, note)
            else:
                return await self._telegram_fallback_link(bot, target_chat, artifact, note)

        from aiogram.types import BufferedInputFile

        await asyncio.wait_for(
            bot.send_document(
                target_chat,
                BufferedInputFile(send_bytes, filename=send_name),
                caption=note or None,
            ),
            timeout=30.0,
        )
        return {
            "status": "delivered",
            "channel": "telegram",
            "chat_id": target_chat,
            "filename": send_name,
            "size_bytes": len(send_bytes),
        }

    async def _telegram_fallback_link(
        self,
        bot,
        target_chat: int,
        artifact: ArtifactRecord,
        note: str | None,
    ) -> dict[str, Any]:
        pub = self._get_public_url()
        if pub:
            token = self.store.issue_download_token(artifact.file_id, ttl_s=self._token_ttl_s)
            url = f"{pub}/artifacts/download/{token}"
            msg = (
                f"Файл «{artifact.filename}» ({artifact.size_bytes // (1024 * 1024)} МБ) превышает лимит Telegram (50 МБ).\n"
                f"{note + chr(10) if note else ''}"
                f"Одноразовая ссылка для скачивания: {url}"
            )
            await bot.send_message(target_chat, msg)
            return {"status": "delivered", "channel": "telegram", "via": "download_link", "url": url}
        return {
            "status": "failed",
            "channel": "telegram",
            "error": "Файл превышает лимит Telegram (50 МБ), а ARTIFACTS_PUBLIC_URL не задан.",
        }

    async def _deliver_device(
        self,
        artifact: ArtifactRecord,
        target_device: str,
        *,
        target_folder: str = "downloads",
        open_after_save: bool = False,
    ) -> dict[str, Any]:
        ws = self._connected_fn().get(target_device)
        if ws is None:
            # Ставим в Offline Queue БЕЗ генерации download_token — токен выпустим при отправке!
            delivery = self.store.create_delivery(
                file_id=artifact.file_id,
                target_device=target_device,
                target_folder=target_folder,
                open_after_save=open_after_save,
                status="pending",
            )
            return {
                "status": "queued_offline",
                "delivery_id": delivery.delivery_id,
                "device_id": target_device,
                "message": f"Устройство {target_device} сейчас не в сети — файл поставлен в очередь и придёт после подключения.",
            }

        delivery = self.store.create_delivery(
            file_id=artifact.file_id,
            target_device=target_device,
            target_folder=target_folder,
            open_after_save=open_after_save,
            status="sending",
        )
        return await self._push_delivery_ws(artifact, delivery, ws)

    async def _push_delivery_ws(
        self,
        artifact: ArtifactRecord,
        delivery: DeliveryRecord,
        ws,
    ) -> dict[str, Any]:
        pub = self._get_public_url()
        payload: dict[str, Any] = {
            "type": "deliver_file",
            "delivery_id": delivery.delivery_id,
            "file_id": artifact.file_id,
            "filename": artifact.filename,
            "format": artifact.fmt,
            "mime_type": artifact.mime_type,
            "size_bytes": artifact.size_bytes,
            "sha256": artifact.sha256,
            "target_subdir": delivery.target_folder,
            "open_after_save": delivery.open_after_save,
        }
        if pub:
            # Токен генерируется строго в момент фактической отправки!
            token = self.store.issue_download_token(
                artifact.file_id,
                delivery_id=delivery.delivery_id,
                ttl_s=self._token_ttl_s,
            )
            payload["download_url"] = f"{pub}/artifacts/download/{token}"
            via = "http"
        elif artifact.size_bytes <= self._get_inline_max():
            raw = await asyncio.to_thread(self.store.read_bytes, artifact)
            payload["content_b64"] = base64.b64encode(raw).decode("ascii")
            via = "inline"
        else:
            self.store.update_delivery(
                delivery.delivery_id,
                status="failed",
                error="Файл больше лимита inline fallback, а ARTIFACTS_PUBLIC_URL не задан.",
            )
            return {
                "status": "failed",
                "delivery_id": delivery.delivery_id,
                "device_id": delivery.target_device,
                "error": "Файл слишком большой для inline-отправки, а ARTIFACTS_PUBLIC_URL не задан.",
            }

        try:
            self.store.update_delivery(delivery.delivery_id, status="sending")
            await ws.send(json.dumps(payload, ensure_ascii=False))
        except Exception as exc:
            # Откатываем в pending, чтобы реконнект автоматически дослал файл
            self.store.update_delivery(delivery.delivery_id, status="pending", error=str(exc))
            log.warning("[delivery] не удалось отправить %s на %s: %s", delivery.delivery_id, delivery.target_device, exc)
            return {
                "status": "queued_offline",
                "delivery_id": delivery.delivery_id,
                "device_id": delivery.target_device,
                "message": "Соединение прервалось — файл остался в очереди на повторную доставку.",
            }

        return {
            "status": "sending",
            "via": via,
            "delivery_id": delivery.delivery_id,
            "device_id": delivery.target_device,
            "target_folder": delivery.target_folder,
            "message": f"Отправлено на {delivery.target_device} (ожидаю подтверждения сохранения).",
        }

    def handle_ack(self, device_id: str | None, data: dict[str, Any]) -> bool:
        """Безопасная обработка delivery_ack с проверкой владельца delivery_id."""
        delivery_id = str(data.get("delivery_id") or "").strip()
        if not delivery_id or not device_id:
            return False
        delivery = self.store.get_delivery(delivery_id)
        if delivery is None:
            log.warning("[delivery] ack для неизвестного delivery_id=%s от %s", delivery_id, device_id)
            return False
        if delivery.target_device != device_id:
            log.warning(
                "[delivery] отклонён ack от %s для %s (владелец: %s)",
                device_id, delivery_id, delivery.target_device,
            )
            return False
        ok = bool(data.get("ok"))
        final_path = str(data.get("final_path") or "").strip() or None
        error = str(data.get("error") or "").strip() or None
        new_status = "delivered" if ok else "failed"
        self.store.update_delivery(delivery_id, status=new_status, final_path=final_path, error=error)
        log.info("[delivery] ack %s device=%s status=%s path=%s", delivery_id, device_id, new_status, final_path)
        return True

    async def flush_pending_for_device(self, device_id: str, websocket) -> int:
        """Отправляет все pending и зависшие sending задачи для подключившегося устройства."""
        if not device_id or websocket is None:
            return 0
        pending = self.store.pending_for_device(device_id)
        if not pending:
            return 0
        sent = 0
        for delivery in pending:
            artifact = self.store.get(delivery.file_id)
            if artifact is None:
                self.store.update_delivery(delivery.delivery_id, status="failed", error="Артефакт истёк или удалён.")
                continue
            res = await self._push_delivery_ws(artifact, delivery, websocket)
            if res.get("status") == "sending":
                sent += 1
        if sent:
            log.info("[delivery] дослано из очереди на %s: %d", device_id, sent)
        return sent


_default_router: Optional[DeliveryRouter] = None


def get_router() -> DeliveryRouter:
    global _default_router
    if _default_router is None:
        _default_router = DeliveryRouter()
    return _default_router


def set_router(router: Optional[DeliveryRouter]) -> None:
    global _default_router
    _default_router = router
