"""Проверки носителя перед открытием локальных моделей."""
import ctypes
import os
from pathlib import Path


def is_local_drive(path: Path) -> bool:
    if not path.is_absolute() or str(path).startswith(("\\\\", "//")):
        return False
    if os.name != "nt":
        return True
    # Не открывать и сетевые ресурсы, подключённые как буква диска.
    # DRIVE_REMOVABLE, DRIVE_FIXED, DRIVE_RAMDISK.
    return ctypes.windll.kernel32.GetDriveTypeW(path.anchor) in (2, 3, 6)
