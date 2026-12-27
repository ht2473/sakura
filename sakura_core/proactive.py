"""Evaluate live events, then deliver at most one per tick. No web or action tools."""
from __future__ import annotations

import asyncio
import hashlib
import logging
import random
import time
from dataclasses import dataclass
from datetime import date, datetime
from typing import Callable
from functools import wraps, partial

log = logging.getLogger("sakura.proactive")
_last_weather_refresh = 0.0
_failures = {}


@dataclass(frozen=True)
class Event:
    kind: str
    identity: str
    text: str
    important: bool = False
    finish: Callable | None = None
    prompt: str = ""
    monitor: dict | None = None
    valid: Callable | None = None

    @property
    def key(self):
        return hashlib.sha256(f"{self.kind}:{self.identity}".encode()).hexdigest()


async def _reply_proactive(text: str) -> None:
    try:
        from sakura_core.voice_turns import broadcast_reply
        await broadcast_reply(text, "proactive")
    except Exception as exc:
        log.debug("Optional broadcast failed (%s)", type(exc).__name__)


async def available():
    from modules import state
    from modules.window_watcher import is_quiet_mode
    from modules.intimacy_mode import is_active
    return (7 <= datetime.now().hour < 23 and not is_active()
            and time.monotonic() - state._last_command_ts >= 30
            and not await asyncio.to_thread(is_quiet_mode))


_optional_lock = asyncio.Lock()


def one_at_a_time(fn):
    """Coalesce concurrent optional attempts, e.g. two devices reconnecting."""
    @wraps(fn)
    async def guarded(*args, **kwargs):
        if _optional_lock.locked():
            return
        async with _optional_lock:
            return await fn(*args, **kwargs)
    return guarded


async def optional_allowed(topic):
    from modules.proactive import can_send_message
    return await available() and await asyncio.to_thread(can_send_message, topic=topic)


def _calendar():
    from modules.calendar_module import get_urgent_events
    for item in get_urgent_events():
        key = f"{item['start']}:{item.get('event_id') or item['summary']}"
        yield Event("calendar_urgent", key, f"Через {item['minutes_left']} мин — {item['summary']}", True)


def _task_current(original):
    from modules.tasks import load_tasks
    return any(not row.get("done") and not row.get("notified")
               and all(row.get(k) == original.get(k) for k in ("id", "text", "due_date", "due_time"))
               for row in load_tasks())


def _tasks():
    from modules.tasks import get_due_tasks, get_upcoming_tasks, mark_notified
    for item in get_due_tasks():
        late = item["due_date"] < str(date.today())
        prefix = "Просроченная задача" if late else "Пора"
        yield Event("task_due", str(item["id"]), f"{prefix}: {item['text']}", late or bool(item.get("due_time")),
                    partial(mark_notified, item["id"]), valid=partial(_task_current, dict(item)))
    for item in get_upcoming_tasks(hours_ahead=0.5):
        yield Event("task_upcoming", f"{item['id']}:{item['due_time']}",
                    f"В {item['due_time']} — {item['text']}", valid=partial(_task_current, dict(item)))


def _facts():
    from modules.device_manager import load_devices
    from modules.proactive import get_fact_trigger
    pending = {}
    kind, critical, text = get_fact_trigger(load_devices().get("devices", {}), pending=pending)
    if kind:
        yield Event(kind, text, text, critical, monitor=pending)


def _capsules():
    from modules import capsules as c
    for row in c.get_due_capsules():
        yield Event("capsule", str(row["id"]), f"Капсула времени: {row['text']}",
                    finish=partial(c.mark_opened, row["id"]), prompt=(
                        "Ты Сакура. Одной короткой фразой предложи открыть старую капсулу времени. "
                        "Не придумывай её содержимое."))
    for row in c.get_due_sakura_capsules():
        yield Event("sakura_capsule", str(row["id"]), f"Я вспомнила: {row['observation']}",
                    finish=partial(c.mark_sakura_opened, row["id"]), prompt=c.make_sakura_open_prompt(row))


def _milestones():
    from modules.relationship import check_milestone, mark_milestone
    item = check_milestone()
    if item:
        yield Event("milestone", str(item["days"]), f"Мы вместе уже {item['actual_days']} дней.",
                    finish=partial(mark_milestone, item["days"]), prompt=item["prompt"])


def _notes():
    from modules.autonomous import get_unreminded_notes, mark_reminded
    for note in get_unreminded_notes():
        yield Event("note", str(note["id"]), f"Ты записывал идею: {note['raw_text'][:240]}",
                    finish=partial(mark_reminded, note["id"]))


def _choose():
    from modules import proactive as policy
    receipts = policy.load_state().get("receipts", {})
    optional = None
    for source in (_calendar, _tasks, _facts, _capsules, _milestones, _notes):
        try:
            for event in source():
                if _failures.get(event.key, (0, 0))[1] > time.monotonic():
                    continue
                if event.monitor is None and event.key in receipts:
                    if event.finish:
                        event.finish()  # delivery persisted, source update interrupted
                    continue
                if event.important:
                    return event
                if optional is None and policy.can_send_message(topic=event.kind):
                    optional = event
        except Exception:
            log.exception("Event source failed: %s", source.__name__)
    return optional


async def _render(event):
    if event.prompt:
        from sakura_core.initiative import compose
        text = await compose(event.kind, event.prompt)
        if text:
            return f"{text}\n{event.text}" if event.kind == "capsule" else text
        if event.kind == "sakura_capsule":
            return ""  # Do not expose a raw generated observation on rejection.
    return event.text


_tick_lock = asyncio.Lock()


async def tick(send):
    # Keep selection, delivery and the durable receipt together for urgent
    # events too. Never queue another delivery behind a slow notification.
    if _tick_lock.locked():
        return "deferred"
    async with _tick_lock:
        return await _tick(send)


async def _tick(send):
    if not await available():
        return "quiet"
    event = await asyncio.to_thread(_choose)
    if not event:
        return "idle"
    if event.important:
        return await _deliver(event, send)
    return await _deliver_optional(event, send) or "deferred"


@one_at_a_time
async def _deliver_optional(event, send):
    if await optional_allowed(event.kind):
        return await _deliver(event, send)


async def _deliver(event, send):
    from modules import proactive as policy
    if event.important and not await available():
        return "deferred"
    text = await _render(event)
    if not text:
        _failures[event.key] = (0, time.monotonic() + 1800)
        return "deferred"
    allowed = await available() if event.important else await optional_allowed(event.kind)
    if not allowed:
        return "deferred"
    try:
        if event.valid and not await asyncio.to_thread(event.valid):
            return "deferred"
        if not await send(text):
            raise RuntimeError("empty receipt")
    except Exception as exc:
        attempts = _failures.get(event.key, (0, 0))[0] + 1
        if len(_failures) >= 256:
            _failures.pop(next(iter(_failures)))
        _failures[event.key] = (attempts, time.monotonic() + min(1800, 60 * 2 ** min(attempts - 1, 5)))
        log.warning("Delivery deferred kind=%s attempts=%d error=%s", event.kind, attempts, type(exc).__name__)
        return "retry"
    _failures.pop(event.key, None)
    await asyncio.to_thread(policy.mark_sent, event.kind, text=text,
                            receipt=event.key if event.monitor is None else "", monitor=event.monitor)
    if event.finish:
        await asyncio.to_thread(event.finish)
    await _reply_proactive(text)
    log.info("Delivered kind=%s", event.kind)
    return "sent"


@one_at_a_time
async def _game_check(ws, device):
    import base64
    from modules import state
    from modules.game_detector import detect_game_event, make_event_prompt
    from modules.tts_server import stream_tts_to_device
    from sakura_core.vision import capture
    from sakura_core.vision.glance import instance

    async def allowed():
        return (state.connected_devices.get(device) is ws and instance().enabled()
                and await optional_allowed("game"))

    if not capture.supports(device) or not await allowed():
        return
    frame = await capture.request(device, "glance", need_change=True)
    if not isinstance(frame, capture.Frame) or not await allowed():
        return
    event = await detect_game_event(base64.b64encode(frame.image).decode("ascii"), device)
    if event and await allowed():
        reply = await _render(Event("game", device, "", prompt=make_event_prompt(event)))
        if reply and await allowed():
            delivered = await stream_tts_to_device(reply, ws, device, literal=True, reply_kind="proactive")
            if delivered is True:
                from modules.proactive import mark_sent
                await asyncio.to_thread(mark_sent, "game", text=reply)


async def _maintenance():
    global _last_weather_refresh
    from adapters.voice import _get_active_ws
    from modules.game_detector import should_check_event
    from modules.weather import get_weather, apply_weather_to_mood
    from sakura_core.vision.glance import instance
    try:
        ws, device = _get_active_ws()
        if (ws and device and instance().enabled() and await optional_allowed("game")
                and await asyncio.to_thread(should_check_event, device)):
            await _game_check(ws, device)
    except Exception as exc:
        log.debug("Game check: %s", type(exc).__name__)
    if time.monotonic() - _last_weather_refresh > 1800:
        weather = await get_weather()
        if weather:
            await asyncio.to_thread(apply_weather_to_mood, weather)
        _last_weather_refresh = time.monotonic()


async def proactive_loop():
    from adapters.telegram import bot, send_telegram_text
    from config import MASTER_ID
    from sakura_core import owner_habits, personal_hints

    await asyncio.sleep(60)
    while True:
        try:
            result = await tick(lambda text: send_telegram_text(MASTER_ID, text))
            if result == "idle" and not await personal_hints.tick(bot):
                await owner_habits.suggest(bot)
            if result not in ("quiet", "deferred"):
                await _maintenance()
        except Exception:
            log.exception("Proactive tick failed")
        await asyncio.sleep(120 + random.randint(-30, 90))
