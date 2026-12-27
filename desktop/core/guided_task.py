"""One foreground window, one live connection, one confirmed goal per task."""
from __future__ import annotations

import asyncio
import re
import time

from desktop.core import control
from desktop.core import results as R
from desktop.core.control import safety
from desktop.core.control.registry import Ctx
from desktop.core.platform import guided_uia
from desktop.core.platform.guided_uia import Stopped, Target
from desktop.core.vision_capture import changed, fingerprint, is_black
from desktop.core.vision_privacy import is_private

MAX_STEPS = 12
MAX_SECONDS = 120
BLOCKED = {"cmd.exe", "powershell.exe", "pwsh.exe", "windowsterminal.exe", "regedit.exe",
           "mmc.exe", "taskmgr.exe", "conhost.exe", "wt.exe", "wezterm-gui.exe",
           "powershell_ise.exe", "mintty.exe", "putty.exe", "code.exe", "devenv.exe",
           "pycharm64.exe", "wsl.exe", "bash.exe", "python.exe", "pythonw.exe"}
SENSITIVE = re.compile(
    r"\b(?:удал|оплат|купить|отправ|подтверд|парол|плат[её]ж|разреш|запуст|установ|"
    r"пересла|поделит|опубликов|выполн|загрузить|скачать|войти|соглас|безопасност|доступ|"
    r"консол|терминал|скрипт|макрос|разработчик|адресная строка|закрыть|свернуть|"
    r"delete|remove|send|pay|buy|purchase|password|confirm|allow|install|run\b|submit|pin\b|"
    r"publish|upload|download|share|forward|execute|developer|terminal|console|shell|macro|address bar|"
    r"sign in|log ?in|security|permission|authorize|accept|close|minimize|ok\b|yes\b|ок\b|да\b)", re.I)
PRIVATE = re.compile(
    r"\b(?:парол|секрет|токен|пин[ -]?код|код (?:проверки|из смс)|password|passcode|secret|"
    r"token|pin\b|otp\b|cvv|cvc|api[ _-]?key|private key|sk-|ghp-)|(?:\d[ -]?){12}", re.I)
CODE = re.compile(r"(?:javascript|vbscript|file|data):|(?:^|\s)(?:cmd|powershell|pwsh|bash)(?:\.exe)?\b", re.I)
SYSTEM_DIALOG = re.compile(r"^(?:выполнить|run|windows security|безопасность windows|"
                           r"диспетчер учётных данных|credential manager)$", re.I)


def plan(action):
    if not isinstance(action, dict):
        raise Stopped("неверный ответ планировщика")
    kind, target, text = (action.get(k, "") for k in ("type", "target", "text"))
    if not all(isinstance(v, str) and v.isprintable() for v in (kind, target, text)):
        raise Stopped("некорректные поля шага")
    if (len(target) > 200 or "|" in target or len(text) > 500 or SENSITIVE.search(target)
            or PRIVATE.search(target) or PRIVATE.search(text) or CODE.search(text)):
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


class WindowTask:
    def __init__(self, agent, peer):
        self.agent, self.peer = agent, peer
        self.link = getattr(agent, "server_link", None)
        self.vision = getattr(agent, "vision", None)
        self.deadline = time.monotonic() + MAX_SECONDS
        self.cancelled = False
        self.window = None
        self.last_frame = None
        self.target = None
        self.verified = None
        self.step_error = None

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
        if (process.lower() in BLOCKED or PRIVATE.search(title) or SYSTEM_DIALOG.fullmatch(title.strip())
                or is_private(title, process, self.vision.private_list()) or safety.blocked_window(title, process)):
            raise Stopped("защищённое окно или поле")
        try:
            protected = uia.focused_is_password()
        except Exception:  # noqa: BLE001 — без UI Automation приватность проверить нельзя
            raise Stopped("не удалось проверить поле ввода через UI Automation") from None
        if protected:
            raise Stopped("защищённое окно или поле")
        # Пока провайдер UI Automation отвечал, фокус мог перейти в другое окно.
        current = self.vision._foreground() or {}
        self.check()
        if (current.get("hwnd"), current.get("process", "").lower(), current.get("title", "")) != identity:
            raise Stopped("изменилось активное окно")
        self.window = identity

    def frame(self):
        from PIL import ImageGrab

        self.guard()
        if guided_uia.has_password(self.window[0]):
            raise Stopped("в окне есть защищённое поле")
        self.guard()
        try:
            img = ImageGrab.grab(window=self.window[0]).convert("RGB")
        except Exception:  # noqa: BLE001 — не подменять снимок окна захватом рабочего стола
            raise Stopped("не удалось получить отдельный снимок окна") from None
        self.guard()
        if guided_uia.has_password(self.window[0]):
            raise Stopped("в окне есть защищённое поле")
        mark = fingerprint(img)
        if is_black(mark):
            raise Stopped("окно недоступно")
        return img, mark

    def verify(self):
        if changed(self.last_frame, self.frame()[1]):
            raise Stopped("содержимое окна изменилось во время ожидания")

    def capture(self):
        img, mark = self.frame()
        # Небольшой флажок может не изменить общий отпечаток кадра.
        if not self.verified and not changed(self.last_frame, mark):
            return None
        self.last_frame = mark
        image = self.vision._jpeg(img, 1120, 65, max_b64=546132, note_size=False)
        if not image:
            raise Stopped("не удалось подготовить кадр")
        return image

    def prepare(self, command, arg):
        self.verify()
        target = Target.parse(arg.partition("|")[0], typing=command == "ui.type")
        return guided_uia.prepare(self.window[0], target, self.guard)

    def _perform(self, text=None):
        try:
            self.verified = guided_uia.perform(self.window[0], self.target, self.guard, text)
        except Stopped as exc:
            # Реестр сводит внешние исключения к коду ошибки. Сохраняем только безопасное пояснение.
            self.step_error = str(exc)
            raise

    def click(self, name):
        self._perform()
        return True

    def type_into(self, name, text):
        self._perform(text)
        return "done"

    def scroll(self, direction, pages):
        from desktop.core.platform import uia

        return uia.scroll(direction, pages, guard=self.guard, hwnd=self.window[0])

    def hotkey(self, *keys):
        if keys != ("ctrl", "f"):
            raise Stopped("недопустимое сочетание клавиш")
        # Импорт клавиатурного модуля может занять время. Сначала получаем обработчик.
        hotkey = self.keyboard.hotkey
        self.guard()
        hotkey(*keys)

    def execute(self, command, arg):
        self.verify()
        ctx = Ctx.default()
        self.keyboard = ctx.keyboard
        ctx.ui = ctx.keyboard = self
        result = control.execute(command, arg, ctx=ctx)
        if self.step_error:
            raise Stopped(self.step_error)
        return result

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
            self.verified = None
            key = command, arg
            if command in ("ui.click", "ui.type"):
                self.target = await asyncio.to_thread(self.prepare, command, arg)
                key = self.target, arg.partition("|")[2]
            if key == previous and command != "ui.scroll":
                raise Stopped("повтор предыдущего действия")
            if command == "ui.click":
                await self.approve("element", self.target.label)
            elif command == "ui.type":
                await self.approve("type", self.target.name + "|" + action["text"])
            self.check()
            result = await asyncio.to_thread(self.execute, command, arg)
            if result.get("status") != "done":
                if command == "ui.scroll":
                    raise Stopped("нет однозначной доступной области для прокрутки")
                raise Stopped("элемент недоступен или действие не выполнено")
            previous = key
            history.append({"type": action["type"], "target": action.get("target", ""),
                            "result": self.verified or "done"})
            await asyncio.sleep(.3)
        raise Stopped("лимит шагов")


async def run_goal(agent, peer, goal, confirmed):
    if (confirmed is not True or not isinstance(goal, str) or not goal.strip()
            or len(goal) > 300 or not goal.isprintable()):
        return R.unsupported("нужны цель и подтверждение владельца")
    if PRIVATE.search(goal) or CODE.search(goal):
        return R.unsupported("не могу взять задачу с конфиденциальными данными или командой запуска")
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
