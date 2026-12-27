"""Протокол v2: единый контекстный контракт UserContextEnvelope.

Принимает обращения с любого устройства клана (watch | pc | phone) с живым
состоянием пользователя и окружения, записывает в единый кросс-девайсный
диалог chat_log, обогащает контекст мозга Сакуры и маршрутизирует ответ
на preferred_reply_device.
"""

from __future__ import annotations

import base64
import datetime as dt
import logging

import modules.state as st
from sakura_core import chat_hooks, proto_devices, proto_v2, voice_turns
from sakura_core.proto_v2 import V2Error

log = logging.getLogger("sakura.context_envelope")

_MAX_AUDIO_BYTES = 4 * 1024 * 1024
_ALLOWED_MIME = frozenset({
    "audio/mp4", "audio/m4a", "audio/aac", "audio/mpeg", "audio/wav",
    "audio/x-wav", "audio/webm", "audio/ogg",
})


def normalize_envelope(raw: dict | None) -> dict:
    raw = raw if isinstance(raw, dict) else {}
    inp = raw.get("input") if isinstance(raw.get("input"), dict) else {}
    usr = raw.get("user_state") if isinstance(raw.get("user_state"), dict) else {}
    env = raw.get("environment") if isinstance(raw.get("environment"), dict) else {}

    origin = str(inp.get("origin_device") or "phone").strip().lower()
    if origin not in ("watch", "pc", "phone"):
        origin = "phone"
    trigger = str(inp.get("trigger_type") or "button").strip().lower()
    if trigger not in ("pinch_gesture", "voice_wake", "button"):
        trigger = "button"
    preferred = str(inp.get("preferred_reply_device") or origin).strip().lower()
    if preferred not in ("watch", "pc", "phone"):
        preferred = origin

    return {
        "input": {
            "text_or_audio": str(inp.get("text_or_audio") or ""),
            "is_audio": bool(inp.get("is_audio", False)),
            "audio_mime": str(inp.get("audio_mime") or "audio/mp4"),
            "origin_device": origin,
            "trigger_type": trigger,
            "preferred_reply_device": preferred,
        },
        "user_state": {
            "heart_rate_bpm": usr.get("heart_rate_bpm"),
            "activity_state": str(usr.get("activity_state") or "still"),
            "steps_today": usr.get("steps_today"),
            "local_time": str(usr.get("local_time") or dt.datetime.now().isoformat(timespec="seconds")),
        },
        "environment": {
            "pc_online": bool(env.get("pc_online", False)),
            "pc_presence": str(env.get("pc_presence") or ("AT_DESK" if env.get("pc_online") else "AWAY")),
            "pc_idle_seconds": env.get("pc_idle_seconds"),
            "pc_active_window": str(env.get("pc_active_window") or ""),
            "pc_media_playing": bool(env.get("pc_media_playing", False)),
            "phone_battery": env.get("phone_battery"),
            "watch_battery": env.get("watch_battery"),
            "headphones_connected": bool(env.get("headphones_connected", False)),
        },
    }


def format_context_block(envelope: dict | None) -> str:
    if not isinstance(envelope, dict):
        return ""
    env = normalize_envelope(envelope)
    inp = env["input"]
    usr = env["user_state"]
    e = env["environment"]

    parts = [
        f"origin={inp['origin_device']}",
        f"trigger={inp['trigger_type']}",
        f"reply_to={inp['preferred_reply_device']}",
        f"activity={usr['activity_state']}",
    ]
    if usr.get("heart_rate_bpm") is not None:
        parts.append(f"hr={usr['heart_rate_bpm']}bpm")
    if usr.get("steps_today") is not None:
        parts.append(f"steps={usr['steps_today']}")
    parts.append(f"pc_online={e['pc_online']}")
    parts.append(f"pc_presence={e['pc_presence']}")
    if e.get("pc_idle_seconds") is not None:
        parts.append(f"pc_idle={e['pc_idle_seconds']}s")
    if e.get("pc_active_window"):
        parts.append(f"pc_window={e['pc_active_window'][:80]}")
    if e.get("pc_media_playing"):
        parts.append("pc_media=playing")
    if e.get("phone_battery") is not None:
        parts.append(f"phone_bat={e['phone_battery']}%")
    if e.get("watch_battery") is not None:
        parts.append(f"watch_bat={e['watch_battery']}%")
    if e.get("headphones_connected"):
        parts.append("headphones=connected")
    return "UserContextEnvelope[" + ", ".join(parts) + "]"


def _resolve_reply_target(preferred: str, fallback_ws, fallback_device_id: str) -> tuple[object, str]:
    if preferred == "pc":
        for candidate in ("pc", "laptop", "mostech"):
            ws = st.connected_devices.get(candidate)
            if ws is not None:
                return ws, candidate
        for d in proto_devices.devices():
            if d.get("online") and d.get("kind") == "pc" and d["id"] in st.connected_devices:
                return st.connected_devices[d["id"]], d["id"]
    return fallback_ws, fallback_device_id


async def _handle_context_envelope(websocket, data: dict, ctx: dict) -> dict:
    raw_env = data.get("envelope") or data.get("context_envelope")
    if not isinstance(raw_env, dict):
        raise V2Error("bad_request", "envelope: нужен объект UserContextEnvelope")

    env = normalize_envelope(raw_env)
    inp = env["input"]
    raw_input = inp["text_or_audio"].strip()
    if not raw_input:
        raise V2Error("bad_request", "input.text_or_audio: пустой запрос")

    if inp["is_audio"]:
        try:
            audio_bytes = base64.b64decode(raw_input, validate=True)
        except Exception as e:
            raise V2Error("bad_request", f"audio: некорректный base64 ({e})") from e
        if not audio_bytes or len(audio_bytes) > _MAX_AUDIO_BYTES:
            raise V2Error("bad_request", "audio: пустой или слишком большой файл")
        mime = str(inp.get("audio_mime") or "audio/mp4").split(";")[0].strip().lower()
        if mime == "audio/x-m4a":
            mime = "audio/mp4"
        if mime not in _ALLOWED_MIME:
            mime = "audio/mp4"
        from sakura_core.llm import transcribe_audio
        text = (await transcribe_audio(audio_bytes, mime)) or ""
        if not text:
            return {"type": "context_envelope_ok", "transcript": "", "actions": []}
    else:
        text = raw_input

    device_id = str(data.get("device_id") or inp["origin_device"] or "phone")
    speak = data.get("speak") is not False

    turn_id = voice_turns.new_turn_id()
    msg, created = await chat_hooks.record(
        "user", "voice" if inp["is_audio"] else "text", text,
        device=inp["origin_device"],
        meta={"turn_id": turn_id, "trigger_type": inp["trigger_type"]},
        push=False,
    )
    if msg is not None and created:
        await chat_hooks.push_message(msg)

    target_ws, target_device_id = _resolve_reply_target(
        inp["preferred_reply_device"], websocket, device_id
    )

    from adapters.ws import handle_voice_command
    turn_data = {
        "type": "voice_command",
        "device_id": target_device_id,
        "_errand_source": (device_id, websocket),
        "text": text,
        "channel": "voice" if inp["is_audio"] else "text",
        "active_window": env["environment"].get("pc_active_window") or str(data.get("active_window") or ""),
        "context": [],
        "context_envelope": env,
        "_chat_msg_id": msg["id"] if msg else None,
        "speak": speak,
    }
    voice_turns.start(
        target_device_id, target_ws,
        lambda: handle_voice_command(target_ws, turn_data, ctx),
        turn_id=turn_id,
        speak=speak,
    )
    return {
        "type": "context_envelope_ok",
        "transcript": text,
        "turn_id": turn_id,
        "preferred_reply_device": inp["preferred_reply_device"],
        "actions": [],
    }


proto_v2.register("context_envelope", _handle_context_envelope)
