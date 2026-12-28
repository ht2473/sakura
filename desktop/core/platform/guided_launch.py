"""Запуск приложения из закрытого списка для computer.do. Внешних аргументов нет."""
from __future__ import annotations

import ctypes
import os
import subprocess
from pathlib import Path

from desktop.core.platform import guided_windows as windows
from desktop.core.platform.guided_uia import Stopped

SYSTEM = {"notepad.exe", "mspaint.exe"}
OFFICE = {"winword.exe", "excel.exe", "powerpnt.exe"}
APP_ENV = ("SystemRoot", "SystemDrive", "WINDIR", "TMP", "TEMP", "USERPROFILE", "USERNAME",
           "USERDOMAIN", "HOMEDRIVE", "HOMEPATH", "APPDATA", "LOCALAPPDATA", "ProgramData",
           "ProgramFiles", "ProgramFiles(x86)", "ProgramW6432", "CommonProgramFiles",
           "CommonProgramFiles(x86)", "CommonProgramW6432", "PUBLIC", "COMPUTERNAME", "LANG")


def _folders(exe):
    buffer = ctypes.create_unicode_buffer(32768)
    if exe in SYSTEM:
        size = ctypes.windll.kernel32.GetSystemDirectoryW(buffer, len(buffer))
        if 0 < size < len(buffer):
            yield Path(buffer.value)
    elif exe in OFFICE:
        for folder in (0x26, 0x2A):  # Program Files и Program Files (x86), не переменные окружения
            if ctypes.windll.shell32.SHGetFolderPathW(None, folder, None, 0, buffer) == 0:
                root = Path(buffer.value) / "Microsoft Office"
                yield root / "root" / "Office16"
                yield root / "Office16"


def executable(exe):
    if exe not in SYSTEM | OFFICE:
        raise Stopped("для этой программы доступен только переход в открытое окно")
    try:
        paths = {base / exe for base in _folders(exe) if base.is_absolute() and (base / exe).is_file()}
        if len(paths) == 1:
            path = paths.pop()
            if path.resolve(strict=True) == path:
                return path
    except (OSError, RuntimeError):
        pass
    raise Stopped("не нашла единственную проверенную установку программы, открой её вручную")


def prepare(exe):
    import psutil

    path = executable(exe)
    if any((p.info["name"] or "").casefold() == exe for p in psutil.process_iter(["name"])):
        raise Stopped("программа уже запущена без доступного окна, открой её вручную")
    return path


def start(exe, expected, guard):
    """Проверяем заново после локального подтверждения. Не открываем второй экземпляр."""
    path = prepare(exe)
    if path != expected:
        raise Stopped("установка программы изменилась после подтверждения")
    try:
        windows.find(("process", exe))
    except windows.MissingWindow:
        pass
    else:
        raise Stopped("за время ожидания окно уже появилось, повторного запуска не будет")
    # Не передавать дочернему приложению ключи и параметры подключения Сакуры.
    env = {key: os.environ[key] for key in APP_ENV if key in os.environ}
    guard()
    try:
        return subprocess.Popen([str(path)], executable=str(path), shell=False, cwd=str(path.parent), env=env,
                                stdin=subprocess.DEVNULL, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
    except OSError:
        raise Stopped("Windows не подтвердила запуск приложения") from None


def check_process(child, path):
    import psutil

    try:
        if child.poll() is None and Path(psutil.Process(child.pid).exe()).resolve(strict=True) == path:
            return
    except (psutil.Error, OSError, RuntimeError):
        pass
    raise Stopped("не подтвердила процесс по PID и пути, проверь приложение вручную")
