"""One foreground window, one live connection, one confirmed goal per task."""
from __future__ import annotations

import asyncio
import re
import time

from desktop.core import control
from desktop.core import results as R
from desktop.core.control import safety
from desktop.core.control.registry import Ctx
from desktop.core.vision_capture import changed, fingerprint, is_black
from desktop.core.vision_privacy import is_private

MAX_STEPS = 12
MAX_SECONDS = 120
BLOCKED = {"cmd.exe", "powershell.exe", "pwsh.exe", "windowsterminal.exe", "regedit.exe",
           "mmc.exe", "taskmgr.exe", "conhost.exe", "wt.exe", "wezterm-gui.exe"}
SENSITIVE = re.compile(
    r"\b(?:удал|оплат|купить|отправ|подтверд|парол|плат[её]ж|разреш|запуст|установ|"
    r"delete|remove|send|pay|buy|purchase|password|confirm|allow|install|run\b|submit|pin\b)", re.I)


class Stopped(Exception):
    pass


def plan(action):
    if not isinstance(action, dict):
        raise Stopped("неверный ответ планировщика")
    kind, target, text = (action.get(k, "") for k in ("type", "target", "text"))
    if not all(isinstance(v, str) and v.isprintable() for v in (kind, target, text)):
        raise Stopped("некорректные поля шага")
    if len(target) > 200 or "|" in target or len(text) > 500 or SENSITIVE.search(target):
        raise Stopped("недопустимые параметры шага")
    if kind == "scroll" and target in ("up", "down", "left", "right"):
        return "ui.scroll", target
    if kind == "key" and text.lower() == "ctrl+f":
        return "keys.hotkey", "ctrl+f"
    if kind == "click" and target.strip():
        return "ui.click", target
    if kind == "type" and target.strip() and text.strip():
        return "ui.type", target + "|" + text
    raise Stopped("шаг запрещён или требует ручного действия")


def _exact(name):
    from desktop.core.platform import uia

    found = None
    for i, el in enumerate(uia._descendants(), 1):
        if i >= uia._SCAN_LIMIT:
            return None
        if el.CurrentIsOffscreen or (el.CurrentName or "").strip().casefold() != name.strip().casefold():
            continue
        if found is not None or el.CurrentIsPassword or not el.CurrentIsEnabled:
            return None
        found = el
    return found


class WindowTask:
    def __init__(self, agent, peer):
        self.agent, self.peer = agent, peer
        self.link = getattr(agent, "server_link", None)
        self.vision = getattr(agent, "vision", None)
        self.deadline = time.monotonic() + MAX_SECONDS
        self.cancelled = False
        self.window = None
        self.last_frame = None

    def check(self):
        if self.cancelled or safety.PAUSED["on"] or time.monotonic() >= self.deadline:
            raise Stopped("управление остановлено")
        state = getattr(getattr(self.agent, "transport", None), "state", {})
        if (self.peer is None or self.agent._ws is not self.peer or not self.link or not self.link.online
                or self.link.master is not True or state.get("secure") is not True
                or state.get("transport") != "noise"):
            raise Stopped("нужно защищённое подключение владельца")
        if not self.vision or self.vision.settings.get("computer_control_allowed") is not True:
            raise Stopped("управление отключено на ПК")

    def guard(self):
        from desktop.core.platform import uia

        self.check()
        win = self.vision._foreground() or {}
        title, process = win.get("title", ""), win.get("process", "")
        identity = (win.get("hwnd"), process.lower(), title)
        if not identity[0] or not process or (self.window and identity != self.window):
            raise Stopped("изменилось активное окно")
        if (process.lower() in BLOCKED or is_private(title, process, self.vision.private_list())
                or safety.blocked_window(title, process) or uia.focused_is_password()):
            raise Stopped("защищённое окно или поле")
        self.window = identity

    def frame(self):
        from PIL import ImageGrab

        self.guard()
        img = ImageGrab.grab(window=self.window[0]).convert("RGB")
        self.guard()
        mark = fingerprint(img)
        if is_black(mark):
            raise Stopped("окно недоступно")
        return img, mark

    def verify(self):
        if changed(self.last_frame, self.frame()[1]):
            raise Stopped("содержимое окна изменилось во время ожидания")

    def capture(self):
        img, mark = self.frame()
        if not changed(self.last_frame, mark):
            return None
        self.last_frame = mark
        image = self.vision._jpeg(img, 1120, 65, max_b64=546132, note_size=False)
        if not image:
            raise Stopped("не удалось подготовить кадр")
        return image

    def click(self, name):
        from desktop.core.platform import uia

        el = _exact(name)
        if el is None:
            return None
        pattern = uia._pattern(el, uia._INVOKE, uia._gen().IUIAutomationInvokePattern)
        if not pattern:
            return False
        self.guard()
        pattern.Invoke()
        return True

    def type_into(self, name, text):
        from desktop.core.platform import uia

        el = _exact(name)
        if el is None:
            return "not_found"
        value = uia._pattern(el, uia._VALUE, uia._gen().IUIAutomationValuePattern)
        if not value or value.CurrentIsReadOnly:
            return "readonly"
        self.guard()
        value.SetValue(text)
        return "done" if value.CurrentValue == text else "failed"

    def scroll(self, direction, pages):
        from desktop.core.platform import uia

        return uia.scroll(direction, pages, guard=self.guard)

    def execute(self, command, arg):
        self.verify()
        ctx = Ctx.default()
        if command.startswith("ui."):
            ctx.ui = self
        return control.execute(command, arg, ctx=ctx)

    async def approve(self, kind, arg):
        asker = getattr(self.agent, "confirmations", None)
        if not asker or not await asker.ask("computer." + kind, arg):
            raise Stopped("шаг не подтверждён на ПК")
        # A local confirmation dialog can temporarily take focus.
        for _ in range(40):
            self.check()
            win = await asyncio.to_thread(self.vision._foreground)
            if win and win.get("hwnd") == self.window[0]:
                await asyncio.to_thread(self.guard)
                return
            await asyncio.sleep(.2)
        raise Stopped("исходное окно не в фокусе")

    async def run(self, goal):
        await asyncio.to_thread(self.guard)
        await self.approve("start", f"{goal}» в окне «{self.window[2][:100]} ({self.window[1]})")
        history = []
        previous = None
        for _ in range(MAX_STEPS):
            self.check()
            image = await asyncio.to_thread(self.capture)
            if not image:
                await asyncio.sleep(.45)
                image = await asyncio.to_thread(self.capture)
                if not image:
                    raise Stopped("нет видимого изменения после шага")
            self.check()
            reply = await self.link.request({"type": "computer_step", "goal": goal, "history": list(history),
                                             "screenshot": image}, timeout=18)
            self.check()
            if not isinstance(reply, dict):
                raise Stopped("неверный ответ сервера")
            action = reply.get("action")
            if reply.get("type") != "computer_step" or not isinstance(action, dict):
                raise Stopped("неверный ответ сервера")
            await asyncio.to_thread(self.guard)
            if action.get("type") == "done":
                await asyncio.to_thread(self.verify)
                if not history:
                    return R.noop("по кадру цель уже достигнута, действий не было")
                return R.done(f"по последнему кадру цель достигнута, шагов: {len(history)}")
            if action.get("type") == "fail":
                raise Stopped("планировщик не смог продолжить")
            if len(history) == MAX_STEPS - 1:
                raise Stopped("лимит шагов, цель не подтверждена")
            command, arg = plan(action)
            if (command, arg) == previous and command != "ui.scroll":
                raise Stopped("повтор предыдущего действия")
            if command in ("ui.click", "ui.type"):
                await self.approve(action["type"], arg)
            self.check()
            result = await asyncio.to_thread(self.execute, command, arg)
            if result.get("status") != "done":
                raise Stopped("элемент недоступен или действие не выполнено")
            previous = command, arg
            history.append({"type": action["type"], "target": action.get("target", ""), "result": "done"})
            await asyncio.sleep(.3)
        raise Stopped("лимит шагов")


async def run_goal(agent, peer, goal, confirmed):
    if confirmed is not True or not goal.strip() or len(goal) > 300 or not goal.isprintable():
        return R.unsupported("нужны цель и подтверждение владельца")
    if getattr(agent, "_window_task", None):
        return R.failed("уже выполняю задачу на ПК")
    task = agent._window_task = WindowTask(agent, peer)
    try:
        task.check()
        agent.bus.emit("pc_action", active=True)
        runner = asyncio.create_task(task.run(goal.strip()))
        try:
            while not runner.done():
                await asyncio.wait({runner}, timeout=.2)
                task.check()
            return runner.result()
        finally:
            if not runner.done():
                runner.cancel()
            await asyncio.gather(runner, return_exceptions=True)
    except Stopped as exc:
        return R.failed(str(exc))
    except TimeoutError:
        return R.failed("истекло время проверки цели")
    except Exception as exc:
        return R.failed("управление прервано: " + type(exc).__name__)
    finally:
        task.cancelled = True
        agent._window_task = None
        agent.bus.emit("pc_action", active=False)
