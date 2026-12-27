"""WebSocket device handler — extracted from adapters/voice.py.

ws_handler, _execute_plan, _register_command, _resolve_command_status,
speak_now_playing_result.
"""

from __future__ import annotations

import asyncio
import json
import logging
import time
import uuid
import random

from modules.state import _pending_commands, connected_devices, _plan_cancel
from sakura_core import turn_timing, voice_turns
from sakura_core.tasks import spawn

log = logging.getLogger("sakura.ws")


def _cleanup_pending_commands():
    now = time.monotonic()
    expired = [k for k, v in _pending_commands.items() if now - v["ts"] > 300]
    for k in expired:
        del _pending_commands[k]


def _register_command(action: str, device: str, source: str = "", chat_id: int | None = None) -> str:
    cmd_id = uuid.uuid4().hex[:12]
    _pending_commands[cmd_id] = {
        "action": action, "device": device,
        "ts": time.monotonic(), "status": "sent",
        # Голосовой ход команды: ответ по command_result — с его turn_id.
        "turn": voice_turns.current(),
        "source": source,
        "chat_id": chat_id,
    }
    _cleanup_pending_commands()
    return cmd_id


def _resolve_command_status(device: str, ok: bool, detail: str) -> str:
    now = time.monotonic()
    best_id, best_ts = None, -1
    for cmd_id, cmd in _pending_commands.items():
        if cmd["status"] == "sent" and cmd["device"] == device and now - cmd["ts"] < 300:
            if cmd["ts"] > best_ts:
                best_ts, best_id = cmd["ts"], cmd_id
    if best_id:
        _pending_commands[best_id]["status"] = "executed" if ok else "failed"
        _pending_commands[best_id]["detail"] = detail
        return _pending_commands[best_id]["status"]
    return "executed" if ok else "failed"


PLAN_WAIT_ACK = True


async def _execute_plan(plan: dict, master_key: str, ws_dev, device_id) -> tuple[bool, str]:
    steps = plan.get("steps", [])
    summary = plan.get("summary", "задача")

    for i, step in enumerate(steps):
        if _plan_cancel.get(master_key):
            _plan_cancel.pop(master_key, None)
            return False, f"План остановлен на шаге {i + 1} по запросу Мастера."

        action = step.get("action", "")
        arg = step.get("arg", "")

        if action == "wait":
            try:
                wait_sec = min(int(arg), 10)
            except (ValueError, TypeError):
                wait_sec = 1
            await asyncio.sleep(wait_sec)
            continue

        if not ws_dev:
            return False, "Устройство offline, план не может быть выполнен."

        full_action = f"{action}:{arg}" if arg and ":" not in action else action
        _cmd_id = _register_command(full_action, device_id or "laptop")
        await ws_dev.send(json.dumps({"type": "command", "action": full_action, "id": _cmd_id}))

        if PLAN_WAIT_ACK:
            for _ in range(50):
                await asyncio.sleep(0.2)
                cmd = _pending_commands.get(_cmd_id, {})
                if cmd.get("plan_outcome"):
                    if cmd["plan_outcome"] != "done":
                        return False, f"План остановлен на шаге {i + 1}. Успех не подтверждён."
                    break
            else:
                return False, f"План остановлен на шаге {i + 1}: {full_action} — таймаут ожидания"
        else:
            await asyncio.sleep(1.0)

    if not PLAN_WAIT_ACK:
        return False, "Команды отправлены. Результат не подтверждён."
    return True, f"План выполнен: {summary}"


async def speak_now_playing_result(cmd_id: str, ws_dev, device_id: str, bot) -> None:
    import modules.state as st
    from modules.tts_server import stream_tts_to_device
    from config import MASTER_ID

    try:
        for _ in range(125):
            await asyncio.sleep(0.2)
            _cmd = st._pending_commands.get(cmd_id, {})
            if _cmd.get("spoken") or _cmd.get("status") in ("executed", "failed"):
                break
        _cmd    = st._pending_commands.get(cmd_id, {})
        _status = _cmd.get("status", "sent")
        _detail = (_cmd.get("detail") or "").strip()
        if _cmd.get("spoken"):
            return
        if _status == "executed" and _detail:
            _reply = _detail
        else:
            _reply = ("Не вижу, что сейчас играет — Яндекс Музыка не отвечает. "
                      "Похоже, она не запущена.")
        _cmd["answered"] = True
        log.info(f"[голос] ответ: {_reply!r}")
        if ws_dev:
            await stream_tts_to_device(_reply, ws_dev, device_id, literal=True)
        try:
            await bot.send_message(MASTER_ID, _reply)
        except Exception as e:
            log.debug(f"[music] now_playing tg: {type(e).__name__}: {e}")
    except Exception as e:
        log.debug(f"[music] now_playing: {type(e).__name__}: {e}")


def _peer(websocket) -> str:
    """host:port клиента для логов (как у [ws_auth] ОТКЛОНЕНО)."""
    addr = getattr(websocket, "remote_address", None)
    if isinstance(addr, tuple) and len(addr) >= 2:
        return f"{addr[0]}:{addr[1]}"
    return str(addr)


async def _presence_input(device_id: str) -> None:
    """Ввод на устройстве → оно активное; сменилось — сообщить клиентам.
    Ошибки только в лог."""
    try:
        from modules import presence_sync
        from sakura_core.ws_protocol import announce_presence_transfer
        await asyncio.to_thread(presence_sync.note_input, device_id)
        await announce_presence_transfer()
    except Exception as e:
        log.warning(f"[ws] presence-input {device_id}: {type(e).__name__}: {e}")


async def ws_handler(websocket):
    from adapters.telegram import bot, send_safe
    from modules.ws_auth import check_token, is_master_device, reject
    from modules.ws_auth import WS_AUTH_TIMEOUT_SECONDS
    from modules.device_manager import set_device_offline
    from modules.presence_sync import set_offline as ps_offline
    from modules import presence_sync
    from modules.rituals import should_farewell, get_farewell_prompt, mark_farewell
    from modules.app_mapping import find_vip_by_name
    from sakura_core.memory_tasks import clean_slate
    from sakura_core.apps import analyze_apps
    from sakura_core.llm import ask_gemini, ask_gemini_voice
    from adapters.voice import _get_active_ws

    from sakura_core import secure_policy
    from securechannel.frames import is_secure_frame

    device_id = None
    shutdown = False
    log.info(f"[ws] connection open {_peer(websocket)}")
    try:
        try:
            first_raw = await asyncio.wait_for(
                websocket.recv(), timeout=WS_AUTH_TIMEOUT_SECONDS
            )
        except asyncio.TimeoutError:
            await reject(websocket, reason="authentication timeout")
            return

        # ── защищённый канал (docs/security/PROTOCOL.md) ─────────────
        # Первое сообщение — кадр Noise: рукопожатие, дальше websocket —
        # обёртка, которая сама шифрует и расшифровывает JSON.
        sc_mode = secure_policy.mode()
        noise_device = None
        if is_secure_frame(first_raw):
            if sc_mode == "off":
                log.info(f"[ws] transport=noise secure=false {_peer(websocket)} — "
                         f"SECURE_CHANNEL=off, закрытие 4400")
                await websocket.close(4400, "secure channel disabled")
                return
            from securechannel.server import accept
            conn = await accept(websocket, bytes(first_raw), secure_policy.context())
            if conn is None:
                return                      # спаривание или отказ — уже закрыто
            websocket, noise_device = conn, conn.device_id
            try:
                first_raw = await asyncio.wait_for(websocket.recv(),
                                                   timeout=WS_AUTH_TIMEOUT_SECONDS)
            except asyncio.TimeoutError:
                await websocket.close(4408, "no register")
                return
        elif sc_mode == "required":
            log.info(f"[ws] transport=ws secure=false {_peer(websocket)} — "
                     f"SECURE_CHANNEL=required, закрытие 4412")
            await websocket.close(4412, "secure channel required")
            return
        conn_secure = noise_device is not None or secure_policy.is_local_peer(
            secure_policy.peer_ip(websocket))
        log.info(f"[ws] transport={'noise' if noise_device else 'ws'} "
                 f"secure={str(conn_secure).lower()} {_peer(websocket)}"
                 + (f" device={noise_device}" if noise_device else ""))

        def _authorized(msg: dict) -> bool:
            # Noise: устройство уже доказало ключ — токен не нужен.
            return noise_device is not None or check_token(msg)

        try:
            first_data = json.loads(first_raw)
        except (TypeError, ValueError):
            await reject(websocket, reason="invalid authentication message")
            return
        if not isinstance(first_data, dict) or not _authorized(first_data):
            await reject(websocket, reason="invalid token on first message")
            return

        async def incoming_messages():
            yield first_raw
            async for message in websocket:
                yield message

        async for raw in incoming_messages():
            try:
                data     = json.loads(raw)
                msg_type = data.get("type")

                if not _authorized(data):
                    await reject(websocket, reason=f"invalid token on '{msg_type}'")
                    return
                if noise_device is not None:
                    # device_id — из реестра по ключу Noise, не из сообщения.
                    if data.get("device_id") not in (None, noise_device):
                        log.warning(f"[ws] transport=noise device={noise_device}: "
                                    f"в сообщении device_id={data.get('device_id')!r} — заменён")
                    data["device_id"] = noise_device
                if (secure_policy.is_private(msg_type) and not conn_secure
                        and secure_policy.requires_secure()):
                    log.info(f"[ws] transport=ws secure=false {_peer(websocket)}: "
                             f"'{msg_type}' только по защищённому каналу")
                    await websocket.send(json.dumps(
                        secure_policy.secure_error(data.get("request_id")), ensure_ascii=False))
                    continue

                dev_from_msg = data.get("device_id")
                if msg_type in ("voice_command", "apps_list"):
                    if not is_master_device(dev_from_msg):
                        await reject(websocket, reason=f"'{msg_type}' denied: not master device ({dev_from_msg!r})")
                        return

                if msg_type in presence_sync.INPUT_TYPES and is_master_device(dev_from_msg):
                    # Голос или текст с устройства → оно активное сразу.
                    # Фоном: голосовой ход не ждёт присутствие.
                    spawn(_presence_input(dev_from_msg), name="presence-input")

                async def _translate_en(query_text: str) -> str:
                    q = (query_text or "").strip()
                    if not q or q.isascii():
                        return q
                    try:
                        from config import VOICE_MODEL_CHAIN
                        tr = await ask_gemini(
                            f"Translate this image search query to 1-4 concise English keywords only, no punctuation: {q}",
                            save_history=False, search=False, chain=VOICE_MODEL_CHAIN,
                        )
                        tr = (tr or "").strip().strip('"\'.,!?')
                        return tr or q
                    except Exception:
                        return q

                _ctx = {
                    "ask_gemini": ask_gemini,
                    "ask_gemini_voice": ask_gemini_voice,
                    "send_safe": send_safe,
                    "_find_vip_by_name": find_vip_by_name,
                    "_translate_en": _translate_en,
                    "_clean_slate": clean_slate,
                    "_execute_plan": _execute_plan,
                    "_register_command": _register_command,
                    "_resolve_command_status": _resolve_command_status,
                    "_get_active_ws": _get_active_ws,
                    "analyze_apps": analyze_apps,
                    "_gemini_client": None,
                    "bot": bot,
                    "PLAN_WAIT_ACK": PLAN_WAIT_ACK,
                }

                HANDLERS = {
                    "register": handle_register,
                    "ping": handle_ping,
                    "bye": handle_bye,
                    "apps_list": handle_apps_list,
                    "screen_context": handle_screen_context,
                    "command_result": handle_command_result,
                    "kettle_ready": handle_kettle_ready,
                    "game_session_start": handle_game_session_start,
                    "game_event": handle_game_event,
                    "game_session_end": handle_game_session_end,
                    "notification": handle_notification,
                    "tg_message": handle_tg_message,
                    "voice_command": handle_voice_command,
                    "delivery_ack": handle_delivery_ack,
                }
                _SPAWNED_V1_HANDLERS = frozenset({
                    "apps_list", "screen_context", "command_result", "kettle_ready",
                    "game_session_start", "game_event", "game_session_end",
                    "notification", "tg_message",
                })
                handler = HANDLERS.get(msg_type)
                from sakura_core import proto_v2
                if proto_v2.is_v2(msg_type):
                    spawn(proto_v2.handle(websocket, data, _ctx),
                          name=f"v2-{msg_type}-{dev_from_msg}")
                elif msg_type == "vision_request":
                    # «Спросить про окно»: модель думает секунды — задачей,
                    # цикл сокета читает дальше.
                    from sakura_core import vision_request
                    spawn(vision_request.handle(websocket, data),
                          name=f"vision-request-{dev_from_msg}")
                elif msg_type == "vision.frame":
                    # Ответ ПК на vision.capture: отдать ожидающему запросу
                    # (sakura_core/vision/capture.py); кадр не логируется.
                    from sakura_core.vision import capture as _vision_capture
                    await _vision_capture.handle_frame(websocket, data)
                elif msg_type == "computer_step":
                    # Шаг computer.do: модель смотрит кадр — задачей, цикл
                    # сокета читает дальше.
                    from sakura_core import computer_use
                    spawn(computer_use.handle(websocket, data),
                          name=f"computer-step-{dev_from_msg}")
                elif msg_type == "game_state_update":
                    from modules import game_sessions as gs
                    gs.set_game_state(dev_from_msg or "laptop", data)
                elif msg_type == "sing_line":
                    # Подпевка в караоке: сразу в Gemini Live SING_SYSTEM без задержки LLM.
                    line = " ".join(str(data.get("text") or "").split())[:240]
                    if line:
                        from modules.tts_server import stream_tts_to_device
                        spawn(stream_tts_to_device(
                            f"[РЕЖИМ: пение] {line}", websocket, dev_from_msg or "pc", literal=True
                        ), name=f"sing-line-{dev_from_msg}")
                elif msg_type == "hud_map_request":
                    from sakura_core import hud_mapper_vlm
                    spawn(hud_mapper_vlm.handle_hud_map(websocket, data, _ctx),
                          name=f"hud-map-{dev_from_msg}")
                elif msg_type == "hud_crop_read_request":
                    from sakura_core import hud_mapper_vlm
                    spawn(hud_mapper_vlm.handle_hud_crop_read(websocket, data, _ctx),
                          name=f"hud-crop-{dev_from_msg}")
                elif msg_type == "voice_command":
                    # Голосовой ход — задачей (voice_turns): цикл сокета
                    # читает дальше, новый запрос того же устройства
                    # вытесняет незавершённый ход, а не ждёт его.
                    voice_turns.start(
                        dev_from_msg or "laptop", websocket,
                        lambda d=data, c=_ctx, h=handler: h(websocket, d, c),
                        speak=data.get("speak") is not False)
                elif handler:
                    if msg_type in _SPAWNED_V1_HANDLERS:
                        spawn(handler(websocket, data, _ctx),
                              name=f"v1-{msg_type}-{dev_from_msg}")
                    else:
                        await handler(websocket, data, _ctx)
                else:
                    log.warning(f"unknown msg_type: {msg_type}")

                if msg_type in ("register", "ping", "voice_command"):
                    device_id = data.get("device_id")

                if msg_type in ("register", "ping", "bye"):
                    shutdown = msg_type == "bye" and data.get("reason") == "shutdown" and dev_from_msg == device_id
                if msg_type != "ping":
                    update_current_track(data)

            except Exception as e:
                log.error(f"[ws_handler] {e}")

    except Exception as e:
        log.debug(f"[ws_handler] {type(e).__name__}: {e}")
    finally:
        log.info(f"[ws] закрыт сокет {_peer(websocket)} device_id={device_id} "
                 f"code={getattr(websocket, 'close_code', None)} "
                 f"reason={getattr(websocket, 'close_reason', None)!r}")
        current = connected_devices.get(device_id) if device_id else None
        if current is not None and current is not websocket:
            # Клиент уже переподключился: устройство онлайн через новый
            # сокет — регистрацию и presence не трогаем.
            log.info(f"[ws] закрыт устаревший сокет device_id={device_id} "
                     f"(активен другой)")
        elif device_id:
            connected_devices.pop(device_id, None)
            st.device_tracks.pop(device_id, None)
            from sakura_core import proto_devices, proto_v2
            proto_v2.forget(device_id)
            from sakura_core import job_devices
            job_devices.forget(device_id)
            from sakura_core.vision import capture as _vision_capture
            _vision_capture.forget(device_id)
            await proto_devices.on_disconnect(device_id)
            await asyncio.to_thread(set_device_offline, device_id)
            await asyncio.to_thread(ps_offline, device_id)
            log.info(f"Устройство отключено: {device_id}")
            if not connected_devices:
                try:
                    from modules.tts_server import stop_warm_standby
                    await stop_warm_standby()
                except Exception:
                    pass

            if (shutdown and is_master_device(device_id) and presence_sync.is_pc(device_id)
                    and await asyncio.to_thread(should_farewell)):
                from sakura_core.ws_protocol import _optional_message

                def still_away():
                    return not any(is_master_device(d) and presence_sync.is_pc(d)
                                   for d in connected_devices)

                await _optional_message({"bot": bot}, "farewell", get_farewell_prompt,
                                        mark_farewell, valid=still_away)


import modules.state as st
from modules import acks
from config import MASTER_ID
from modules.chains import match_voice_trigger, list_voice_triggers, list_custom_chains
from modules.tts_server import (
    stream_tts_to_device,
    preconnect as tts_preconnect,
    release_preconnect as tts_release_preconnect,
    ensure_turn_end as tts_ensure_turn_end,
)
from modules.user_commands import parse_teaching, add as add_cmd, list_all as list_cmds
from modules.voice_info import pending_forget_active
from modules.pranks import should_prank, choose_prank, record_prank
from modules.web_search import search_and_fetch, needs_search, search_image, download_bytes
from modules.intimacy_mode import mark as _im_mark

log = logging.getLogger(__name__)

# Слова/фразы для чистки payload перед отправкой в Telegram/поиска.
# Вырезаются строго по границам слов — подстрочный replace калечил
# «мнение» → «ние», «задание» → «за ние» и т.п.
from sakura_core.send import (
    strip_payload_words as _strip_payload_words,
    has_tg_trigger as _has_tg_trigger,
    voice_to_tg as _voice_to_tg,
)


# ── Протокольные хендлеры перенесены в sakura_core/ws_protocol.py (7C-1) ──
from sakura_core.ws_protocol import (
    handle_register,
    handle_ping,
    handle_bye,
    handle_apps_list,
    handle_screen_context,
    handle_kettle_ready,
    handle_game_session_start,
    handle_game_event,
    handle_game_session_end,
    handle_notification,
    handle_tg_message,
    handle_command_result,
    handle_delivery_ack,
    update_current_track,
)

# ── execute_critical_action перенесён в sakura_core/executor.py (7C-2) ──
from sakura_core.pending_dialog import _handle_pending as _handle_pending_core



async def _handle_pending(text, text_lower, _mk, ws_dev, device_id, ctx, data) -> bool:
    """Обёртка: делегирует в sakura_core.pending_dialog."""
    return await _handle_pending_core(text, text_lower, _mk, ws_dev, device_id, ctx, data)


async def _maybe_run_scenario(data, ws_dev, ctx, speak) -> bool:
    """Фраза-условие сценария (v1): запуск сценария вместо обычного разбора.
    Сценарий с опасными действиями голосом не запускается."""
    from sakura_core import scenarios
    try:
        s = await asyncio.to_thread(scenarios.match_phrase, data.get("text") or "")
    except Exception as e:
        log.debug(f"[scenario] фраза: {type(e).__name__}: {e}")
        return False
    if s is None:
        return False
    if scenarios.dangerous_actions(s):
        await speak(f"У сценария «{s['name']}» есть опасные действия — запусти его из приложения.")
        return True
    await speak(f"Запускаю сценарий «{s['name']}».")

    async def _emit(event):
        if ws_dev is not None:
            try:
                await ws_dev.send(json.dumps(event, ensure_ascii=False))
            except Exception:
                pass
    spawn(scenarios.run(s, emit=_emit, device_ws=ws_dev, device_id=data.get("device_id"),
                        register_command=ctx.get("_register_command")),
          name=f"scenario-{s['id']}")
    return True


def prepare_voice():
    """Warm the first turn before accepting connections. No API calls or capture."""
    import gc

    from modules import chat_log, context, game_sessions  # noqa: F401
    from sakura_core import (  # noqa: F401
        chat_hooks, early_gate, power_confirm, proto_v2, scenarios, tts_control, work_requests,
    )
    from sakura_core.vision import intent, seen  # noqa: F401

    try:
        chat_log.is_paused()  # Initialize SQLite schema, without logging a fake turn.
    except Exception as exc:
        log.warning("Chat log unavailable at startup (%s)", type(exc).__name__)
    # Cold imports can otherwise trigger a full collection during first synthesis.
    gc.collect()


async def handle_voice_command(websocket, data, ctx) -> None:
    """Голосовой ход целиком: любой выход (в т.ч. ранние return — стоп
    озвучки, v3 confirm, pending — и исключения) закрывается tts_end.

    Клиент уходит в idle только по tts_end; потоковый ответ и команды без
    озвучки его не шлют. Если tts_end (в т.ч. с listen) уже ушёл в этом
    ходе — второго не будет."""
    # П.5: точка отсчёта голосовых бюджетов — приём голоса, а не старт
    # стрима/сборки ответа (классификация идёт параллельно, п.2).
    t_recv = time.monotonic()
    device_id = data.get("device_id")
    ws_dev = websocket or st.connected_devices.get(device_id)
    try:
        # Журнал чата: запрос — в журнал; «не записывай»/«запись» — здесь же.
        async def _speak(phrase):
            if ws_dev is not None:
                await stream_tts_to_device(phrase, ws_dev, device_id or "laptop", literal=True)
        from sakura_core import chat_hooks, errands, owner_memory, owner_permissions, personal_hints
        if await chat_hooks.on_voice_request(data, _speak):
            return
        if await owner_permissions.voice(websocket, data, _speak):
            return
        if await owner_memory.voice(websocket, data, _speak):
            return
        if await personal_hints.voice(websocket, data, _speak):
            return
        if await errands.voice(websocket, data, _speak, bot=ctx.get("bot")):
            return
        data.pop("_errand_source", None)
        if await _maybe_run_scenario(data, ws_dev, ctx, _speak):
            return
        await _handle_voice_command_inner(websocket, data, ctx, t_recv)
    finally:
        # Команда агенту с подтверждением: ход закроет tts_end самой фразы
        # (по command_result или «Выполняю.»), не обработчик.
        if ws_dev is not None and not acks.closes_turn(device_id or "laptop", t_recv):
            await tts_ensure_turn_end(ws_dev, device_id or "laptop", t_recv)


async def _handle_voice_command_inner(websocket, data, ctx, t_recv: float) -> None:
    ask_gemini = ctx["ask_gemini"]
    ask_gemini_voice = ctx["ask_gemini_voice"]
    send_safe = ctx["send_safe"]
    _find_vip_by_name = ctx["_find_vip_by_name"]
    _translate_en = ctx["_translate_en"]
    _clean_slate = ctx["_clean_slate"]
    _execute_plan = ctx["_execute_plan"]
    _register_command = ctx["_register_command"]
    _get_active_ws = ctx["_get_active_ws"]
    bot = ctx["bot"]

    device_id  = data.get("device_id")
    text       = data.get("text", "")
    ws_dev     = websocket or st.connected_devices.get(device_id)
    text_lower = text.lower()
    raw_channel = data.get("channel", "voice")
    channel = "text" if raw_channel == "text" else "voice"
    # Интим-режим: детект на каждое сообщение Мастера с учётом канала
    _im_mark(text, channel)
    from modules.intimacy_mode import redact as _im_redact
    log.info(f"[{channel}] получено: {_im_redact(text, channel)}")

    # ── СТОП долгой озвучки («стоп», «хватит», «достаточно») ─────────
    # Если идёт чтение полного списка и Мастер просит остановить — ставим
    # флаг (чтение оборвётся между пакетами) и не даём «стоп» распознаться
    # как посторонняя команда.
    from sakura_core.tts_control import is_tts_stop
    if is_tts_stop(text_lower):
        stopped_msg = None
        try:
            from modules.state import tts_is_reading, tts_request_stop
            if tts_is_reading(device_id or "laptop"):
                tts_request_stop(device_id or "laptop")
                stopped_msg = "Хорошо, остановилась."
        except Exception:
            pass
        try:
            from sakura_core.browser_step import stop_if_active as _stop_browser
            b_msg = await _stop_browser(device_id)
            if b_msg:
                stopped_msg = b_msg
        except Exception:
            pass
        if stopped_msg and ws_dev:
            await stream_tts_to_device(stopped_msg, ws_dev,
                                       device_id or "laptop", literal=True)
            return

    # ── Подтверждение выключения/перезагрузки/сна: «да»/«нет» откуда угодно ──
    from sakura_core import power_confirm
    if await power_confirm.handle_answer(text, device_id):
        return

    # ── v3 (этап 5): confirm-диалог реестра проверяется ДО v2 _pending_system:
    try:
        from sakura_core.bridge import get_router as _v3_get_router
        _v3_r = _v3_get_router()
        if _v3_r.session.pending is not None:
            from sakura_core.bridge import handle_v3_confirm
            from sakura_core.executor import execute_critical_action as _exec_crit
            async def _v3_ws_execute(action):
                if ws_dev:
                    await _exec_crit(action.replace(".", ":", 1), ws_dev, device_id,
                                      text, data.get("active_window", ""), ask_gemini)
                else:
                    await bot.send_message(MASTER_ID, "Устройство отключилось, не могу выполнить.")
            async def _v3_ws_cancel():
                if ws_dev:
                    await stream_tts_to_device("Хорошо, отменила.", ws_dev,
                                               device_id or "laptop", literal=True)
                else:
                    await bot.send_message(MASTER_ID, "Хорошо, отменила.")
            async def _v3_ws_exec_decision(dec):
                from sakura_core.bridge import execute_decision
                decl = _v3_r._by_id.get(dec.action)
                needs_agent = decl is None or decl.executor == "agent"
                if needs_agent and not ws_dev:
                    await bot.send_message(MASTER_ID, "Устройство отключилось, не могу выполнить.")
                    return
                _ok, _cmd_id = await execute_decision(
                    dec, device_ws=ws_dev, device_id=device_id,
                    register_command=ctx.get("_register_command"),
                    text=text, source=device_id)
                if isinstance(_cmd_id, tuple) and len(_cmd_id) == 2 and isinstance(_cmd_id[0], str):
                    if _cmd_id[0]:
                        if ws_dev:
                            await stream_tts_to_device(_cmd_id[0], ws_dev,
                                                       device_id or "laptop", literal=True)
                        else:
                            await bot.send_message(MASTER_ID, _cmd_id[0])
                elif isinstance(_cmd_id, str) and _cmd_id:
                    # Результат агента озвучит подтверждение: «Готово» при
                    # status=done, иначе «Не получилось: …».
                    acks.arm(_cmd_id, ws=ws_dev, device_id=device_id or "laptop",
                             action=dec.action, param=dec.param)
            if await handle_v3_confirm(text, source=device_id,
                                       on_execute=_v3_ws_execute,
                                       on_cancel=_v3_ws_cancel,
                                       on_execute_decision=_v3_ws_exec_decision):
                return
    except Exception as _v3_conf_err:
        log.debug(f"[ws] v3 confirm: {type(_v3_conf_err).__name__}: {_v3_conf_err}")

    # ── PENDING-СОСТОЯНИЯ: проверяются раньше всего остального ──
    # Если Сакура ждёт подтверждения — короткий ответ Мастера принадлежит
    # этому диалогу, а не классификатору намерений.
    _mk = device_id or "tg"
    if (_mk in st._pending_system
            or _mk in st._pending_plan
            or _mk in st._pending_clarify
            or pending_forget_active()):
        _handled = await _handle_pending(text, text_lower, _mk, ws_dev, device_id, ctx, data)
        if _handled:
            return

    from sakura_core.work_requests import parse, wants_llm_orchestration
    from sakura_core.reply_checks import discussion
    _needs_orch = not discussion(text) and wants_llm_orchestration(text)
    job = parse(text, strict=True)
    if job is not None:
        from modules.intimacy_mode import is_active
        from modules.ws_auth import is_master_device
        if not is_master_device(device_id) or is_active(channel):
            return
        from sakura_core.workflow import handle
        phrase = await handle(job, device_id, bot)
        if ws_dev:
            await stream_tts_to_device(phrase, ws_dev, device_id, literal=True)
        return

    # ── v3 (этап 5): быстрый путь реестра — все домены ────────────────
    # Реестр без LLM; действие уходит агенту каноническим id. Временный
    # крюк: на этапе 6 ветки старого пути вынимаются вместе с ним.
    from sakura_core.bridge import resolve_conv_reply

    async def _ws_resolve_reply(_r):
        from config import VOICE_MODEL_CHAIN

        async def _speak(phrase):
            if ws_dev:
                await stream_tts_to_device(phrase, ws_dev, device_id or "laptop", literal=True,
                                           reply_kind="llm")
        await resolve_conv_reply(
            _r, text=text,
            deliver=_speak,
            ask_gemini_fn=ask_gemini,
            get_active_ws_fn=_get_active_ws,
            clean_slate_fn=_clean_slate,
            send_vip_fn=(lambda vip_id, txt: bot.send_message(vip_id, txt)) if bot is not None else None,
            request_chain=VOICE_MODEL_CHAIN,
            short_send_ack=True,
        )

    # ── v3 (этап 5): быстрый путь реестра — все домены ────────────────
    # П.2 (perf/voice-latency): до LLM-классификатора голос готовим
    # ПАРАЛЛЕЛЬНО (build_system + стрим токенов), но токены в TTS не идут,
    # пока вердикт не станет «не команда» (шлюз VoiceGate).
    voice_gate = None
    voice_task = None
    from sakura_core.dialog_context import DialogTurn
    from modules.intimacy_mode import is_active
    dialog_turn = DialogTurn(private=is_active(channel))

    def _voice_context():
        if dialog_turn.situation:
            return {"situation": dialog_turn.situation}
        if not dialog_turn.private and (data.get("context") or data.get("context_envelope")):
            # Compatibility for handlers that bypass routing.
            from sakura_core.situation import Situation
            return {"passive_context": "\n\n" + Situation.capture(data, device_id, device_id).block()}
        return {}

    def _prefetch_voice():
        """Хук Router.route: классификатор запущен — стартует и голос."""
        nonlocal voice_gate, voice_task
        if voice_task is not None:
            return
        from adapters.voice import VoiceGate
        voice_gate = VoiceGate()
        log.info(f"[voice] prefetch старт +{(time.monotonic()-t_recv)*1000:.0f}мс "
                 f"от приёма (параллельно классификатору)")
        # Ранний шлюз (perf/voice-2): вопрос без командных глаголов —
        # звук не ждёт вердикта; «команда» всё равно снимет поток.
        import config as _cfg
        from sakura_core.early_gate import opens_early
        if _cfg.VOICE_EARLY_GATE and opens_early(text):
            voice_gate.open()
            turn_timing.flag("early_gate")
            log.info("[voice] ранний шлюз: вопрос без командных глаголов — звук не ждёт вердикта")
        voice_task = asyncio.create_task(ask_gemini_voice(
            user_message  = text,
            **_voice_context(),
            websocket     = ws_dev,
            device_id     = device_id or "laptop",
            active_window = data.get("active_window", ""),
            gate          = voice_gate,
            received_at   = t_recv,
            channel       = channel,
            **({"dialog_hint": dialog_turn.hint} if dialog_turn.hint else {}),
        ))

    prefetch_closed = False

    async def _on_command_verdict():
        """Вердикт «команда» (или готовый ответ разговорного слоя)."""
        turn_timing.mark("verdict")
        turn_timing.set_kind("command")
        turn = voice_turns.current()
        if turn is not None and "first_audio" in turn.marks and voice_task is not None:
            # Ранний шлюз уже отдал звук ответа — отмена после первого звука.
            turn_timing.flag("verdict_after_audio")
            log.warning("[voice] ранний шлюз: вердикт «команда» пришёл после первого звука")
        await _cancel_voice_prefetch()

    async def _cancel_voice_prefetch():
        """Команда подтверждена — стрим ответа отменяется, TTS не зван.

        Идемпотентна: ветка-команда зовёт её вручную, finally — ещё раз.
        """
        nonlocal voice_task, prefetch_closed
        if prefetch_closed:
            return
        prefetch_closed = True
        task = voice_task
        voice_task = None
        # Отмена стрима — до первого await: при отмене самого обработчика
        # release_preconnect пере-бросает CancelledError, и стрим бы выжил.
        if task is not None:
            task.cancel()
        # Предконнект TTS больше не нужен: команда отвечает своим путём.
        try:
            await tts_release_preconnect()
        except Exception as _pc_err:
            log.debug(f"[voice] предконнект: закрытие: {_pc_err}")
        if task is None:
            return
        try:
            await task
        except asyncio.CancelledError:
            pass
        except Exception as e:
            log.debug(f"[voice] prefetch отменён: {type(e).__name__}: {e}")

    # Выход любым путём (return, исключение, отмена) до передачи стрима
    # в TTS через voice_gate.open() — стрим снимается, предконнект
    # закрывается. Ручные вызовы в ветках-командах идемпотентны.
    handed_off = False
    try:
        # ── Предконнект TTS (п.3 perf/voice-latency) ────────────────────
        # Пока идут проверки реестра и LLM-классификатор, Live-сессия
        # открывается заранее: первая стадия синтеза платит только за
        # генерацию звука. Команда/отмена — предконнект закрывается.
        if ws_dev is not None:
            try:
                await tts_preconnect()
            except Exception as _pc_err:
                log.debug(f"[voice] предконнект: {type(_pc_err).__name__}: {_pc_err}")

        try:
            if not _needs_orch:
                from sakura_core.bridge import v3_fast_path
                async def _v3_speak(phrase: str, listen=None):
                    if ws_dev:
                        await stream_tts_to_device(
                            phrase, ws_dev, device_id or "laptop", literal=True,
                            listen=listen)
                async def _arm_ack(decision, cmd_id):
                    acks.arm(cmd_id, ws=ws_dev, device_id=device_id or "laptop",
                             action=decision.action, param=decision.param)
                async def _v3_chat(chat_text: str):
                    # Гибрид «команда + разговор»: команды уже исполнены, prefetch
                    # снят вердиктом. Отвечаем заново — модель узнаёт о сделанном
                    # из sakura_core/action_note (блок системного промпта).
                    turn_timing.set_kind("conversation")
                    await ask_gemini_voice(
                        user_message  = chat_text,
                        **_voice_context(),
                        websocket     = ws_dev,
                        device_id     = device_id or "laptop",
                        active_window = data.get("active_window", ""),
                        received_at   = t_recv,
                        channel       = channel,
                    )
                if await v3_fast_path(text, data=data, device_ws=ws_dev,
                                      device_id=device_id,
                                      register_command=ctx.get("_register_command"),
                                      speak=_v3_speak,
                                      resolve_reply=_ws_resolve_reply,
                                      on_llm=_prefetch_voice,
                                      on_command=_on_command_verdict,
                                      on_agent_command=_arm_ack,
                                      on_chat=_v3_chat if ws_dev is not None else None,
                                      source=device_id, turn=dialog_turn):
                    await _cancel_voice_prefetch()
                    return
        except Exception as _v3_err:
            log.debug(f"[v3] быстрый путь: {type(_v3_err).__name__}: {_v3_err}")

        # «Протокол чистый лист» — в conversation/clean_slate (этап 5, 3/3).
        # ── ГОЛОСОВЫЕ ТРИГГЕРЫ (проверяются первыми) ──────
        # A proposed step may literally contain a trigger or a request to share.
        command_text = "" if dialog_turn.advisory else text_lower
        _trigger = None if dialog_turn.advisory else match_voice_trigger(text)
        if _trigger and ws_dev:
            await _cancel_voice_prefetch()
            log.info(f"[trigger] сработал: '{_trigger['phrase']}'")
            for act in _trigger["actions"]:
                action = act.get("action", "")
                if action.startswith("say:"):
                    await stream_tts_to_device(action[4:], ws_dev, device_id or "laptop", literal=True)
                elif action.startswith("volume:"):
                    await ws_dev.send(json.dumps({"type": "command", "action": action}))
                elif action == "music:play_pause":
                    await ws_dev.send(json.dumps({"type": "command", "action": "music:play_pause"}))
                elif action == "music:wave":
                    await ws_dev.send(json.dumps({"type": "command", "action": "music:wave"}))
                elif action.startswith("open_app:"):
                    await ws_dev.send(json.dumps({"type": "command", "action": action}))
                else:
                    await ws_dev.send(json.dumps({"type": "command", "action": action}))
            return

        # ── ОБУЧЕНИЕ НОВЫМ КОМАНДАМ (раньше всего) ───────────
        if any(w in command_text for w in ('покажи команды', 'список команд', 'мои команды')):
            await _cancel_voice_prefetch()
            from config import VOICE_HISTORY_LIMIT, VOICE_MODEL_CHAIN
            cmds = list_cmds()
            cmd_list = ', '.join(list(cmds.keys())[:10]) if cmds else None
            if cmd_list:
                _lr = await ask_gemini(
                    f'Скажи Мастеру его сохранённые команды: {cmd_list}. Коротко.',
                    save_history=False, history_limit=VOICE_HISTORY_LIMIT,
                    chain=VOICE_MODEL_CHAIN, search=False,
                )
            else:
                _lr = await ask_gemini(
                    'Скажи Мастеру что он ещё не добавил своих команд. Можно добавить голосом: "запомни: слово = действие".',
                    save_history=False, history_limit=VOICE_HISTORY_LIMIT,
                    chain=VOICE_MODEL_CHAIN, search=False,
                )
            if _lr and ws_dev:
                await stream_tts_to_device(_lr, ws_dev, device_id or 'laptop', literal=True,
                                           reply_kind="llm")
            return
        _teaching = None if dialog_turn.advisory else parse_teaching(text)
        if _teaching:
            await _cancel_voice_prefetch()
            from config import VOICE_HISTORY_LIMIT, VOICE_MODEL_CHAIN
            _trigger, _action = _teaching
            add_cmd(_trigger, _action)
            _tr = await ask_gemini(
                f'Запомнила команду "{_trigger}". Подтверди коротко.',
                save_history=False, history_limit=VOICE_HISTORY_LIMIT,
                chain=VOICE_MODEL_CHAIN, search=False,
            )
            if _tr and ws_dev:
                await stream_tts_to_device(_tr, ws_dev, device_id or 'laptop', literal=True,
                                           reply_kind="llm")
            return

        # ── ПОЛЬЗОВАТЕЛЬСКИЕ ЦЕПОЧКИ ────────────────────
        if any(w in command_text for w in ("создай цепочку", "новая цепочка", "добавь цепочку")):
            await _cancel_voice_prefetch()
            from config import VOICE_HISTORY_LIMIT, VOICE_MODEL_CHAIN
            _chain_prompt = (
                "Мастер хочет создать цепочку команд. "
                "Попроси его описать что нужно сделать по порядку. "
                "Скажи коротко какие действия доступны: открыть приложение, громкость, музыка, сказать фразу."
            )
            _chain_reply = await ask_gemini(
                _chain_prompt, save_history=False,
                history_limit=VOICE_HISTORY_LIMIT, chain=VOICE_MODEL_CHAIN,
                search=False,
            )
            if _chain_reply and ws_dev:
                await stream_tts_to_device(_chain_reply, ws_dev, device_id or "laptop",
                                           literal=True, reply_kind="llm")
            return

        if any(w in command_text for w in ("цепочки", "список цепочек", "мои цепочки")):
            await _cancel_voice_prefetch()
            _chain_list = list_custom_chains()
            if ws_dev:
                await stream_tts_to_device(_chain_list, ws_dev, device_id or "laptop", literal=True)
            return

        # ── ГОЛОСОВЫЕ ТРИГГЕРЫ: создание ──────────────────
        if "запомни триггер" in command_text or "создай триггер" in command_text:
            await _cancel_voice_prefetch()
            from config import VOICE_HISTORY_LIMIT, VOICE_MODEL_CHAIN
            _trig_prompt = (
                "Мастер хочет создать голосовой триггер. "
                "Попроси его сказать фразу-триггер и что делать при срабатывании. "
                "Доступные действия: остановить музыку, включить музыку, сказать фразу, "
                "выключить звук, включить приложение."
            )
            _trig_reply = await ask_gemini(
                _trig_prompt, save_history=False,
                history_limit=VOICE_HISTORY_LIMIT, chain=VOICE_MODEL_CHAIN,
                search=False,
            )
            if _trig_reply and ws_dev:
                await stream_tts_to_device(_trig_reply, ws_dev, device_id or "laptop",
                                           literal=True, reply_kind="llm")
            return

        if any(w in command_text for w in ("триггеры", "список триггеров", "мои триггеры")):
            await _cancel_voice_prefetch()
            _trig_list = list_voice_triggers()
            if ws_dev:
                await stream_tts_to_device(_trig_list, ws_dev, device_id or "laptop", literal=True)
            return

        # Чтение активной страницы переехало в реестр (ext.page_content /
        # ext.page_content_youtube, этап 5 2/2) — ветка снята.
        # Написать VIP — в conversation/vip_message (этап 5, 3/3).
        # ── отправка в Telegram по голосу ──
        if not dialog_turn.advisory and not _needs_orch and _has_tg_trigger(text_lower):
            await _cancel_voice_prefetch()
            payload = _strip_payload_words(text_lower)

            async def _say(phrase, kind="template"):
                if ws_dev:
                    await stream_tts_to_device(phrase, ws_dev, device_id or "laptop",
                                               literal=True, reply_kind=kind)

            if not payload:
                await _say("Что прислать в телеграм, Мастер?")
                return

            aw = data.get("active_window", "")
            # Сбор с поиском и картинками — десятки секунд: голос отвечает
            # сразу, отправка идёт фоном (ход не держим, сторож хода не нужен).
            await _say("Отправляю в Телеграм.", kind="ack")
            spawn(_voice_to_tg(
                text, text_lower, payload, aw,
                ask_gemini, send_safe, search_image, download_bytes,
                search_and_fetch, needs_search, _translate_en, bot, MASTER_ID,
                device_id=device_id,
            ), name="voice-to-tg")
            return

        active_win = data.get("active_window", "")
        # Обновляем контекст игрового хаба
        try:
            from modules.game_hub import get_game_context_for_device
            get_game_context_for_device(active_win)
        except Exception as e:
            log.debug(f"[voice] game_hub ctx: {e}")
        log.info(f"[voice] → ask_gemini_voice ws_dev={ws_dev is not None} device={device_id}")
        turn_timing.mark("verdict")
        turn_timing.set_kind("conversation")
        if channel == "text" or _needs_orch:
            # Текстовый чат ПК/телефона (proto_chat) и сложные/файловые/multi-intent
            # голосовые запросы идут напрямую в ask_gemini() с полными _mind_tools().
            await _cancel_voice_prefetch()
            from config import CHAT_HISTORY_LIMIT
            from sakura_core.voice_turns import send_reply
            _extra_parts = []
            if dialog_turn.hint:
                _extra_parts.append(dialog_turn.hint)
            if channel == "voice":
                _extra_parts.append(
                    "[ГОЛОСОВОЙ ОТВЕТ ПОСЛЕ ВЫПОЛНЕНИЯ ИНСТРУМЕНТОВ: "
                    "подведи итог естественно и кратко для речи (2–5 предложений). "
                    "НЕ зачитывай вслух технические пути файлов, file_id, sha256 и длинные URL — "
                    "просто назови суть: что создала, куда отправила, какие команды выполнила, "
                    "и ответь на разговорную часть.]"
                )
            _reply = await ask_gemini(
                text,
                history_limit=CHAT_HISTORY_LIMIT,
                channel=channel,
                chat_id=MASTER_ID,
                device_id=device_id or "laptop",
                ws_dev=ws_dev,
                **({"advisory": True} if dialog_turn.advisory else {}),
                **({"situation": dialog_turn.situation} if dialog_turn.situation else {}),
                **({"extra_system": "\n\n".join(_extra_parts)} if _extra_parts else {}),
            )
            handed_off = True
            if _reply:
                dialog_turn.remember(_reply)
                if ws_dev:
                    await send_reply(ws_dev, device_id or "laptop", _reply)
                    if data.get("speak") is not False:
                        await stream_tts_to_device(
                            _reply, ws_dev, device_id or "laptop",
                            literal=True, reply_kind="llm",
                        )
            spoken = (_reply, "neutral")
        elif voice_task is not None:
            # Классификатор вернул «не команда» (и ветки-команды выше не
            # сработали): удержанный звук — на устройство, ждём стрим.
            voice_gate.open()
            handed_off = True
            spoken = await voice_task
        else:
            spoken = await ask_gemini_voice(
                user_message  = text,
                **_voice_context(),
                websocket     = ws_dev,
                device_id     = device_id or "laptop",
                active_window = active_win,
                received_at   = t_recv,
                channel       = channel,
                **({"dialog_hint": dialog_turn.hint} if dialog_turn.hint else {}),
            )
        if isinstance(spoken, tuple) and spoken:
            dialog_turn.remember(spoken[0])
        # ── ПРАНКИ + РЕАКЦИИ САКУРЫ (фоновая задача) ──────
        async def _maybe_prank_and_react():
            try:
                if should_prank(text):
                    prank = choose_prank()
                    record_prank()
                    response = random.choice(prank.get("responses", ["Хаха"]))
                    log.info(f"[pranks] выполняю: {prank['name']}")
                    if ws_dev:
                        await stream_tts_to_device(response, ws_dev, device_id or "laptop", literal=True)

                from sakura_core.reactions import get_mood_reaction, get_sticker_or_gif
                reaction = get_mood_reaction(text)
                if reaction:
                    sticker, gif = get_sticker_or_gif(reaction["emotion"])
                    if sticker:
                        log.info(f"[reactions] {reaction['emotion']} → sticker")
                        try:
                            await bot.send_sticker(MASTER_ID, sticker)
                        except Exception as e:
                            log.debug(f"[ws] reaction sticker: {type(e).__name__}: {e}")
                    elif gif:
                        log.info(f"[reactions] {reaction['emotion']} → GIF")
                        try:
                            await bot.send_animation(MASTER_ID, gif)
                        except Exception as e:
                            log.debug(f"[ws] reaction gif: {type(e).__name__}: {e}")
            except Exception as e:
                log.debug(f"[pranks/react] error: {e}")
        spawn(_maybe_prank_and_react(), name="prank-and-react")
    finally:
        if handed_off:
            # Предконнект TTS: если его не забрала первая стадия (например,
            # пустой ответ), закрываем сразу — слот семафора не держим зря.
            try:
                await tts_release_preconnect()
            except Exception as _pc_err:
                log.debug(f"[voice] предконнект: закрытие: {_pc_err}")
        else:
            await _cancel_voice_prefetch()
