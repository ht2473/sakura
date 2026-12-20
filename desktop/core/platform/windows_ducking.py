"""desktop.core.platform.windows_ducking — Windows Audio Ducking через pycaw.

Плавно приглушает внешние приложения при речи/слушании Сакуры:
- Музыка (Яндекс Музыка / браузерные плееры) — до DUCK_MUSIC_FACTOR (30% от текущей громкости)
- Активная игра (foreground window process) — до DUCK_GAME_FACTOR (55% от текущей громкости)
- Исключения: сама Сакура (текущий PID / python) и голосовые чаты (Discord, Telegram и др.)

Безопасность:
- Исходная громкость сохраняется ДО приглушения: orig_vol * factor
- Гарантированное восстановление в исходное состояние при отбое, ошибке и выходе из процесса (atexit)
"""

import atexit
import logging
import os
import threading
from typing import Dict, Optional, Tuple

log = logging.getLogger("sakura.ducking")

# Ключевые слова музыкальных процессов
_MUSIC_PROCESS_KEYWORDS = (
    "yandex", "яндекс", "music", "spotify", "musicbee",
    "foobar2000", "aimp", "vlc", "wmplayer"
)

# Системные процессы Windows, которые никогда не считаются игрой
_SYSTEM_PROCESSES = frozenset({
    "explorer.exe", "dwm.exe", "taskmgr.exe", "svchost.exe",
    "shellexperiencehost.exe", "searchhost.exe", "startmenuexperiencehost.exe",
    "cmd.exe", "powershell.exe", "conhost.exe", "windowsterminal.exe"
})


class WindowsAudioDucker:
    """Управляет плавным приглушением громкости игр и музыки через WASAPI/pycaw."""

    def __init__(self):
        self._enabled = os.name == "nt"
        self._lock = threading.Lock()
        self._orig_volumes: Dict[tuple, float] = {}  # (pid, session) -> исходная громкость (0.0..1.0)
        self._current_factors: Dict[tuple, float] = {}  # (pid, session) -> текущий множитель
        self._target_ducked = False
        self._worker_thread: Optional[threading.Thread] = None
        self._wake_event = threading.Event()
        self._stop_event = threading.Event()

        if self._enabled:
            atexit.register(self.restore_all_sync)
            self._start_worker()

    def _start_worker(self):
        self._worker_thread = threading.Thread(
            target=self._ramp_loop,
            daemon=True,
            name="sakura-audio-ducking"
        )
        self._worker_thread.start()

    def set_voice_state(self, state: str):
        """Реакция на смену состояния Сакуры: speaking/listening -> duck, иначе -> unduck."""
        if not self._enabled:
            return
        should_duck = state in ("speaking", "listening")
        with self._lock:
            if self._target_ducked == should_duck:
                return
            self._target_ducked = should_duck
            self._wake_event.set()

    def restore_all_sync(self):
        """Синхронное экстренное восстановление всех уровней громкости (atexit/shutdown)."""
        if not self._enabled:
            return
        with self._lock:
            if not self._orig_volumes:
                return
            log.info("[ducking] Экстренное восстановление исходной громкости Windows-сессий...")
            try:
                import comtypes
                try:
                    comtypes.CoInitialize()
                except Exception:
                    pass
                from pycaw.pycaw import AudioUtilities
                sessions = AudioUtilities.GetAllSessions()
                for s in sessions:
                    pid = self._session_key(s)
                    if pid in self._orig_volumes and s.SimpleAudioVolume:
                        try:
                            s.SimpleAudioVolume.SetMasterVolume(self._orig_volumes[pid], None)
                        except Exception:
                            pass
            except Exception as e:
                log.debug(f"[ducking] restore_all_sync ошибка: {e}")
            finally:
                self._orig_volumes.clear()
                self._current_factors.clear()
                self._target_ducked = False

    def _get_foreground_process(self) -> Tuple[Optional[int], str]:
        """Возвращает (pid, process_name) активного переднего окна."""
        try:
            import psutil
            import win32gui
            import win32process
            hwnd = win32gui.GetForegroundWindow()
            if not hwnd:
                return None, ""
            _, pid = win32process.GetWindowThreadProcessId(hwnd)
            if pid:
                pname = psutil.Process(pid).name().lower()
                return pid, pname
        except Exception:
            pass
        return None, ""

    def _classify_session(self, pid: int, pname: str, fg_pid: Optional[int], fg_pname: str,
                           exclude_set: set) -> Optional[Tuple[str, float]]:
        """Определяет категорию сессии и множитель громкости: ('music', factor) или ('game', factor)."""
        from desktop.core import config
        current_pid = os.getpid()

        # 1. Исключения: текущий процесс Сакуры, Python и голосовые чаты
        if pid == current_pid or "python" in pname or pname in exclude_set:
            return None

        # 2. Музыкальное приложение
        if any(kw in pname for kw in _MUSIC_PROCESS_KEYWORDS):
            factor = getattr(config, "DUCK_MUSIC_FACTOR", 0.30)
            return ("music", factor)

        # 3. Активная игра: окно на переднем плане (если не системный процесс и не исключение)
        if fg_pid and pid == fg_pid and fg_pname not in _SYSTEM_PROCESSES:
            factor = getattr(config, "DUCK_GAME_FACTOR", 0.55)
            return ("game", factor)

        return None

    def _ramp_loop(self):
        """Фоновый цикл плавного изменения громкости (атака / возврат)."""
        try:
            from importlib import import_module

            import comtypes

            import_module("pycaw.pycaw")  # Verify the optional backend before entering the loop.
            comtypes.CoInitialize()
        except Exception as exc:
            self._enabled = False
            log.warning("Windows audio ducking unavailable: %s", type(exc).__name__)
            return
        try:
            while not self._stop_event.is_set():
                self._wake_event.wait(timeout=0.25)
                self._wake_event.clear()
                with self._lock:
                    target = self._target_ducked
                    if not target and not self._orig_volumes:
                        continue
                try:
                    self._process_ramp(target)
                except Exception as exc:
                    log.debug("Audio session update failed: %s", type(exc).__name__)
        finally:
            comtypes.CoUninitialize()

    @staticmethod
    def _session_key(session):
        return session.ProcessId, getattr(session, "InstanceIdentifier", None)

    def _process_ramp(self, target_duck: bool):
        import psutil
        from pycaw.pycaw import AudioUtilities

        from desktop.core import config

        exclude_set = set(getattr(config, "DUCK_EXCLUDE_PROCESSES", (
            "discord.exe", "telegram.exe", "slack.exe", "zoom.exe", "teams.exe"
        )))

        fg_pid, fg_pname = self._get_foreground_process()
        sessions = AudioUtilities.GetAllSessions()

        # Кэш имён процессов по PID
        proc_names: Dict[int, str] = {}
        for s in sessions:
            pid = s.ProcessId
            if pid and pid not in proc_names:
                try:
                    proc_names[pid] = psutil.Process(pid).name().lower()
                except Exception:
                    proc_names[pid] = ""

        # Keep each session separate even when a player owns multiple streams.
        # Release follows the original session, including after a focus change.
        ramps = []
        active = set()
        with self._lock:
            if self._target_ducked != target_duck:
                return
            for session in sessions:
                pid = session.ProcessId
                if not pid or not session.SimpleAudioVolume:
                    continue
                key = self._session_key(session)
                active.add(key)
                category = self._classify_session(pid, proc_names.get(pid, ""), fg_pid, fg_pname, exclude_set)
                end = category[1] if target_duck and category else 1.0
                volume = session.SimpleAudioVolume
                if key not in self._orig_volumes:
                    if end == 1.0:
                        continue
                    try:
                        self._orig_volumes[key] = volume.GetMasterVolume()
                    except Exception:
                        continue
                start = self._current_factors.get(key, 1.0)
                if start != end:
                    ramps.append((key, volume, start, end))
            for key in self._orig_volumes.keys() - active:
                self._orig_volumes.pop(key, None)
                self._current_factors.pop(key, None)
        if not ramps:
            return

        duration = getattr(config, "DUCK_ATTACK_MS", 120) if target_duck else getattr(config, "DUCK_RELEASE_MS", 450)
        steps = max(3, int(duration // 30))
        for step in range(1, steps + 1):
            with self._lock:
                if self._target_ducked != target_duck:
                    return
                for key, volume, start, end in ramps:
                    if key not in self._orig_volumes:
                        continue
                    factor = end if step == steps else start + (end - start) * step / steps
                    try:
                        volume.SetMasterVolume(max(0.0, min(1.0, self._orig_volumes[key] * factor)), None)
                    except Exception:
                        continue
                    if step == steps and end == 1.0:
                        self._orig_volumes.pop(key)
                        self._current_factors.pop(key, None)
                    else:
                        self._current_factors[key] = factor
            if step < steps and self._wake_event.wait(duration / steps / 1000):
                return
