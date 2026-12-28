"""desktop.core.service — сборка ядра: Agent + ServerLink + локальный API.

Шина событий агента (EventBus) переводится в события локального API
(PROTOCOL.md, «Ядро ↔ интерфейс»); команды интерфейса вызывают агента,
hands и ServerLink. Всё живёт в одном asyncio-цикле с агентом.
"""
import asyncio
import json
import logging
import os
import threading
import time
import uuid

from desktop.core import config
from desktop.core.api.server import ApiError, LocalApiServer, default_token_path
from desktop.core.server_link import ServerLink

log = logging.getLogger("sakura.service")

STATES = ("idle", "listening", "thinking", "speaking")
DEFAULT_SETTINGS = {
    "quick_prompts": ["Что у меня сегодня?", "Погода", "Включи музыку"],
    "language": "ru",
    "theme": "sakura-night",
    "voice_volume": 50,
    "cable_volume": 85,
    "stt_model": config.GIGAAM_MODEL if config.STT_ENGINE != "vosk" and config.GIGAAM_ENABLED else "vosk",
    # Зрение (docs/VISION.md): поглядывать без просьбы — только с разрешения.
    "vision_glance_allowed": False,
    "computer_control_allowed": False,
    "vision_private": [],
    # Экран Сакуры (desktop/core/screens.py): монитор для зрения, рисования и оверлея; None — основной.
    "target_display": None,
    # Присутствие в играх (desktop/core/game_presence.py): уровень по умолчанию и по играм.
    "game_presence_default": "reactions",
    "game_presence": {},
    # Оверлей поверх игр и экрана (окно «сцена» в Electron).
    "stage_enabled": True,
    "stage_subtitles_always": False,
    # Игры: «это игра» / «это не игра» (exe), автоклипы, приглушать игру, пока Сакура говорит.
    "game_processes": [],
    "game_not_processes": [],
    "game_autoclip": True,
    "game_duck": True,
    # Голос и активация: вейк-ворд и жест с часов — два независимых переключателя.
    "wake_word_enabled": True,
    "watch_gesture_enabled": True,
    "watch_gesture_target": "auto",
    "mic_routing_mode": "auto",
}
# Ключи настроек, которые интерфейс может менять (остальное — через .env).
SETTINGS_KEYS = frozenset(DEFAULT_SETTINGS) | {"autostart", "game_processes", "wake_sensitivity",
                                               "stt_model", "hotkey_talk", "input_device",
                                               "output_device", "music_accessibility", "stt_replacements",
                                               "vision_glance_allowed", "vision_private",
                                               "voice_volume", "cable_volume", "target_display",
                                               "game_presence_default", "game_presence", "stage_enabled",
                                               "stage_subtitles_always", "game_not_processes", "game_autoclip",
                                               "game_duck", "wake_word_enabled", "watch_gesture_enabled",
                                               "watch_gesture_target", "mic_routing_mode", "headphones_mode"}
# Встроенный сценарий «Фокус» на сервере.
FOCUS_SCENARIO_ID = "focus"


# Допустимые источники send_text (метка сообщения в чате).
TEXT_SOURCES = ("ui", "e2e", "api")


class CoreService:
    def __init__(self, agent_factory=None, api: LocalApiServer | None = None,
                 settings=None, hands=None, media=None):
        from desktop.core.events import EventBus
        self.bus = EventBus()
        self.link = ServerLink(auth=self._auth, on_push=self._on_push, on_state=self._emit)
        self.api = api or LocalApiServer(token_path=default_token_path(),
                                         restrict=self._restrict, snapshot=self.snapshot)
        self.api._snapshot = self.snapshot
        # Без фабрики агент создаётся в run() после старта API: конструктор грузит
        # модели распознавания (~1 мин), интерфейс за это время уже подключается.
        self._agent_factory = agent_factory
        self._agent = agent_factory(self.bus, server_link=self.link) if agent_factory else None
        if settings is None:
            from desktop.core.settings import Settings
            settings = Settings(os.path.join(config.DATA_DIR, "ui_settings.json"))
        self.settings = settings
        self._stt_revision = 0
        self._stt_lock = threading.Lock()
        if hands is None:
            from desktop.core import hands
        self.hands = hands
        # Встроенные плееры (desktop.core.media). media=False — без них (тесты).
        if media is None:
            from desktop.core.media.service import MediaService
            media = MediaService(self._emit, self.settings)
        self.media = media or None
        if self._agent is not None:
            self._agent.media = self.media
            self._attach_vision()
        self._state = "idle"
        # Ходы чата: все реплики Сакуры, результаты команд, заглушка «звук без текста».
        from desktop.core.chat_turns import ChatTurns
        self.chat = ChatTurns(self._chat_emit, device=config.DEVICE_ID, schedule=self._later)
        self.bus.subscribe(self._on_bus)
        self._register_commands()

    # ── вспомогательное ────────────────────────────────────────────
    @property
    def agent(self):
        if self._agent is None:
            raise ApiError("starting", "ядро ещё запускается")
        return self._agent

    @staticmethod
    def _auth() -> dict:
        return {"device_id": config.DEVICE_ID, "token": config.WS_TOKEN.strip()}

    @staticmethod
    def _restrict(path: str):
        from desktop.core.platform import get_platform
        get_platform().restrict_to_current_user(path)

    def _emit(self, event: dict):
        self.api.emit_threadsafe(event)

    def settings_snapshot(self) -> dict:
        from desktop.core import app_launch
        saved = self.settings.items().get("music_accessibility")
        if saved is not None:
            app_launch.PREFS["yandex_music"] = bool(saved)
        out = dict(DEFAULT_SETTINGS)
        items = self.settings.items()
        out.update({k: v for k, v in items.items() if k in SETTINGS_KEYS})
        out["headphones_mode"] = (
            bool(items["headphones_mode"]) if "headphones_mode" in items else bool(config.HEADPHONES_MODE)
        )
        out["music_accessibility"] = app_launch.PREFS.get("yandex_music", True)
        out["device_id"] = config.DEVICE_ID
        out["extension_id"] = os.getenv("SAKURA_EXTENSION_ID", "")
        hearing = getattr(self._agent, "hearing", None)
        out["mic_enabled"] = bool(getattr(hearing, "mic_enabled", True))
        out["core_ready"] = self._agent is not None
        # Настройки → «Сеть» и «Расширение»: только адрес и транспорт (без токена), подключено ли расширение.
        from urllib.parse import urlparse
        out["server_url"] = "" if config.OFFLINE else urlparse(config.VPS_WS_URL)._replace(query="").geturl()
        out["server_transport"] = config.SERVER_TRANSPORT or ("wss" if config.VPS_WS_URL.startswith("wss://") else "ws")
        out["cert_pinned"] = bool(config.SERVER_CERT_SHA256)
        out["offline"] = bool(config.OFFLINE)
        try:
            import sys as _sys
            ext = _sys.modules.get("desktop.core.extension_server")
            out["extension_connected"] = bool(ext and ext.is_connected())
            st = ext.get_status() if ext is not None else {}
            out["extension_version"] = st.get("version") or ""
            out["extension_connected_id"] = st.get("extension_id") or ""
        except Exception:  # noqa: BLE001
            out["extension_connected"] = False
        # Агент браузера: папка, из которой можно загружать файлы на сайты (пусто — выключено).
        out["browser_upload_dir"] = os.getenv("BROWSER_UPLOAD_DIR", config.BROWSER_UPLOAD_DIR)
        return out

    def snapshot(self) -> list[dict]:
        snap = [self.link.state_event(),
                {"type": "state", "value": self._state, "level": 0},
                {"type": "settings", "settings": self.settings_snapshot()}]
        if self.media is not None:
            snap.append({"type": "media_settings", "settings": self.media.snapshot()})
        return snap

    # ── шина → API ─────────────────────────────────────────────────
    def _chat_emit(self, event: dict):
        # Сервер v2 сам шлёт chat_message с репликами — их не дублируем; строки команд,
        # локальные ink-ответы и заглушка «звук без текста» — только от клиента, их показываем всегда.
        # Локальные template-сообщения (офлайн-команды) пропускаем только без серверного turn_id и офлайн.
        msg = event.get("message") or {}
        kind = msg.get("kind")
        if self.link.proto == 2 and msg.get("role") != "system":
            if kind == "template":
                if self.link.online or getattr(self, "_sakura_has_server_turn", False):
                    return
            elif kind not in ("command", "voice_only", "ink"):
                return
        self._emit(event)

    @staticmethod
    def _later(delay: float, fn):
        import threading
        t = threading.Timer(delay, fn)
        t.daemon = True
        t.start()

    def _on_bus(self, event: str, data: dict):
        if event == "state" and data.get("value") in STATES:
            # Агент повторяет «speaking» на каждый аудио-чанк — интерфейсу нужна только смена.
            if data["value"] == self._state:
                return
            self._state = data["value"]
            if self.media is not None:
                self.media.on_voice_state(self._state)
            self._emit({"type": "state", "value": self._state, "level": 0})
            if self._state == "speaking":
                self.chat.audio()
        elif event == "user_text":
            source = data.get("source", "mic")
            self._emit({"type": "transcript", "text": data.get("text", ""), "final": True, "source": source})
            self.chat.user(data.get("text", ""), source)
        elif event == "sakura_text":
            self._sakura_has_server_turn = bool(data.get("turn_id"))
            try:
                self.chat.reply(data.get("text", ""), kind=data.get("kind"), turn_id=data.get("turn_id"),
                                ts=data.get("ts"))
            finally:
                self._sakura_has_server_turn = False
        elif event == "sakura_text_delta":
            self._emit({"type": "reply_chunk", "text": data.get("text", ""),
                        "turn_id": data.get("turn_id")})
        elif event == "command_result":
            self.chat.command(data.get("detail", ""), data.get("status", "failed"), data.get("action", ""))
        elif event == "tts_end":
            self.chat.tts_end()
        elif event == "power_pending":
            what = "Перезагружаю" if data.get("action") == "restart" else "Выключаю"
            seconds = int(data.get("seconds") or 0)
            self._emit({"type": "power_pending", "action": data.get("action"), "seconds": seconds})
            msg = (
                f"{what} компьютер через {seconds} секунд. Скажи «отмени», чтобы остановить."
                if seconds > 0
                else f"{what} компьютер."
            )
            self.chat.reply(msg, kind="proactive")

        elif event == "power_cancelled":
            self._emit({"type": "power_cancelled"})
        elif event == "transport_state":
            self._channel = dict(data)
            self._emit({"type": "channel", **self._channel})
        elif event in ("confirm_request", "confirm_done"):
            self._emit({"type": event, **data})
        elif event == "vision_look":
            # Индикатор «Сакура смотрит на экран» (взгляд/слежение, не по просьбе).
            active = bool(data.get("active"))
            self._emit({"type": "vision_look", "active": active, "purpose": data.get("purpose")})
            if active:
                self._emit({"type": "notify", "text": "Сакура глянула на экран", "level": "info"})
        elif event == "pc_action":
            # Индикатор в трее на время действия с компьютером.
            self._emit({"type": "pc_action", "active": bool(data.get("active"))})
        elif event == "agent_alert":
            self._emit({"type": "notify", "text": data.get("text", ""), "level": "warn"})
        elif event == "game_mode":
            self._emit({"type": "game_mode", "on": bool(data.get("on"))})
        elif event in ("orb_arrival", "orb_departure"):
            self._emit({"type": event})
        elif event == "mood_update":
            self._emit({"type": "mood", "params": data.get("params") or {}})
        elif event == "extension_status":
            self._emit({"type": "settings", "settings": self.settings_snapshot()})
        elif event == "browser_task":
            self._on_browser_task(data)

    def _on_browser_task(self, data: dict):
        """Задача агента браузера: событие интерфейсу и уведомление на паузе и в конце."""
        self._emit({"type": "browser_task", **data})
        state, text = data.get("state"), str(data.get("text") or "")
        if state == "paused":
            note, level = ("Задача в браузере на паузе" + (f": {text}" if text else "")
                           + ". Сделайте нужное в окне агента и нажмите «Готово».", "warn")
        elif state == "done":
            note, level = "Задача в браузере выполнена" + (f": {text}" if text else ""), "info"
        elif state == "fail":
            note, level = "Задача в браузере не выполнена" + (f": {text}" if text else ""), "warn"
        else:
            return
        self._emit({"type": "notify", "text": note, "level": level})

    def _on_push(self, msg: dict):
        self._emit(msg)

    # ── команды интерфейса ─────────────────────────────────────────
    def _register_commands(self):
        c = self.api.command
        c("send_text", self.cmd_send_text)
        c("mic_toggle", self.cmd_mic_toggle)
        c("stop_speaking", self.cmd_stop_speaking)
        c("listen_now", self.cmd_listen_now)
        c("sing_line", self.cmd_sing_line)
        c("window_ask", self.cmd_window_ask)
        c("power_cancel", self.cmd_power_cancel)
        c("quick_action", self.cmd_quick_action)
        c("list_apps", self.cmd_list_apps)
        c("list_audio_devices", self.cmd_list_audio_devices)
        c("settings_set", self.cmd_settings_set)
        c("game_mode", self.cmd_game_mode)
        c("games_state", self.cmd_games_state)
        c("game_auto_activate_set", self.cmd_game_auto_activate_set)
        c("game_presence_set", self.cmd_game_presence_set)
        c("game_mark", self.cmd_game_mark)
        c("gsi_install", self.cmd_gsi_install)
        c("fullscreen_fix", self.cmd_fullscreen_fix)
        c("ink_test", self.cmd_ink_test)
        c("apps_state", self.cmd_apps_state)
        c("music_ui_ack", self.cmd_music_ui_ack)
        c("ym_token_check", self.cmd_ym_token_check)
        c("logs_tail", self.cmd_logs_tail)
        c("panic", self.cmd_panic)
        c("secure_status", self.cmd_secure_status)
        c("secure_pair", self.cmd_secure_pair)
        c("secure_reset", self.cmd_secure_reset)
        c("secure_devices", self.cmd_secure_devices)
        c("actions_recent", self.cmd_actions_recent)
        c("confirm_answer", self.cmd_confirm_answer)
        c("diagnostics", self.cmd_diagnostics)
        c("update_status", self.cmd_update_status)
        c("update_pull", self.cmd_update_pull)
        c("problem_report", self.cmd_problem_report)
        c("music_metrics", self.cmd_music_metrics)
        c("app_restart", self.cmd_app_restart)
        c("secrets_status", self.cmd_secrets_status)
        c("config_values", self.cmd_config_values)
        c("config_set", self.cmd_config_set)
        c("sound_test", self.cmd_sound_test)
        c("mic_level", self.cmd_mic_level)
        c("stt_status", self.cmd_stt_status)
        c("secrets_set", self.cmd_secrets_set)
        c("extension_set", self.cmd_extension_set)
        c("browser_resume", self.cmd_browser_resume)
        c("core_restart", self.cmd_core_restart)
        c("companion_status", self.cmd_companion_status)
        if os.getenv("SAKURA_LIVECHECK") == "1":
            c("run_action", self.cmd_run_action)
        if self.media is not None:
            self.media.register(c)
        c("server", self.cmd_server)

    async def cmd_send_text(self, msg: dict):
        text = str(msg.get("text") or "").strip()
        if not text:
            raise ApiError("bad_request", "пустое сообщение")
        # Источник виден в чате: окно (ui), проверка (e2e) или другой клиент API.
        source = msg.get("source") if msg.get("source") in TEXT_SOURCES else "api"
        self.agent.submit_user_text(text, channel="text", source=source)

    async def cmd_mic_toggle(self, msg: dict):
        hearing = self.agent.hearing
        on = msg.get("on")
        hearing.mic_enabled = (not hearing.mic_enabled) if on is None else bool(on)
        self._emit({"type": "settings", "settings": self.settings_snapshot()})
        return {"mic": hearing.mic_enabled}

    async def cmd_sing_line(self, msg: dict):
        """Отправить строку караоке на сервер в вокальный режим (SING_SYSTEM)."""
        line = " ".join(str(msg.get("text") or "").split())[:240]
        if not line:
            return {"ok": False}
        ws = getattr(self.agent, "_ws", None)
        if ws is None:
            raise ApiError("offline", "нет связи с сервером")
        await ws.send(json.dumps({
            "type": "sing_line",
            "text": line,
            "device_id": config.DEVICE_ID,
            "token": config.WS_TOKEN.strip(),
        }, ensure_ascii=False))
        return {"ok": True}

    async def cmd_stop_speaking(self, msg: dict):
        # «стоп»: озвучка прерывается, встроенные плееры — на паузу.
        interrupt = getattr(self.agent, "interrupt_speech", None)
        if callable(interrupt):
            interrupt()
        else:
            self.agent.player.interrupt()
        self.agent.set_state("idle")
        if self.media is not None:
            self.media.audio.stop_all()

    async def cmd_listen_now(self, msg: dict):
        # «Говорить сейчас» (короткий клик по ядру): без слова «Сакура» — открываем окно
        # дослушивания; если Сакура говорит, озвучка прерывается.
        hearing = self.agent.hearing
        if not hearing.mic_enabled:
            raise ApiError("mic_off", "микрофон выключен")
        interrupt = getattr(self.agent, "interrupt_speech", None)
        if callable(interrupt):
            interrupt()
        else:
            self.agent.player.interrupt()
        hearing.open_followup()
        self.agent.set_state("listening")

    # Один кадр окна — серверу на описание, только по явному нажатию «Спросить про окно».
    # Кадр не пишется на диск и не попадает в лог; размер ограничен.
    WINDOW_ASK_MAX_B64 = 2_000_000

    async def cmd_window_ask(self, msg: dict):
        image = str(msg.get("image") or "")
        question = str(msg.get("question") or "Что в этом окне?").strip()[:500]
        if not image or len(image) > self.WINDOW_ASK_MAX_B64:
            raise ApiError("bad_request", "нет кадра или он слишком большой")
        if self.link.proto != 2:
            raise ApiError("unsupported", "сервер не поддерживает")
        log.info("[window_ask] кадр %d КиБ отправлен по запросу пользователя", len(image) * 3 // 4 // 1024)
        return await self.link.request({"type": "vision_request", "image": image, "question": question})

    async def cmd_run_action(self, msg: dict):
        """Живая проверка: действие напрямую в диспетчер агента (только при SAKURA_LIVECHECK=1)."""
        action = str(msg.get("action") or "").strip()
        if not action:
            raise ApiError("bad_request", "нет действия")
        cmd_id = f"local:{uuid.uuid4().hex[:8]}"
        fut = asyncio.get_running_loop().create_future()
        if not hasattr(self.agent, "_local_results"):
            self.agent._local_results = {}
        self.agent._local_results[cmd_id] = fut
        log.info("[livecheck] %s", action)
        await self.agent._run_command(action, cmd_id, str(msg.get("arg") or ""), confirmed=msg.get("confirmed") is True)
        try:
            return await asyncio.wait_for(fut, timeout=30)
        except asyncio.TimeoutError:
            return {"ok": False, "status": "failed", "detail": "нет ответа от действия за 30 с"}
        finally:
            self.agent._local_results.pop(cmd_id, None)

    # ── Настройки → Приложения: параметры запуска (белый список) ──
    async def cmd_apps_state(self, msg: dict):
        from desktop.core import app_launch
        st = await asyncio.to_thread(app_launch.AppLauncher().state, "yandex_music")
        return {"yandex_music": {**st, "enabled": app_launch.PREFS.get("yandex_music", True),
                                 "args": app_launch.default_args("yandex_music")}}

    async def cmd_app_restart(self, msg: dict):
        from desktop.core import app_launch
        key = app_launch.app_key(str(msg.get("app") or "yandex_music"))
        if key is None:
            raise ApiError("bad_request", "это приложение нельзя перезапускать из Сакуры")
        return await asyncio.to_thread(app_launch.AppLauncher().restart, key)

    # ── «Секреты»: только «задан / не задан» и запись; значения не возвращаются и не журналируются ──
    async def cmd_secrets_status(self, msg: dict):
        from desktop.core import envfile
        path = envfile.env_path()
        return {"env_file": path, "exists": bool(path and os.path.isfile(path)), "keys": envfile.status(path)}

    async def cmd_secrets_set(self, msg: dict):
        from desktop.core import envfile
        path = envfile.env_path()
        if not path:
            raise ApiError("unsupported", "файл .env не найден — запустите Сакуру ярлыком или задайте SAKURA_ENV_FILE")
        try:
            await asyncio.to_thread(envfile.set_secret, path, str(msg.get("key") or ""), msg.get("value"),
                                    self._restrict)
        except envfile.SecretError as e:
            raise ApiError("bad_request", str(e)) from None
        key = str(msg.get("key") or "")
        if key == "YANDEX_MUSIC_TOKEN":
            # Токен Яндекс.Музыки применяется сразу: клиенты API пересоздадутся с новым значением.
            from desktop.core import music
            music.apply_ym_token(str(msg.get("value") or ""))
            remote = getattr(self.media, "_ym_remote", None) if getattr(self, "media", None) else None
            if remote is not None:
                remote._likes = None
            return {"keys": envfile.status(path), "restart_suggested": False}
        return {"keys": envfile.status(path), "restart_suggested": True}

    # ── Настройки → «Расширение браузера» ──
    async def cmd_extension_set(self, msg: dict):
        """SAKURA_EXTENSION_ID (закрепление ID) или BROWSER_UPLOAD_DIR: в .env и сразу в работу."""
        from desktop.core import envfile
        key = str(msg.get("key") or "")
        if key not in envfile.EXTENSION_KEYS:
            raise ApiError("bad_request", "этот ключ нельзя менять в разделе расширения")
        path = envfile.env_path()
        if not path:
            raise ApiError("unsupported", "файл .env не найден — запустите Сакуру ярлыком или задайте SAKURA_ENV_FILE")
        value = msg.get("value")
        try:
            await asyncio.to_thread(envfile.set_secret, path, key, value, self._restrict)
        except envfile.SecretError as e:
            raise ApiError("bad_request", str(e)) from None
        value = str(value).strip()
        # Проверка Origin читает SAKURA_EXTENSION_ID при каждом подключении — без перезапуска ядра.
        os.environ[key] = value
        uploads = getattr(self._agent, "uploads", None)
        if key == "BROWSER_UPLOAD_DIR" and uploads is not None:
            uploads.set_root(value or None)
        snap = self.settings_snapshot()
        self._emit({"type": "settings", "settings": snap})
        return {"settings": snap}

    async def cmd_browser_resume(self, msg: dict):
        """«Готово» Мастера на паузе задачи агента браузера (капча, вход)."""
        ba = getattr(self._agent, "browser_agent", None)
        if ba is None or not ba.resume(str(msg.get("task_id") or ""), local=True):
            raise ApiError("not_found", "задача не на паузе")
        return {"resumed": True}

    # ── мастер «Подключение» ──
    async def cmd_config_values(self, msg: dict):
        from desktop.core import envfile
        return {"values": envfile.config_values(envfile.env_path()), "running": {
            "DEVICE_ID": config.DEVICE_ID, "VPS_WS_URL": config.VPS_WS_URL,
            "SERVER_TRANSPORT": config.SERVER_TRANSPORT or "ws"}}

    async def cmd_config_set(self, msg: dict):
        from desktop.core import envfile
        key = str(msg.get("key") or "")
        if key not in envfile.CONFIG_KEYS:
            raise ApiError("bad_request", "этот ключ нельзя менять в мастере")
        return await self.cmd_secrets_set(msg)

    async def cmd_sound_test(self, msg: dict):
        """Тестовый звук на устройство вывода голоса: 0.6 с, 440→660 Гц, негромко."""
        try:
            import numpy as np
            import sounddevice as sd
        except ImportError:
            raise ApiError("unavailable", "звуковая библиотека недоступна") from None
        rate = 24000
        t = np.arange(int(rate * 0.6)) / rate
        f = np.where(t < 0.3, 440.0, 660.0)
        wave = (0.15 * np.sin(2 * np.pi * f * t) * np.minimum(1, (0.6 - t) * 20)).astype("float32")
        device = self.settings.items().get("output_device")
        await asyncio.to_thread(lambda: (sd.play(wave, rate, device=device), sd.wait()))
        return {"ok": True}

    async def cmd_stt_status(self, msg: dict):
        hearing = getattr(self._agent, "hearing", None)
        rec = getattr(hearing, "recognizer", None)
        info = rec.diagnostics() if rec else {"active": "none", "reason": "распознавание ещё не готово"}
        return {**info, "stream_ready": bool(getattr(hearing, "stream_ready", False)),
                "mic_enabled": bool(getattr(hearing, "mic_enabled", False))}

    async def cmd_mic_level(self, msg: dict):
        """Уровень фона микрофона (dBFS) по оценке слуха — для индикатора в мастере."""
        hearing = getattr(self._agent, "hearing", None)
        noise = getattr(hearing, "noise", None)
        return {"db": round(noise.db, 1) if noise is not None else None,
                "mic_enabled": bool(getattr(hearing, "mic_enabled", False))}

    async def cmd_companion_status(self, msg: dict):
        from desktop.core.features import get_call_mode_manager, get_husk_agent_bridge, get_watch_along_manager
        cm = get_call_mode_manager()
        wa = get_watch_along_manager()
        husk = get_husk_agent_bridge()
        from desktop.core.discord_rpc import get_discord_rpc_manager
        drpc = get_discord_rpc_manager()
        active_sp = drpc.get_active_speaker()[0]
        return {
            "call_mode": bool(cm.active),
            "caller_name": active_sp or (getattr(cm, "caller_name", "") if cm.active else ""),
            "watch_along": bool(wa.active),
            "husk_port": getattr(husk, "port", 19482),
            "discord_connected": drpc.connected,
            "discord_channel": drpc.current_channel_name,
            "discord_participants": [p.display_name for p in drpc.participants.values()],
        }

    async def cmd_core_restart(self, msg: dict):
        """Перезапуск ядра (новые значения .env): окно (CoreSupervisor) запустит ядро заново."""
        log.info("[core] перезапуск по запросу интерфейса")
        asyncio.get_running_loop().call_later(0.3, os._exit, 0)
        return {"restarting": True}

    async def cmd_power_cancel(self, msg: dict):
        """Кнопка «Отмена» в тосте выключения — то же, что «отмени выключение»."""
        from desktop.core.platform import get_platform
        await asyncio.to_thread(get_platform().power, "shutdown_cancel")
        self._emit({"type": "power_cancelled"})
        self.chat.command("выключение отменено", "done")
        return {"ok": True}

    async def cmd_quick_action(self, msg: dict):
        kind, arg = msg.get("id"), msg.get("arg")
        if kind == "screenshot":
            vision = getattr(getattr(self, "_agent", None), "vision", None)
            if vision is None:
                raise ApiError("starting", "модуль снимков ещё не готов")
            frame = await asyncio.to_thread(vision.capture, {"purpose": "ask"})
            if frame.get("status") != "ok":
                raise ApiError("failed", "снимок недоступен: " + frame.get("reason", "capture_failed"))
            jpeg_b64 = frame.get("image")
            if not jpeg_b64:
                raise ApiError("failed", "скриншот не получился")
            return {"image": jpeg_b64}
        if kind == "open_app":
            if not arg:
                raise ApiError("bad_request", "не указано приложение")
            return {"text": await asyncio.to_thread(self.hands.open_app, str(arg))}
        if kind == "focus_mode":
            return await self.link.request({"type": "scenario_run", "id": FOCUS_SCENARIO_ID})
        if kind == "run_scenario":
            if not arg:
                raise ApiError("bad_request", "не указан сценарий")
            return await self.link.request({"type": "scenario_run", "id": str(arg)})
        if kind == "clip_that":
            from desktop.core.features import get_clip_buffer
            path = await asyncio.to_thread(get_clip_buffer().save_clip, 30)
            if path:
                self._emit({"type": "clip_saved", "path": str(path)})
                if self._agent and getattr(self._agent, "_state", "") not in ("speaking", "thinking"):
                    self._agent.submit_user_text(
                        "[Геймплей]: Скажи коротко: «Момент заклипан, Мастер! Видео сохранено в папку Clips.»",
                        source="clip",
                    )
                return {"text": f"Клип сохранён: {path.name}", "path": str(path)}
            return {"text": "Не удалось сохранить клип"}
        if kind == "clear_ink":
            from desktop.core.features import get_ink_manager
            get_ink_manager().clear()
            self._emit({"type": "ink_clear"})
            return {"text": "Чернила стёрты"}
        if kind == "draw_demo_ink":
            from desktop.core.features import get_ink_manager

            get_ink_manager().draw(
                "circle 400 300 200 200; arrow 250 150 380 280; text 400 520 Интерактивная зона Сакуры"
            )
            return {"text": "Нарисовала подсказку на экране"}
        if kind in ("toggle_game_mode", "toggle_companion_mode"):
            cur_active = self._games.manual_active if (hasattr(self, "_games") and self._games) else False
            new_active = not cur_active
            self.bus.emit("game_mode", on=new_active)
            return {"active": new_active}
        if kind == "toggle_call_mode":
            from desktop.core.features import get_call_mode_manager
            cm = get_call_mode_manager()
            if cm.active:
                cm.disable()
            else:
                cm.enable()
            return {"active": cm.active}
        if kind == "toggle_watch_along":
            from desktop.core.features import get_watch_along_manager
            wa = get_watch_along_manager()
            if wa.active:
                wa.stop()
            else:
                wa.start("видео")
            return {"active": wa.active}
        raise ApiError("bad_request", f"неизвестное быстрое действие: {kind}")

    async def cmd_list_apps(self, msg: dict):
        apps = self.hands._app_cache or await asyncio.to_thread(self.hands.scan_apps)
        return {"apps": [{"name": n} for n in sorted(apps)]}

    async def cmd_list_audio_devices(self, msg: dict):
        try:
            import sounddevice as sd
        except ImportError:
            raise ApiError("unavailable", "sounddevice недоступен") from None
        devs = sd.query_devices()
        default_in, default_out = sd.default.device
        inputs = [{"id": i, "name": d["name"], "default": i == default_in}
                  for i, d in enumerate(devs) if d["max_input_channels"] > 0]
        outputs = [{"id": i, "name": d["name"], "default": i == default_out}
                   for i, d in enumerate(devs) if d["max_output_channels"] > 0]
        return {"inputs": inputs, "outputs": outputs}

    async def cmd_settings_set(self, msg: dict):
        key = msg.get("key")
        if key not in SETTINGS_KEYS:
            raise ApiError("bad_request", f"нельзя менять настройку: {key}")
        if key == "computer_control_allowed" and type(msg.get("value")) is not bool:
            raise ApiError("bad_request", "нужно явное разрешение на управление")
        if key == "stt_model" and msg.get("value") not in (
            "vosk", "v2_ctc", "v3_ctc", "v3_e2e_ctc", "multilingual_ctc", "v4_ctc", "v4_rnnt",
        ):
            raise ApiError("bad_request", "неизвестная модель распознавания")
        self.settings.set(key, msg.get("value"))
        if key == "computer_control_allowed" and not msg["value"]:
            task = getattr(self._agent, "_window_task", None)
            if task is not None:
                task.cancelled = True
        self._apply_voice_settings()
        if key == "target_display":
            from desktop.core import screens
            screens.set_target(msg.get("value"))
        if key == "music_accessibility":
            from desktop.core import app_launch
            app_launch.PREFS["yandex_music"] = bool(msg.get("value"))
        snap = self.settings_snapshot()
        self._emit({"type": "settings", "settings": snap})
        return {"settings": snap}

    def _attach_vision(self):
        """Кадр по запросу сервера читает разрешения из настроек интерфейса;
        момент снятия (взгляд, слежение) — событием шины для индикатора."""
        from desktop.core.vision_capture import VisionCapture
        self._agent.vision = VisionCapture(
            self.settings, on_look=lambda purpose, active: self.bus.emit(
                "vision_look", purpose=purpose, active=active))

    def _apply_voice_settings(self):
        """Голос: чувствительность «Сакура» — в слух, таблица замен — в агента,
        модель STT и устройство ввода — применяются без перезапуска ядра."""
        items = self.settings.items()
        if "voice_volume" in items:
            try:
                config.VOICE_VOLUME = int(items["voice_volume"])
            except Exception:
                pass
        if "cable_volume" in items:
            try:
                config.CABLE_VOLUME = int(items["cable_volume"])
            except Exception:
                pass
        agent = getattr(self, "_agent", None)
        hearing = getattr(agent, "hearing", None)
        if "input_device" in items:
            dev_pref = items.get("input_device")
            if dev_pref is None or str(dev_pref).strip() == "":
                dev_pref = "default"
            prev_dev = getattr(hearing, "input_device", config.AUDIO_INPUT_DEVICE)
            config.AUDIO_INPUT_DEVICE = dev_pref
            if hearing is not None:
                hearing.input_device = dev_pref
                if prev_dev != dev_pref and hasattr(hearing, "request_reopen"):
                    log.info("[voice] смена микрофона: %r → %r", prev_dev, dev_pref)
                    hearing.request_reopen()
        if "stt_model" in items:
            m = str(items["stt_model"] or "").strip().lower()
            if m:
                if m == "vosk":
                    want_engine, want_model = "vosk", config.GIGAAM_MODEL
                else:
                    want_engine, want_model = "gigaam", m
                changed = want_engine != str(getattr(config, "STT_ENGINE", "gigaam")).strip().lower() or (
                    want_engine == "gigaam"
                    and want_model != str(getattr(config, "GIGAAM_MODEL", config.DEFAULT_GIGAAM_MODEL)).strip().lower()
                )
                config.STT_ENGINE = want_engine
                if want_engine == "gigaam":
                    config.GIGAAM_MODEL = want_model
                rec = getattr(hearing, "recognizer", None) if hearing is not None else None
                if changed and rec is not None and callable(getattr(rec, "reload", None)):
                    self._stt_revision += 1
                    revision = self._stt_revision

                    def _do_reload(r=rec, eng=want_engine, mdl=want_model):
                        try:
                            with self._stt_lock:
                                if revision == self._stt_revision:
                                    r.reload(engine=eng, model_name=mdl if eng == "gigaam" else None)
                        except Exception as e:
                            log.warning("[STT] ошибка переключения модели на %s/%s: %s", eng, mdl, e)
                    threading.Thread(target=_do_reload, daemon=True).start()
        if "headphones_mode" in items:
            config.HEADPHONES_MODE = bool(items["headphones_mode"])
            log.info(
                "[voice] режим звука: %s",
                "наушники (VAD barge-in)" if config.HEADPHONES_MODE else "колонки (защита от эха)",
            )
        if hearing is not None:
            hearing.wake_sensitivity = str(items.get("wake_sensitivity") or "auto")
            hearing.wake_word_enabled = bool(items.get("wake_word_enabled", True))
        if agent is not None:
            agent.watch_gesture_enabled = bool(items.get("watch_gesture_enabled", True))
            pairs = items.get("stt_replacements") or []
            agent.stt_replacements = [p for p in pairs if isinstance(p, (list, tuple)) and len(p) == 2][:200]

    async def cmd_game_mode(self, msg: dict):
        # Тот же путь, что команда сервера game_mode:on/off — событие шины (оверлей, трей).
        on = bool(msg.get("on"))
        self.bus.emit("game_mode", on=on)
        return {"on": on}

    # ── Игры (desktop/core/game_director.py) ──
    def _director(self):
        d = getattr(self, "_games", None)
        if d is None:
            raise ApiError("unsupported", "игровой модуль ещё запускается")
        return d

    async def cmd_games_state(self, msg: dict):
        from desktop.core import fullscreen
        from desktop.core import game_integrations as gi
        from desktop.core.game_presence import LEVEL_NAMES, LEVELS
        d = getattr(self, "_games", None)
        gsi = await asyncio.to_thread(lambda: [gi.gsi_status(g) for g in gi.GSI_GAMES])
        return {
            "session": d.snapshot() if d else {"active": False},
            "levels": [{"id": lv, "name": LEVEL_NAMES[lv]} for lv in LEVELS],
            "presence": self.settings.get("game_presence", {}) or {},
            "presence_default": self.settings.get("game_presence_default", "reactions"),
            "auto_activate": bool(self.settings.get("game_auto_activate", False)),
            "games": self.settings.get("game_processes", []) or [],
            "not_games": self.settings.get("game_not_processes", []) or [],
            "gsi": gsi,
            "global_fso_disabled": await asyncio.to_thread(fullscreen.global_fso_disabled),
        }

    async def cmd_game_auto_activate_set(self, msg: dict):
        enabled = bool(msg.get("enabled", False))
        self.settings.set("game_auto_activate", enabled)
        self._emit({"type": "settings", "settings": self.settings_snapshot()})
        return {"game_auto_activate": enabled}

    async def cmd_game_presence_set(self, msg: dict):
        key = str(msg.get("key") or "").strip().lower()
        if not key:
            raise ApiError("bad_request", "нет key (exe игры)")
        level = self._director().set_level(key, str(msg.get("level") or ""))
        self._emit({"type": "settings", "settings": self.settings_snapshot()})
        return {"key": key, "level": level}

    async def cmd_game_mark(self, msg: dict):
        """«Это игра» / «это не игра» для exe: списки game_processes / game_not_processes."""
        exe = str(msg.get("exe") or "").strip().lower()
        if not exe.endswith(".exe") or len(exe) > 120:
            raise ApiError("bad_request", "нужно имя exe, например game.exe")
        is_game = bool(msg.get("is_game", True))
        games = [g for g in (self.settings.get("game_processes", []) or []) if g != exe]
        not_games = [g for g in (self.settings.get("game_not_processes", []) or []) if g != exe]
        (games if is_game else not_games).append(exe)
        self.settings.set("game_processes", games)
        self.settings.set("game_not_processes", not_games)
        self._emit({"type": "settings", "settings": self.settings_snapshot()})
        return {"games": games, "not_games": not_games}

    async def cmd_gsi_install(self, msg: dict):
        from desktop.core import game_integrations as gi
        game = str(msg.get("game") or "")
        if game not in gi.GSI_GAMES:
            raise ApiError("bad_request", "игра: cs2 или dota2")
        return await asyncio.to_thread(gi.install_gsi, game, self._director().gsi_token)

    async def cmd_ink_test(self, msg: dict):
        """«Проверить сцену»: обвести центр «экрана Сакуры» на 4 с — видно, тот ли монитор выбран."""
        from desktop.core import screens
        from desktop.core.features import get_ink_manager
        b = screens.target()
        w, h = (b.width, b.height) if b else (1920, 1080)
        screens.note_shot_size(w, h)
        cx, cy, r = w // 2, h // 2, min(w, h) // 8
        shapes = (f"circle {cx - r} {cy - r} {cx + r} {cy + r};"
                  f" arrow {cx - 3 * r} {cy - 2 * r} {cx - r} {cy - r // 2};"
                  f" text {cx - r} {cy + r + 40} Я здесь ✿")
        get_ink_manager().draw(shapes, duration=4)
        return {"display": screens.describe()}

    async def cmd_fullscreen_fix(self, msg: dict):
        """Только по явному действию Мастера: снять «Отключить оптимизацию во весь экран»."""
        from desktop.core import fullscreen
        if msg.get("scope") == "global":
            return await asyncio.to_thread(fullscreen.enable_global_fso)
        path = str(msg.get("path") or "")
        if not path.lower().endswith(".exe"):
            raise ApiError("bad_request", "нужен путь к exe игры")
        return await asyncio.to_thread(fullscreen.enable_fso_for, path)

    async def cmd_server(self, msg: dict):
        inner = msg.get("message")
        if not isinstance(inner, dict) or not inner.get("type"):
            raise ApiError("bad_request", "нет message.type")
        return await self.link.request(inner)

    # ── запуск ─────────────────────────────────────────────────────
    # ── мгновенный трек (события SMTC → окно ≤ 300 мс) ──
    MUSIC_METRIC_N = 200

    def _on_music_state(self, st: dict, t_event: float | None):
        import collections
        if not hasattr(self, "_music_t"):
            self._music_t, self._music_ms = {}, collections.deque(maxlen=self.MUSIC_METRIC_N)
            self._covers = {}
        if t_event is not None:
            self._music_t[st["seq"]] = t_event
            while len(self._music_t) > 50:
                self._music_t.pop(next(iter(self._music_t)))
        self._emit({"type": "music_state", "state": st})
        if st.get("status") == "ok":
            track = {k: st.get(k) for k in ("title", "artist", "album")}
            track["status"] = "играет" if st.get("playing") else "пауза"
            agent = self._agent
            if agent is not None:
                agent._current_track = {**getattr(agent, "_current_track", {}), **track}
                if st.get("changed") in ("track", "restart"):
                    push = getattr(agent, "push_current_track", None)
                    if push is not None:
                        asyncio.ensure_future(push())
            if st.get("changed") == "track":
                asyncio.ensure_future(self._music_cover(st))

    async def _music_cover(self, st: dict):
        """Обложка — асинхронно, после текста; кэш по (artist, title, album)."""
        from desktop.core.media.smtc_watch import track_key
        key = track_key(st)
        cover = self._covers.get(key)
        if cover is None:
            try:
                from desktop.core import music
                from desktop.core.media.yandex_remote import _cover_url
                cover = _cover_url(await music.smtc_cover()) or ""
            except Exception:  # noqa: BLE001
                cover = ""
            if len(self._covers) > 64:
                self._covers.pop(next(iter(self._covers)))
            self._covers[key] = cover
        if cover:
            self._emit({"type": "music_cover", "seq": st["seq"], "cover": cover})

    async def cmd_music_ui_ack(self, msg: dict):
        """Окно применило music_state: время «событие SMTC → окно»."""
        import time as _t
        t0 = getattr(self, "_music_t", {}).pop(msg.get("seq"), None)
        if t0 is None:
            return None
        ms = int((_t.monotonic() - t0) * 1000)
        self._music_ms.append(ms)
        log.info("[music] event→ui %d ms", ms)
        return {"ms": ms}

    async def cmd_ym_token_check(self, msg: dict):
        """«Проверить токен» (Настройки → Секреты): что доступно по токену — только статусы и счётчики."""
        from desktop.core.media.yandex_api import YandexApi
        return await YandexApi().inventory()

    # ── Настройки → «Безопасность»: защищённый канал (securechannel/1) ──
    def _keystore(self):
        import os as _os

        from desktop.core.securechannel.keys import KeyStore
        restrict = self._restrict if _os.name == "nt" else None
        return KeyStore(_os.path.join(config.DATA_DIR, "secure"), restrict=restrict)

    async def cmd_secure_status(self, msg: dict):
        ks = self._keystore()
        return {"keys": await asyncio.to_thread(ks.status), "channel": self.channel_state(),
                "mode": config.SERVER_TRANSPORT or "ws", "pinned": bool(config.SERVER_PUBKEY_SHA256)}

    async def cmd_secure_pair(self, msg: dict):
        """Спаривание по 8 словам или QR (текст sakura-pair://1): XXpsk3, сохранение ключей."""
        import websockets

        from desktop.core.securechannel.client import SecureError, xx_pair
        from desktop.core.securechannel.keys import fingerprint
        from desktop.core.securechannel.pairing import PairingError, parse_qr_uri, words_to_psk
        try:
            if msg.get("uri"):
                qr = parse_qr_uri(str(msg["uri"]))
                url, words, expected = qr["url"], qr["words"], qr["server_pub"]
            else:
                url, words, expected = str(msg.get("url") or config.VPS_WS_URL), str(msg.get("words") or ""), None
            psk = words_to_psk(words)
        except PairingError as e:
            raise ApiError("bad_request", str(e)) from None
        ks = self._keystore()
        priv, pub = await asyncio.to_thread(ks.device_keypair)
        info = {"name": str(msg.get("name") or config.DEVICE_ID)[:40], "kind": "pc", "device_id_hint": config.DEVICE_ID}
        try:
            async with websockets.connect(url, open_timeout=10, max_size=None, proxy=None, compression=None) as ws:
                res = await xx_pair(ws, priv, psk, info, expected_server_pub=expected)
        except SecureError as e:
            raise ApiError("failed", str(e)) from None
        except OSError:
            raise ApiError("failed", "сервер недоступен — проверьте адрес и интернет") from None
        await asyncio.to_thread(ks.save_server, res["server_pub"], res["device_id"] or config.DEVICE_ID, url)
        return {"device_id": res["device_id"], "server_fp": res["server_fp"], "device_fp": fingerprint(pub),
                "restart_suggested": True}

    async def cmd_secure_reset(self, msg: dict):
        ks = self._keystore()
        await asyncio.to_thread(ks.reset)
        return {"keys": await asyncio.to_thread(ks.status)}

    async def cmd_secure_devices(self, msg: dict):
        """Список устройств сервера (когда сервер отдаёт); сейчас — честное «сервер ещё не поддерживает»."""
        try:
            return await self.link.request({"type": "secure_devices"})
        except ApiError:
            raise
        except Exception:  # noqa: BLE001
            raise ApiError("unsupported", "сервер ещё не поддерживает список устройств") from None

    # ── Безопасность управления: аварийная остановка, последние действия, подтверждения ──
    async def cmd_panic(self, msg: dict):
        """PANIC_HOTKEY / кнопка: остановить речь, отменить выключение, приостановить управление ПК."""
        from desktop.core.control import safety
        on = msg.get("on", True) is not False
        safety.panic(on)
        if on:
            agent = self._agent
            player = getattr(agent, "player", None)
            if player is not None:
                player.interrupt()
            browser_agent = getattr(agent, "browser_agent", None)
            task = getattr(agent, "_window_task", None)
            if task is not None:
                task.cancelled = True
            if browser_agent is not None:
                browser_agent.cancel_all()  # задачи в браузере тоже останавливаются
            try:
                from desktop.core.platform import get_platform
                await asyncio.to_thread(get_platform().power, "shutdown_cancel")
            except Exception:  # noqa: BLE001
                pass
        self._emit({"type": "control_paused", "on": on})
        return {"paused": on}

    async def cmd_actions_recent(self, msg: dict):
        from desktop.core.control import safety
        asker = getattr(self._agent, "confirmations", None)
        return {"actions": safety.recent(), "pending": asker.pending() if asker else [],
                "paused": safety.PAUSED["on"]}

    async def cmd_confirm_answer(self, msg: dict):
        asker = getattr(self._agent, "confirmations", None)
        if asker is None or not asker.answer(str(msg.get("id")), msg.get("yes") is True, msg.get("choice")):
            raise ApiError("not_found", "запрос подтверждения уже закрыт")
        return {"ok": True}

    # ── Диагностика, журнал, обновление ──
    LOG_HIDE = ("token", "key", "secret", "password", "пароль")

    async def cmd_logs_tail(self, msg: dict):
        """Последние строки sakura.log; строки со словами token/key/secret/password скрываются целиком."""
        n = max(10, min(int(msg.get("n") or 200), 1000))
        path = os.path.join(config.LOG_DIR, "sakura.log")
        try:
            with open(path, encoding="utf-8", errors="replace") as f:
                lines = f.readlines()[-n:]
        except OSError:
            return {"lines": [], "path": path}
        safe = ["[строка скрыта: служебные данные]" if any(w in ln.lower() for w in self.LOG_HIDE) else ln.rstrip("\n")
                for ln in lines]
        return {"lines": safe, "path": path}

    async def cmd_diagnostics(self, msg: dict):
        import platform as _pf
        import sys as _sys
        return {"python": _sys.version.split()[0], "os": _pf.platform(), "pid": os.getpid(),
                "device_id": config.DEVICE_ID, "offline": bool(config.OFFLINE),
                "server": {"online": self.link.state_event().get("server") == "online",
                           "proto": self.link.state_event().get("proto")},
                "music": await self.cmd_music_metrics({}), "data_dir": config.DATA_DIR, "log_dir": config.LOG_DIR,
                "channel": self.channel_state()}

    def channel_state(self) -> dict:
        """Канал до сервера: транспорт, защищён ли, причина отката, возраст сеанса и rekey (без ключей)."""
        st = dict(getattr(self, "_channel", None) or {"transport": None, "secure": False})
        agent = getattr(self, "_agent", None)
        ws = getattr(agent, "_ws", None) if agent is not None else None
        stats = getattr(ws, "stats", None)
        if callable(stats):
            st.update({k: v for k, v in stats().items() if k in ("age_s", "rekeys", "session")})
        st["proto"] = self.link.state_event().get("proto")
        return st

    @staticmethod
    def _repo_dir() -> str:
        return os.path.dirname(os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

    @staticmethod
    def _git(*args, timeout=60) -> tuple[int, str]:
        import subprocess
        r = subprocess.run(["git", "-C", CoreService._repo_dir(), *args], capture_output=True, text=True,
                           timeout=timeout, creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0))
        return r.returncode, (r.stdout or r.stderr).strip()

    async def cmd_update_status(self, msg: dict):
        """Есть ли обновление: git fetch и сравнение с веткой на сервере (без изменения файлов)."""
        code, branch = await asyncio.to_thread(self._git, "rev-parse", "--abbrev-ref", "HEAD")
        if code:
            raise ApiError("unavailable", "это не git-репозиторий — обновите вручную")
        await asyncio.to_thread(self._git, "fetch", "--quiet", "origin", branch)
        _, counts = await asyncio.to_thread(self._git, "rev-list", "--left-right", "--count", f"HEAD...origin/{branch}")
        ahead, behind = (int(x) for x in (counts.split() + ["0", "0"])[:2])
        _, dirty = await asyncio.to_thread(self._git, "status", "--porcelain", "--untracked-files=no")
        news: list[str] = []
        if behind:
            _, out = await asyncio.to_thread(self._git, "log", "--format=%s", "-10", f"HEAD..origin/{branch}")
            news = [ln[:140] for ln in out.splitlines() if ln.strip()]
        return {"branch": branch, "behind": behind, "ahead": ahead, "dirty": bool(dirty), "news": news}

    async def cmd_update_pull(self, msg: dict):
        """Обновить по кнопке: только перемотка вперёд (git pull --ff-only), без локальных изменений."""
        st = await self.cmd_update_status({})
        if st["dirty"]:
            raise ApiError("conflict", "есть несохранённые изменения в коде — обновление не выполняю")
        if not st["behind"]:
            return {"updated": False, "detail": "обновлений нет"}
        from desktop.core import support
        out = await asyncio.to_thread(support.update_with_rollback, st["branch"], config.DATA_DIR)
        log.info("[update] %s", out.get("detail"))
        if not out.get("updated") and not out.get("rolled_back"):
            raise ApiError("failed", out["detail"])
        return out

    async def cmd_problem_report(self, msg: dict):
        """«Отчёт о проблеме»: архив журналов и версий без секретов и без содержимого разговора."""
        from desktop.core import support
        diag = await self.cmd_diagnostics({})
        path = await asyncio.to_thread(support.problem_report, config.LOG_DIR,
                                       os.path.join(config.DATA_DIR, "reports"),
                                       {"device_id": diag.get("device_id"), "server": diag.get("server")})
        return {"path": path}

    async def cmd_music_metrics(self, msg: dict):
        vals = sorted(getattr(self, "_music_ms", []))
        if not vals:
            return {"count": 0}
        pick = lambda q: vals[min(len(vals) - 1, int(q * len(vals)))]  # noqa: E731
        return {"count": len(vals), "p50": pick(0.5), "p95": pick(0.95), "max": vals[-1]}

    async def _start_music_watch(self):
        if os.name != "nt":
            return
        try:
            from desktop.core.media.smtc_watch import SmtcWatch
            self._music_watch = SmtcWatch(self._on_music_state)
            await self._music_watch.start()
        except Exception as e:  # noqa: BLE001
            log.warning("[music] наблюдатель SMTC не запущен: %s", type(e).__name__)

    def _start_companion_features(self):
        """Автозапуск подсистем Capri Companion Suite при старте ядра."""
        try:
            from desktop.core.features import (
                get_care_manager,
                get_clip_buffer,
                get_husk_manager,
                get_ink_manager,
                get_lookout_engine,
            )
            # 1. Husk manager (тело для AI-агентов)
            husk = get_husk_manager()
            husk.on_notify = lambda title, text: self._emit(
                {"type": "notify", "text": f"{title}: {text}", "level": "info"}
            )

            def _husk_say(text: str):
                self._emit({"type": "notify", "text": text, "level": "info"})
                if self._agent and getattr(self._agent, "_state", "") not in ("speaking", "thinking"):
                    prompt = f'[Оповещение]: Скажи голосом для Мастера: "{text}"'
                    self._agent.submit_user_text(prompt, source="husk")
            husk.on_say = _husk_say
            husk.start()

            # 2. Ink manager -> отправка событий рисования в UI
            ink = get_ink_manager()
            from desktop.core import screens
            ink.on_render = lambda shapes: self._emit({
                "type": "ink_render", "shapes": shapes, "space": screens.ink_space(),
                "duration": getattr(ink.current_drawing, "duration", 10.0)})

            # 3. Clip buffer -> фоновый буфер последних 30-60 секунд (кадры подаются только при активности)
            clips = get_clip_buffer()

            # 4. Care manager -> периодические напоминания
            care = get_care_manager()
            care.on_care_nudge = lambda k, msg: self._emit(
                {"type": "notify", "text": f"Сакура: {msg}", "level": "info"}
            )

            # 5. Lookout engine
            lookout = get_lookout_engine()
            lookout.on_alert = lambda msg: self._emit({"type": "notify", "text": msg, "level": "info"})
            # Текст экрана — встроенный OCR Windows по выбранному монитору (без сети).
            from desktop.core import ocr
            lookout.capture_func = ocr.screen_text

            # 5b. Игры: определение по процессу, GameSense, игровые API, клипы, тильт, приглушение.
            from desktop.core.game_director import GameDirector

            def _send_game(msg: dict):
                if self._agent is not None:
                    self._agent.send_threadsafe(
                        {**msg, "device_id": config.DEVICE_ID, "token": config.WS_TOKEN.strip()}
                    )

            self._games = GameDirector(self.settings, emit=self._emit, send_server=_send_game, bus=self.bus,
                                       clips=clips)
            self._games.start()

            # 6. Управление режимом игры / компаньона через шину
            def _on_bus_game_mode(data):
                on = bool(data.get("on", False)) if isinstance(data, dict) else bool(data)
                if hasattr(self, "_games") and self._games is not None:
                    self._games.set_manual_mode(on)
            self.bus.on("game_mode", _on_bus_game_mode)

            # 6. Call Mode & Watch Along loopback speech listener (захват речи друга из Discord/видео)
            from desktop.core.features import (
                get_call_mode_manager,
                get_loopback_speech_listener,
                get_watch_along_manager,
            )
            cm = get_call_mode_manager()
            cm.on_say_in_call = lambda text: self._emit(
                {"type": "notify", "text": f"Сакура (в звонок): {text}", "level": "info"}
            )
            cm.on_notify = lambda title, text: self._emit(
                {"type": "notify", "text": f"{title}: {text}", "level": "info"}
            )

            wa = get_watch_along_manager()
            wa.on_comment = lambda text: self._emit({"type": "notify", "text": f"Сакура: {text}", "level": "info"})

            def _is_loopback_active():
                return cm.active or wa.active

            def _is_tts_playing():
                if self._agent and getattr(self._agent, "player", None):
                    return self._agent.player.is_playing()
                return False

            _last_caller_reply = 0.0
            from desktop.core.discord_rpc import get_discord_rpc_manager
            drpc = get_discord_rpc_manager()
            drpc.start()

            def _on_caller_speech(text: str):
                nonlocal _last_caller_reply
                clean = text.lower().strip()
                import re
                clean = re.sub(r'\bс[аоеи][кг]ур[а-я]*\b', 'сакура', clean)

                # Имя и статус говорящего участника из Discord
                speaker_name, speaker_id, is_master = drpc.get_active_speaker(include_self=False)
                speaker_label = speaker_name or "Друг"

                # 1. Уведомление в UI с конкретным именем участника
                cm.process_caller_speech(text, speaker_name=speaker_label)
                now = time.monotonic()
                has_sakura = bool(re.search(r'\bсакур[а-я]*\b', clean))

                # 2. Если собеседник обратился к Сакуре («Сакура, ...»)
                if has_sakura and not cm.held_request:
                    if (now - _last_caller_reply) > 5.0:
                        if self._agent and getattr(self._agent, "_state", "") not in ("thinking", "speaking"):
                            _last_caller_reply = now
                            if is_master:
                                prompt = f"[В звонке Discord говорит Мастер]: \"{text}\". Ответь Мастеру."
                            else:
                                prompt = (
                                    f'[В звонке Discord говорит {speaker_label}]: "{text}". '
                                    f"Ответь {speaker_label} едко, с сарказмом и в характере Сакуры, "
                                    "коротко в 1 предложение, обратившись к нему по имени."
                                )
                            self._agent.submit_user_text(prompt, source="call")

            loopback = get_loopback_speech_listener()
            loopback.is_active_fn = _is_loopback_active
            loopback.is_muted_fn = _is_tts_playing
            loopback.on_caller_speech = _on_caller_speech
            loopback.on_watch_speech = lambda text: (wa.feed_speech(text), wa.maybe_comment())
            if self._agent and getattr(self._agent, "hearing", None):
                loopback.recognizer = getattr(self._agent.hearing, "recognizer", None)
            loopback.start()

            log.info(
                "[companion] Все подсистемы Capri Suite (Husk, Ink, Clips, Care, Lookout, LoopbackSpeech) "
                "успешно запущены"
            )
        except Exception as e:
            log.warning("[companion] Ошибка инициализации подсистем: %s", e)

    async def run(self, api_port: int = 0):
        await self.api.start(api_port)
        from desktop.core import support
        support.confirm_started(config.DATA_DIR)  # ядро после обновления поднялось — откат не нужен
        asyncio.ensure_future(self._start_music_watch())
        if self.media is not None:
            self.media.start()
            self._emit({"type": "media_settings", "settings": self.media.snapshot()})
        if self._agent is None:
            from desktop.core.agent import Agent
            factory = self._agent_factory or Agent
            # Конструктор тяжёлый (модели STT) — в потоке, чтобы API отвечал.
            self._agent = await asyncio.to_thread(factory, self.bus, server_link=self.link)
            self._agent.media = self.media
            self._attach_vision()
            from desktop.core import screens
            screens.set_target(self.settings.get("target_display"))
            self._start_companion_features()
            self._apply_voice_settings()
            self._emit({"type": "settings", "settings": self.settings_snapshot()})
        await self._agent.run()
