"""desktop.core.platform.windows — реализация Platform для Windows.

Перенесено из agent/core: простой (idle.py), медиаклавиши (hands.media_key,
browser._media), питание (hands.execute_command «system»), путь Steam
(hands._steam_path), активация окна (hands._activate_hwnd).
Методы, которые ещё не перенесены, бросают NotImplementedError (заглушка).
"""
import ctypes
import os
import subprocess
import sys
import time

from ._stub import make_stub

try:
    import win32gui
    import win32process
except ImportError:
    win32gui = win32process = None

# Браузеры: окно ищется по исполняемому файлу И классу окна. Только класс не годится —
# Chrome_WidgetWin_1 есть и у Electron-приложений (VS Code, сама Сакура).
BROWSER_EXES = frozenset({"chrome.exe", "msedge.exe", "opera.exe", "brave.exe", "browser.exe",
                          "firefox.exe", "vivaldi.exe", "yandex.exe"})
BROWSER_CLASSES = frozenset({"Chrome_WidgetWin_1", "MozillaWindowClass"})


def pick_browser_window(windows):
    """Из окон в порядке z-order (верхнее первым) — первое окно браузера.

    windows: [(hwnd, title, exe, cls)]. Возвращает (hwnd, title) или None.
    """
    for hwnd, title, exe, cls in windows:
        if title and (exe or "").lower() in BROWSER_EXES and cls in BROWSER_CLASSES:
            return hwnd, title
    return None

IDLE_UNKNOWN = 10 ** 9


class _LASTINPUTINFO(ctypes.Structure):
    _fields_ = [("cbSize", ctypes.c_uint), ("dwTime", ctypes.c_uint)]


def _query_idle() -> float:
    user32 = ctypes.windll.user32
    kernel32 = ctypes.windll.kernel32
    lii = _LASTINPUTINFO()
    lii.cbSize = ctypes.sizeof(_LASTINPUTINFO)
    if not user32.GetLastInputInfo(ctypes.byref(lii)):
        raise OSError("GetLastInputInfo failed")
    # Оба счётчика 32-битные: разница по модулю 2^32 переживает переполнение.
    ms = (kernel32.GetTickCount() - lii.dwTime) & 0xFFFFFFFF
    return ms / 1000.0


class _XINPUT_GAMEPAD(ctypes.Structure):
    _fields_ = [
        ("wButtons", ctypes.c_uint16),
        ("bLeftTrigger", ctypes.c_uint8),
        ("bRightTrigger", ctypes.c_uint8),
        ("sThumbLX", ctypes.c_int16),
        ("sThumbLY", ctypes.c_int16),
        ("sThumbRX", ctypes.c_int16),
        ("sThumbRY", ctypes.c_int16),
    ]


class _XINPUT_STATE(ctypes.Structure):
    _fields_ = [("dwPacketNumber", ctypes.c_uint32), ("Gamepad", _XINPUT_GAMEPAD)]


_xinput_dll = None
_xinput_loaded = False
_xinput_packets = [0, 0, 0, 0]
_xinput_last_active = 0.0


def _query_gamepad_idle() -> float:
    """Track Xbox/XInput controller packet changes so gamepad play counts as AT_DESK."""
    global _xinput_dll, _xinput_loaded, _xinput_last_active
    if not _xinput_loaded:
        _xinput_loaded = True
        for dll in ("xinput1_4.dll", "xinput9_1_0.dll", "xinput1_3.dll"):
            try:
                _xinput_dll = ctypes.WinDLL(dll)
                break
            except OSError:
                continue
    if _xinput_dll is None:
        return float(IDLE_UNKNOWN)
    now = time.monotonic()
    state = _XINPUT_STATE()
    changed = False
    for idx in range(4):
        try:
            if _xinput_dll.XInputGetState(idx, ctypes.byref(state)) == 0:
                if _xinput_packets[idx] != state.dwPacketNumber:
                    if _xinput_packets[idx] != 0:
                        changed = True
                    _xinput_packets[idx] = state.dwPacketNumber
        except Exception:
            break
    if changed:
        _xinput_last_active = now
    if _xinput_last_active <= 0.0:
        return float(IDLE_UNKNOWN)
    return max(0.0, now - _xinput_last_active)


def _query_screen_locked() -> bool:
    """Return True if the Windows workstation is currently locked."""
    try:
        user32 = ctypes.windll.user32
        DESKTOP_SWITCHDESKTOP = 0x0100
        hdesk = user32.OpenInputDesktop(0, False, DESKTOP_SWITCHDESKTOP)
        if not hdesk:
            return True
        user32.CloseDesktop(hdesk)
        return False
    except Exception:
        return False


# ── Аппаратные ScanCodes через SendInput (для DirectX/Havok игр) ──────

_SCANCODE_VK_MAP: dict[str, int] = {
    **{c: ord(c.upper()) for c in "abcdefghijklmnopqrstuvwxyz0123456789"},
    "space": 0x20,
    "lshift": 0xA0,
    "shift": 0xA0,
    "up": 0x26,
    "down": 0x28,
    "left": 0x25,
    "right": 0x27,
    "enter": 0x0D,
    "esc": 0x1B,
}
_SCANCODE_EXTENDED = frozenset({"up", "down", "left", "right"})


class _KEYBDINPUT(ctypes.Structure):
    _fields_ = [
        ("wVk", ctypes.c_ushort),
        ("wScan", ctypes.c_ushort),
        ("dwFlags", ctypes.c_uint32),
        ("time", ctypes.c_uint32),
        ("dwExtraInfo", ctypes.POINTER(ctypes.c_ulong)),
    ]


class _INPUT_UNION(ctypes.Union):
    _fields_ = [("ki", _KEYBDINPUT), ("padding", ctypes.c_byte * 24)]


class _INPUT(ctypes.Structure):
    _fields_ = [("type", ctypes.c_uint32), ("union", _INPUT_UNION)]


def _send_scancode_event(vk: int, *, key_up: bool = False, extended: bool = False) -> None:
    if os.name != "nt":
        return
    user32 = ctypes.windll.user32
    scan = user32.MapVirtualKeyW(vk, 0)
    flags = 0x0008  # KEYEVENTF_SCANCODE
    if extended:
        flags |= 0x0001  # KEYEVENTF_EXTENDEDKEY
    if key_up:
        flags |= 0x0002  # KEYEVENTF_KEYUP
    extra = ctypes.c_ulong(0)
    inp = _INPUT(
        type=1,  # INPUT_KEYBOARD
        union=_INPUT_UNION(ki=_KEYBDINPUT(0, scan, flags, 0, ctypes.pointer(extra))),
    )
    user32.SendInput(1, ctypes.byref(inp), ctypes.sizeof(_INPUT))


def send_scancode_keys(keys: tuple[str, ...], *, hold_s: float = 0.09) -> bool:
    """Нажать одну клавишу или аккорд (например lshift+left) через аппаратные ScanCodes."""
    if not keys or os.name != "nt":
        return False
    vks = []
    for k in keys:
        kl = k.lower().strip()
        if kl not in _SCANCODE_VK_MAP:
            return False
        vks.append((kl, _SCANCODE_VK_MAP[kl]))
    try:
        for name, vk in vks[:-1]:
            _send_scancode_event(vk, key_up=False, extended=name in _SCANCODE_EXTENDED)
            time.sleep(0.03)
        main_name, main_vk = vks[-1]
        _send_scancode_event(main_vk, key_up=False, extended=main_name in _SCANCODE_EXTENDED)
        time.sleep(max(0.04, hold_s))
        _send_scancode_event(main_vk, key_up=True, extended=main_name in _SCANCODE_EXTENDED)
        for name, vk in reversed(vks[:-1]):
            time.sleep(0.02)
            _send_scancode_event(vk, key_up=True, extended=name in _SCANCODE_EXTENDED)
        return True
    except Exception:
        return False


_SESSION_EXPIRED = 2  # AudioSessionStateExpired


def pick_app_sessions(sessions, names, procs) -> list:
    """Громкости сессий приложения: сессия процесса, чьё имя или имя предка совпадает с names.

    Chromium/Electron играет звук из дочернего процесса (audio service), у главного сессии нет.
    sessions: [(pid, state, volume)], procs: {pid: (имя в нижнем регистре, ppid)}.
    Истёкшие сессии пропускаются; активные — первыми (по ним читается громкость).
    """
    wanted = tuple(n.lower() for n in names)

    def belongs(pid) -> bool:
        seen = set()
        while pid and pid not in seen and pid in procs:
            seen.add(pid)
            name, ppid = procs[pid]
            if any(w in name for w in wanted):
                return True
            pid = ppid
        return False
    hits = [(state, vol) for pid, state, vol in sessions if state != _SESSION_EXPIRED and belongs(pid)]
    hits.sort(key=lambda h: h[0] != 1)  # 1 — AudioSessionStateActive
    return [vol for _, vol in hits]


class WindowsPlatform(make_stub("windows")):
    name = "windows"

    def idle_seconds(self) -> float:
        if sys.platform != "win32":
            return float(IDLE_UNKNOWN)
        try:
            return min(_query_idle(), _query_gamepad_idle())
        except Exception:
            return float(IDLE_UNKNOWN)

    def is_screen_locked(self) -> bool:
        if sys.platform != "win32":
            return False
        return _query_screen_locked()

    # ── клавиши ────────────────────────────────────────────────────
    def press_virtual_key(self, vk: int, hold: float = 0.0) -> bool:
        if os.name != "nt":
            return False
        try:
            ctypes.windll.user32.keybd_event(vk, 0, 0, 0)
            if hold:
                time.sleep(hold)
            ctypes.windll.user32.keybd_event(vk, 0, KEYEVENTF_KEYUP, 0)
            return True
        except Exception:
            return False

    # ── громкость отдельного приложения (сессия микшера, ISimpleAudioVolume) ──
    @staticmethod
    def _app_sessions(names):
        import comtypes
        try:
            comtypes.CoInitialize()
        except Exception:
            pass
        import psutil
        from pycaw.pycaw import AudioUtilities
        procs = {}
        for p in psutil.process_iter(["pid", "name", "ppid"]):
            procs[p.info["pid"]] = ((p.info["name"] or "").lower(), p.info["ppid"])
        sessions = [(s.ProcessId, s.State, s.SimpleAudioVolume) for s in AudioUtilities.GetAllSessions()]
        return pick_app_sessions(sessions, names, procs)

    def app_volume_get(self, names):
        try:
            vols = self._app_sessions(names)
        except Exception:
            return None
        return round(vols[0].GetMasterVolume() * 100) if vols else None

    def app_volume_set(self, names, percent):
        try:
            vols = self._app_sessions(names)
        except Exception:
            return None
        if not vols:
            return None
        level = max(0, min(100, int(percent)))
        for v in vols:  # у приложения бывает несколько сессий — двигаем все
            v.SetMasterVolume(level / 100.0, None)
        return level

    def media_key(self, kind: str) -> None:
        vk = MEDIA_VK.get(kind)
        if vk is None:
            raise ValueError(f"неизвестная медиа-команда: {kind}")
        if not self.press_virtual_key(vk):
            raise OSError("медиаклавиша не отправлена")

    # ── окна ───────────────────────────────────────────────────────
    def _top_level_windows(self):
        """Видимые окна верхнего уровня в порядке z-order: [(hwnd, title, exe, cls)]."""
        import psutil
        out = []

        def _cb(hwnd, _):
            if not win32gui.IsWindowVisible(hwnd):
                return True
            try:
                _, pid = win32process.GetWindowThreadProcessId(hwnd)
                exe = psutil.Process(pid).name()
            except Exception:
                exe = ""
            try:
                out.append((hwnd, win32gui.GetWindowText(hwnd), exe, win32gui.GetClassName(hwnd)))
            except Exception:
                pass
            return True
        try:
            win32gui.EnumWindows(_cb, None)
        except Exception:
            pass
        return out

    def close_browser_window(self) -> str | None:
        if not win32gui:
            return None
        hit = pick_browser_window(self._top_level_windows())
        if hit is None:
            return None
        hwnd, title = hit
        WM_CLOSE = 0x0010
        win32gui.PostMessage(hwnd, WM_CLOSE, 0, 0)
        return title

    # ── окна (п. 2.3) ──────────────────────────────────────────────
    def windows(self) -> list[dict]:
        if not win32gui:
            return []
        return [{"hwnd": h, "title": t, "process": exe} for h, t, exe, _cls in self._top_level_windows() if t]

    def foreground_window(self) -> dict | None:
        if not win32gui:
            return None
        h = win32gui.GetForegroundWindow()
        if not h:
            return None
        exe = ""
        pid = None
        try:
            import psutil
            _, pid = win32process.GetWindowThreadProcessId(h)
            exe = psutil.Process(pid).name()
        except Exception:
            pass
        return {"hwnd": h, "title": win32gui.GetWindowText(h), "process": exe, "pid": pid}

    def window_show(self, hwnd: int, state: str) -> bool:
        cmd = {"minimize": 6, "maximize": 3, "restore": 9}.get(state)  # SW_MINIMIZE, SW_MAXIMIZE, SW_RESTORE
        if cmd is None or not win32gui:
            return False
        win32gui.ShowWindow(hwnd, cmd)
        return True

    @staticmethod
    def _monitors() -> list[tuple[int, int, int, int]]:
        import win32api
        out = []
        for hmon, _hdc, _rect in win32api.EnumDisplayMonitors():
            out.append(tuple(win32api.GetMonitorInfo(hmon)["Work"]))
        return out

    def window_snap(self, hwnd: int, side: str) -> bool:
        import win32api
        if not win32gui or side not in ("left", "right", "top"):
            return False
        info = win32api.GetMonitorInfo(win32api.MonitorFromWindow(hwnd, 2))
        x0, y0, x1, y1 = info["Work"]
        if side == "top":
            win32gui.ShowWindow(hwnd, 3)
            return True
        win32gui.ShowWindow(hwnd, 9)
        half = (x1 - x0) // 2
        x = x0 if side == "left" else x0 + half
        win32gui.MoveWindow(hwnd, x, y0, half, y1 - y0, True)
        return True

    def window_to_monitor(self, hwnd: int, target: str) -> bool:
        import win32api
        if not win32gui:
            return False
        mons = self._monitors()
        if len(mons) < 2:
            return False
        cur = tuple(win32api.GetMonitorInfo(win32api.MonitorFromWindow(hwnd, 2))["Work"])
        idx = mons.index(cur) if cur in mons else 0
        if target == "next":
            dst = mons[(idx + 1) % len(mons)]
        elif target.isdigit() and 1 <= int(target) <= len(mons):
            dst = mons[int(target) - 1]
        else:
            return False
        left, top, right, bottom = win32gui.GetWindowRect(hwnd)
        w, h = min(right - left, dst[2] - dst[0]), min(bottom - top, dst[3] - dst[1])
        # То же смещение от угла рабочей области, но окно целиком на новом мониторе.
        x = dst[0] + max(0, min(left - cur[0], dst[2] - dst[0] - w))
        y = dst[1] + max(0, min(top - cur[1], dst[3] - dst[1] - h))
        win32gui.ShowWindow(hwnd, 9)
        win32gui.MoveWindow(hwnd, x, y, w, h, True)
        return True

    # ── экран, звук, сеть, файлы (п. 2.3) ──────────────────────────
    def display_off(self) -> None:
        HWND_BROADCAST, WM_SYSCOMMAND, SC_MONITORPOWER = 0xFFFF, 0x0112, 0xF170
        ctypes.windll.user32.PostMessageW(HWND_BROADCAST, WM_SYSCOMMAND, SC_MONITORPOWER, 2)

    def set_brightness(self, percent: int) -> bool:
        # WMI: работает для встроенного экрана ноутбука; внешний монитор без DDC/CI — False.
        level = max(0, min(100, int(percent)))
        cmd = ("(Get-CimInstance -Namespace root/WMI -ClassName WmiMonitorBrightnessMethods -ErrorAction Stop)"
               f" | Invoke-CimMethod -MethodName WmiSetBrightness -Arguments @{{Timeout=1; Brightness={level}}}")
        r = subprocess.run(["powershell", "-NoProfile", "-Command", cmd], capture_output=True,
                           creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0), timeout=10)
        return r.returncode == 0

    def mic_mute(self, mute: bool | None) -> bool | None:
        try:
            import comtypes
            try:
                comtypes.CoInitialize()
            except Exception:
                pass
            from ctypes import POINTER, cast

            from comtypes import CLSCTX_ALL
            from pycaw.pycaw import AudioUtilities, IAudioEndpointVolume
            mic = AudioUtilities.GetMicrophone()
            if mic is None:
                return None
            vol = cast(mic.Activate(IAudioEndpointVolume._iid_, CLSCTX_ALL, None), POINTER(IAudioEndpointVolume))
            target = (not vol.GetMute()) if mute is None else bool(mute)
            vol.SetMute(int(target), None)
            return bool(vol.GetMute())
        except Exception:
            return None

    def radio(self, kind: str, on: bool) -> bool:
        # Windows.Devices.Radios — как переключатель в Центре уведомлений, без прав администратора.
        import asyncio as _aio

        from winsdk.windows.devices.radios import Radio, RadioKind, RadioState
        want = {"wifi": RadioKind.WI_FI, "bluetooth": RadioKind.BLUETOOTH}.get(kind)
        if want is None:
            return False

        async def go():
            await Radio.request_access_async()
            radios = [r for r in await Radio.get_radios_async() if r.kind == want]
            if not radios:
                return False
            for r in radios:
                await r.set_state_async(RadioState.ON if on else RadioState.OFF)
            return True
        return bool(_aio.run(go()))

    def restore_from_recycle(self, path: str) -> bool:
        """Корзина (Shell, папка 10): элемент с тем же исходным местом и именем — «Восстановить»."""
        import comtypes.client
        sh = comtypes.client.CreateObject("Shell.Application", dynamic=True)
        bin_ = sh.Namespace(10)
        folder, name = os.path.dirname(path), os.path.basename(path)
        stem = os.path.splitext(name)[0]
        items = bin_.Items()
        for i in range(items.Count):
            it = items.Item(i)
            if (os.path.normcase(str(bin_.GetDetailsOf(it, 1))) == os.path.normcase(folder)
                    and str(it.Name) in (name, stem)):
                it.InvokeVerb("undelete")
                for _ in range(20):
                    if os.path.exists(path):
                        return True
                    time.sleep(0.1)
                return os.path.exists(path)
        return False

    def recycle(self, path: str) -> bool:
        # SHFileOperationW + FOF_ALLOWUNDO — только в корзину, без окна подтверждения Windows.
        from ctypes import wintypes

        class SHFILEOPSTRUCTW(ctypes.Structure):
            _fields_ = [("hwnd", wintypes.HWND), ("wFunc", wintypes.UINT), ("pFrom", wintypes.LPCWSTR),
                        ("pTo", wintypes.LPCWSTR), ("fFlags", ctypes.c_uint16),
                        ("fAnyOperationsAborted", wintypes.BOOL),
                        ("hNameMappings", ctypes.c_void_p), ("lpszProgressTitle", wintypes.LPCWSTR)]
        FO_DELETE, FOF_ALLOWUNDO, FOF_NOCONFIRMATION, FOF_SILENT, FOF_NOERRORUI = 3, 0x40, 0x10, 0x4, 0x400
        op = SHFILEOPSTRUCTW(None, FO_DELETE, os.path.abspath(path) + "\0", None,
                             FOF_ALLOWUNDO | FOF_NOCONFIRMATION | FOF_SILENT | FOF_NOERRORUI, False, None, None)
        return ctypes.windll.shell32.SHFileOperationW(ctypes.byref(op)) == 0 and not op.fAnyOperationsAborted

    def reveal(self, path: str) -> bool:
        if not os.path.exists(path):
            return False
        subprocess.Popen(["explorer", "/select,", os.path.abspath(path)])
        return True

    def focused_is_password(self) -> bool:
        try:
            from desktop.core.platform import uia
            return uia.focused_is_password()
        except Exception:
            return True  # не удалось проверить — считаем полем пароля и не печатаем

    def activate_window_handle(self, hwnd: int) -> bool:
        """Windows может отказать в смене фокуса. Проверяем фактическое окно."""
        if not win32gui or not hwnd:
            return False
        try:
            if win32gui.IsIconic(hwnd):
                win32gui.ShowWindow(hwnd, 9)  # SW_RESTORE
            if win32gui.GetForegroundWindow() != hwnd:
                win32gui.SetForegroundWindow(hwnd)
            return win32gui.GetForegroundWindow() == hwnd
        except Exception:
            return False

    # ── система ────────────────────────────────────────────────────
    def power(self, action: str) -> None:
        if action == "lock":
            ctypes.windll.user32.LockWorkStation()
            return
        if action == "sleep":
            # Прямой вызов API: bHibernate=False — именно сон. rundll32 передавал строку вместо трёх
            # BOOL, и при включённой гибернации компьютер уходил в гибернацию.
            ctypes.windll.powrprof.SetSuspendState(False, True, False)
            return
        cmd = power_command(action)
        if cmd is None:
            raise ValueError(f"неизвестная системная команда: {action}")
        subprocess.Popen(cmd)

    def steam_path(self) -> str | None:
        try:
            import winreg
            with winreg.OpenKey(winreg.HKEY_CURRENT_USER, r"Software\Valve\Steam") as k:
                return winreg.QueryValueEx(k, "SteamPath")[0]
        except Exception:
            for p in (r"C:\Program Files (x86)\Steam", r"C:\Program Files\Steam"):
                if os.path.isdir(p):
                    return p
        return None

    def epic_manifest_dir(self) -> str | None:
        try:
            import winreg
            with winreg.OpenKey(winreg.HKEY_LOCAL_MACHINE, r"SOFTWARE\WOW6432Node\Epic Games\EpicGamesLauncher") as key:
                return os.path.join(winreg.QueryValueEx(key, "AppDataPath")[0], "Manifests")
        except Exception:
            return None

    def enable_dpi_awareness(self) -> bool:
        if sys.platform != "win32":
            return True
        for setter in (
            lambda: ctypes.windll.user32.SetProcessDpiAwarenessContext(-4),
            lambda: ctypes.windll.shcore.SetProcessDpiAwareness(2),
            lambda: ctypes.windll.user32.SetProcessDPIAware(),
        ):
            try:
                setter()
                return True
            except Exception:
                continue
        return False

    def open_path(self, target: str) -> bool:
        try:
            os.startfile(target)  # программа по умолчанию для файла / URL
            return True
        except OSError:
            return False

    def restrict_to_current_user(self, path: str) -> None:
        # Убрать наследуемые права и выдать полный доступ только текущему пользователю.
        user = os.environ.get("USERNAME") or os.getlogin()
        domain = os.environ.get("USERDOMAIN")
        who = f"{domain}\\{user}" if domain else user
        subprocess.run(["icacls", path, "/inheritance:r", "/grant:r", f"{who}:F"],
                       check=True, capture_output=True,
                       creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0))


KEYEVENTF_KEYUP = 0x0002
MEDIA_VK = {"play_pause": 0xB3, "next": 0xB0, "prev": 0xB1,
            "mute": 0xAD, "volume_down": 0xAE, "volume_up": 0xAF}
# Подтверждение выключения уже получено на сервере (modules/ws_handlers.py); выключение и
# перезагрузка — с задержкой SHUTDOWN_DELAY_S, чтобы «отмени выключение» (shutdown /a) успело.
def power_command(action: str, delay_s: int | None = None) -> list[str] | None:
    from desktop.core import config
    delay = str(max(0, int(config.SHUTDOWN_DELAY_S if delay_s is None else delay_s)))
    return {
        "shutdown": ["shutdown", "/s", "/t", delay, "/c", "Команда Сакуры"],
        "restart": ["shutdown", "/r", "/t", delay, "/c", "Команда Сакуры"],
        "shutdown_cancel": ["shutdown", "/a"],
    }.get(action)


def uninstall_exes(names, exe_name: str) -> list[str]:
    """Пути exe из реестра Uninstall (HKCU, HKLM) для программ, чьё DisplayName содержит одно из names."""
    import os
    import winreg
    out = []
    for hive in (winreg.HKEY_CURRENT_USER, winreg.HKEY_LOCAL_MACHINE):
        try:
            root = winreg.OpenKey(hive, r"Software\Microsoft\Windows\CurrentVersion\Uninstall")
        except OSError:
            continue
        for i in range(winreg.QueryInfoKey(root)[0]):
            try:
                k = winreg.OpenKey(root, winreg.EnumKey(root, i))
                name = str(winreg.QueryValueEx(k, "DisplayName")[0]).lower()
            except OSError:
                continue
            if not any(n in name for n in names):
                continue
            for v in ("DisplayIcon", "InstallLocation"):
                try:
                    val = str(winreg.QueryValueEx(k, v)[0]).split(",")[0].strip('"')
                except OSError:
                    continue
                out.append(val if val.lower().endswith(".exe") else os.path.join(val, exe_name))
    return out
