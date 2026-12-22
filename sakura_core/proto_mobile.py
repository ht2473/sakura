"""Протокол v2 — интеграция мобильного пульта, виджетов и голоса (remote_command, widgets_data, voice_audio).

Все три запроса приватны (PRIVATE_PREFIXES в proto_v2): требуют master-устройства
и защищённого Noise-канала.
"""

from __future__ import annotations

import asyncio
import base64
import datetime as dt
import json
import logging
import time
import uuid

import modules.state as st
from sakura_core import proto_devices, proto_v2, voice_turns
from sakura_core.proto_v2 import V2Error
from sakura_core.tasks import spawn

log = logging.getLogger("sakura.mobile_v2")

_MAX_AUDIO_BYTES = 4 * 1024 * 1024
_ALLOWED_MIME = frozenset({
    "audio/mp4", "audio/m4a", "audio/aac", "audio/mpeg", "audio/wav",
    "audio/x-wav", "audio/webm", "audio/ogg",
})
_LEGACY_SYSTEM = {
    "system.shutdown": "system:shutdown",
    "system.restart": "system:restart",
    "system.sleep": "system:sleep",
    "system.lock": "system:lock",
    "system.shutdown_cancel": "system:shutdown_cancel",
}


def _pick_target_pc(requested: str | None) -> tuple[str, object]:
    """Найти онлайн-устройство ПК (явный target или первый онлайн PC)."""
    if requested and requested != "auto":
        ws = st.connected_devices.get(requested)
        if ws is None or proto_devices._bye(requested):
            raise V2Error("offline", f"Устройство {requested} не в сети")
        return requested, ws
    devs = [d for d in proto_devices.devices() if d["online"] and d["kind"] == "pc"]
    for preferred in ("pc", "laptop"):
        if any(d["id"] == preferred for d in devs):
            return preferred, st.connected_devices[preferred]
    if devs:
        device_id = devs[0]["id"]
        return device_id, st.connected_devices[device_id]
    raise V2Error("offline", "Компьютер не в сети")


def _normalize_remote_wire(action: str, arg: str) -> tuple[str, str]:
    a = (action or "").strip()
    v = (arg or "").strip()
    if a == "system.volume_up":
        step = v.lstrip("+") if v else "10"
        return "system.volume", f"+{step if step.isdigit() else '10'}"
    if a == "system.volume_down":
        step = v.lstrip("-") if v else "10"
        return "system.volume", f"-{step if step.isdigit() else '10'}"
    if a == "power.sleep":
        return "system.sleep", ""
    return a, v


_MIC_TIMEOUT = 3.0
_mic_waiters: dict[str, tuple[str, object, asyncio.Future]] = {}

_POWER_ACTIONS = frozenset({
    "system.shutdown",
    "system.restart",
    "system.sleep",
    "system.lock",
    "system.shutdown_cancel",
})
_POWER_ACK_TIMEOUT = 5.0
_remote_waiters: dict[str, tuple[str, object, asyncio.Future]] = {}


def accept_mic_result(websocket, data: dict) -> bool:
    """Consume only our IDs, including late replies. Never trust a claimed device_id alone."""
    cid = data.get("id")
    if not isinstance(cid, str) or not cid.startswith("watch_mic_"):
        return False
    entry = _mic_waiters.get(cid)
    if entry:
        target, peer, result = entry
        if (websocket is peer and st.connected_devices.get(target) is peer
                and data.get("device_id") == target and not result.done()):
            result.set_result(data)
    return True


def notify_remote_result(websocket, data: dict) -> bool:
    """Deliver a PC command_result to an awaiting remote_command without consuming it.

    Normal command_result handling (pending state, replay guard, worklog) still runs.
    """
    cid = data.get("id")
    if not isinstance(cid, str):
        return False
    entry = _remote_waiters.get(cid)
    if not entry:
        return False
    target, peer, result = entry
    if (websocket is peer and st.connected_devices.get(target) is peer
            and data.get("device_id") == target and not result.done()):
        result.set_result(data)
        return True
    return False


async def _finish_mic_request(websocket, rid, cid, target, result):
    """Leave the phone's receive loop free for other messages during desktop wake."""
    try:
        try:
            ack = await asyncio.wait_for(result, timeout=_MIC_TIMEOUT)
        except asyncio.TimeoutError:
            ack = {}
        from sakura_core.plan_results import outcome
        if ack.get("status") == "done" and outcome(ack) == "done":
            reply = {"type": "remote_command_ok", "id": cid, "target": target,
                     "action": "voice.listen_now", "ok": True, "status": "done"}
        else:
            rejected = outcome(ack) in ("noop", "failed", "unsupported")
            detail = str(ack.get("detail") or "ПК отклонил запрос")[:96]
            reply = {"type": "error", "code": "mic_rejected" if rejected else "mic_unconfirmed",
                     "message": detail if rejected else "ПК не подтвердил включение микрофона"}
        await websocket.send(json.dumps({**reply, "request_id": rid}, ensure_ascii=False))
    finally:
        _mic_waiters.pop(cid, None)


async def _finish_remote_request(websocket, rid, cid, target, action, result):
    """Wait for desktop command_result on critical remote actions without blocking recv loop."""
    try:
        try:
            ack = await asyncio.wait_for(result, timeout=_POWER_ACK_TIMEOUT)
        except asyncio.TimeoutError:
            ack = {}
        from sakura_core.plan_results import outcome
        ev = outcome(ack)
        if ack.get("status") == "done" and ev == "done":
            log.info("[mobile] remote_command ack action=%s target=%s id=%s status=done",
                     action, target, cid)
            reply = {"type": "remote_command_ok", "id": cid, "target": target,
                     "action": action, "ok": True, "status": "done"}
        elif ev in ("noop", "failed", "unsupported"):
            detail = str(ack.get("detail") or "ПК отклонил команду")[:96]
            log.warning("[mobile] remote_command rejected action=%s target=%s id=%s status=%s detail=%r",
                        action, target, cid, ev, detail)
            reply = {"type": "error", "code": "command_rejected", "message": detail}
        else:
            log.warning("[mobile] remote_command unconfirmed action=%s target=%s id=%s (timeout=%.1fs)",
                        action, target, cid, _POWER_ACK_TIMEOUT)
            reply = {"type": "error", "code": "command_unconfirmed",
                     "message": "ПК не подтвердил команду"}
        try:
            await websocket.send(json.dumps({**reply, "request_id": rid}, ensure_ascii=False))
        except Exception as e:
            log.debug("[mobile] remote_command reply send failed id=%s: %s", cid, e)
    finally:
        _remote_waiters.pop(cid, None)


async def _remote_command(websocket, data: dict, ctx: dict) -> dict | None:
    """Выполнение команды с мобильного пульта на онлайн-ПК.

    Для критических команд питания на proto 2 ждём command_result от ПК
    (если клиент не передал await_result=False), чтобы не рапортовать ложный успех
    при полумёртвом сокете.
    """
    action = str(data.get("action") or "").strip()
    if not action:
        raise V2Error("bad_request", "action: нужна команда")
    arg = str(data.get("arg") or "").strip()
    target_req = data.get("target")
    target_id, target_ws = _pick_target_pc(str(target_req).strip() if target_req else None)

    wire_action, wire_arg = _normalize_remote_wire(action, arg)
    wait_mic = (wire_action == "voice.listen_now" and wire_arg == "watch_gesture"
                and data.get("await_result") is True)
    wait_power = (
        not wait_mic
        and wire_action in _POWER_ACTIONS
        and st.device_proto.get(target_id) == 2
        and data.get("await_result") is not False
    )
    result = None
    if wait_mic:
        if (target_ws is websocket or target_id not in ("pc", "mostech", "laptop")
                or proto_devices.device(target_id)["kind"] != "pc"):
            raise V2Error("bad_request", "Нужен подключённый компьютер")
        if any(peer is target_ws for _, peer, _ in _mic_waiters.values()):
            raise V2Error("busy", "Уже ожидаю ответ ПК")
        cmd_id = "watch_mic_" + uuid.uuid4().hex
        result = asyncio.get_running_loop().create_future()
        _mic_waiters[cmd_id] = (target_id, target_ws, result)
    else:
        cmd_id = uuid.uuid4().hex[:10]
    if st.device_proto.get(target_id) == 2 or wire_action not in _LEGACY_SYSTEM:
        msg: dict[str, object] = {
            "type": "command",
            "action": wire_action,
            "id": cmd_id,
            "confirmed": bool(data.get("confirmed", True)),
        }
        if wire_arg:
            msg["arg"] = wire_arg
    else:
        msg = {"type": "command", "action": _LEGACY_SYSTEM[wire_action]}

    reg = ctx.get("_register_command") if isinstance(ctx, dict) else None
    if callable(reg) and not wait_mic and "id" in msg:
        try:
            registered = reg(wire_action, target_id)
            if isinstance(registered, str) and registered:
                msg["id"] = cmd_id = registered
        except Exception:
            pass
    if wait_power:
        result = asyncio.get_running_loop().create_future()
        _remote_waiters[cmd_id] = (target_id, target_ws, result)
    try:
        if wait_mic or wait_power:
            await asyncio.wait_for(target_ws.send(json.dumps(msg)), timeout=1.5)
        else:
            await target_ws.send(json.dumps(msg))
    except asyncio.CancelledError:
        _mic_waiters.pop(cmd_id, None)
        _remote_waiters.pop(cmd_id, None)
        raise
    except Exception as e:
        _mic_waiters.pop(cmd_id, None)
        _remote_waiters.pop(cmd_id, None)
        raise V2Error("offline", f"Не удалось отправить на {target_id}: {e}") from e

    st._last_command_ts = time.monotonic()
    log.info(
        "[mobile] remote_command dispatched action=%s target=%s id=%s confirmed=%s await=%s",
        wire_action, target_id, cmd_id, bool(msg.get("confirmed", False)),
        bool(wait_mic or wait_power),
    )
    if wait_mic:
        spawn(_finish_mic_request(websocket, data.get("request_id"), cmd_id, target_id, result),
              name="watch-mic-result")
        return None
    if wait_power:
        spawn(_finish_remote_request(websocket, data.get("request_id"), cmd_id, target_id,
                                     wire_action, result),
              name="remote-power-result")
        return None
    return {
        "type": "remote_command_ok",
        "target": target_id,
        "action": wire_action,
        "id": cmd_id,
    }


def _lesson_wire(lesson) -> dict:
    return {
        "date": lesson.date.isoformat(),
        "start": f"{lesson.start:%H:%M}",
        "end": f"{lesson.end:%H:%M}",
        "subject": lesson.subject,
        "room": lesson.room or "",
        "teacher": lesson.teacher or "",
        "kind": lesson.kind_raw or "",
    }


def _build_widgets_snapshot(now: dt.datetime | None = None) -> dict:
    now = now or dt.datetime.now()
    today = now.date()
    tomorrow = today + dt.timedelta(days=1)

    schedule_out: dict = {
        "has_data": False,
        "stale": True,
        "today_label": "Сегодня",
        "tomorrow_label": "Завтра",
        "today": [],
        "tomorrow": [],
        "current": None,
        "next": None,
    }
    try:
        from sakura_core.schedule import query as sched
        has_data = sched.has_data()
        cur = sched.current_lesson(now)
        nxt = sched.next_lesson(now)
        schedule_out = {
            "has_data": has_data,
            "stale": sched.is_stale(now) if has_data else True,
            "today_label": sched.day_label(today, today),
            "tomorrow_label": sched.day_label(tomorrow, today),
            "today": [_lesson_wire(x) for x in sched.on(today)],
            "tomorrow": [_lesson_wire(x) for x in sched.on(tomorrow)],
            "current": _lesson_wire(cur) if cur else None,
            "next": _lesson_wire(nxt) if nxt else None,
        }
    except Exception as e:
        log.debug(f"[mobile] widgets schedule: {e}")

    mem_counts: dict = {}
    mem_total = 0
    try:
        from memory.db import list_memories
        _, mem_total, mem_counts = list_memories(None, 0, 1)
    except Exception as e:
        log.debug(f"[mobile] widgets memory: {e}")

    pc_dev = None
    for d in proto_devices.devices():
        if d.get("kind") == "pc":
            if pc_dev is None or (d.get("online") and not pc_dev.get("online")):
                pc_dev = d

    return {
        "type": "widgets_data",
        "schedule": schedule_out,
        "memory": {"total": mem_total, "counts": mem_counts},
        "pc": pc_dev,
        "status": proto_devices.status(today),
    }


async def _widgets_data(websocket, data: dict, ctx: dict) -> dict:
    return await asyncio.to_thread(_build_widgets_snapshot)


async def _voice_audio(websocket, data: dict, ctx: dict) -> dict:
    """Принять записанное с телефона аудио (base64), распознать речь и запустить ход Сакуры."""
    raw_b64 = data.get("audio")
    if not raw_b64 or not isinstance(raw_b64, str):
        raise V2Error("bad_request", "audio: нужна base64-строка аудио")
    try:
        audio_bytes = base64.b64decode(raw_b64, validate=True)
    except Exception as e:
        raise V2Error("bad_request", f"audio: некорректный base64 ({e})") from e
    if not audio_bytes or len(audio_bytes) > _MAX_AUDIO_BYTES:
        raise V2Error("bad_request", "audio: пустой или слишком большой файл")

    mime = str(data.get("mime_type") or "audio/mp4").split(";")[0].strip().lower()
    if mime == "audio/x-m4a":
        mime = "audio/mp4"
    if mime not in _ALLOWED_MIME:
        mime = "audio/mp4"

    from sakura_core.llm import transcribe_audio
    transcript = await transcribe_audio(audio_bytes, mime)
    if not transcript:
        return {"type": "voice_audio_ok", "transcript": ""}

    device_id = str(data.get("device_id") or "phone")
    speak = data.get("speak") is not False

    from sakura_core import chat_hooks
    turn_id = voice_turns.new_turn_id()
    msg, created = await chat_hooks.record(
        "user", "voice", transcript, device=device_id,
        meta={"turn_id": turn_id}, push=False,
    )
    if msg is not None and created:
        await chat_hooks.push_message(msg)

    from adapters.ws import handle_voice_command
    turn_data = {
        "type": "voice_command",
        "device_id": device_id,
        "text": transcript,
        "channel": "voice",
        "active_window": str(data.get("active_window") or ""),
        "context": [],
        "context_envelope": data.get("context_envelope"),
        "_chat_msg_id": msg["id"] if msg else None,
        "speak": speak,
    }
    voice_turns.start(
        device_id, websocket,
        lambda: handle_voice_command(websocket, turn_data, ctx),
        turn_id=turn_id,
        speak=speak,
    )
    return {"type": "voice_audio_ok", "transcript": transcript, "turn_id": turn_id}


proto_v2.register("remote_command", _remote_command)
proto_v2.register("widgets_data", _widgets_data)
proto_v2.register("voice_audio", _voice_audio)
