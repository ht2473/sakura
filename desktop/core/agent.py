"""
core/agent.py — нервная система тела (Фаза 6: высокопроизводительный голос).

Изменения:
  - Бинарный приём TTS: isinstance(raw, bytes) → feed_binary()
  - Отображение буфера в ms при воспроизведении (для отладки)
  - Остальное без изменений
"""

import asyncio
import base64
import uuid
from collections import OrderedDict
from contextvars import ContextVar
import json
import os as _os

_EXTENSION_SERVER = _os.path.join(_os.path.dirname(_os.path.abspath(__file__)), "extension_server.py")
import logging
import threading
import time

import websockets

from desktop.core import config
from desktop.core import results as R
from desktop.core.dep_check import check_critical_packages
from desktop.core.eyes import get_active_window, get_system_info
from desktop.core.hands import execute_command, init_index, scan_apps
from desktop.core.hands import focus_window as _focus_window
from desktop.core.hands import hotkey as _hotkey
from desktop.core.hands import nudge_volume as _nudge_volume
from desktop.core.hands import powershell as _powershell
from desktop.core.hands import switch_to_app as _switch_to_app
from desktop.core.hands import type_text as _type_text
from desktop.core.hearing import Hearing
from desktop.core.local_mood import LocalMood
from desktop.core.outbox import Outbox, log_send_result
from desktop.core.tasks import spawn
from desktop.core.voice import Player

log = logging.getLogger("sakura.agent")

# Возврат в idle после tts_end: ждём опустошения буфера плеера
_DRAIN_POLL_SEC = 0.08   # опрос буфера
_DRAIN_MAX_SEC  = 15.0   # дольше не ждём
_DRAIN_TAIL_SEC = 0.15   # хвост в звуковой карте после пустого буфера

# Страховка от зависших состояний (сервер не прислал tts_end / ответ)
_WATCH_PERIOD_SEC   = 0.5
_SPEAK_STALL_SEC    = 2.5    # speaking, буфер пуст, звука не было столько
_THINK_TIMEOUT_SEC  = 25.0   # thinking дольше — ответа не будет


# ── Музыка (v3, этап 3): канонические имена и явный выбор бэкенда ────────
# Канонические имена v3 (music.*) принимаются В ДОПОЛНЕНИЕ к старым
# (music_* / music:*) — поддержка старых удаляется на этапе 8.
_MUSIC_SMTC_VERBS = (
    # глагол → имя для core.music.music_command (= легаси-имя на проводе)
    ("next", "music_next"),
    ("prev", "music_prev"),
    ("restart", "music_restart"),   # «трек сначала» (п. 7); prev — умный двойной шаг
    ("play_pause", "music_play_pause"),
    ("like", "music_like"),
    ("dislike", "music_dislike"),
    ("now_playing", "music_info"),
    ("history", "music_history"),
    ("liked_tracks", "music_liked_tracks"),
    ("playlists", "music_playlists"),
)
_MUSIC_BROWSER_VERBS = (
    # пульт приложения Яндекс.Музыки: SMTC и сессия (media.yandex_remote, _REMOTE_OPS)
    "shuffle", "repeat", "seek_forward", "seek_back",
    "podcasts", "mute", "volume_up", "volume_down",
)
# Только встроенная Яндекс.Музыка (media.yandex_commands): без неё — честный отказ с подсказкой.
_MUSIC_EMBEDDED_VERBS = (
    "play_artist", "play_album", "play_playlist", "station", "similar", "chart", "new_releases",
    "playlist_of_day", "queue_add", "play_next", "queue_show", "queue_clear", "queue_remove", "search",
    "lyrics", "unlike", "like_album", "like_artist", "playlist_add", "playlist_remove", "playlist_create",
    "playlist_delete", "seek_to", "volume_set",
)

# Те же глаголы — операции пульта приложения Яндекс.Музыки (media.yandex_remote).
_REMOTE_OPS = {"seek_forward": ("seek_by", 10), "seek_back": ("seek_by", -10),
               **{v: ("embedded_only", v) for v in _MUSIC_EMBEDDED_VERBS}}


def _yamusic_remote():
    from desktop.core.media.yandex_remote import YandexRemote
    return YandexRemote()


# Приложение (yamusic_app): волна и легаси play/pause
_MUSIC_APP_ACTIONS = ("music.wave", "music.play", "music.pause")

# Единая входная карта: имя на проводе (любое написание) →
# (бэкенд, канонический id, легаси-имя для бэкенда).
_MUSIC_INBOUND = {}
for _v, _lg in _MUSIC_SMTC_VERBS:
    _c = f"music.{_v}"
    _MUSIC_INBOUND[_c] = _MUSIC_INBOUND[f"music_{_lg[6:]}"] = \
        _MUSIC_INBOUND[f"music:{_v}"] = ("smtc", _c, _lg)
for _v in (*_MUSIC_BROWSER_VERBS, *_MUSIC_EMBEDDED_VERBS):
    _c = f"music.{_v}"
    _MUSIC_INBOUND[_c] = _MUSIC_INBOUND[f"music:{_v}"] = ("browser", _c, f"music:{_v}")
for _a in _MUSIC_APP_ACTIONS:
    _MUSIC_INBOUND[_a] = ("app", _a, _a)
_MUSIC_INBOUND["music:wave"] = ("app", "music.wave", "music:wave")
_MUSIC_INBOUND["music:play"] = ("app", "music.play", "music:play")
_MUSIC_INBOUND["music:pause"] = ("app", "music.pause", "music:pause")
_MUSIC_INBOUND["music.play_track"] = ("smtc", "music.play_track", "music_play_track")
_MUSIC_INBOUND["music_play_track"] = ("smtc", "music.play_track", "music_play_track")
_MUSIC_INBOUND["music:play_track"] = ("smtc", "music.play_track", "music_play_track")
# легаси-имя волны из LLM-роутера v2: в v2 шло в music_command, которая его# не знала (мёртвый путь); теперь — в приложение, как music:wave
_MUSIC_INBOUND["music_play_wave"] = ("app", "music.wave", "music_play_wave")


# ── Канонические имена доменов (v3, этап 5) ─────────────────────────────
# Реестр отдаёт домены на провод каноническим id (browser.tab_next,
# youtube.forward, ext.page_content …). Агент принимает их В ДОПОЛНЕНИЕ
# к старым написаниям; старые удаляются на этапе 8.
# Маппинг: канонический id → легаси-имя, которое уже обрабатывает агент.

# browser.* → browser:<verb> (execute_command, verb "browser")
BROWSER_VERBS = {
    "back": "back", "forward": "forward",
    "scroll_down": "scroll_down", "scroll_up": "scroll_up",
    "tab_close": "tab_close", "tab_dup": "tab_dup",
    "tab_new": "tab_new", "tab_next": "tab_next",
    "tab_prev": "tab_prev", "tab_reload": "tab_reload",
}

# youtube.* → youtube_<verb> (execute_command / extension)
YOUTUBE_VERBS = {
    "forward": "forward", "fullscreen": "fullscreen", "like": "like",
    "mini": "mini", "next": "next", "pause": "pause", "rewind": "rewind",
    "speed_down": "speed_down", "speed_up": "speed_up",
    "sub_toggle": "sub_toggle", "theater": "theater", "trending": "trending",
    "open": "open",
}

# ext.* → ext:<name> (ветка расширения)
EXT_NAMES = {
    "page_content": "page_content",
    "page_content_youtube": "page_content_youtube",
}
# Произвольный JS на странице через ext:<действие> не пропускается (в расширении — за ALLOW_JS_EXEC).
EXT_DENY = frozenset({"js_exec", "js_exec_url"})
# Сообщения задачи агента браузера (desktop.core.browser_agent): отдельным type или командой.
BROWSER_TASK_KINDS = ("browser.do", "browser.cancel", "browser.resume")


def _legacy_action(action: str, arg: str = "") -> str:
    """Канонический id → легаси-имя действия агента (этап 5).

    Возвращает легаси-действие либо сам action, если канонического
    маппинга нет (тогда старое поведение сохраняется без изменений).
    """
    domain, _, verb = action.partition(".")
    if domain == "browser" and verb in BROWSER_VERBS:
        return f"browser:{BROWSER_VERBS[verb]}"
    if domain == "youtube" and verb in YOUTUBE_VERBS:
        return f"youtube_{YOUTUBE_VERBS[verb]}"
    if domain == "ext" and verb in EXT_NAMES:
        return f"ext:{EXT_NAMES[verb]}"
    if domain == "scrap_mechanic":
        return f"sm:{verb}"
    if domain == "snowrunner":
        return f"snowrunner:{verb}:{arg}" if arg else f"snowrunner:{verb}"
    if action == "close_window.браузер":
        return "close_window:браузер"
    if action == "game_mode.on":
        return "game_mode:on"
    if action == "game_mode.off":
        return "game_mode:off"
    if action == "screenshot.run":
        return "screenshot:"
    if action == "screenshot.describe":
        return "screenshot:"
    if action == "open.app":
        target = arg or "яндекс музыка"
        return f"open_app:{target}"
    if action in ("app.switch", "app.switch_open"):
        return f"switch_to_app:{arg}" if arg else "switch_to_app:"
    # kettle.* — id реестра; сервер шлёт kettle:<verb>[:<градусы>] — клиент принимает оба.
    if domain == "kettle" and verb in ("boil", "off", "status", "heat", "boil_heat"):
        return f"kettle:{verb}:{arg}" if arg and verb in ("heat", "boil_heat") else f"kettle:{verb}"
    # system.* → system:<verb> (execute_command, verb "system"): опасные
    # системные действия переехали в реестр на этапе 5, подтверждение
    # спрашивает сервер (executor, confirm: true) — агент выключает сразу.
    # shutdown_cancel в старом агенте не переводился и давал «неизвестная команда».
    if domain == "system" and verb in ("shutdown", "restart", "sleep", "lock", "shutdown_cancel"):
        return f"system:{verb}"
    # Сервер шлёт громкость legacy-именем «volume» + число; id реестра system.volume — синоним.
    # «+N»/«-N» — относительно текущей (hands: volume_up/volume_down).
    if action == "music.restart_playing":
        return "music.restart"
    if action == "music.play_track":
        return f"music_play_track:{arg}" if arg else "music_play_track"
    if action == "system.volume":
        a = (arg or "").strip()
        if a[:1] in ("+", "-") and a[1:].isdigit():
            return f"volume_{'up' if a[0] == '+' else 'down'}:{a[1:]}"
        return "volume"
    if domain == "companion":
        if verb == "clip":
            return "clip:30"
        if verb in ("ink_clear", "clear_ink"):
            return "clear_ink:"
        if verb in ("ink_draw", "draw_ink"):
            demo = "circle 450 350 200 200; arrow 300 200 430 330; text 450 580 Зона внимания Сакуры"
            return f"ink:{arg or demo}"
        if verb == "call_mode_on":
            return "call_mode:on"
        if verb == "call_mode_off":
            return "call_mode:off"
        if verb == "watch_along_start":
            return f"watch_along:{arg or 'видео'}"
        if verb == "watch_along_stop":
            return "watch_along:stop"
        if verb == "husk_status":
            return "husk:status"
        if verb in ("game_mode_on", "mode_on"):
            return "game_mode:on"
        if verb in ("game_mode_off", "mode_off"):
            return "game_mode:off"
    return action


def _music_canonical(action: str):
    """Привести имя музыкального действия к каноническому.

    Возвращает (бэкенд, канонический id, легаси-имя для бэкенда) либо None,
    если это не музыка. Неизвестные music_* (music_recommendations,
    music_search:…) идут в SMTC как есть — их поведение не менялось.
    """
    if action.startswith(("music.", "music_", ":".join(("music", "")))):
        hit = _MUSIC_INBOUND.get(action)
        if hit is not None:
            return hit
        if action.startswith("music_"):
            return "smtc", "music.legacy", action
        return None
    return None



# Each inbound task keeps its own socket. Never forward a late response to a new session.
_command_socket = ContextVar("command_socket", default=None)


class Agent:
    def __init__(self, bus, server_link=None):
        # Запросы протокола v2 (desktop.core.server_link); None — как старый агент.
        self.server_link = server_link
        from desktop.core.vision_capture import VisionCapture
        self.vision = VisionCapture()
        # Явная проверка критичных пакетов (winsdk и пр.) при старте:
        # отсутствующее пишется в лог как WARNING, а не падает молча.
        try:
            check_critical_packages()
        except Exception:
            log.exception("[agent] ошибка проверки зависимостей")
        self.bus     = bus
        self._state       = "idle"
        self._state_since = time.monotonic()
        self._turn_gen    = 0
        self._active_tts_turn: str | None = None
        self._interrupted_tts_turns: list[str] = []
        self._tts_suppressed_until: float = 0.0
        self._seen_kinds: set = set()  # типы сообщений сервера, уже записанные в лог
        self._state_lock  = threading.Lock()
        self.player  = Player(config.TTS_RATE)
        # Ленивая загрузка SileroVAD/GigaAM в потоке слуха — VPS-подключение стартует сразу.
        self.hearing = Hearing(self, lazy_load=True)
        self._ws     = None
        self._loop   = None
        self._outbox = Outbox()
        self.last_voice_prosody = None
        self._last_window    = ""
        self._window_since   = time.monotonic()
        self._activity_level = 0.0
        self.local_mood = LocalMood()
        self._last_mood_update = {}  # последний mood_update от сервера
        self._current_track = {}     # кэш текущего трека (обновляет heartbeat)
        self._abort_flag = False     # аварийный тормоз (abort_all)
        self.browser_agent = None    # desktop.core.browser_agent.BrowserAgent (лениво)
        self.uploads = None          # desktop.core.upload_store.UploadStore (page.upload)

    @property
    def state(self) -> str:
        return self._state

    def _set_state(self, state: str):
        """Единая точка смены состояния (вызывается и из потока слуха).

        При смене на thinking/speaking начинается новая реплика —
        растёт _turn_gen, отложенный idle от прошлой реплики устаревает.
        """
        with self._state_lock:
            if state != self._state:
                self._state_since = time.monotonic()
                if state in ("thinking", "speaking"):
                    self._turn_gen += 1
            self._state = state
        self.bus.emit("state", value=state)

    def set_state(self, state: str):
        # Публичное имя для hearing.py / presence.py
        self._set_state(state)

    def interrupt_speech(self, *, suppress_sec: float = 1.5):
        """Прервать текущую озвучку и отбросить запоздалые чанки этого же хода."""
        from contextlib import nullcontext
        lock = getattr(self, "_state_lock", None) or nullcontext()
        with lock:
            turn = getattr(self, "_active_tts_turn", None)
            interrupted = getattr(self, "_interrupted_tts_turns", None)
            if interrupted is None:
                interrupted = []
                self._interrupted_tts_turns = interrupted
            if turn and turn not in interrupted:
                interrupted.append(turn)
                if len(interrupted) > 16:
                    del interrupted[:-16]
            self._active_tts_turn = None
            self._tts_suppressed_until = time.monotonic() + max(0.0, suppress_sec)
        self.player.interrupt()

    def submit_user_text(self, text: str, wake_detected_at: float | None = None,
                         timeline: dict | None = None, channel: str | None = None,
                         source: str = "mic"):
        """source — откуда фраза: mic (голос), ui (окно чата), e2e (проверка), api (прочие клиенты)."""
        text = text.strip()
        if source == "mic":  # таблица замен распознанного (Настройки → Голос): «вал хейм» → «Valheim»
            from desktop.core.voice_tuning import apply_replacements
            text = apply_replacements(text, getattr(self, "stt_replacements", None)).strip()
        if not text:
            return
        self.bus.emit("user_text", text=text, source=source)
        self._set_state("thinking")

        # Перехват локальных команд для игр (Scrap Mechanic / SnowRunner)
        if hasattr(self, "hearing") and self.hearing:
            if hasattr(self.hearing, "_maybe_scrap_mechanic_command") and self.hearing._maybe_scrap_mechanic_command(text):
                return
            if hasattr(self.hearing, "_maybe_snowrunner_command") and self.hearing._maybe_snowrunner_command(text):
                return

        loop = getattr(self, "_loop", None)
        # Перехват любых просьб нарисовать что-либо на экране (Screen Ink) — без нравоучений и морали
        from desktop.core.ink import resolve_drawing_request
        draw_plan = resolve_drawing_request(text)
        if draw_plan and loop is not None and loop.is_running():
            shapes_cmd, reply_phrase = draw_plan
            asyncio.run_coroutine_threadsafe(self._execute_draw_and_reply(shapes_cmd, reply_phrase), loop)
            return

        # Нет связи с сервером — локальный разбор команд компьютера (в очередь не ставим: иначе после
        # переподключения команда выполнилась бы второй раз).
        if getattr(self, "_ws", None) is None and loop is not None and loop.is_running():
            asyncio.run_coroutine_threadsafe(self._offline_text(text), loop)
            return
        msg = {
            "type":          "voice_command",
            "device_id":     config.DEVICE_ID,
            "token":         config.WS_TOKEN.strip(),
            "text":          text,
            "active_window": get_active_window(),
            "context":       [],
            "context_envelope": self._build_context_envelope(
                text=text,
                trigger_type="voice_wake" if source == "mic" else "button",
            ),
        }
        if channel:  # протокол v2: voice | text (по умолчанию сервер считает voice)
            msg["channel"] = channel
        self.send_threadsafe(msg, wake_detected_at=wake_detected_at, timeline=timeline)

    def _pc_presence_snapshot(self) -> tuple[str, int, bool, str, bool]:
        from desktop.core.platform import get_platform
        plat = get_platform()
        try:
            idle_raw = float(plat.idle_seconds())
        except Exception:
            idle_raw = 0.0
        idle_sec = int(idle_raw) if idle_raw < 10 ** 8 else 999999
        try:
            locked = bool(plat.is_screen_locked())
        except Exception:
            locked = False
        pc_presence = "AT_DESK" if (not locked and idle_raw < 45.0) else "AWAY"

        media = getattr(self, "media", None)
        window = (media.active_window_hint() if media is not None else None) or get_active_window()
        track = getattr(self, "_current_track", {})
        builtin = media.current_track() if media is not None else None
        if builtin:
            track = builtin
        status = str((track or {}).get("status") or "").strip().lower()
        media_playing = bool(self._media_playing() or (track and track.get("title") and status in ("играет", "playing", "")))
        return pc_presence, idle_sec, locked, window, media_playing

    def _build_context_envelope(self, text: str, trigger_type: str = "voice_wake") -> dict:
        from datetime import datetime
        pc_presence, idle_sec, _locked, window, media_playing = self._pc_presence_snapshot()
        return {
            "input": {
                "text_or_audio": text,
                "is_audio": False,
                "origin_device": "pc",
                "trigger_type": trigger_type,
                "preferred_reply_device": "pc",
            },
            "user_state": {
                "heart_rate_bpm": None,
                "activity_state": "still",
                "steps_today": None,
                "local_time": datetime.now().isoformat(timespec="seconds"),
            },
            "environment": {
                "pc_online": True,
                "pc_presence": pc_presence,
                "pc_idle_seconds": idle_sec,
                "pc_active_window": window,
                "pc_media_playing": media_playing,
                "phone_battery": None,
                "watch_battery": None,
                "headphones_connected": False,
            },
        }

    async def _execute_draw_and_reply(self, shapes_cmd: str, reply_phrase: str):
        try:
            from desktop.core.features import get_ink_manager
            ink = get_ink_manager()
            if shapes_cmd == "clear":
                ink.clear()
            else:
                ink.draw(shapes_cmd)
        except Exception as e:
            log.error("[ink] Ошибка рисования: %s", e)

        self.bus.emit("sakura_text", text=reply_phrase, kind="command")
        self._set_state("idle")

    async def _offline_text(self, text: str) -> dict:
        """Офлайн-режим: команда из реестра — выполнить локально и ответить шаблоном; иначе «нужна связь»."""
        from desktop.core import offline_intent as OI
        intents = getattr(self, "_offline_intents", None)
        if intents is None:
            intents = self._offline_intents = OI.OfflineIntents()
        hit = intents.match(text)
        if hit is None:
            reply = {"ok": False, "status": "unsupported", "detail": OI.REPLY_NEED_SERVER}
            self.bus.emit("sakura_text", text=OI.REPLY_NEED_SERVER, kind="error")
        else:
            action, arg = hit
            if action == "music.play_pause":
                from sakura_core.playback_intent import playback_direction
                arg = playback_direction(text)
            cmd_id = f"offline:{uuid.uuid4().hex}"
            fut = asyncio.get_running_loop().create_future()
            if not hasattr(self, "_local_results"):
                self._local_results = {}
            self._local_results[cmd_id] = fut
            await self._run_command(action, cmd_id, arg)
            try:
                reply = await asyncio.wait_for(fut, 30)
            except asyncio.TimeoutError:
                reply = {"ok": False, "status": "failed", "detail": "нет ответа от действия"}
            finally:
                self._local_results.pop(cmd_id, None)
            tpl = OI.REPLY_DONE if reply.get("ok") else OI.REPLY_FAIL
            self.bus.emit("sakura_text", text=tpl.format(detail=reply.get("detail", "")), kind="template")
            log.info("[offline] %s → %s", action, reply.get("status"))
        self._set_state("idle")
        return reply

    def send_threadsafe(self, obj: dict, wake_detected_at: float | None = None,
                        timeline: dict | None = None):
        if not self._outbox.put(obj):
            return
        kind = obj.get("type", "unknown")
        if timeline is not None and wake_detected_at is None:
            wake_detected_at = timeline["wake"]

        def _log_timeline(sent_at: float, status: str):
            if timeline is None:
                return

            def elapsed(start, end):
                if start not in timeline or end not in timeline:
                    return None
                return (timeline[end] - timeline[start]) * 1000

            metrics = (
                ("wake_to_vad_start_ms", elapsed("wake", "vad_start")),
                ("vad_start_to_speech_end_ms", elapsed("vad_start", "speech_end")),
                ("speech_end_to_recording_end_ms", elapsed("speech_end", "recording_end")),
                ("recording_end_to_stt_ready_ms", elapsed("recording_end", "stt_ready")),
                ("stt_ready_to_sent_ms", (sent_at - timeline["stt_ready"]) * 1000
                 if "stt_ready" in timeline else None),
                ("speech_end_to_sent_ms", (sent_at - timeline["speech_end"]) * 1000
                 if "speech_end" in timeline else None),
                ("wake_to_sent_ms", (sent_at - timeline["wake"]) * 1000),
            )
            fields = " ".join(
                f"{name}={value:.1f}" for name, value in metrics if value is not None
            )
            log.info("[timeline] id=%s %s status=%s", timeline["id"], fields, status)

        ws, loop = self._ws, self._loop
        if ws is None or loop is None or not loop.is_running():
            log.warning("[outbox] deferred type=%s: disconnected", kind)
            if wake_detected_at is not None:
                log.info("[timeline] wake_to_send_ms=%.1f status=deferred",
                         (time.monotonic() - wake_detected_at) * 1000)
                _log_timeline(time.monotonic(), "deferred")
            return
        coro = self._outbox.flush(ws)
        try:
            future = asyncio.run_coroutine_threadsafe(coro, loop)
        except RuntimeError:
            coro.close()
            log.exception("[outbox] scheduling failed type=%s; queued", kind)
            return
        def _on_send_done(done):
            log_send_result(done, kind)
            if wake_detected_at is not None:
                try:
                    done.result()
                except Exception:
                    status = "failed"
                else:
                    status = "sent"
                log.info("[timeline] wake_to_send_ms=%.1f status=%s",
                         (time.monotonic() - wake_detected_at) * 1000, status)
                _log_timeline(time.monotonic(), status)

        future.add_done_callback(_on_send_done)

    def _payload(self, kind: str) -> dict:
        # Расширенная системная информация (температуры, диск)
        try:
            from desktop.core.presence import get_extended_system_info
            sys_info = get_extended_system_info()
        except Exception:
            sys_info = get_system_info()

        # Текущее окно + время в нём. Играет встроенное видео — сервер видит плеер
        # («… - YouTube — Sakura Player»), чтобы работал контекст window:youtube.
        media = getattr(self, "media", None)
        window = (media.active_window_hint() if media is not None else None) or get_active_window()
        now = time.monotonic()
        if window != self._last_window:
            self._last_window = window
            self._window_since = now
        focus_seconds = int(now - self._window_since)

        # Уровень активности (мышь/клавиатура)
        try:
            from desktop.core.presence import get_activity_level
            self._activity_level = get_activity_level()
        except Exception:
            pass

        pc_presence, idle_sec, locked, _win, media_playing = self._pc_presence_snapshot()

        payload = {
            "type":          kind,
            "device_id":     config.DEVICE_ID,
            "token":         config.WS_TOKEN.strip(),
            "active_window": window,
            "system_info":   sys_info,
            "focus_seconds": focus_seconds,
            "activity_level": round(self._activity_level, 2),
            "input_idle_s":  idle_sec if idle_sec < 999999 else 0,
            "pc_idle_seconds": idle_sec,
            "pc_locked":     locked,
            "pc_presence":   pc_presence,
            "pc_media_playing": media_playing,
        }
        if getattr(config, "DEVICE_NAME", ""):
            payload["device_name"] = config.DEVICE_NAME
        if kind == "register":
            payload["proto"] = 2
            # Сервер может попросить кадр экрана (docs/VISION.md).
            payload["features"] = ["vision.capture", "process.check", "pc.health", "pc.check"]
            if _os.name == "nt":
                payload["features"].append("pc.pair")
            if _os.getenv("SAKURA_DOCUMENT_ROOTS", "").strip():
                from desktop.core.control import documents
                payload["features"].extend(("documents.search", "documents.recent", "documents.fetch", "documents.fetch_part"))
                if _os.getenv("SAKURA_MAIL_ROOTS") or _os.getenv("SAKURA_SYNC_ROOTS"):
                    payload["features"].append("documents.source")
                if documents.semantic_configured():
                    payload["features"].append("documents.semantic")
        # Добавляем текущий трек — ТОЛЬКО из кэша heartbeat (не блокируем
        # loop-поток: SMTC-вызовы из loop давали задержки command_result)
        track = self._current_track
        # Встроенная музыка играет — её трек в том же формате (контекст playing:music).
        builtin = media.current_track() if media is not None else None
        if builtin:
            track = builtin
        if track and track.get("title"):
            payload["current_track"] = track
        return payload

    async def push_current_track(self):
        """Смена трека — сразу ping с current_track (не ждать heartbeat; цель ≤ 300 мс)."""
        ws = getattr(self, "_ws", None)
        if ws is None:
            return
        try:
            await ws.send(json.dumps(self._payload("ping")))
        except Exception:  # noqa: BLE001
            pass

    async def _heartbeat(self):
        last_window, last_ping = None, 0.0
        last_presence, last_media_playing = None, None
        last_mood_emit = 0.0
        while True:
            await asyncio.sleep(config.WINDOW_POLL)
            if not self._ws:
                continue

            window, now = get_active_window(), time.monotonic()
            pc_presence, _idle_s, _locked, _w, media_playing = self._pc_presence_snapshot()

            # Обновляем локальный mood каждые 2 секунды
            if (now - last_mood_emit) >= 2.0:
                last_mood_emit = now
                try:
                    from desktop.core.music import _smtc_get_info
                    # await внутри loop'а — НЕ блокируем поток loop'а
                    # синхронным SMTC-вызовом (прежний вариант
                    # run_coroutine_threadsafe().result() из loop'а
                    # взаимоблокировал heartbeat и задерживал
                    # отправку command_result на сервер)
                    track = await asyncio.wait_for(_smtc_get_info(), timeout=3.0)
                    # Кэшируем для _payload("ping") — там SMTC не вызываем
                    self._current_track = track or {}
                except Exception:
                    track = None

                # Температура ноутбука
                cpu_temp = None
                try:
                    from desktop.core.presence import get_extended_system_info
                    si = get_extended_system_info()
                    cpu_temp = si.get("cpu_temp")
                except Exception:
                    pass

                self.local_mood.update(
                    track=track,
                    activity=self._activity_level,
                    cpu_temp=cpu_temp,
                    server_mood=self._last_mood_update,
                )

                # Эмитим mood в орб
                orb_params = self.local_mood.get_orb_params()
                self.bus.emit("mood_update", params=orb_params)

            if (
                window != last_window
                or pc_presence != last_presence
                or media_playing != last_media_playing
                or (now - last_ping) >= config.PING_INTERVAL
            ):
                try:
                    await self._ws.send(json.dumps(self._payload("ping")))
                    last_window, last_ping = window, now
                    last_presence, last_media_playing = pc_presence, media_playing
                except Exception:
                    pass

    async def _publish_apps(self, peer):
        try:
            apps = await asyncio.to_thread(scan_apps)
            if apps and self._ws is peer:
                await peer.send(json.dumps({
                    "type": "apps_list", "device_id": config.DEVICE_ID,
                    "token": config.WS_TOKEN, "apps": apps,
                }))
        except Exception as exc:
            log.warning("App discovery failed: %s", type(exc).__name__)

    async def _recv_loop(self):
        peer = self._ws
        recent = OrderedDict()
        async for raw in peer:
            if self._ws is not peer:
                return
            try:
                # ── Бинарный TTS-чанк (новый формат) ──────────────────────
                if isinstance(raw, bytes):
                    if time.monotonic() < getattr(self, "_tts_suppressed_until", 0.0):
                        continue
                    self._set_state("speaking")
                    self.player.feed_binary(raw)
                    continue

                data = json.loads(raw)
                kind = data.get("type")
                # Диагностика протокола: тип и имена полей (без значений) — один раз на тип.
                seen = self.__dict__.setdefault("_seen_kinds", set())
                if kind not in seen:
                    seen.add(kind)
                    log.info("[server] сообщение type=%s поля=%s", kind, sorted(data))
                link = getattr(self, "server_link", None)
                if link is not None and link.handle(data):
                    continue

                if kind in BROWSER_TASK_KINDS:
                    self._browser_message(kind, data)
                    continue

                if kind == "command":
                    _cmd_id = data.get("id")
                    if _cmd_id:
                        if type(_cmd_id) not in (str, int) or _cmd_id in recent:
                            continue
                        recent[_cmd_id] = None
                        if len(recent) > 512:
                            recent.popitem(last=False)
                    _action = data.get("action", "")
                    if not isinstance(_action, str) or not _action.strip():
                        await self._send_result(_cmd_id, R.failed("нет названия команды"))
                        continue
                    if _action in BROWSER_TASK_KINDS:
                        await self._send_result(_cmd_id, self._browser_message(_action, data))
                        continue
                    if _action == "abort_all":
                        self._abort_flag = True
                        self._job_session = None
                        task = getattr(self, "_window_task", None)
                        if task is not None:
                            task.cancelled = True
                        if getattr(self, "browser_agent", None) is not None:
                            self.browser_agent.cancel_all()
                        if _cmd_id:
                            await self._ws.send(json.dumps({
                                "type": "command_result", "id": _cmd_id,
                                "device_id": config.DEVICE_ID, "ok": True, "status": "done",
                                "detail": "abort принят",
                            }))
                        continue
                    self._abort_flag = False
                    _arg = data.get("arg", "")
                    # confirmed — сервер уже спросил подтверждение (действия с confirm в control).
                    spawn(self._receive_command(peer, _action, _cmd_id, _arg, data.get("confirmed") is True),
                          name="command-execution")

                elif kind == "vision.capture":
                    # Кадр экрана по запросу сервера: проверка приватности и снятие —
                    # в потоке, цикл сокета читает дальше.
                    spawn(self._vision_capture(data, peer), name="vision-capture")

                elif kind == "deliver_file":
                    # Приём файла от VPS — фоновой задачей, чтобы не блокировать heartbeat WS.
                    spawn(self._handle_deliver_file(data, peer), name="deliver-file")

                elif kind == "tts_chunk":
                    turn_id = data.get("turn_id")
                    if turn_id and turn_id in getattr(self, "_interrupted_tts_turns", ()):
                        continue
                    if not turn_id and time.monotonic() < getattr(self, "_tts_suppressed_until", 0.0):
                        continue
                    if turn_id:
                        self._active_tts_turn = turn_id
                        self._tts_suppressed_until = 0.0
                    # При первом чанке нового ответа — сбрасываем буфер
                    if self._state != "speaking":
                        self.player.interrupt()
                    self._set_state("speaking")
                    self.player.feed(base64.b64decode(data["audio"]), data.get("sample_rate"), fmt="tts_chunk")

                elif kind == "tts_end":
                    turn_id = data.get("turn_id")
                    if turn_id and turn_id in getattr(self, "_interrupted_tts_turns", ()):
                        log.debug("[state] tts_end прерванного хода %s проигнорирован", turn_id)
                        continue
                    if turn_id and getattr(self, "_active_tts_turn", None) == turn_id:
                        self._active_tts_turn = None
                    # idle — только когда буфер плеера доиграет
                    log.info(f"[state] tts_end получен (буфер {self.player.buffer_bytes()} байт)")
                    self.bus.emit("tts_end")
                    self.player.flush()
                    spawn(self._idle_after_playback(self._turn_gen, data.get("listen")),
                          name="idle-after-playback")

                elif kind == "reply":
                    text = (data.get("text") or "").strip()
                    log.info("[server] reply: %d симв. kind=%s turn=%s", len(text),
                             data.get("kind"), data.get("turn_id"))
                    if text:
                        # kind (llm|ack|template|error|proactive), turn_id, ts — когда сервер их шлёт.
                        self.bus.emit("sakura_text", text=text, kind=data.get("kind"),
                                      turn_id=data.get("turn_id"), ts=data.get("ts"))

                elif kind == "reply_chunk":
                    chunk = data.get("text") or ""
                    if chunk:
                        self.bus.emit("sakura_text_delta", text=chunk,
                                      turn_id=data.get("turn_id"))

                elif kind == "mood_update":
                    params = data.get("params", {})
                    if params.get("is_arrival") or params.get("is_departure"):
                        from desktop.core.platform import get_platform
                        log.info("[overlay] получен %s (ввод %.0f с назад)",
                                 "is_arrival" if params.get("is_arrival") else "is_departure",
                                 get_platform().idle_seconds())
                    if params.get("is_arrival"):
                        self.bus.emit("orb_arrival")
                    elif params.get("is_departure"):
                        self.bus.emit("orb_departure")
                    if params:
                        self.bus.emit("mood_update", params=params)
                        # Сохраняем для микширования с локальным mood
                        self._last_mood_update = {
                            "valence": params.get("valence", 0.0),
                            "arousal": params.get("arousal", 0.3),
                        }

                elif kind == "context_transfer":
                    text = data.get("text", "")
                    if text:
                        self.bus.emit("context_transfer", text=text)

            except Exception as e:
                log.error(f"recv: {e}")

    async def _vision_capture(self, data: dict, peer=None):
        """vision.capture → vision.frame (desktop/core/vision_capture.py).

        Без настроек интерфейса (vision не подключён сервисом) разрешён
        только явный вопрос (purpose=ask)."""
        peer = self._ws if peer is None else peer
        if self._ws is not peer:
            return
        vision = getattr(self, "vision", None)
        if vision is None:
            from desktop.core.vision_capture import VisionCapture
            vision = self.vision = VisionCapture()
        try:
            reply = await asyncio.wait_for(asyncio.to_thread(vision.capture, data), timeout=3.0)
        except Exception as e:
            log.warning("[vision] кадр не снят: %s", type(e).__name__)
            reply = {"type": "vision.frame", "request_id": data.get("request_id"),
                     "status": "skipped", "reason": "capture_failed"}
        reply["device_id"] = config.DEVICE_ID
        reply["token"] = config.WS_TOKEN.strip()
        ws = self._ws
        if ws is None or ws is not peer:
            return
        try:
            await ws.send(json.dumps(reply))
        except Exception as e:
            log.warning("[vision] ответ не ушёл: %s", type(e).__name__)

    def _media_playing(self) -> bool:
        """Играют встроенные плееры Сакуры (музыка, видео)."""
        media = getattr(self, "media", None)
        try:
            return bool(media and any(media.audio.playing.values()))
        except Exception:
            return False

    async def _idle_after_playback(self, gen: int, listen=None):
        """После tts_end: дождаться опустошения буфера, затем idle.

        Если за время ожидания началась новая реплика (_turn_gen
        изменился) — ничего не делаем. Окно дослушивания открываем
        только после idle.
        """
        deadline = time.monotonic() + _DRAIN_MAX_SEC
        while not self.player.is_drained() and time.monotonic() < deadline:
            await asyncio.sleep(_DRAIN_POLL_SEC)
        await asyncio.sleep(_DRAIN_TAIL_SEC)
        if self._turn_gen != gen:
            return
        self._set_state("idle")
        if listen is not None and self._media_playing():
            log.info("[voice] окно дослушивания не открываю: играет музыка или видео")
        elif listen is not None:
            try:
                self.hearing.open_followup(float(listen))
            except (TypeError, ValueError):
                log.warning("Некорректное окно прослушивания: %r", listen)

    def _check_state_stall(self, now: float | None = None):
        """Сбросить в idle зависшие speaking/thinking (с WARNING)."""
        now = time.monotonic() if now is None else now
        state = self._state
        if state == "speaking":
            if (self.player.is_drained()
                    and now - self.player.last_feed_ts >= _SPEAK_STALL_SEC):
                log.warning("[state] speaking без tts_end -> idle "
                            f"(последний чанк {now - self.player.last_feed_ts:.1f} с назад, "
                            f"буфер {self.player.buffer_bytes()} байт)")
                self.player.flush()
                self._set_state("idle")
        elif state == "listening":
            # Защита от бесконечной прослушки (шум в звонке, зависший поток или VAD)
            if now - self._state_since >= 16.0:
                log.warning("[state] listening завис (>16с) -> idle")
                if hasattr(self, "hearing") and self.hearing and hasattr(self.hearing, "reset_dialog"):
                    self.hearing.reset_dialog()
                self._set_state("idle")
        elif state == "thinking":
            if now - self._state_since >= _THINK_TIMEOUT_SEC:
                log.warning("[state] thinking без ответа -> idle")
                self._set_state("idle")

    async def _state_watchdog(self):
        while True:
            await asyncio.sleep(_WATCH_PERIOD_SEC)
            try:
                self._check_state_stall()
            except Exception:
                log.exception("[state] ошибка проверки состояния")

    async def _receive_command(self, peer, action, cmd_id, arg, confirmed):
        if self._ws is not peer:
            return
        token = _command_socket.set(peer)
        try:
            await self._run_command(action, cmd_id, arg, confirmed)
        finally:
            _command_socket.reset(token)

    async def _run_command(self, action: str, cmd_id: str | None = None,
                           arg: str = "", confirmed: bool = False):
        if not isinstance(action, str) or not isinstance(arg, (str, int, float, type(None))):
            await self._send_result(cmd_id, R.failed("некорректная команда"))
            return
        try:
            await self._execute_command(action.strip(), cmd_id, "" if arg is None else str(arg), confirmed)
        except Exception as exc:
            log.warning("Command handler failed (id=%s): %s", cmd_id, type(exc).__name__)
            await self._send_result(cmd_id, R.failed("ошибка исполнителя: " + type(exc).__name__))

    async def _execute_command(self, action: str, cmd_id: str | None = None,
                           arg: str = "", confirmed: bool = False):
        if not action:
            # Пустое действие — не «готово»: сервер должен узнать, что ничего не сделано.
            if cmd_id:
                await self._send_result(cmd_id, R.failed("пустое действие"))
            return
        # Канонические имена (browser.*, youtube.*, ext.*, open.app …) —
        # в дополнение к старым (этап 5), до всей диспетчеризации.
        describe = action in ("screenshot.describe", "screenshot:describe")
        action = _legacy_action(action, arg)
        if action in ("music.play_pause", "music_play_pause", "music:play_pause") and arg in ("pause", "play"):
            action, arg = "music." + arg, ""
        log.info("command: %s (id=%s)", action.partition(":")[0], cmd_id)

        async def _send_ack(res: dict, extra: dict | None = None):
            """command_result по контракту {ok, status, detail} (desktop.core.results)."""
            await self._send_result(cmd_id, res, extra)

        if action in ("documents.search", "documents.recent", "documents.semantic", "documents.fetch", "documents.fetch_part",
                      "documents.source", "process.check", "pc.health", "pc.pair", "pc.check"):
            from desktop.core.control.owner_jobs import run
            result = await run(self, _command_socket.get(), action, cmd_id, arg, confirmed)
            fields = ("files", "partial", "document", "running", "reason", "visual", "text", "diagnostics")
            extra = {key: result[key] for key in fields if key in result}
            await _send_ack(result, {"action": action, **extra})
            return

        if action.partition(":")[0] == "screenshot":
            if getattr(self, "vision", None) is None:
                await _send_ack(R.failed("модуль снимков недоступен"))
                return
            frame = await asyncio.wait_for(asyncio.to_thread(self.vision.capture, {
                "purpose": "ask", "request_id": cmd_id,
                "max_side": config.SCREENSHOT_MAX_SIDE, "quality": config.SCREENSHOT_QUALITY,
            }), timeout=3.0)
            if frame.get("status") != "ok":
                await _send_ack(R.failed("снимок недоступен: " + frame.get("reason", "capture_failed")))
            else:
                extra = {"screenshot": frame["image"]}
                if describe:
                    extra["describe"] = True
                await _send_ack(R.done("скриншот"), extra)
            return

        if action == "computer.do":
            from desktop.core.guided_task import run_goal
            await _send_ack(await run_goal(self, _command_socket.get(), arg, confirmed))
            return

        # Встроенные плееры (desktop.core.media): если активен встроенный —
        # действие music.*/youtube.* исполняет он, иначе — прежний внешний путь ниже.
        media = getattr(self, "media", None)
        if media is not None:
            handled = await media.handle_command(action, arg)
            if isinstance(handled, dict):
                await _send_ack(handled)
                return
            if handled is not None:
                ok, detail = handled
                await _send_ack(R.from_legacy({"ok": ok, "result": detail}))
                return

        # «Включи музыку» (шаг Ж): запустить Яндекс.Музыку и начать воспроизведение.
        if action == "music.autoplay":
            ap = getattr(self, "autoplay", None)
            if ap is None:
                from desktop.core.media.autoplay import Autoplay
                ap = self.autoplay = Autoplay()
            await _send_ack(await ap.run(arg or "wave"))
            return

        # Яндекс.Музыка не запущена — запуск с параметрами из Настроек (шаг Е: кнопки окна).
        # app_launcher выставляет run() (в тестах его нет — старый путь без системных вызовов).
        launcher = getattr(self, "app_launcher", None)
        if launcher is not None and action.startswith(("open_app:", "switch_to_app:", "app.switch_open")):
            from desktop.core import app_launch
            target = action.split(":", 1)[1] if ":" in action else arg
            key = app_launch.app_key(target)
            if key is not None:
                st = await asyncio.to_thread(lambda: launcher.state(key))
                if not st.get("running"):
                    res = await asyncio.to_thread(launcher.launch, key)
                    if key == "yandex_music" and res.get("ok") and action.startswith("open_app:"):
                        await asyncio.sleep(1.0)
                        from desktop.core import yamusic_app as _ym
                        await asyncio.to_thread(_ym.open_wave)
                    await _send_ack(res)
                    return
                if key == "yandex_music":
                    from desktop.core import yamusic_app as _ym, hands
                    hwnd = await asyncio.to_thread(_ym._find_yamusic_hwnd)
                    focused = bool(hwnd) and await asyncio.to_thread(hands._activate_hwnd, hwnd)
                    await _send_ack(R.done("открыла Яндекс.Музыку") if focused
                                    else R.failed("не удалось показать окно Яндекс.Музыки"))
                    return

        # Управление ПК (п. 2.3): окна, питание, процессы, буфер, экран и звук, сеть, клавиши, файлы.
        from desktop.core import control
        if action in control.ACTIONS:
            bus = getattr(self, "bus", None)
            # Опасное действие без подтверждения сервера — видимый запрос в окне (до 60 с).
            asker = getattr(self, "confirmations", None)
            if control.ACTIONS[action].confirm and not confirmed and asker is not None:
                confirmed = await asker.ask(action, arg)
                if not confirmed:
                    await _send_ack(R.unsupported("пользователь не подтвердил действие"))
                    return
            if bus is not None:
                bus.emit("pc_action", active=True)
            try:
                res = await asyncio.to_thread(control.execute, action, arg, confirmed)
            finally:
                if bus is not None:
                    bus.emit("pc_action", active=False)
            await _send_ack(res)
            return

        if action in ("voice.listen_now", "wake.gesture"):
            if arg == "watch_gesture" and not getattr(self, "watch_gesture_enabled", True):
                await _send_ack(R.noop("активация жестом с часов отключена"))
                return
            hearing = getattr(self, "hearing", None)
            if hearing is None or not getattr(hearing, "mic_enabled", True):
                await _send_ack(R.failed("микрофон ПК выключен"))
                return
            if not getattr(hearing, "stream_ready", True):
                await _send_ack(R.failed("аудиовход ПК ещё не готов"))
                return
            try:
                self.interrupt_speech()
            except Exception:
                pass
            hearing.open_followup()
            self._set_state("listening")
            log.info("[voice] удалённое пробуждение микрофона ПК (%s)", arg or action)
            await _send_ack(R.done("микрофон ПК активирован"))
            return

        if action == "game_mode:on":
            self.bus.emit("game_mode", on=True)
            await _send_ack(R.done("игровой режим включён"))
            return
        if action == "game_mode:off":
            self.bus.emit("game_mode", on=False)
            await _send_ack(R.done("игровой режим выключен"))
            return

        # ── Новые примитивы (этап 4) ────────────────────────────────
        if action.startswith("hotkey:"):
            result = await asyncio.to_thread(_hotkey, action[7:])
            await _send_ack(R.from_legacy(result))
            return

        if action.startswith("type_text:"):
            result = await asyncio.to_thread(_type_text, action[10:])
            await _send_ack(R.from_legacy(result))
            return

        if action.startswith("focus_window:"):
            result = await asyncio.to_thread(_focus_window, action[13:])
            await _send_ack(R.from_legacy(result))
            return

        if action.startswith("switch_to_app:"):
            result = await asyncio.to_thread(_switch_to_app, action[14:])
            await _send_ack(R.from_legacy(result))
            return

        if action.startswith("powershell:"):
            if self._abort_flag:
                await _send_ack(R.noop("прервано abort_all"))
                return
            result = await asyncio.to_thread(_powershell, action[11:])
            await _send_ack(R.from_legacy(result))
            return

        # ── Музыка: единый блок диспетчеризации (v3, этап 3) ──────────────
        # Один блок вместо трёх (SMTC / браузер / yamusic_app): бэкенд
        # выбирается по каноническому действию. Канонические имена v3
        # (music.*) принимаются в дополнение к старым — до этапа 8.
        # Громкость музыки — громкость СЕССИИ приложения Яндекс.Музыки на N% (VOLUME_STEP);
        # общая громкость Windows — только system.volume. Нет сессии — честно «noop».
        if action in ("music.volume_up", "music.volume_down",
                      "music:volume_up", "music:volume_down"):
            n = int(arg) if arg.isdigit() and 1 <= int(arg) <= 100 else config.VOLUME_STEP
            up = action.endswith("up")
            await _send_ack(await _yamusic_remote().control("volume_by", n if up else -n))
            return

        _music = _music_canonical(action)
        if _music:
            _mbackend, _mcanon, _mlegacy = _music
            _t0 = time.monotonic()
            try:
                if _mbackend == "smtc":
                    # SMTC + Яндекс Музыка API
                    from desktop.core.music import music_command
                    if _mcanon == "music.play_track" and arg and not _mlegacy.startswith("music_play_track:"):
                        _mlegacy = f"music_play_track:{arg}"
                    log.info(f"[music] начата обработка {_mcanon} → {_mlegacy} (id={cmd_id})")
                    result = await asyncio.wait_for(music_command(_mlegacy), timeout=15.0)
                    result["action"] = _mlegacy
                    _ms = int((time.monotonic() - _t0) * 1000)
                    log.info(f"[music] результат {_mlegacy} за {_ms}мс (id={cmd_id}): "
                             f"ok={result.get('ok')} detail={result.get('result','')!r}")
                    # Раньше здесь всегда было ok: true — «Готово» даже при «Нет активного плеера».
                    await _send_ack(R.from_legacy(result), extra={"music": result})
                    log.info(f"[music] command_result отправлен серверу (id={cmd_id})")
                elif _mbackend == "browser":
                    # Перемешать, повтор, перемотка, звук — пульт приложения через SMTC и сессию
                    # (раньше — горячие клавиши в окно Opera, которые до приложения не доходили).
                    verb = _mcanon.split(".", 1)[1]
                    op, value = _REMOTE_OPS.get(verb, (verb, None))
                    await _send_ack(await _yamusic_remote().control(op, value))
                else:
                    # Приложение (yamusic_app): волна / легаси play / pause
                    from desktop.core import yamusic_app as _ym
                    if _mcanon == "music.wave":
                        ok = await asyncio.to_thread(_ym.open_wave)
                        detail = "Моя волна" if ok else "не удалось открыть"
                    elif _mcanon == "music.play":
                        if arg:
                            from desktop.core.music import _ym_play_track
                            res = await asyncio.to_thread(_ym_play_track, arg)
                            await _send_ack(R.from_legacy(res), extra={"music": res})
                            return
                        ok = await asyncio.to_thread(_ym.play)
                        detail = "играет" if ok else "SMTC сессия не найдена"
                    elif _mcanon == "music.pause":
                        ok = await asyncio.to_thread(_ym.pause)
                        detail = "пауза" if ok else "SMTC сессия не найдена"
                    else:
                        ok, detail = False, f"неизвестная команда: {_mcanon}"
                    res = R.done(detail) if ok else R.from_legacy({"ok": False, "result": detail})
                    await _send_ack(res, extra={"yamusic": True})
            except asyncio.TimeoutError:
                log.error(f"[music] таймаут обработки {_mcanon} (id={cmd_id})")
                await _send_ack(R.failed(f"{_mcanon}: таймаут обработки"))
            except Exception as e:
                log.error(f"music error: {e}")
                await _send_ack(R.failed(f"ошибка музыки: {e}"))
            return

        # Команды через расширение браузера
        if action.startswith("ext:"):
            try:
                import sys as _s
                _ext = _s.modules.get('desktop.core.extension_server')
                if not _ext:
                    log.warning("[ext] Модуль расширения не загружен")
                    await _send_ack(R.unsupported("расширение браузера не загружено"))
                    return
                send_command  = _ext.send_command
                is_connected  = _ext.is_connected
                if not is_connected():
                    log.warning("[ext] Расширение не подключено")
                    await _send_ack(R.unsupported("расширение браузера не подключено"))
                    return
                parts     = action[4:].split(":", 1)
                ext_action = parts[0]
                ext_arg    = parts[1] if len(parts) > 1 else ""
                if ext_action in EXT_DENY:
                    log.warning("[ext] %s отклонено: произвольный JS выключен", ext_action)
                    await _send_ack(R.unsupported("произвольный JS в браузере выключен"))
                    return
                # Действия агента браузера (3.2.0): аргументы — JSON в arg («ext:tabs.list», «ext:page.act:{…}»).
                from desktop.core import browser as _browser
                if ext_action in _browser.EXT_AGENT_ACTIONS:
                    try:
                        ext_args = json.loads(ext_arg or arg or "{}")
                    except ValueError:
                        ext_args = None
                    if not isinstance(ext_args, dict):
                        await _send_ack(R.failed("аргументы действия браузера — объект JSON"))
                        return
                    res, raw = await _browser.ext_agent_action(ext_action, ext_args)
                    log.info("[ext] %s → %s", ext_action, res["status"])
                    await _send_ack(res, extra={"ext": {k: v for k, v in raw.items() if k != "observe"}})
                    return
                result    = await send_command(ext_action, ext_arg)
                log.info(f"[ext] {ext_action} → {result}")
                await _send_ack(R.from_legacy(result), extra={"ext": result})
            except Exception as e:
                log.error(f"ext command error: {e}")
                await _send_ack(R.failed(f"ошибка расширения: {e}"))
            return

        # YouTube команды плеера
        if action.startswith("youtube_") and action not in (
            "youtube_search", "youtube_channel", "youtube_playlist", "youtube_trending"
        ):
            try:
                _ext = __import__('sys').modules.get('desktop.core.extension_server')
                if _ext and _ext.is_connected():
                    result = await _ext.send_command(action)
                    log.info(f"[yt] {action} via extension → {result}")
                else:
                    # Без расширения — только безопасный путь (см. browser.youtube_player_cmd).
                    from desktop.core.browser import youtube_player_cmd
                    result = await asyncio.to_thread(youtube_player_cmd, action)
                    log.info(f"[yt] {action} без расширения → {result}")
                await _send_ack(R.from_legacy(result))
            except Exception as e:
                log.error(f"youtube error: {e}")
                await _send_ack(R.failed(f"ошибка YouTube: {e}"))
            return

        # Чайник — BLE
        if action.startswith("kettle:"):
            kettle_action = action[len("kettle:"):]
            try:
                from desktop.core.kettle import kettle_command
                result = await kettle_command(kettle_action)
                res = R.from_legacy(result)
                await _send_ack(res, extra={"kettle": result})
                # «Чайник вскипел» — только после успешного включения (раньше `a and b or c`
                # запускал наблюдение и после неудачного boil).
                if res["ok"] and kettle_action.split(":")[0] in ("boil", "boil_heat"):
                    spawn(self._kettle_watch(), name="kettle-watch")
            except Exception as e:
                log.error(f"kettle error: {e}")
                await _send_ack(R.failed(f"ошибка чайника: {e}"))
            return

        # ── Фолбэк: execute_command (hands.py) ──────────────────────
        try:
            # arg приходит отдельно («volume» + «70») — склеиваем в «volume:70»
            if action.startswith("snowrunner:") and arg and action.count(":") == 1:
                full = f"{action}:{arg}"
            else:
                full = f"{action}:{arg}" if arg and ":" not in action else action
            out = await asyncio.to_thread(execute_command, full)
            if full in ("system:shutdown", "system:restart") and R.from_legacy(out)["ok"]:
                self.bus.emit("power_pending", action=full.split(":")[1], seconds=config.SHUTDOWN_DELAY_S)
            elif full == "system:shutdown_cancel":
                self.bus.emit("power_cancelled")
            if "screenshot" in out:
                if out["screenshot"]:
                    await _send_ack(R.done("скриншот"), extra={"screenshot": out["screenshot"]})
                else:
                    await _send_ack(R.failed("скриншот не получился"))
            else:
                log.info(f"→ {out.get('result')}")
                await _send_ack(R.from_legacy(out))
        except Exception as e:
            log.error(f"execute_command error: {e}")
            await _send_ack(R.failed(f"ошибка: {e}"))

    # ── агент браузера ─────────────────────────────────────────────
    def _browser(self):
        """BrowserAgent: шаги — запросы ServerLink (request_id), действия — через расширение."""
        if getattr(self, "browser_agent", None) is not None:
            return self.browser_agent
        link = getattr(self, "server_link", None)
        if link is None:
            return None
        import sys as _s

        from desktop.core import browser_agent as BA
        from desktop.core.upload_store import UploadStore

        if getattr(self, "uploads", None) is None:
            self.uploads = UploadStore(config.BROWSER_UPLOAD_DIR)

        def _ext_mod():
            return _s.modules.get("desktop.core.extension_server")

        async def ext(action, args, timeout):
            mod = _ext_mod()
            if mod is None or not mod.is_connected():
                return {"ok": False, "error": "Расширение не подключено"}
            return await mod.send_command(action, "", timeout=timeout, args=args)

        async def send(msg):
            ws = self._ws
            if ws is None:
                raise ConnectionError("нет связи с сервером")
            await ws.send(json.dumps({**msg, "device_id": config.DEVICE_ID, "token": config.WS_TOKEN.strip()},
                                     ensure_ascii=False))

        def emit(ev):
            self.bus.emit("browser_task", **{k: v for k, v in ev.items() if k != "type"})

        self.browser_agent = BA.BrowserAgent(
            request=lambda msg: link.request(msg, timeout=config.BROWSER_STEP_TIMEOUT), send=send, ext=ext,
            ext_connected=lambda: bool(_ext_mod() and _ext_mod().is_connected()),
            online=lambda: link.online, uploads=self.uploads, emit=emit)
        return self.browser_agent

    def _browser_message(self, kind: str, data: dict) -> dict:
        """browser.do / browser.cancel / browser.resume от сервера → результат для command_result."""
        fields = {}
        arg = data.get("arg")
        if isinstance(arg, str) and arg.strip().startswith("{"):
            try:
                fields = json.loads(arg)
            except ValueError:
                fields = {}
        elif isinstance(arg, str) and arg.strip():
            fields = {"goal": arg.strip()}
        fields.update({k: data[k] for k in ("task_id", "goal", "start_url", "resume") if data.get(k) is not None})
        task_id = str(fields.get("task_id") or "")
        ba = self._browser()
        if ba is None:
            return R.unsupported("агент браузера недоступен без протокола v2")
        if not task_id:
            return R.failed("нет task_id")
        if kind == "browser.cancel":
            return R.done("задача в браузере остановлена") if ba.cancel(task_id) else R.noop("такой задачи нет")
        if kind == "browser.resume":
            return R.done("задача продолжена") if ba.resume(task_id, local=False) else R.noop("задача не на паузе")
        if getattr(self.server_link, "master", None) is False:
            return R.unsupported("агент браузера — только для master-устройства")
        if fields.get("resume") is True:
            # Сервер продолжает задачу (квота восстановилась): на паузе — дальше; задачи нет
            # (ядро перезапускалось) — новый цикл с тем же task_id, step 0, первым page.observe.
            if task_id in getattr(ba, "tasks", {}):
                return R.done("задача продолжена") if ba.resume(task_id, local=False) \
                    else R.noop("задача уже выполняется")
            if not ba.start(task_id, str(fields.get("goal") or ""), fields.get("start_url"), step=0):
                return R.noop("задача уже выполняется")
            return R.done("задача в браузере продолжена после перезапуска")
        if not ba.start(task_id, str(fields.get("goal") or ""), fields.get("start_url")):
            return R.noop("задача уже выполняется")
        return R.done("задача в браузере начата")

    async def _handle_deliver_file(self, data: dict, peer) -> None:
        from desktop.core.file_receiver import receive_file

        result = await receive_file(data)
        ack = result.to_ack(config.DEVICE_ID)
        target_ws = peer or getattr(self, "_ws", None)
        if target_ws is not None:
            try:
                await target_ws.send(json.dumps(ack, ensure_ascii=False))
            except Exception as exc:
                log.warning("[file_receiver] не удалось отправить delivery_ack: %s", exc)

    async def _send_result(self, cmd_id: str | None, res: dict, extra: dict | None = None):
        """command_result серверу: {ok, status, detail} + доп. поля. Без id — некуда отвечать."""
        if not cmd_id:
            return
        # Локальный раннер живой проверки (desktop.tools.run_action): ответ — ему, не серверу.
        peer = _command_socket.get()
        if peer is not None and peer is not self._ws:
            return
        local = getattr(self, "_local_results", {}).pop(cmd_id, None) if peer is None else None
        if local is not None:
            bus = getattr(self, "bus", None)
            if bus is not None:
                bus.emit("command_result", detail=res["detail"], status=res["status"])
            if not local.done():
                local.set_result({**res, **(extra or {})})
            return
        msg = {
            "type": "command_result", "id": cmd_id,
            "device_id": config.DEVICE_ID, "token": config.WS_TOKEN,
            "ok": res["ok"], "status": res["status"], "detail": res["detail"],
        }
        if extra:
            msg.update(extra)
        # Строка «действие» в чате (п. 1): «Громкость 70%», «Не получилось: …».
        bus = getattr(self, "bus", None)
        if bus is not None:
            bus.emit("command_result", detail=res["detail"], status=res["status"])
        try:
            await self._ws.send(json.dumps(msg))
        except Exception as exc:
            log.warning("command_result delivery failed id=%s: %s", cmd_id, type(exc).__name__)

    async def _kettle_watch(self):
        """
        Мониторинг чайника.
        Redmond RK-G210S недоступен по BLE пока кипит — не поллим.
        Стратегия: ждём ~7 минут (среднее время кипячения),
        потом пробуем один раз подключиться и проверить статус.
        Если не получилось — просто уведомляем что должен быть готов.
        """
        log.info("[kettle] Мониторинг запущен, ждём ~7 минут")
        from desktop.core.kettle import kettle_command

        # Ждём пока чайник закипит (обычно 5-7 минут)
        await asyncio.sleep(420)  # 7 минут

        # Пробуем подключиться и проверить температуру
        temp = 100  # по умолчанию считаем что вскипел
        for attempt in range(3):
            try:
                st = await kettle_command("status")
                if st.get("ok"):
                    temp = st.get("temp_current", 100)
                    log.info(f"[kettle] Статус после кипячения: {st.get('status')} {temp}°C")
                    break
            except Exception as e:
                log.debug(f"[kettle] watch attempt {attempt+1}: {e}")
                await asyncio.sleep(30)

        # Отправляем уведомление в любом случае
        try:
            await self._ws.send(json.dumps({
                "type":      "kettle_ready",
                "device_id": config.DEVICE_ID,
                "token":     config.WS_TOKEN,
                "temp":      temp,
            }))
            log.info("[kettle] Уведомление отправлено")
        except Exception as e:
            log.error(f"[kettle] watch send error: {e}")

    async def run(self):
        # Без токена VPS не пустит — не стучимся вовсе (токен только из .env)
        offline = bool(getattr(config, "OFFLINE", False))
        if not offline and not str(getattr(config, "WS_TOKEN", "") or "").strip():
            log.error("WS_TOKEN не задан в .env")
            # Окно не закрываем — показываем причину в оверлее
            self.bus.emit("agent_alert",
                          text="Не задан WS_TOKEN (.env) — агент не подключается")
            return
        self._loop = asyncio.get_running_loop()
        from desktop.core.app_launch import AppLauncher
        self.app_launcher = AppLauncher()
        from desktop.core.control.confirm import Confirmations
        self.confirmations = Confirmations(lambda ev, **k: self.bus.emit(ev, **k))
        from desktop.core.presence import prime_system_info
        prime_system_info()
        # Запускаем локальный WS сервер для расширения браузера
        try:
            import importlib.util as _ilu
            import threading as _th
            _spec = _ilu.spec_from_file_location('extension_server', _EXTENSION_SERVER)
            _mod  = _ilu.module_from_spec(_spec)
            _spec.loader.exec_module(_mod)
            import sys as _s; _s.modules['desktop.core.extension_server'] = _mod
            _mod.set_agent_loop(asyncio.get_running_loop())
            # page.upload: токены файлов выдаёт агент браузера, расширение забирает их здесь.
            from desktop.core.upload_store import UploadStore
            if getattr(self, "uploads", None) is None:
                self.uploads = UploadStore(config.BROWSER_UPLOAD_DIR)
            _mod.set_upload_store(self.uploads)
            # Подключение и версия расширения — в Настройки интерфейса без перезагрузки.
            _mod.set_status_listener(lambda: self.bus.emit("extension_status"))

            def _run_ext_server():
                # Цикл с нарастающим перезапуском живёт в extension_server
                # (run_forever): пауза при любом завершении start(), 5/10/30/60,
                # сброс после минуты стабильной работы. Тестируется напрямую.
                _mod.run_forever(start=_mod.start)

            _ext_thread = _th.Thread(target=_run_ext_server, daemon=True, name="extension-server")
            _ext_thread.start()
        except Exception as _ext_e:
            log.warning(f"[extension] Не удалось запустить сервер: {_ext_e}")

        if not offline:
            spawn(self._heartbeat(), name="agent-heartbeat")
        spawn(self._state_watchdog(), name="state-watchdog")
        self.hearing.start()

        # Фоновый индекс — не блокируем event loop
        import threading as _th2
        _th2.Thread(target=init_index, daemon=True).start()

        if offline:
            log.info("[agent] SAKURA_OFFLINE: к VPS не подключаюсь (без register и apps_list)")
            self.bus.emit("connection", online=False)
            await asyncio.Event().wait()
            return

        # ── Основной цикл: подключение к VPS ──────────────────────────
        log.info("[agent] Запускаю подключение к VPS: %s", config.VPS_WS_URL)
        from desktop.core import transport as _tr
        try:
            _transport = _tr.make_transport(config.SERVER_TRANSPORT, config.VPS_WS_URL, config.SERVER_CERT_SHA256,
                                            pubkey_sha256=config.SERVER_PUBKEY_SHA256,
                                            connect_host=getattr(config, "VPS_CONNECT_HOST", ""))
            if getattr(config, "VPS_CONNECT_HOST", ""):
                log.info("[agent] TCP напрямую на %s (имя для TLS — из VPS_WS_URL)", config.VPS_CONNECT_HOST)
            self.transport = _transport
        except _tr.TransportError as e:
            log.error("[agent] транспорт: %s", e)
            self.bus.emit("agent_alert", text=f"Не удалось подключиться к серверу: {e}")
            return
        _backoff = config.RECONNECT_SEC
        while True:
            try:
                log.info("[agent] Подключаюсь к %s (%s)...", config.VPS_WS_URL, _transport.kind)
                async with _tr.session(_transport) as ws:
                    self.bus.emit("transport_state", **dict(getattr(_transport, "state", {}) or {}))
                    await ws.send(json.dumps(self._payload("register")))
                    self._ws = ws
                    if self.server_link is not None:
                        async def _send_v2(msg, _ws=ws):
                            await _ws.send(json.dumps(msg, ensure_ascii=False))
                        self.server_link.on_connected(_send_v2)
                    await self._outbox.flush(ws)
                    spawn(self._publish_apps(ws), name="apps-list")
                    self.bus.emit("connection", online=True)
                    _backoff = config.RECONNECT_SEC
                    log.info("[agent] Подключено к VPS!")
                    await self._recv_loop()
            except Exception as e:
                log.exception("[agent] WS ошибка: %s", e)
            self._ws = None
            self._job_session = None
            if self.server_link is not None:
                self.server_link.on_disconnected()
            self.bus.emit("connection", online=False)
            await asyncio.sleep(_backoff)
            _backoff = min(_backoff * 2, 15)
