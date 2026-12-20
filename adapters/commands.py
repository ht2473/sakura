"""TG command handler implementations — extracted from adapters/telegram.py.

Thin @dp wrappers stay in telegram.py; logic lives here.
"""

from __future__ import annotations

import asyncio
import os
import subprocess
import time
import logging
from typing import TYPE_CHECKING
from sakura_core.tasks import spawn

if TYPE_CHECKING:
    from aiogram.types import Message

log = logging.getLogger("sakura.cmd")


def _is_master(message: "Message") -> bool:
    from modules.users import is_master
    return is_master(message.from_user.id)


async def cmd_help_impl(message: "Message"):
    from modules import device_commands
    await message.answer(device_commands.help_text())


async def cmd_health_impl(message: "Message"):
    await message.answer(await asyncio.to_thread(_health_report))


def _health_report():
    import psutil
    cpu  = psutil.cpu_percent(interval=0.5)
    ram  = psutil.virtual_memory()
    disk = psutil.disk_usage("/")
    load = psutil.getloadavg()
    up   = int(time.monotonic() - _get_start_time())
    return (
        f"Сервер:\n"
        f"CPU: {cpu:.0f}%  |  load: {load[0]:.2f} {load[1]:.2f} {load[2]:.2f}\n"
        f"RAM: {ram.percent:.0f}% ({ram.used >> 20} / {ram.total >> 20} МБ)\n"
        f"Диск: {disk.percent:.0f}% (свободно {disk.free >> 30} ГБ)\n"
        f"Аптайм: {up // 3600}ч {(up % 3600) // 60}м"
    )


async def cmd_restart_impl(message: "Message"):
    await message.answer("Перезапускаюсь, Мастер. Вернусь через пару секунд.")
    subprocess.Popen(["systemctl", "restart", "sakura.service"])


async def cmd_start_impl(message: "Message", ask_gemini):
    from config import VOICE_HISTORY_LIMIT
    reply = await ask_gemini(
        "Мастер только что запустил бота. Поприветствуй коротко.",
        history_limit=VOICE_HISTORY_LIMIT,
        search=False,
    )
    await message.answer(reply)


async def cmd_status_impl(message: "Message"):
    from modules.device_manager import get_device_status
    await message.answer(get_device_status())


async def cmd_diagnostics_impl(message: "Message"):
    if message.chat.type != "private" or not _is_master(message):
        return
    from sakura_core.diagnostics import report
    await message.answer(await report(), parse_mode=None)


async def cmd_initiative_impl(message: Message):
    if message.chat.type != "private" or not _is_master(message):
        return
    if any(getattr(message, field, None) for field in ("forward_origin", "forward_date", "forward_from", "forward_from_chat")):
        return
    from modules.proactive import initiative_report
    args = (message.text or "").split(maxsplit=1)
    report = await asyncio.to_thread(initiative_report, args[1] if len(args) > 1 else "")
    await message.answer(report, parse_mode=None)


async def cmd_budget_impl(message: "Message"):
    from sakura_core import spending
    if message.chat.type != "private" or not _is_master(message):
        return
    if spending.ledger is None:
        await message.answer("Учёт расходов API не запущен.")
        return
    await message.answer(await asyncio.to_thread(spending.ledger.report))


async def cmd_memory_impl(message: "Message"):
    from memory.db import get_memory_context as db_get_memory_context
    ctx = db_get_memory_context()
    await message.answer(ctx if ctx else "Память пока пуста.")


async def cmd_tasks_impl(message: "Message"):
    from modules.tasks import get_tasks_context
    ctx = get_tasks_context()
    await message.answer(ctx if ctx else "Задач пока нет.")


async def cmd_forget_tasks_impl(message: "Message"):
    """/забудь_задачи — сколько задач и нитей будет удалено; Да/Нет кнопками."""
    import asyncio
    from aiogram.types import InlineKeyboardButton, InlineKeyboardMarkup
    from modules import task_cleanup
    pv = await asyncio.to_thread(task_cleanup.preview)
    if not pv["tasks"] and not pv["threads"]:
        await message.answer("Задач и открытых нитей нет — чистить нечего.")
        return
    kb = InlineKeyboardMarkup(inline_keyboard=[[
        InlineKeyboardButton(text="Да", callback_data="forget_tasks:yes"),
        InlineKeyboardButton(text="Нет", callback_data="forget_tasks:no")]])
    await message.answer(
        f"Будет удалено задач: {len(pv['tasks'])}, нитей: {len(pv['threads'])}. "
        f"Копия сохранится в memory/backup. Удалить?", reply_markup=kb)


async def cb_forget_tasks_impl(callback):
    """Ответ на «Да/Нет» после /забудь_задачи."""
    import asyncio
    from modules import task_cleanup
    yes = callback.data == "forget_tasks:yes"
    if yes:
        res = await asyncio.to_thread(task_cleanup.run)
        text = (f"Готово: удалено задач {res['tasks']}, закрыто нитей {res['threads']}. "
                f"Копия: {res['backup']}")
    else:
        text = "Хорошо, ничего не удаляю."
    await callback.message.edit_text(text)
    await callback.answer()


async def cmd_clear_impl(message: "Message", ask_gemini):
    from memory.memory import clear_history, clear_session_summary
    clear_history()
    clear_session_summary()
    from config import VOICE_HISTORY_LIMIT
    reply = await ask_gemini(
        "Мастер очистил историю диалога. Отреагируй коротко.",
        history_limit=VOICE_HISTORY_LIMIT,
        search=False,
    )
    await message.answer(reply)


async def cmd_clean_slate_impl(message: "Message", clean_slate_fn):
    await clean_slate_fn()
    await message.answer("Протокол выполнен. Я тебя не помню.")


async def cmd_guests_impl(message: "Message"):
    from adapters.guest_commands import cmd_guests_panel_impl
    await cmd_guests_panel_impl(message)


def _parse_id_name_note(raw_args: str) -> tuple[int | None, str, str]:
    """Разбирает '123456 [Имя] [| заметка]'."""
    parts = (raw_args or "").strip().split(maxsplit=1)
    if not parts or not parts[0].isdigit():
        return None, "", ""
    uid = int(parts[0])
    if len(parts) < 2:
        return uid, str(uid), ""
    rest = parts[1].strip()
    if "|" in rest:
        name, note = (x.strip() for x in rest.split("|", 1))
        return uid, (name or str(uid)), note
    return uid, (rest or str(uid)), ""


async def cmd_vip_impl(message: "Message"):
    from modules.users import add_vip
    parts = (message.text or "").split(maxsplit=1)
    if len(parts) < 2:
        await message.answer("Использование: /vip id [Имя | заметка]")
        return
    uid, name, note = _parse_id_name_note(parts[1])
    if not uid:
        await message.answer("Укажи числовой Telegram ID: поиск по @username недоступен.")
        return
    add_vip(uid, name=name, note=note)
    suffix = f" ({name}{' — ' + note if note else ''})" if name != str(uid) or note else ""
    await message.answer(f"Пользователь {uid}{suffix} добавлен в VIP.")


async def cmd_trusted_impl(message: "Message"):
    from modules.users import add_trusted
    parts = (message.text or "").split(maxsplit=1)
    if len(parts) < 2:
        await message.answer("Использование: /trusted id [Имя | заметка]")
        return
    uid, name, note = _parse_id_name_note(parts[1])
    if not uid:
        await message.answer("Укажи числовой Telegram ID: поиск по @username недоступен.")
        return
    add_trusted(uid, name=name, note=note)
    suffix = f" ({name}{' — ' + note if note else ''})" if name != str(uid) or note else ""
    await message.answer(f"Пользователь {uid}{suffix} добавлен в доверенные.")


async def cmd_users_impl(message: "Message"):
    from modules.users import list_users
    await message.answer(list_users())


async def cmd_unvip_impl(message: "Message"):
    from modules.users import remove_user
    parts = (message.text or "").split(maxsplit=1)
    if len(parts) < 2:
        await message.answer("Использование: /unvip id")
        return
    arg = parts[1].strip()
    if arg.isdigit():
        remove_user(int(arg))
        await message.answer(f"Пользователь {arg} удалён.")
    else:
        await message.answer("Укажи numeric ID.")


async def cmd_block_impl(message: "Message"):
    from modules.users import block_user
    parts = (message.text or "").split(maxsplit=1)
    if len(parts) < 2:
        await message.answer("Использование: /block id")
        return
    arg = parts[1].strip()
    if arg.isdigit():
        block_user(int(arg))
        await message.answer(f"Пользователь {arg} заблокирован.")
    else:
        await message.answer("Укажи numeric ID.")


_start_time = None

def _get_start_time() -> float:
    global _start_time
    if _start_time is None:
        # _START живёт в adapters.telegram (переехал туда при 7D-2).
        # Импорт ленивый: telegram → commands, обратный на уровне модуля дал бы цикл.
        import adapters.telegram as _tg
        _start_time = _tg._START
    return _start_time


async def device_control_impl(message: "Message", *, connected_devices,
                               stream_tts_to_device, get_current_emotion):
    import asyncio, json
    text = (message.text or "").removeprefix("/устройство").strip()
    if not text:
        await message.answer("Что сделать с устройством? (выкл, перезагрузка, спящий режим)")
        return
    from modules.presence_sync import get_active_device
    dev_id = get_active_device() or "laptop"
    ws = connected_devices.get(dev_id)
    if not ws:
        await message.answer("Устройство оффлайн.")
        return
    cmd_map = {
        "выкл": "system.shutdown",
        "выключить": "system.shutdown",
        "перезагрузка": "system.restart",
        "перезагрузить": "system.restart",
        "спящий": "system.sleep",
        "спящий режим": "system.sleep",
        "спать": "system.sleep",
    }
    action = None
    for key, val in cmd_map.items():
        if key in text.lower():
            action = val
            break
    if not action:
        await message.answer("Не поняла команду. Доступно: выкл, перезагрузка, спящий режим.")
        return
    await ws.send(json.dumps({"type": "command", "action": action}))
    await message.answer(f"Команда {action} отправлена на {dev_id}.")
    await asyncio.sleep(0.3)
    if action == "system.shutdown":
        spawn(stream_tts_to_device(
            "Выключаюсь, Мастер. Спокойной ночи.", ws, dev_id,
            literal=True, emotion=get_current_emotion()), name="shutdown-tts")


# ── Защищённый канал: спаривание и устройства (docs/security) ───────

async def cmd_pair_impl(message: "Message"):
    """/pair — одноразовый код спаривания (QR + 8 слов, 10 минут).

    Слова уходят только в это сообщение Мастеру: сервер хранит хеш (PSK),
    в журнал слова не пишутся."""
    import io
    import time
    import config
    from aiogram.types import BufferedInputFile
    from sakura_core import secure_policy
    from securechannel.keys import fingerprint
    from securechannel.pairing import make_qr_uri
    if secure_policy.mode() == "off":
        await message.answer("Защищённый канал выключен (SECURE_CHANNEL=off) — спаривать некуда.")
        return
    ctx = secure_policy.context()
    words, expires = ctx.pairing.create()
    pub = ctx.keys.current[1]
    uri = make_qr_uri(config.SECURE_PUBLIC_URL, pub, words, expires)
    left = int((expires - time.time()) // 60)
    text = (f"Код спаривания (одноразовый, {left} мин, 5 попыток):\n\n"
            f"<code>{words}</code>\n\n"
            f"Отпечаток ключа сервера: <code>{fingerprint(pub)}</code>\n"
            f"Сверьте его в клиенте. Новый /pair отменяет этот код.")
    try:
        import qrcode
        buf = io.BytesIO()
        qrcode.make(uri).save(buf, format="PNG")
        await message.answer_photo(BufferedInputFile(buf.getvalue(), "pair.png"),
                                   caption=text, parse_mode="HTML")
    except Exception:
        await message.answer(text + "\n\n(QR недоступен — введите слова вручную)",
                             parse_mode="HTML")


async def cmd_devices_impl(message: "Message"):
    """/devices — спаренные устройства защищённого канала."""
    import time
    import modules.state as st
    from sakura_core import secure_policy
    devs = secure_policy.context().registry.list()
    if not devs:
        await message.answer("Спаренных устройств нет. /pair — спарить новое.")
        return

    def ago(ts):
        if not ts:
            return "никогда"
        m = int((time.time() - ts) // 60)
        return f"{m} мин назад" if m < 120 else f"{m // 60} ч назад"
    lines = []
    for d in devs:
        state = ("отозвано" if d.get("revoked")
                 else "онлайн" if d["id"] in st.connected_devices else "не в сети")
        lines.append(f"• <b>{d['id']}</b> — {d['name']} ({d['kind']}), {state}\n"
                     f"  отпечаток <code>{d['fp']}</code>, вход: {ago(d.get('last_seen'))}")
    await message.answer("\n".join(lines) + "\n\n/revoke &lt;id&gt; — отозвать.",
                         parse_mode="HTML")


async def cmd_revoke_impl(message: "Message"):
    """/revoke <id> — отозвать ключ устройства и оборвать его соединение."""
    import modules.state as st
    from sakura_core import secure_policy
    parts = (message.text or "").split(maxsplit=1)
    if len(parts) < 2:
        await message.answer("Использование: /revoke <id> (список — /devices)")
        return
    device_id = parts[1].strip()
    if not secure_policy.context().registry.revoke(device_id):
        await message.answer(f"Устройство {device_id!r} не найдено или уже отозвано.")
        return
    ws = st.connected_devices.get(device_id)
    if ws is not None and getattr(ws, "transport", None) == "noise":
        try:
            await ws.close(4408, "revoked")
        except Exception:
            pass
    await message.answer(f"Ключ {device_id} отозван; его соединение закрыто. "
                         f"Для нового ключа — /pair.")

# ── Журнал чата ─────────────────────────────────────────────────

async def cmd_export_chat_impl(message: "Message"):
    """/export_chat — весь журнал чата файлом (Markdown)."""
    import asyncio
    import time
    from aiogram.types import BufferedInputFile
    from modules import chat_log
    try:
        n = await asyncio.to_thread(chat_log.count)
        if not n:
            await message.answer("Журнал чата пуст.")
            return
        text = await asyncio.to_thread(chat_log.export, "md")
    except Exception as e:
        await message.answer(f"Не получилось выгрузить журнал: {type(e).__name__}.")
        return
    name = time.strftime("sakura_chat_%Y%m%d_%H%M.md")
    await message.answer_document(
        BufferedInputFile(text.encode("utf-8"), filename=name),
        caption=f"Журнал чата: {n} сообщ.")


async def cmd_clear_chat_impl(message: "Message"):
    """/clear_chat — стереть журнал чата; без «да» только спрашивает."""
    import asyncio
    from modules import chat_log
    arg = (message.text or "").split(maxsplit=1)[1:]
    try:
        if not arg or arg[0].strip().lower() not in ("да", "yes"):
            n = await asyncio.to_thread(chat_log.count)
            await message.answer(
                f"В журнале {n} сообщ. Стереть всё без возврата — отправь: /clear_chat да")
            return
        n = await asyncio.to_thread(chat_log.clear)
    except Exception as e:
        await message.answer(f"Не получилось: {type(e).__name__}.")
        return
    await message.answer(f"Журнал чата очищен: удалено {n} сообщ.")
