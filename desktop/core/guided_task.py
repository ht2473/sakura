"""One live connection, one confirmed goal and individually approved foreground windows."""
from __future__ import annotations

import asyncio
import re
import time

from desktop.core import control
from desktop.core import results as R
from desktop.core.control import safety
from desktop.core.control.registry import Ctx
from desktop.core.platform import guided_fields, guided_find, guided_launch, guided_tabs, guided_uia, guided_windows
from desktop.core.platform.guided_uia import Stopped, Target
from desktop.core.platform.guided_windows import Window
from desktop.core.vision_capture import changed, fingerprint, is_black
from desktop.core.vision_privacy import is_private

MAX_STEPS = 12
MAX_SECONDS = 120
MAX_SWITCHES = 4
BLOCKED = {"cmd.exe", "powershell.exe", "pwsh.exe", "windowsterminal.exe", "regedit.exe",
           "mmc.exe", "taskmgr.exe", "conhost.exe", "wt.exe", "wezterm-gui.exe",
           "powershell_ise.exe", "mintty.exe", "putty.exe", "code.exe", "devenv.exe",
           "searchhost.exe", "startmenuexperiencehost.exe", "shellexperiencehost.exe",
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
    if (len(target) > 200 or ("|" in target and kind != "switch") or len(text) > 500 or SENSITIVE.search(target)
            or PRIVATE.search(target) or PRIVATE.search(text) or CODE.search(text)):
        raise Stopped("недопустимые параметры шага")
    if kind == "scroll" and target in ("up", "down", "left", "right"):
        return "ui.scroll", target
    if kind == "switch" and target.strip() and not text:
        return "window.focus", target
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
        self.pending = []
        self.transitions = set()
        self.launched = {}
        self.local_search = False
        self.tab_choice = None
        self.tab_active = False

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

    def check_privacy(self, title, process):
        if (process.lower() in BLOCKED or PRIVATE.search(title) or SYSTEM_DIALOG.fullmatch(title.strip())
                or not title.isprintable() or not process.isprintable()
                or is_private(title, process, self.vision.private_list()) or safety.blocked_window(title, process)):
            raise Stopped("защищённое окно или поле")

    def check_window(self, window):
        process = window.process
        self.check_privacy(window.title, process)
        if process in self.launched:
            child, path = self.launched[process]
            if window.pid != child.pid:
                raise Stopped("окно принадлежит другому процессу, продолжать не буду")
            guided_launch.check_process(child, path)

    def guard(self):
        from desktop.core.platform import uia

        self.check()
        identity = Window.from_info(self.vision._foreground())
        if self.window and identity != self.window:
            raise Stopped("изменилось активное окно")
        self.check_window(identity)
        try:
            protected = uia.focused_is_password()
        except Exception:  # noqa: BLE001 — без UI Automation приватность проверить нельзя
            raise Stopped("не удалось проверить поле ввода через UI Automation") from None
        if protected:
            raise Stopped("защищённое окно или поле")
        # Пока провайдер UI Automation отвечал, фокус мог перейти в другое окно.
        current = Window.from_info(self.vision._foreground())
        self.check()
        if current != identity:
            raise Stopped("изменилось активное окно")
        self.window = identity

    def destination(self, label):
        self.check()
        if not self.pending or label != self.pending[0].label:
            raise Stopped("этот переход не предусмотрен в поручении владельца")
        candidate = (guided_tabs.bound_window(self.tab_choice) if self.tab_choice
                     else guided_windows.find(self.pending[0].selector))
        self.check_window(candidate)
        if not candidate.title.strip() or len(candidate.title) > 180 or len(candidate.process) > 80:
            raise Stopped("не удалось однозначно показать заголовок окна для подтверждения")
        private = (guided_uia.has_password(candidate.hwnd, include_hidden=True) if guided_windows.minimized(candidate)
                   else guided_uia.has_password(candidate.hwnd))
        if private:
            raise Stopped("в целевом окне есть защищённое поле")
        if self.tab_choice:
            guided_tabs.validate_choice(self.tab_choice)
        self.check()
        return candidate

    def activate(self, label, candidate, restore):
        self.verify()
        if self.destination(label) != candidate or guided_windows.minimized(candidate) != restore:
            raise Stopped("целевое окно изменилось после подтверждения")
        self.guard()
        operation = guided_windows.restore if restore else guided_windows.activate
        operation(self.window, candidate, self.check)

    async def launch(self, step):
        field, exe = step.selector
        if not step.launch or field != "process":
            raise Stopped("нет нужного окна, для запуска явно попроси «открой» и назови программу")
        if exe in self.launched:
            raise Stopped("эту программу уже запускала, проверь её вручную")
        self.check_privacy(step.label, exe)
        path = await asyncio.to_thread(guided_launch.prepare, exe)
        await asyncio.to_thread(self.guard)
        await self.approve("launch", f"«{step.label}» ({path})")

        def verify():
            self.verify()
            self.check_privacy(step.label, exe)
            self.guard()

        child = await asyncio.to_thread(guided_launch.start, exe, path, verify)
        self.launched[exe] = child, path
        previous = None
        for _ in range(50):
            self.check()
            await asyncio.to_thread(guided_launch.check_process, child, path)
            active = Window.from_info(await asyncio.to_thread(self.vision._foreground))
            if active != self.window and (active.pid != child.pid or active.process != exe):
                raise Stopped("при запуске фокус перешёл в другое приложение")
            try:
                candidate = await asyncio.to_thread(self.destination, step.label)
            except guided_windows.MissingWindow:
                candidate = None
            # Не принимать заставку приложения за готовое основное окно.
            if candidate and candidate == previous and active in (self.window, candidate):
                return candidate
            previous = candidate
            await asyncio.sleep(.2)
        raise Stopped("программа запущена, но не нашла стабильное окно, проверь его вручную")

    async def switch(self, label):
        if len(self.transitions) >= MAX_SWITCHES:
            raise Stopped("исчерпан лимит переходов между окнами")
        await asyncio.to_thread(self.verify)
        launched = False
        try:
            candidate = await asyncio.to_thread(self.destination, label)
        except guided_windows.MissingWindow:
            if self.local_search:
                raise Stopped("открой нужную страницу или документ перед локальным поиском") from None
            candidate = await self.launch(self.pending[0])
            launched = True
        if candidate.hwnd == self.window.hwnd:
            raise Stopped("это окно уже активно")
        pair = self.window, candidate
        if pair in self.transitions:
            raise Stopped("повтор перехода между окнами")
        name = f"«{candidate.title}» ({candidate.process})"
        active = Window.from_info(await asyncio.to_thread(self.vision._foreground))
        if launched and active == candidate:
            # Новая программа сама заняла передний план. До отдельного согласия снимков нет.
            self.window = candidate
            await asyncio.to_thread(self.guard)
            await self.approve("opened", name)
        else:
            await asyncio.to_thread(self.guard)
            restore = await asyncio.to_thread(guided_windows.minimized, candidate)
            kind = "restore" if restore else "switch"
            await self.approve("find_" + kind if self.local_search else kind, name)
            await asyncio.to_thread(self.activate, label, candidate, restore)
        # Windows иногда запрещает перевод фокуса. Не эмулируем Alt+Tab и не повторяем команду.
        for _ in range(40):
            self.check()
            active = Window.from_info(await asyncio.to_thread(self.vision._foreground))
            if active == candidate and not await asyncio.to_thread(guided_windows.minimized, candidate):
                if await asyncio.to_thread(self.destination, label) != candidate:
                    raise Stopped("цель изменилась во время перехода")
                self.window = candidate
                await asyncio.to_thread(self.guard)
                self.last_frame = None
                self.target = None
                self.transitions.add(pair)
                return
            if active != self.window:
                raise Stopped("фокус перешёл в другое окно, задача остановлена")
            await asyncio.sleep(.2)
        raise Stopped("Windows не передала фокус выбранному окну")

    def frame(self):
        from PIL import ImageGrab

        if self.local_search:
            raise Stopped("локальный поиск не допускает снимков")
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
        if self.local_search:
            self.guard()
            if guided_uia.has_password(self.window.hwnd, include_hidden=True):
                raise Stopped("в документе есть защищённое поле, поиск остановлен")
            if self.tab_active and not guided_tabs.selected(self.tab_choice, self.window):
                raise Stopped("активная вкладка изменилась, поиск остановлен")
            self.guard()
            return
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
        await self.return_to_source()

    async def return_to_source(self):
        # A local confirmation dialog can temporarily take focus.
        for _ in range(40):
            self.check()
            win = await asyncio.to_thread(self.vision._foreground)
            if win and win.get("hwnd") == self.window[0]:
                await asyncio.to_thread(self.guard)
                return
            await asyncio.sleep(.2)
        raise Stopped("исходное окно не в фокусе")

    def observe_tab(self):
        self.check()
        current = Window.from_info(self.vision._foreground())
        self.check_window(current)
        if guided_tabs.selected(self.tab_choice, current):
            return current
        if current != self.window:
            raise Stopped("переключение привело в другую вкладку")
        return None

    async def find_tab(self, request):
        self.local_search = True
        await asyncio.to_thread(self.verify)
        await self.approve("tabs", request.title)
        tabs = await asyncio.to_thread(guided_tabs.search, request.title, self.verify, self.check_privacy)
        index = await self.agent.confirmations.choose_tab([tab.option() for tab in tabs])
        if type(index) is not int or not 0 <= index < len(tabs):
            raise Stopped("выбор вкладки отменён или устарел")
        await self.return_to_source()
        choice = self.tab_choice = tabs[index]
        self.check_privacy(choice.name, choice.window.process)
        if choice.window != self.window:
            self.pending = [guided_windows.Destination("tab", ("title", choice.window.title))]
            await self.switch("tab")
        await asyncio.to_thread(self.verify)
        await asyncio.to_thread(guided_tabs.select, choice, self.verify)
        # У выбранной вкладки должен стабилизироваться заголовок именно того же окна.
        previous = None
        for _ in range(12):
            current = await asyncio.to_thread(self.observe_tab)
            if current and current == previous:
                self.window = current
                self.tab_active = True
                await asyncio.to_thread(self.verify)
                if request.entry:
                    return await self.fill_field(request.entry)
                if request.search:
                    return await self.find_text(request.search)
                return R.done("Нужная вкладка открыта и проверена на ПК.")
            previous = current
            await asyncio.sleep(.2)
        raise Stopped("не подтвердила выбор вкладки, проверь браузер")

    async def fill_field(self, entry):
        self.local_search = True
        await asyncio.to_thread(self.verify)
        field = await asyncio.to_thread(guided_fields.prepare, self.window, entry, self.verify)
        name = f"«{self.window.title}» ({self.window.process})"
        await self.approve("fill", f"«{field.name}» в окне {name} и ввести «{entry.text}»")
        await asyncio.to_thread(guided_fields.fill, self.window, entry, field, self.verify)
        await asyncio.to_thread(self.verify)
        return R.done("Заполнила пустое поле и сверила текст. Кнопку отправки не нажимала.")

    async def find_text(self, search):
        self.local_search = True
        await asyncio.to_thread(self.verify)
        destination = search.destination
        if destination and not self.window.matches(destination.selector):
            self.pending = [destination]
            await self.switch(destination.label)
        await asyncio.to_thread(self.verify)
        if not self.window.title.strip() or len(self.window.title) > 180:
            raise Stopped("не удалось показать заголовок документа для подтверждения")
        name = f"«{self.window.title}» ({self.window.process})"
        await self.approve("find", f"{search.description} в окне {name}")
        await asyncio.to_thread(self.verify)
        result = await asyncio.to_thread(guided_find.navigate, self.window, search, self.verify)
        await asyncio.to_thread(self.verify)
        return R.done(result)

    async def run(self, goal):
        tabs = guided_tabs.parse(goal)
        entry = None if tabs else guided_fields.parse(goal)
        search = None if tabs or entry else guided_find.parse(goal)
        if tabs or search or entry:
            status = "failed"
            action = "computer.tabs" if tabs else "computer.find"
            if entry or (tabs and tabs.entry):
                action = "computer.fill"
            try:
                if tabs:
                    result = await self.find_tab(tabs)
                elif entry:
                    result = await self.fill_field(entry)
                else:
                    result = await self.find_text(search)
                status = "done"
                return result
            finally:
                safety.journal(action, status)
        self.pending = guided_windows.route(goal)
        first = self.pending[0] if self.pending and guided_windows.starts_with_app(goal) else None
        await asyncio.to_thread(self.guard)
        await self.approve("start", f"{goal}» в окне «{self.window.title[:100]} ({self.window.process})")
        history = []
        performed = set()
        for _ in range(MAX_STEPS):
            self.check()
            image = await asyncio.to_thread(self.capture)
            if not image:
                await asyncio.sleep(.45)
                image = await asyncio.to_thread(self.capture)
                if not image:
                    raise Stopped("нет видимого изменения после шага")
            self.check()
            payload = {"type": "computer_step", "goal": goal, "history": list(history), "screenshot": image}
            while self.pending and self.window.matches(self.pending[0].selector):
                self.pending.pop(0)
            if self.pending:
                # На каждом шаге доступен только следующий переход из цели владельца.
                payload["switch_targets"] = [self.pending[0].label]
            reply = await self.link.request(payload, timeout=18)
            self.check()
            if not isinstance(reply, dict):
                raise Stopped("неверный ответ сервера")
            action = reply.get("action")
            if reply.get("type") != "computer_step" or not isinstance(action, dict):
                raise Stopped("неверный ответ сервера")
            await asyncio.to_thread(self.guard)
            if action.get("type") == "done":
                await asyncio.to_thread(self.verify)
                if self.pending:
                    raise Stopped("ещё не все указанные окна проверены, результат не подтверждён")
                if not history:
                    return R.noop("по кадру цель уже достигнута, действий не было")
                return R.done(f"по последнему кадру цель достигнута, шагов: {len(history)}")
            if action.get("type") == "fail":
                raise Stopped("планировщик не смог продолжить")
            if len(history) == MAX_STEPS - 1:
                raise Stopped("лимит шагов, цель не подтверждена")
            command, arg = plan(action)
            if self.pending and self.pending[0] is first and command != "window.focus":
                raise Stopped("сначала нужно перейти в запрошенное приложение")
            self.verified = None
            if command == "window.focus":
                status = "failed"
                try:
                    await self.switch(arg)
                    status = "done"
                finally:
                    safety.journal("computer.switch", status)
                history.append({"type": "switch", "target": arg, "result": "фокус проверен"})
                continue
            key = command, arg
            if command in ("ui.click", "ui.type"):
                self.target = await asyncio.to_thread(self.prepare, command, arg)
                key = self.target, arg.partition("|")[2]
            if (self.window, key) in performed and command != "ui.scroll":
                raise Stopped("повтор действия в этом окне")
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
            performed.add((self.window, key))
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
