"""Два открытых окна на одном мониторе. Снимок расположения не покидает ПК."""
from __future__ import annotations

import re
from dataclasses import dataclass

from desktop.core import results as R
from desktop.core.control import safety

_NAME = re.compile(r"[a-z0-9][a-z0-9._-]{0,80}\.exe", re.ASCII)


@dataclass(frozen=True)
class Window:
    handle: int
    identity: tuple
    placement: tuple


class Windows:
    def __init__(self):
        import win32gui
        self.gui = win32gui

    def choose(self, name):
        from desktop.core.platform import get_platform
        found = [row for row in get_platform().windows() if row["process"].casefold() == name]
        if len(found) != 1:
            raise ValueError
        window = self.capture(found[0]["hwnd"])
        if window.identity[0] != name:
            raise ValueError
        return window

    def capture(self, h):
        import psutil
        import win32process
        gui = self.gui
        thread, pid = win32process.GetWindowThreadProcessId(h)
        proc = psutil.Process(pid)
        exe = proc.name().casefold()
        if (not gui.IsWindowVisible(h) or not gui.IsWindowEnabled(h) or gui.GetWindow(h, 4)
                or exe in safety.PROTECTED_PROCESSES or safety.blocked_window(gui.GetWindowText(h), exe)):
            raise ValueError
        return Window(h, (exe, pid, proc.create_time(), thread, gui.GetClassName(h)), gui.GetWindowPlacement(h))

    def boxes(self, h):
        import win32api
        x, y, right, bottom = win32api.GetMonitorInfo(win32api.MonitorFromWindow(h, 2))["Work"]
        mid = (right + x) // 2
        return (x, y, mid, bottom), (mid, y, right, bottom)

    def move(self, h, box):
        x, y, right, bottom = box
        self.gui.ShowWindow(h, 9)  # SW_RESTORE
        self.gui.MoveWindow(h, x, y, right - x, bottom - y, True)

    def fits(self, h, box):
        return all(abs(a - b) <= 8 for a, b in zip(self.gui.GetWindowRect(h), box, strict=False))

    def restore(self, window):
        self.gui.SetWindowPlacement(window.handle, window.placement)


class Pair:
    def __init__(self):
        self.undo = []

    def run(self, arg, active):
        api = Windows()
        if arg == "undo":
            if not self.undo:
                return R.failed("нет сохранённого расположения в этом подключении")
            return self._restore(api, active)
        names = arg.casefold().split()
        if len(set(names)) != 2 or len(names) != 2 or not all(_NAME.fullmatch(n) for n in names):
            return R.failed("нужны имена двух разных приложений")
        try:
            windows = [api.choose(name) for name in names]
            boxes = api.boxes(windows[0].handle)
        except Exception:  # noqa: BLE001 — окно закрылось или доступ ограничен
            return R.failed("нужно по одному доступному окну каждого приложения")
        before = []
        try:
            for window, box in zip(windows, boxes, strict=False):
                if not active() or api.capture(window.handle) != window:
                    raise ValueError
                before.append(window)
                api.move(window.handle, box)
            after = [api.capture(w.handle) for w in windows]
            if not all(a.identity == b.identity and api.fits(a.handle, box)
                       for a, b, box in zip(after, windows, boxes, strict=False)):
                raise ValueError
        except Exception:  # noqa: BLE001 — частичное перемещение требует отката
            for window in before:
                try:
                    if active() and api.capture(window.handle).identity == window.identity:
                        api.restore(window)
                except Exception:  # noqa: BLE001 — второе окно всё равно нужно вернуть
                    continue
            return R.failed("не удалось разместить оба окна, проверь их расположение")
        self.undo = list(zip(windows, after, strict=False))
        return R.done("разместила окна рядом, отменить можно командой /pc_undo")

    def _restore(self, api, active):
        saved, self.undo = self.undo, []
        restored = 0
        for before, after in saved:
            try:
                if active() and api.capture(after.handle) == after:
                    api.restore(before)
                    current = api.capture(before.handle)
                    if current.identity == before.identity and current.placement[1:] == before.placement[1:]:
                        restored += 1
            except Exception:  # noqa: BLE001 — не трогаем исчезнувшее или недоступное окно
                continue
        if restored == len(saved):
            return R.done("вернула прежнее расположение окон")
        return R.failed(f"подтверждено восстановление {restored} из {len(saved)} окон")
