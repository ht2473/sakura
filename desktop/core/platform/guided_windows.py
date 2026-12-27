"""Явные назначения для computer.do. Названия остальных окон не покидают ПК."""
from __future__ import annotations

import ctypes
import re
from typing import NamedTuple

from desktop.core.platform.guided_uia import Stopped

APPS = {
    "notepad.exe": ("блокнот", "блокноте", "notepad"),
    "winword.exe": ("word", "ворд", "ворде"),
    "excel.exe": ("excel", "эксель", "экселе"),
    "powerpnt.exe": ("powerpoint", "power point"),
    "mspaint.exe": ("paint", "пейнт"),
    "chrome.exe": ("chrome", "google chrome", "хром", "хроме"),
    "msedge.exe": ("edge", "microsoft edge"),
    "firefox.exe": ("firefox", "mozilla firefox"),
    "browser.exe": ("яндекс браузер", "яндекс браузере"),
    "telegram.exe": ("telegram", "телеграм", "телеграме"),
}
_PROCESS = {alias: exe for exe, aliases in APPS.items() for alias in aliases}
_APPLICATION = re.compile(
    r"\b(?:в|во|открой|переключись на|перейди к) +(" + "|".join(map(re.escape, _PROCESS)) + r")\b", re.I)
_QUOTED = re.compile(r'(?P<window>\b(?:окно|окне|окну) +)?(?:«([^«»]+)»|"([^"]+)"|„([^„“]+)“)', re.I)


class Window(NamedTuple):
    hwnd: int
    process: str
    title: str
    pid: int

    def matches(self, selector):
        attr, value = selector
        return getattr(self, attr).casefold() == value.casefold()

    @classmethod
    def from_info(cls, info):
        if not info or not info.get("hwnd") or not info.get("pid") or not info.get("process"):
            raise Stopped("не удалось определить владельца окна")
        return cls(info["hwnd"], info["process"].lower(), info.get("title", ""), info["pid"])


def route(goal):
    """Сохраняем порядок и явные возвраты. Строки в кавычках сами не задают приложения."""
    targets = []
    if re.search(r"\b(?:не|никогда|кроме)\b", goal, re.I):
        return targets
    for match in _QUOTED.finditer(goal):
        if match["window"] and len(match[0]) <= 160:
            title = match[2] or match[3] or match[4]
            targets.append((match.start(), match[0], ("title", title)))
    remaining = _QUOTED.sub(lambda m: "·" * len(m[0]), goal)
    if any(c in remaining for c in '"«»„“'):
        return []
    for match in _APPLICATION.finditer(remaining):
        targets.append((match.start(), match[1], ("process", _PROCESS[match[1].casefold()])))
    return [(label, selector) for _, label, selector in sorted(targets)]


def _visible(hwnd):
    from desktop.core.platform.windows import win32gui

    if not (win32gui.IsWindowVisible(hwnd) and win32gui.IsWindowEnabled(hwnd)):
        return False
    if win32gui.IsIconic(hwnd) or win32gui.GetWindow(hwnd, 4):  # GW_OWNER
        return False
    # Другие виртуальные рабочие столы и окна, скрытые оболочкой.
    cloaked = ctypes.c_uint()
    status = ctypes.windll.dwmapi.DwmGetWindowAttribute(
        ctypes.c_void_p(hwnd), 14, ctypes.byref(cloaked), ctypes.sizeof(cloaked))
    return status == 0 and not cloaked.value


def _describe(hwnd):
    import psutil

    from desktop.core.platform.windows import win32gui, win32process

    _, pid = win32process.GetWindowThreadProcessId(hwnd)
    return Window(hwnd, psutil.Process(pid).name().lower(), win32gui.GetWindowText(hwnd), pid)


def find(selector):
    """Учитываем и неоднозначность до фильтрации приватности. При ошибке перечисления — отказ."""
    from desktop.core.platform.windows import win32gui

    attr, value = selector
    matches = []
    uncertain = False

    def visit(hwnd, _):
        nonlocal uncertain
        try:
            if not _visible(hwnd):
                return True
            title = win32gui.GetWindowText(hwnd)
            if not title or (attr == "title" and title.casefold() != value.casefold()):
                return True
            candidate = _describe(hwnd)
            if candidate.matches(selector):
                matches.append(candidate)
        except Exception:  # noqa: BLE001 — окно закрылось или Windows запретила проверку
            uncertain = True
        return True

    try:
        win32gui.EnumWindows(visit, None)
    except Exception:  # noqa: BLE001 — никогда не полагаемся на частичный список
        raise Stopped("Windows не предоставила список окон") from None
    if uncertain:
        raise Stopped("не удалось проверить список окон, попробуй указать полный заголовок")
    if len(matches) > 1:
        raise Stopped("нашла несколько окон, укажи точный заголовок нужного окна")
    if not matches:
        raise Stopped("не нашла такое видимое окно, открой его и проверь заголовок")
    return matches[0]


def activate(source, target, check):
    """Одна попытка штатной активации. Если Windows запретит её, фокус может вернуть владелец."""
    from desktop.core.platform.windows import win32gui

    if (not _visible(target.hwnd) or _describe(target.hwnd) != target
            or _describe(source.hwnd) != source or win32gui.GetForegroundWindow() != source.hwnd):
        raise Stopped("окна изменились перед переходом")
    check()
    try:
        win32gui.SetForegroundWindow(target.hwnd)
    except Exception:  # noqa: BLE001 — результат определяется только фактическим фокусом
        pass
