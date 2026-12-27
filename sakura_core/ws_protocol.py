"""Обработчики WebSocket-протокола: register, ping, apps_list, screen_context,
kettle_ready, notification, tg_message, command_result, update_current_track.

Перенесено из modules/ws_handlers.py (7C-1). Протокол не меняется —
только перемещение функций. Каждый хендлер принимает (websocket, data, ctx),
ctx — словарь зависимостей из main.py.
"""

from __future__ import annotations

import asyncio
import base64
import json
import logging
import re
import time as _time

import modules.state as st
from config import MASTER_ID, VOICE_MODEL_CHAIN, BACKGROUND_MODEL_CHAIN
from sakura_core.proactive import optional_allowed, available, one_at_a_time
from modules.proactive import mark_sent
from sakura_core import voice_turns
from sakura_core.tasks import spawn
from modules.tts_server import stream_tts_to_device
from modules.device_manager import update_device
from modules.window_watcher import update as watcher_update
from modules.proactive_recs import track_activity as track_rec_activity
from modules.steam_integration import get_current_game
from modules.integrations import (
    should_comment_music,
    make_music_comment_prompt, mark_music_commented,
)
from modules.evening_pulse import check_pc_health, mark_health_alert
from modules.presence_sync import update as ps_update, check_device_transfer, broadcast_transfer
from modules.notification_tracker import add_notification
from modules.music_memory import track_play, like_artist, dislike_artist, generate_taste_comment
from modules.rituals import should_greet_device, get_greeting_prompt, mark_greeted
from modules.briefing import should_brief, run_briefing
from modules.ws_auth import is_master_device
from aiogram.types import BufferedInputFile

log = logging.getLogger(__name__)

# ── Константы ──────────────────────────────────────────────────────────

_DANGEROUS_SYSTEM_ACTIONS = frozenset({"system:shutdown", "system:restart", "system:sleep"})
_SYSTEM_CONFIRM_PROMPTS = {
    "system:shutdown": "Выключаю компьютер. Подтверждаешь?",
    "system:restart": "Перезагружаю компьютер. Подтверждаешь?",
    "system:sleep": "Отправляю компьютер в сон. Подтверждаешь?",
}


# ── привязка сокета к устройству ──────────────────────────────────────

# Код закрытия старого сокета, вытесненного новым подключением того же
# device_id (диапазон 4000-4999 — прикладные коды, как 4401 в ws_auth).
WS_CLOSE_REPLACED = 4000


def bind_device_socket(device_id, websocket) -> None:
    """Сделать websocket текущим сокетом device_id.

    Был другой сокет (клиент переподключился, не закрыв старый) — он
    закрывается с кодом 4000 «replaced». Порядок важен: сначала запись
    нового, потом закрытие старого — finally старого обработчика увидит,
    что активен другой сокет, и не снимет регистрацию устройства.
    """
    old = st.connected_devices.get(device_id)
    st.connected_devices[device_id] = websocket
    if old is None or old is websocket:
        return
    log.info(f"[ws] замена сокета device_id={device_id}")

    async def _close_old():
        try:
            await old.close(code=WS_CLOSE_REPLACED, reason="replaced")
        except Exception as e:
            log.debug(f"[ws] закрытие вытесненного сокета {device_id}: {e}")

    # Не ждём close-handshake старого сокета в обработчике нового.
    spawn(_close_old(), name=f"ws-close-replaced-{device_id}")


# ── register ───────────────────────────────────────────────────────────

async def handle_register(websocket, data, ctx) -> None:
    bot = ctx["bot"]

    device_id = data.get("device_id")
    bind_device_socket(device_id, websocket)
    from sakura_core import job_devices
    job_devices.register(device_id, websocket, data.get("features"))
    from sakura_core import proto_devices, proto_v2
    await proto_v2.on_register(websocket, data)
    from sakura_core.vision import capture as _vision_capture
    _vision_capture.note_features(device_id, data)
    await proto_devices.on_heartbeat(device_id, data)
    await asyncio.to_thread(
        update_device,
        device_id,
        active_window=data.get("active_window"),
        context=data.get("context"),
        system_info=data.get("system_info"),
    )
    log.info(f"Устройство подключено: {device_id}")

    if is_master_device(device_id):
        try:
            from modules.tts_server import start_warm_standby
            start_warm_standby()
        except Exception:
            pass

    try:
        if is_master_device(device_id) and await asyncio.to_thread(should_brief):
            from functools import partial
            from sakura_core.llm import generate
            spawn(run_briefing(
                device_id, websocket, generate,
                partial(stream_tts_to_device, reply_kind="proactive"),
                telegram_bot=bot, master_id=MASTER_ID,
            ), name="device-briefing")
        elif is_master_device(device_id) and should_greet_device(device_id):
            spawn(_optional_message(ctx, "greeting", get_greeting_prompt, mark_greeted,
                                    valid=lambda: st.connected_devices.get(device_id) is websocket),
                  name="device-greeting")
    except Exception as e:
        log.debug(f"briefing: {e}")

    await asyncio.to_thread(ps_update, device_id, data)

    if device_id and is_master_device(device_id):
        async def _flush_files():
            try:
                from sakura_core.delivery_router import get_router as _get_delivery_router
                await _get_delivery_router().flush_pending_for_device(device_id, websocket)
            except Exception as exc:
                log.warning("[delivery] flush_pending %s: %s", device_id, exc)

        spawn(_flush_files(), name=f"deliver-flush-{device_id}")


async def announce_presence_transfer() -> None:
    """Сменилось активное устройство → сообщить клиентам (proto 2 — presence,
    proto 1 — mood_update с is_arrival/is_departure)."""
    transfer = await asyncio.to_thread(check_device_transfer, st.connected_devices)
    if transfer:
        await broadcast_transfer(transfer, st.connected_devices)


async def handle_delivery_ack(websocket, data, ctx) -> None:
    """Подтверждение доставки файла от клиента с проверкой device_id."""
    device_id = data.get("device_id")
    if not device_id or not is_master_device(device_id):
        log.warning("[delivery] отклонён delivery_ack от не-master device=%r", device_id)
        return
    try:
        from sakura_core.delivery_router import get_router as _get_delivery_router
        _get_delivery_router().handle_ack(device_id, data)
    except Exception as exc:
        log.warning("[delivery] handle_delivery_ack: %s", exc)


# ── bye ────────────────────────────────────────────────────────────────

async def handle_bye(websocket, data, ctx) -> None:
    """{"type": "bye", "device_id", "reason": shutdown|sleep|exit}: ПК уходит —
    сразу офлайн с причиной (не ждём закрытия сокета). Только master."""
    device_id = data.get("device_id")
    if not is_master_device(device_id):
        return
    from modules import presence_sync
    from modules.device_manager import set_device_offline
    from sakura_core import proto_devices
    reason = data.get("reason")
    reason = reason if reason in presence_sync.BYE_REASONS else "exit"
    await asyncio.to_thread(presence_sync.mark_bye, device_id, reason)
    await asyncio.to_thread(set_device_offline, device_id, reason)
    log.info(f"[ws] bye device_id={device_id} reason={reason}")
    try:
        await proto_devices.push_device(device_id, force=True)
        await proto_devices.push_status()
        await announce_presence_transfer()
    except Exception as e:
        log.debug(f"[ws] bye {device_id}: {type(e).__name__}: {e}")


# ── ping ───────────────────────────────────────────────────────────

async def handle_ping(websocket, data, ctx) -> None:
    bot = ctx["bot"]
    device_id = data.get("device_id")
    bind_device_socket(device_id, websocket)
    update_current_track(data)
    from sakura_core import proto_devices
    await proto_devices.on_heartbeat(device_id, data)
    await asyncio.to_thread(
        update_device,
        device_id,
        active_window=data.get("active_window"),
        context=data.get("context"),
        system_info=data.get("system_info"),
    )

    active_win = data.get("active_window", "")
    await asyncio.to_thread(watcher_update, device_id,
        active_win, data.get("system_info", {}))

    sys_info = data.get("system_info", {})
    focus_sec = data.get("focus_seconds", 0)
    act_level = data.get("activity_level", 0.0)

    if sys_info.get("cpu_temp") or sys_info.get("gpu_temp"):
        try:
            from modules.vps_monitor import _apply_agent_temps
            _apply_agent_temps(sys_info)
        except Exception as e:
            log.debug(f"[ws] handle_ping: {type(e).__name__}: {e}")

    if active_win and isinstance(focus_sec, (int, float)):
        try:
            from modules.context import set_focus_duration
            set_focus_duration(active_win, focus_sec, device_id)
        except Exception as e:
            log.debug(f"[ws] handle_ping: {type(e).__name__}: {e}")

    if act_level > 0:
        try:
            from modules.disposition import _set_activity_hint
            _set_activity_hint(act_level)
        except Exception as e:
            log.debug(f"[ws] handle_ping: {type(e).__name__}: {e}")

    if active_win:
        await asyncio.to_thread(track_rec_activity, active_win)
        spawn(get_current_game(active_win), name="detect-current-game")


    await asyncio.to_thread(ps_update, device_id, data)
    await announce_presence_transfer()

    import time as _t_music
    track = data.get("current_track")
    if (is_master_device(device_id) and isinstance(track, dict) and st._track_playing(track)
            and _t_music.monotonic() - st._last_command_ts > 30 and should_comment_music()):
        spawn(_music_message(ctx, device_id, websocket, dict(track)), name="music-comment")

    if sys_info:
        alert = await asyncio.to_thread(check_pc_health, sys_info)
        if alert and await available():
            text = f"{device_id}: " + ", ".join(alert["issues"]) + "."
            if await bot.send_message(MASTER_ID, text):
                await asyncio.to_thread(mark_health_alert)


async def _music_message(ctx, device_id, websocket, track):
    from sakura_core.initiative import subject_key

    def valid():
        now = st.device_track(device_id)
        return (st.connected_devices.get(device_id) is websocket and st._track_playing(now)
                and all(now.get(k) == track.get(k) for k in ("title", "artist")))

    label = " — ".join(str(track[k])[:120] for k in ("artist", "title") if track.get(k))
    await _optional_message(ctx, "music", lambda: make_music_comment_prompt(label),
                            mark_music_commented, valid=valid, subject=subject_key(label))


@one_at_a_time
async def _optional_message(ctx, topic, make_prompt, finish, *, valid=lambda: True, subject=""):
    from sakura_core.initiative import compose
    from modules.proactive import skipped

    if not await optional_allowed(topic):
        return
    if not valid():
        return skipped(topic, "источник недоступен")
    prompt = await asyncio.to_thread(make_prompt)
    reply = await compose(topic, prompt, subject=subject)
    if not reply or not await optional_allowed(topic):
        return
    if not valid():
        return skipped(topic, "состояние изменилось")
    if await ctx["bot"].send_message(MASTER_ID, reply):
        await asyncio.to_thread(mark_sent, topic, text=reply, subject=subject)
        await asyncio.to_thread(finish)


# ── apps_list ──────────────────────────────────────────────────────────

async def handle_apps_list(websocket, data, ctx) -> None:
    device_id = data.get("device_id")
    apps      = data.get("apps", {})
    log.info(f"Приложения от {device_id}: {len(apps)}")
    # Список нужен не только LLM-маппингу: фильтр param.resolve
    # (installed_apps) матчит по нему однословные «открой/покажи».
    # Агент присылает apps_list после каждой регистрации, так что список
    # обновляется при каждом подключении. Разговорные имена («дискорд»)
    # добираются из маппинга; анализатор (analyze_apps) освежит их после
    # сборки нового маппинга.
    from sakura_core.registry import set_installed_apps
    from modules.app_mapping import mapping_names
    set_installed_apps(apps, extra=mapping_names(device_id))
    spawn(ctx["analyze_apps"](apps, device_id), name="analyze-installed-apps")


# ── screen_context (устарело) ──────────────────────────────────────────

async def handle_screen_context(websocket, data, ctx) -> None:
    """Старые клиенты (agent/, desktop/ до fix/no-silent-capture) раз в 5 мин
    молча шлют скриншот. Сервер его больше не анализирует и не хранит:
    кадр экрана — только по запросу (sakura_core/vision). Тип принимается,
    чтобы не сыпать «unknown msg_type» в лог."""
    log.debug(f"[screen_context] {data.get('device_id')}: устаревший тихий кадр отброшен")


# ── kettle_ready ───────────────────────────────────────────────────────

async def handle_kettle_ready(websocket, data, ctx) -> None:
    ask_gemini = ctx["ask_gemini"]
    bot = ctx["bot"]

    temp = data.get("temp", 100)
    dev  = data.get("device_id", "laptop")
    ws_k = st.connected_devices.get(dev)
    prompt = f"Чайник закипел и выключился, температура {temp}°C. Скажи Мастеру одной короткой фразой — чай готов. Без банальщины."
    reply_k = await ask_gemini(
        prompt, save_history=False, chain=VOICE_MODEL_CHAIN, search=False,
    )
    if reply_k:
        if ws_k:
            await stream_tts_to_device(reply_k, ws_k, dev, literal=True,
                                       reply_kind="proactive")
        await bot.send_message(MASTER_ID, reply_k)


# ── notification ───────────────────────────────────────────────────────

async def handle_notification(websocket, data, ctx) -> None:
    ask_gemini = ctx["ask_gemini"]
    _get_active_ws = ctx["_get_active_ws"]

    source = data.get("source", "unknown")
    title  = data.get("title", "")
    body   = data.get("body", "")
    try:
        notif = await asyncio.to_thread(add_notification, source, title, body)
        if notif and notif.urgent:
            _active_ws, _ad = _get_active_ws()
            if _active_ws:
                prompt = (
                    f"Поступило срочное уведомление из {source}: "
                    f"«{title}» — {body[:100]}. "
                    "Скажи Мастеру одной короткой фразой обратить внимание. Без банальщины."
                )
                _reply = await ask_gemini(
                    prompt, save_history=False, chain=VOICE_MODEL_CHAIN, search=False,
                )
                if _reply:
                    await stream_tts_to_device(_reply, _active_ws, _ad or "laptop", literal=True,
                                               reply_kind="proactive")
    except Exception as e:
        log.error(f"[notification] {e}")


# ── игры с ПК (desktop/core/game_director.py) ─────────────────────────

async def _say_game(prompt: str, dev: str, ctx) -> None:
    ws_dev = st.connected_devices.get(dev)
    if ws_dev is None:
        return
    try:
        reply = await ctx["ask_gemini"](prompt, save_history=False, chain=BACKGROUND_MODEL_CHAIN,
                                        search=False)
    except Exception as e:
        log.debug(f"[game] реплика: {type(e).__name__}: {e}")
        return
    reply = (reply or "").strip()
    if reply:
        await stream_tts_to_device(reply, ws_dev, dev, literal=True, reply_kind="proactive")


async def handle_game_session_start(websocket, data, ctx) -> None:
    from modules import game_hub
    from modules import game_sessions as gs
    dev = data.get("device_id") or "laptop"
    game = str(data.get("game") or "игра")[:80]
    level = str(data.get("level") or "reactions")
    gs.set_level(dev, level)
    game_hub.set_game_active(game)
    if level == "silent":
        return
    prompt = gs.start_prompt(game, gs.last_session(str(data.get("game_key") or game)))
    if not prompt:
        prompt = gs.greeting_prompt(game)
    if prompt:
        spawn(_say_game(prompt, dev, ctx), name="game_start_say")


async def handle_game_event(websocket, data, ctx) -> None:
    from modules import game_hub
    from modules import game_sessions as gs
    dev = data.get("device_id") or "laptop"
    level = str(data.get("level") or "reactions")
    event = str(data.get("event") or "")
    gs.set_level(dev, level)
    if event == "fullscreen_blocked":
        # Совет ПК («включи оконный без рамки…») — дословно, без модели.
        say = str(data.get("say") or "").strip()[:300]
        ws_dev = st.connected_devices.get(dev)
        if say and ws_dev is not None and level != "silent":
            await stream_tts_to_device(say, ws_dev, dev, literal=True, reply_kind="proactive")
        return
    detail = str(data.get("detail") or "")[:80]
    text = str(data.get("event_text") or event)[:60]
    if event in ("multikill", "ace", "victory", "achievement"):
        game_hub.add_highlight(f"{text} {detail}".strip())
    if level == "silent" or not gs.may_speak(dev, level, event):
        return
    prompt = gs.event_prompt(str(data.get("game") or "игра")[:80], level, text, detail,
                             int(data.get("minutes") or 0), data.get("stats") or {})
    spawn(_say_game(prompt, dev, ctx), name="game_event_say")


async def handle_game_session_end(websocket, data, ctx) -> None:
    from modules import game_hub
    from modules import game_sessions as gs
    dev = data.get("device_id") or "laptop"
    game = str(data.get("game") or "игра")[:80]
    key = str(data.get("game_key") or game)
    minutes = int(data.get("minutes") or 0)
    stats = data.get("stats") or {}
    highlights = data.get("highlights") or []
    gs.clear_level(dev)
    game_hub.set_game_idle()
    try:
        await asyncio.to_thread(gs.record_session, key, game, minutes, stats, highlights)
    except OSError as e:
        log.warning(f"[game] запись сессии: {e}")
    if data.get("speak") and minutes >= 10:
        spawn(_say_game(gs.end_prompt(game, minutes, stats, highlights), dev, ctx), name="game_end_say")


# ── tg_message ─────────────────────────────────────────────────────────

async def handle_tg_message(websocket, data, ctx) -> None:
    await ctx["bot"].send_message(MASTER_ID, f"📝 {data.get('text','')}")


# ── command_result ─────────────────────────────────────────────────────

READ_RESULT_MAX = 2000

_READ_PROMPT = (
    "Мастер попросил: «{desc}». Компьютер ответил:\n{detail}\n\n"
    "Перескажи Мастеру коротко и по делу, до трёх предложений, без списков "
    "и разметки. Ничего не добавляй от себя."
)


async def _answer_read_result(action, ok, detail, dev_name, ask_gemini, bot,
                              *, source: str = "", chat_id: int | None = None) -> None:
    """Результат действия-чтения (окна, процессы, буфер, недавние файлы,
    текст окна): пересказ голосом там, где спросили (голос) или в Telegram."""
    from modules import acks
    from sakura_core.registry import load as _load_registry
    detail = (detail or "").strip()[:READ_RESULT_MAX]
    if not ok:
        text = acks.error_phrase(detail)
    else:
        desc = next((d.desc for d in _load_registry() if d.id == action), action)
        text = ""
        if detail:
            try:
                text = await ask_gemini(_READ_PROMPT.format(desc=desc, detail=detail),
                                        save_history=False, chain=VOICE_MODEL_CHAIN,
                                        search=False)
            except Exception as e:
                log.debug(f"[pc] пересказ {action}: {type(e).__name__}: {e}")
        text = (text or detail or "Пусто.").strip()
        if len(text) > 400:
            text = text[:400].rsplit(" ", 1)[0] + "…"
    ws_dev = st.connected_devices.get(dev_name)
    if source != "telegram" and voice_turns.current() is not None and ws_dev is not None:
        await stream_tts_to_device(text, ws_dev, dev_name, literal=True,
                                   reply_kind="llm" if ok else "error")
    else:
        await bot.send_message(chat_id or MASTER_ID, text)


def music_result_phrase(action: str, detail: str) -> str:
    """Что сказать по ответу встроенного плеера: он присылает готовый текст, без блока music."""
    text = (detail or "").strip()
    if action == "music.now_playing":
        text = f"Сейчас играет {text}"
    return text if len(text) <= READ_RESULT_MAX else text[:READ_RESULT_MAX].rsplit(" ", 1)[0] + "…"


async def _say_music_result(action, detail, dev_name, bot,
                            *, source: str = "", chat_id: int | None = None) -> None:
    text = music_result_phrase(action, detail)
    ws_dev = st.connected_devices.get(dev_name)
    if source != "telegram" and voice_turns.current() is not None and ws_dev is not None:
        await stream_tts_to_device(text, ws_dev, dev_name, literal=True, reply_kind="llm")
    else:
        await bot.send_message(chat_id or MASTER_ID, text)


async def handle_command_result(websocket, data, ctx) -> None:
    """Результат команды агента. Ответ на него — продолжение голосового
    хода, отправившего команду: его turn_id, вытеснен ход — без озвучки."""
    from sakura_core.proto_mobile import accept_mic_result, notify_remote_result
    if (data.get("id") is not None and not isinstance(data["id"], str)
            or "device_id" in data and not isinstance(data["device_id"], str)):
        return
    from sakura_core import job_devices
    if job_devices.accept(websocket, data) or accept_mic_result(websocket, data):
        return
    notify_remote_result(websocket, data)
    _cmd = st._pending_commands.get(data.get("id") or "") or {}
    tok = voice_turns.use(_cmd.get("turn"))
    try:
        await _handle_command_result(websocket, data, ctx)
    finally:
        voice_turns.reset(tok)


async def _handle_command_result(websocket, data, ctx) -> None:
    ask_gemini = ctx["ask_gemini"]
    bot = ctx["bot"]
    _resolve_command_status = ctx["_resolve_command_status"]

    result     = data.get("result")
    screenshot = data.get("screenshot")
    dev_name   = data.get("device_id", "устройство")

    _cmd_ok = True
    _cmd_detail = ""
    _cmd_id_from_agent = data.get("id")
    _pend_entry = st._pending_commands.get(_cmd_id_from_agent) if _cmd_id_from_agent else None
    _cmd_source = (_pend_entry or {}).get("source") or ""
    _cmd_chat_id = (_pend_entry or {}).get("chat_id")
    _tg_target = _cmd_chat_id or MASTER_ID
    if _cmd_id_from_agent and _cmd_id_from_agent not in st._pending_commands:
        log.warning(
            f"[ws] command_result с НЕИЗВЕСТНЫМ id={_cmd_id_from_agent!r} "
            f"(device={data.get('device_id')}) — ожидались: "
            f"{[k for k, v in st._pending_commands.items() if v['status'] == 'sent'][-5:]}")
    from modules import acks
    # Контракт desktop: {ok, status: done|noop|failed|unsupported, detail};
    # status главнее ok — «Готово» только при done.
    from sakura_core.plan_results import check_result, outcome
    evidence = outcome(data)
    _status = evidence if "status" in data else None
    if _cmd_id_from_agent and _cmd_id_from_agent in st._pending_commands:
        if _pend_entry.get("device") and _pend_entry["device"] != dev_name:
            log.warning("[ws] результат команды от другого устройства")
            return
        if websocket is not None and st.connected_devices.get(dev_name, websocket) is not websocket:
            return
        previous = _pend_entry.get("plan_outcome")
        check_result(_pend_entry, data)
        if previous:
            if _pend_entry.get("plan_outcome") == "unknown":
                _pend_entry["status"] = "unknown"
            return  # Do not repeat speech, screenshots or LLM followups on retries.
        if "ok" in data or _status is not None or not (result or screenshot or data.get("music") or data.get("ext")):
            _cmd_ok = evidence == "done"
            _cmd_detail = str(data.get("detail") or "")
            if evidence == "unknown":
                _status, _cmd_detail = "failed", "Не удалось подтвердить выполнение"
            st._pending_commands[_cmd_id_from_agent]["status"] = "executed" if _cmd_ok else "failed"
            st._pending_commands[_cmd_id_from_agent]["detail"] = _cmd_detail
        else:
            st._pending_commands[_cmd_id_from_agent]["status"] = "executed"
        _armed = acks.is_armed(_cmd_id_from_agent)
        # Голосовое подтверждение (modules/acks): в фоне — цикл сокета не ждёт.
        spawn(acks.on_result(_cmd_id_from_agent,
                             _cmd_ok and not acks.detail_is_error(_cmd_detail),
                             _cmd_detail, status=_status),
              name=f"ack-{_cmd_id_from_agent}")
        _act = (st._pending_commands.get(_cmd_id_from_agent) or {}).get("action")
        if _act and _tg_target == MASTER_ID:
            from memory import worklog
            spawn(worklog.action(dev_name, _act, evidence), name="worklog-device")
        from capabilities.pc_control import READ_ACTIONS
        if _act in READ_ACTIONS:
            await _answer_read_result(_act, _cmd_ok, _cmd_detail, dev_name, ask_gemini, bot,
                                      source=_cmd_source, chat_id=_cmd_chat_id)
            return
        if (_status not in (None, "done") or not _cmd_ok) and not _armed:
            err_msg = (acks.status_phrase(_cmd_detail) if _status is not None
                       else acks.error_phrase(_cmd_detail))
            if _cmd_source == "telegram":
                await bot.send_message(_tg_target, err_msg)
                return
            if voice_turns.current() is not None:
                # Команда голосового хода без подтверждения (followup=llm) не
                # удалась: честное «Не получилось», без LLM-продолжения.
                _ws_err = st.connected_devices.get(dev_name)
                if _ws_err is not None:
                    await stream_tts_to_device(acks.status_phrase(_cmd_detail), _ws_err,
                                               dev_name, literal=True, reply_kind="error")
                return
        from sakura_core.registry import followup_for
        if (str(_act or "").startswith("music.") and _cmd_ok and _cmd_detail and not data.get("music")
                and followup_for(_act) == "llm"):
            # Без этого ответ встроенного плеера («что играет», «что в очереди») остаётся без голоса.
            await _say_music_result(_act, _cmd_detail, dev_name, bot,
                                    source=_cmd_source, chat_id=_cmd_chat_id)
            return
        if (_cmd_source == "telegram" and _cmd_detail and followup_for(_act or "") == "llm"
                and not data.get("music") and not data.get("ext") and not screenshot):
            await bot.send_message(_tg_target, _cmd_detail)
            return
    elif result and not _cmd_id_from_agent:
        _cmd_detail = str(result)
        _cmd_ok = not any(t in _cmd_detail.lower() for t in
                          ("ошибка", "не нашла", "не найдено", "app_not_found", "оффлайн"))
        _resolve_command_status(dev_name, _cmd_ok, _cmd_detail)

    if data.get("ext"):
        ext_data = data["ext"]
        ext_dev  = data.get("device_id", "laptop")
        ext_ws   = st.connected_devices.get(ext_dev)
        if ext_data.get("ok"):
            from sakura_core.web_safety import wrap_untrusted_web_data
            if ext_data.get("result") and isinstance(ext_data["result"], dict):
                r = ext_data["result"]
                desc = wrap_untrusted_web_data(r["description"]) if r.get("description") else ""
                desc_block = f"Описание:\n{desc}\n" if desc else ""
                _page_prompt = (
                    f"Видео на YouTube: {r.get('title','?')} — канал {r.get('channel','?')}. "
                    f"{desc_block}"
                    f"Расскажи Мастеру об этом видео коротко в своём стиле."
                )
            elif ext_data.get("content"):
                content = wrap_untrusted_web_data(ext_data["content"][:3000])
                title   = ext_data.get("title", "")
                _page_prompt = (
                    f"Страница: {title}\n\nСодержимое:\n{content}\n\n"
                    "Расскажи кратко о чём эта страница — своими словами, в своём стиле."
                )
            else:
                _page_prompt = None
            if _page_prompt:
                from config import VOICE_HISTORY_LIMIT
                _page_reply = await ask_gemini(
                    _page_prompt, save_history=False,
                    history_limit=VOICE_HISTORY_LIMIT,
                    chain=VOICE_MODEL_CHAIN, search=False,
                )
                if _page_reply:
                    if _cmd_source == "telegram":
                        await bot.send_message(_tg_target, _page_reply)
                    elif ext_ws:
                        log.info(f"[голос] ответ: {_page_reply!r}")
                        await stream_tts_to_device(_page_reply, ext_ws, ext_dev, literal=True,
                                                   reply_kind="llm")
                    else:
                        await bot.send_message(_tg_target, _page_reply)
        return

    if data.get("music"):
        music  = data["music"]
        _late_answered = False
        log.info(
            f"[music] command_result получен: id агента={_cmd_id_from_agent!r}, "
            f"в pending={_cmd_id_from_agent in st._pending_commands}, "
            f"action={music.get('action')}, "
            f"detail={(_cmd_detail or music.get('result',''))[:80]!r}")
        if _cmd_id_from_agent and _cmd_id_from_agent in st._pending_commands:
            _pend = st._pending_commands[_cmd_id_from_agent]
            _late_answered = bool(_pend.get("answered")) and not _pend.get("spoken")
            _pend["spoken"] = True
        dev_m  = data.get("device_id", "laptop")
        if _late_answered:
            _info_late = music.get("info") or {}
            log.info(f"[music] поздний результат для уже отвеченного "
                     f"now_playing — молча: {_info_late.get('artist','?')} — {_info_late.get('title','?')}")
            try:
                await asyncio.to_thread(
                    track_play,
                    _info_late.get("artist", ""),
                    _info_late.get("title", ""),
                    _info_late.get("album", ""),
                )
            except Exception as e:
                log.debug(f"[ws] late now_playing: {type(e).__name__}: {e}")
            return
        ws_m   = st.connected_devices.get(dev_m)
        # «Будет ли ответ от модели» — из реестра, а не из захардкоженного
        # списка: followup == llm → command_result зовёт модель и озвучивает
        # сам; followup == ack → молча (ответ уже дан — «Готово» в мосте).
        from sakura_core.registry import followup_for as _followup_for
        if _followup_for(music.get("action", "")) == "ack":
            _trk = st.device_track(dev_m) or st.prompt_track()
            if music.get("action") == "music_like" and _trk:
                try:
                    await asyncio.to_thread(like_artist, _trk.get("artist", ""), "лайк от Мастера")
                except Exception as e:
                    log.debug(f"[ws] handle_command_result: {type(e).__name__}: {e}")
            elif music.get("action") == "music_dislike" and _trk:
                try:
                    await asyncio.to_thread(dislike_artist, _trk.get("artist", ""), "дизлайк от Мастера")
                except Exception as e:
                    log.debug(f"[ws] handle_command_result: {type(e).__name__}: {e}")
            return
        elif "tracks" in music and music["tracks"]:
            items = music["tracks"][:8]
            if items and isinstance(items[0], dict):
                track_texts = [t.get("text", f"{t.get('artist','?')} — {t.get('title','?')}") for t in items]
                _genres = set(t.get("genre", "") for t in items if t.get("genre"))
                _genre_hint = f" Жанры: {', '.join(_genres)}." if _genres else ""
            else:
                track_texts = [str(t) for t in items]
                _genre_hint = ""
            prompt = (
                f"Вот данные из Яндекс Музыки: "
                + ", ".join(track_texts)
                + f".{_genre_hint} Расскажи Мастеру об этом коротко и живо, в своём стиле."
            )
        elif "playlists" in music and music["playlists"]:
            names = [p["title"] for p in music["playlists"][:8]]
            prompt = f"Плейлисты Мастера: {', '.join(names)}. Перечисли кратко."
        elif "info" in music:
            info = music["info"]
            prompt = (
                f"Сейчас играет: {info.get('artist','?')} — {info.get('title','?')}. "
                f"Статус: {info.get('status','?')}. "
                f"Прогресс: {info.get('position','?:??')} из {info.get('duration','?:??')} ({info.get('progress',0)}%). "
            )
            if info.get("genre"):
                prompt += f"Жанр: {info['genre']}. "
            if info.get("album"):
                prompt += f"Альбом: {info['album']}"
                if info.get("album_year"):
                    prompt += f" ({info['album_year']})"
                prompt += ". "
            if info.get("cover_url"):
                prompt += f"Обложка: {info['cover_url']}\n"
            prompt += (
                "Скажи Мастеру ОБЯЗАТЕЛЬНО:\n"
                "1. Сначала назови исполнителя и трек (например «Играет [артист] — [трек]»)\n"
                "2. Потом добавь ОДНУ короткую фразу — своё мнение, воспоминание или наблюдение.\n"
                "Будь живой, как будто делишься музыкой с другом. Максимум 2 предложения."
            )
            try:
                await asyncio.to_thread(
                    track_play, info.get("artist", ""), info.get("title", ""), info.get("album", "")
                )
            except Exception as e:
                log.debug(f"[ws] handle_command_result: {type(e).__name__}: {e}")
            _taste_comment = await asyncio.to_thread(generate_taste_comment, info.get("artist", ""))
            if _taste_comment:
                prompt += f"\n\nКстати, у тебя есть мнение об этом исполнителе: {_taste_comment}"
        else:
            prompt = f"Результат: {music.get('result', 'готово')}. Скажи коротко."
        from config import VOICE_HISTORY_LIMIT
        music_reply = await ask_gemini(
            prompt, save_history=False, history_limit=VOICE_HISTORY_LIMIT,
            chain=VOICE_MODEL_CHAIN, search=False,
        )
        if music_reply:
            log.info(f"[голос] ответ: {music_reply!r}")
            if ws_m and _cmd_source != "telegram":
                await stream_tts_to_device(music_reply, ws_m, dev_m, literal=True,
                                           reply_kind="llm")
            await bot.send_message(_tg_target, music_reply)
    elif screenshot:
        # Два случая, строго один: описание по просьбе (screenshot.describe →
        # vision.ask для старого клиента) и явный
        # «сделай скриншот» (screenshot.run) — только он уходит фото в Telegram.
        _question = st._pending_describe.pop(dev_name, None)
        if not _question and data.get("describe"):
            from sakura_core.vision.ask import DEFAULT_QUESTION as _q_default
            _question = _q_default
        if _question:
            try:
                from sakura_core.vision.ask import describe_legacy
                from sakura_core.vision.capture import _mime as _shot_mime
                img_bytes = base64.b64decode(screenshot)
                _vmime = _shot_mime(img_bytes)
                _vtext = await describe_legacy(dev_name, img_bytes, _vmime, str(_question)) \
                    if _vmime else ""
                img_bytes = None
                _dev_ws = st.connected_devices.get(dev_name)
                if _dev_ws:
                    await stream_tts_to_device(
                        _vtext or "Не получилось рассмотреть экран.", _dev_ws, dev_name,
                        literal=True, reply_kind="llm" if _vtext else "error")
            except Exception as _ve:
                log.error(f"[vision] describe {dev_name}: {type(_ve).__name__}")
        else:
            img_data = base64.b64decode(screenshot)
            await bot.send_photo(MASTER_ID,
                photo   = BufferedInputFile(img_data, "screenshot.jpg"),
                caption = f"Скриншот с {dev_name}, Мастер.")
    elif result and result.startswith("app_not_found:"):
        app_name = result.split(":", 1)[1]
        from config import VOICE_HISTORY_LIMIT
        reply    = await ask_gemini(
            f"Приложение '{app_name}' не найдено на {dev_name}. "
            f"Скажи коротко и предложи написать путь: "
            f"'запомни {app_name} = C:\\путь\\к\\файлу.exe'",
            save_history=False,
            history_limit=VOICE_HISTORY_LIMIT,
            chain=VOICE_MODEL_CHAIN, search=False)
        await bot.send_message(MASTER_ID, reply)
    elif result:
        err_triggers = ("ошибка", "не нашла", "не найдено", "app_not_found", "оффлайн")
        if any(t in result.lower() for t in err_triggers):
            await bot.send_message(MASTER_ID, result)


# ── update_current_track ───────────────────────────────────────────────

def update_current_track(data) -> None:
    """Обновляет текущий трек из любого сообщения агента."""
    if "current_track" in data and not data["current_track"]:
        st.device_tracks.pop(data.get("device_id") or "laptop", None)
    if isinstance(data.get("current_track"), dict) and data["current_track"]:
        track = data["current_track"]
        _dev = data.get("device_id") or "laptop"
        _prev = dict(st.device_track(_dev))
        st.set_device_track(_dev, track)
        log.debug(f"[track] Трек: {track.get('artist','')} — {track.get('title','')} [{track.get('status','')}]")
        if track.get("status") == "играет" and track.get("title"):
            _new_key = f"{track.get('artist','')}|{track.get('title','')}"
            _old_key = f"{_prev.get('artist','')}|{_prev.get('title','')}" if _prev else ""
            if _new_key != _old_key:
                try:
                    track_play(
                        track.get("artist", ""),
                        track.get("title", ""),
                        track.get("album", ""),
                    )
                except Exception as e:
                    log.debug(f"[ws] update_current_track: {type(e).__name__}: {e}")
