"""desktop/core/file_receiver.py — безопасный приём файлов от VPS на Windows-клиент.

Защита:
- Белый список папок назначения: downloads (FILES_RECEIVE_DIR, по умолчанию ~/Downloads/Sakura),
  desktop, documents.
- Жёсткая санитизация имени файла: удаление путей, «..», недопустимых символов Windows
  (<>:"/\\|?*), управляющих и bidi-символов, защита от зарезервированных имён
  (CON, PRN, AUX, NUL, COM1..COM9, LPT1..LPT9).
- Проверка containment через Path.resolve().is_relative_to(allowed_base) и отказ при
  наличии символических ссылок/junction (desktop.core.control.files_safe._has_link).
- Обработка коллизий имён без перезаписи: file (1).ext, file (2).ext.
- Неблокирующее стриминговое скачивание чанками через asyncio.to_thread + urllib.request,
  сверка size_bytes и SHA-256, атомарная запись через .part -> os.replace.
- open_after_save разрешён только для неисполняемых файлов (блок EXEC_EXT).
"""

from __future__ import annotations

import asyncio
import base64
import hashlib
import logging
import os
import re
import urllib.request
from dataclasses import dataclass
from pathlib import Path
from typing import Any, Callable

from desktop.core.control.files_safe import EXEC_EXT, _has_link, forbidden_roots

log = logging.getLogger("sakura.file_receiver")

CHUNK_SIZE = 64 * 1024
MAX_DOWNLOAD_BYTES = 200 * 1024 * 1024
MAX_INLINE_BYTES = 2 * 1024 * 1024
ALLOWED_SUBDIRS = frozenset({"downloads", "desktop", "documents"})

_WINDOWS_RESERVED = frozenset(
    {"CON", "PRN", "AUX", "NUL"}
    | {f"COM{i}" for i in range(1, 10)}
    | {f"LPT{i}" for i in range(1, 10)}
)
_FORBIDDEN_CHARS_RE = re.compile(r'[\x00-\x1f\x7f\u202a-\u202e\u2066-\u2069<>:"/\\|?*]')
_TRAVERSAL_MARKERS = ("..",)


class FileReceiveError(ValueError):
    """Ошибка безопасности или целостности при приёме файла."""


@dataclass(frozen=True)
class ReceiveResult:
    ok: bool
    delivery_id: str
    final_path: str | None = None
    error: str | None = None
    size_bytes: int = 0
    sha256: str = ""

    def to_ack(self, device_id: str) -> dict[str, Any]:
        payload: dict[str, Any] = {
            "type": "delivery_ack",
            "device_id": device_id,
            "delivery_id": self.delivery_id,
            "ok": self.ok,
        }
        if self.final_path:
            payload["final_path"] = self.final_path
        if self.error:
            payload["error"] = self.error
        return payload


def sanitize_filename(raw_name: str, *, reject_traversal: bool = False) -> str:
    """Санитизирует имя файла для Windows.

    Если reject_traversal=True и передана попытка выхода из директории (.. / абсолютный путь),
    выбрасывает FileReceiveError; иначе безопасно извлекает только имя файла.
    """
    if not isinstance(raw_name, str) or not raw_name.strip():
        raise FileReceiveError("Пустое имя файла.")
    if reject_traversal:
        if raw_name.startswith(("/", "\\")) or re.match(r"^[A-Za-z]:", raw_name):
            raise FileReceiveError("Абсолютные пути запрещены.")
        parts = raw_name.replace("/", "\\").split("\\")
        if any(p in _TRAVERSAL_MARKERS for p in parts):
            raise FileReceiveError("Обнаружена попытка path traversal ('..').")

    base = re.split(r"[/\\]", raw_name)[-1]
    base = _FORBIDDEN_CHARS_RE.sub("_", base).strip(" .")
    base = base.replace("..", "_")
    if not base:
        base = "sakura_file"

    stem, dot, ext = base.rpartition(".")
    if not dot:
        stem, ext = base, ""
    if stem.upper().strip(" .") in _WINDOWS_RESERVED:
        stem = f"_{stem}"
    if ext:
        clean = f"{stem}.{ext}"
    else:
        clean = stem
    if len(clean) > 180:
        if ext:
            keep = max(1, 180 - len(ext) - 1)
            clean = f"{stem[:keep]}.{ext}"
        else:
            clean = clean[:180]
    return clean


def resolve_target_dir(
    subdir: str | None = "downloads",
    *,
    base_dir: str | Path | None = None,
    home_dir: str | Path | None = None,
) -> Path:
    """Возвращает разрешённую директорию сохранения по белому списку алиасов."""
    key = (subdir or "downloads").strip().lower()
    if key not in ALLOWED_SUBDIRS:
        key = "downloads"

    if base_dir is not None:
        # Явно заданная базовая папка (например, в тестах или FILES_RECEIVE_DIR)
        root = Path(base_dir)
        target = root if key == "downloads" else root / key
    else:
        from desktop.core import config as client_cfg

        home = Path(home_dir) if home_dir is not None else Path.home()
        if key == "desktop":
            target = home / "Desktop" / "Sakura"
        elif key == "documents":
            target = home / "Documents" / "Sakura"
        else:
            configured = getattr(client_cfg, "FILES_RECEIVE_DIR", "") or ""
            target = Path(configured) if configured else (home / "Downloads" / "Sakura")

    resolved = target.resolve()
    if _has_link(str(target)) if target.exists() else False:
        raise FileReceiveError("Целевая папка проходит через символическую ссылку.")
    if base_dir is None:
        for bad in forbidden_roots():
            try:
                if resolved.is_relative_to(Path(bad).resolve()):
                    raise FileReceiveError("Запрещённая системная папка.")
            except OSError:
                continue
    return resolved


def resolve_safe_destination(
    allowed_base: Path,
    raw_filename: str,
    *,
    reject_traversal: bool = True,
) -> Path:
    """Строит безопасный путь с проверкой containment и защитой от коллизий имён."""
    base_resolved = allowed_base.resolve()
    safe_name = sanitize_filename(raw_filename, reject_traversal=reject_traversal)
    candidate = (base_resolved / safe_name).resolve()
    if not candidate.is_relative_to(base_resolved):
        raise FileReceiveError("Путь выходит за пределы разрешённой папки.")

    if not candidate.exists():
        return candidate

    stem, dot, ext = safe_name.rpartition(".")
    if not dot:
        stem, ext = safe_name, ""
    for idx in range(1, 10000):
        numbered = f"{stem} ({idx}).{ext}" if dot else f"{stem} ({idx})"
        alt = (base_resolved / numbered).resolve()
        if not alt.is_relative_to(base_resolved):
            raise FileReceiveError("Путь выходит за пределы разрешённой папки.")
        if not alt.exists():
            return alt
    raise FileReceiveError("Слишком много файлов с таким именем.")


def _stream_download_to_part(
    download_url: str,
    part_path: Path,
    *,
    expected_size: int | None,
    expected_sha256: str,
    timeout: float = 60.0,
) -> tuple[int, str]:
    if not download_url.startswith(("http://", "https://")):
        raise FileReceiveError("Недопустимый URL для скачивания.")
    hasher = hashlib.sha256()
    total = 0
    req = urllib.request.Request(download_url, headers={"User-Agent": "SakuraDesktop/2"})
    with urllib.request.urlopen(req, timeout=timeout) as resp:  # noqa: S310
        with open(part_path, "wb") as out:
            while True:
                chunk = resp.read(CHUNK_SIZE)
                if not chunk:
                    break
                total += len(chunk)
                if total > MAX_DOWNLOAD_BYTES:
                    raise FileReceiveError("Превышен максимальный допустимый размер загрузки.")
                hasher.update(chunk)
                out.write(chunk)
            out.flush()
            os.fsync(out.fileno())
    digest = hasher.hexdigest()
    if expected_size is not None and expected_size > 0 and total != expected_size:
        raise FileReceiveError(f"Несовпадение размера файла ({total} != {expected_size}).")
    if expected_sha256 and digest.lower() != expected_sha256.lower():
        raise FileReceiveError("Несовпадение контрольной суммы SHA-256.")
    return total, digest


def _write_inline_to_part(
    content_b64: str,
    part_path: Path,
    *,
    expected_size: int | None,
    expected_sha256: str,
) -> tuple[int, str]:
    try:
        raw = base64.b64decode(content_b64.encode("ascii"), validate=True)
    except Exception as exc:
        raise FileReceiveError("Невалидное inline-содержимое (base64).") from exc
    if len(raw) > MAX_INLINE_BYTES:
        raise FileReceiveError("Inline-файл превышает допустимый размер.")
    digest = hashlib.sha256(raw).hexdigest()
    if expected_size is not None and expected_size > 0 and len(raw) != expected_size:
        raise FileReceiveError(f"Несовпадение размера файла ({len(raw)} != {expected_size}).")
    if expected_sha256 and digest.lower() != expected_sha256.lower():
        raise FileReceiveError("Несовпадение контрольной суммы SHA-256.")
    with open(part_path, "wb") as out:
        out.write(raw)
        out.flush()
        os.fsync(out.fileno())
    return len(raw), digest


def _receive_sync(
    data: dict[str, Any],
    *,
    base_dir: str | Path | None = None,
    home_dir: str | Path | None = None,
    open_fn: Callable[[str], Any] | None = None,
    notify_fn: Callable[[str, str], Any] | None = None,
    download_fn: Callable[..., tuple[int, str]] | None = None,
) -> ReceiveResult:
    delivery_id = str(data.get("delivery_id") or "").strip()
    raw_filename = str(data.get("filename") or "")
    target_subdir = str(data.get("target_subdir") or "downloads")
    expected_sha = str(data.get("sha256") or "").strip()
    expected_size_raw = data.get("size_bytes")
    expected_size = int(expected_size_raw) if expected_size_raw is not None else None
    download_url = str(data.get("download_url") or "").strip()
    content_b64 = data.get("content_b64")
    open_after_save = bool(data.get("open_after_save"))

    if not delivery_id:
        return ReceiveResult(ok=False, delivery_id="", error="Отсутствует delivery_id.")

    part_path: Path | None = None
    try:
        allowed_dir = resolve_target_dir(target_subdir, base_dir=base_dir, home_dir=home_dir)
        allowed_dir.mkdir(parents=True, exist_ok=True)
        dest = resolve_safe_destination(allowed_dir, raw_filename, reject_traversal=True)
        part_path = dest.with_name(f".{dest.name}.{delivery_id[:8]}.part")

        if download_url:
            dl = download_fn or _stream_download_to_part
            size, digest = dl(
                download_url,
                part_path,
                expected_size=expected_size,
                expected_sha256=expected_sha,
            )
        elif isinstance(content_b64, str) and content_b64:
            size, digest = _write_inline_to_part(
                content_b64,
                part_path,
                expected_size=expected_size,
                expected_sha256=expected_sha,
            )
        else:
            raise FileReceiveError("Нет ни download_url, ни content_b64.")

        # Перепроверяем коллизию непосредственно перед атомарной заменой
        if dest.exists():
            dest = resolve_safe_destination(allowed_dir, raw_filename, reject_traversal=True)
        os.replace(part_path, dest)
        part_path = None

        if notify_fn is not None:
            try:
                notify_fn("Сакура — получен файл", f"{dest.name} ({size} байт)")
            except Exception:
                pass

        if open_after_save:
            ext = dest.suffix.lower()
            if ext in EXEC_EXT:
                log.warning("[file_receiver] автооткрытие опасного расширения %s заблокировано", ext)
            else:
                opener = open_fn or getattr(os, "startfile", None)
                if opener is not None:
                    try:
                        opener(str(dest))
                    except Exception as exc:
                        log.warning("[file_receiver] не удалось открыть %s: %s", dest, exc)

        return ReceiveResult(
            ok=True,
            delivery_id=delivery_id,
            final_path=str(dest),
            size_bytes=size,
            sha256=digest,
        )
    except Exception as exc:
        if part_path is not None:
            try:
                if part_path.exists():
                    part_path.unlink()
            except OSError:
                pass
        log.warning("[file_receiver] delivery_id=%s ошибка: %s", delivery_id, exc)
        return ReceiveResult(ok=False, delivery_id=delivery_id, error=str(exc))


async def receive_file(
    data: dict[str, Any],
    *,
    base_dir: str | Path | None = None,
    home_dir: str | Path | None = None,
    open_fn: Callable[[str], Any] | None = None,
    notify_fn: Callable[[str, str], Any] | None = None,
    download_fn: Callable[..., tuple[int, str]] | None = None,
) -> ReceiveResult:
    """Неблокирующий приём файла: скачивание/проверка/запись выполняются в рабочем потоке."""
    return await asyncio.to_thread(
        _receive_sync,
        data,
        base_dir=base_dir,
        home_dir=home_dir,
        open_fn=open_fn,
        notify_fn=notify_fn,
        download_fn=download_fn,
    )
