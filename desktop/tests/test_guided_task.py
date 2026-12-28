"""Exercise the actual command and request/response paths without touching a desktop."""
import asyncio
import base64
import json
from types import SimpleNamespace as NS
from unittest.mock import AsyncMock, Mock

import pytest
from PIL import Image, ImageGrab

from desktop.core import guided_task as gt
from desktop.core.agent import Agent
from desktop.core.control import registry
from desktop.core.platform import guided_fields as fields
from desktop.core.platform import guided_find as page
from desktop.core.platform import guided_tabs as tabs
from desktop.core.platform import guided_uia as gui
from desktop.core.platform import guided_windows as windows
from desktop.core.platform import uia
from desktop.core.server_link import ServerLink
from desktop.core.vision_capture import VisionCapture


def element(role, name, **updates):
    attrs = dict(CurrentName=name, CurrentControlType=role, CurrentIsOffscreen=False, CurrentIsEnabled=True,
                 CurrentIsPassword=False, CurrentBoundingRectangle=NS(left=1, top=1, right=80, bottom=22),
                 pattern=Mock(CurrentIsReadOnly=False, CurrentIsSelected=False, CurrentToggleState=0))
    attrs.update(updates)
    return NS(**attrs)


@pytest.fixture
def pc(monkeypatch):
    agent = Agent.__new__(Agent)
    agent.bus = NS(emit=Mock())
    agent.transport = NS(state={"secure": True, "transport": "noise"})
    agent.confirmations = NS(ask=AsyncMock(return_value=True))
    agent._ws = NS(send=AsyncMock())
    link = agent.server_link = ServerLink(auth=lambda: {"device_id": "test"})
    scene = NS(agent=agent, link=link, win=dict(hwnd=5, title="Example", process="reader.exe", pid=61),
               color="white", actions=[], sent=[], allowed=True, password=False)
    agent.vision = VisionCapture(NS(get=lambda k: scene.allowed, get_list=lambda k, d: d), foreground=lambda: scene.win)
    scene.grab = Mock(side_effect=lambda *, window: Image.new("RGB", (450, 320), scene.color))
    monkeypatch.setattr(ImageGrab, "grab", scene.grab)
    monkeypatch.setattr(uia, "focused_is_password", lambda: scene.password)
    monkeypatch.setattr(gui, "has_password", lambda hwnd, **kw: False)
    scene.elements = [element(50004, "Поиск"), element(50000, "Справка")]
    monkeypatch.setattr(gui, "_elements", lambda hwnd: iter(scene.elements))
    monkeypatch.setattr(uia, "_gen", Mock())
    monkeypatch.setattr(uia, "_pattern", lambda el, pid, iface: el.pattern)
    monkeypatch.setattr(uia, "client", Mock(side_effect=AssertionError("real desktop")))
    monkeypatch.setattr(gt.Ctx, "default", lambda: gt.Ctx(platform=NS(foreground_window=lambda: scene.win)))
    monkeypatch.setattr(registry, "_limiter", gt.safety.RateLimiter())
    monkeypatch.setitem(gt.safety.PAUSED, "on", False)
    monkeypatch.setattr(gt.control, "execute", Mock(side_effect=AssertionError("unexpected OS command")))

    async def send(msg):
        scene.sent.append(msg)
        action = scene.actions.pop(0)
        if callable(action):
            action = action()
        link.handle(dict(type="computer_step", action=action, request_id=msg["request_id"]))

    link.on_connected(send)
    link.handle(dict(type="registered", proto=2, master=True))
    return scene


def run(pc, confirmed=True, goal="Поиск"):
    agent = pc.agent
    asyncio.run(agent._receive_command(agent._ws, "computer.do", "t", goal, confirmed))
    assert getattr(agent, "_window_task", None) is None
    return json.loads(agent._ws.send.await_args.args[0])


def test_session_and_feedback(pc, monkeypatch):
    pc.actions = [dict(type="type", target="Поиск", text="тест"), dict(type="done")]

    def execute(command, arg, ctx):
        assert (command, arg) == ("ui.type", "Поиск|тест")
        pc.color = "orange"
        return {"status": "done"}

    monkeypatch.setattr(gt.control, "execute", execute)
    assert run(pc)["status"] == "done"
    assert len(pc.sent) == 2
    assert pc.sent[0]["history"] == []
    assert pc.sent[1]["history"] == [dict(type="type", target="Поиск", result="done")]
    assert pc.agent.confirmations.ask.await_count == 2
    assert all(call.kwargs == {"window": 5} for call in pc.grab.call_args_list)
    frame = base64.b64decode(pc.sent[0]["screenshot"], validate=True)
    assert frame.startswith(b"\xff\xd8\xff") and len(frame) <= 400 * 1024


def test_local_find_keeps_page_and_match_off_wire(pc, monkeypatch):
    phrase = "Летние каникулы"

    def navigate(window, search, guard):
        guard()
        assert window.hwnd == 5
        assert search == page.Search(phrase, 2, True)
        return "Выделение проверено"

    monkeypatch.setattr(page, "navigate", navigate)
    result = run(pc, goal=f"Найди и выдели на странице «{phrase}», второе совпадение")
    assert result["status"] == "done"
    assert phrase not in str(result) + str(gt.safety.recent())
    assert pc.agent.confirmations.ask.await_args.args[0] == "computer.find"
    assert phrase in pc.agent.confirmations.ask.await_args.args[1]
    pc.grab.assert_not_called()
    gt.control.execute.assert_not_called()
    assert not pc.sent


@pytest.mark.parametrize("event", ["deny", "password", "private", "missing", "insecure", "changed", "cancel"])
def test_no_local_find_fallback_to_model(pc, monkeypatch, event):
    def approve(kind, arg):
        if event == "changed":
            pc.win["title"] = "Другой документ"
        if event == "cancel":
            pc.agent._window_task.cancelled = True
        return event != "deny"

    pc.agent.confirmations.ask.side_effect = approve
    if event == "password":
        monkeypatch.setattr(gui, "has_password", lambda hwnd, **kw: kw["include_hidden"])
    if event == "private":
        pc.win["title"] = "Окно инкогнито"
    if event == "insecure":
        pc.agent.transport.state["secure"] = False
    monkeypatch.setattr(page, "navigate", Mock(side_effect=gt.Stopped("нет страницы")))
    result = run(pc, goal="Найди в документе дату")
    assert result["status"] == "failed"
    assert page.navigate.call_count == int(event == "missing")
    pc.grab.assert_not_called()
    assert not pc.sent


@pytest.mark.parametrize("goal", [
    "Найди на странице", "Найди на странице «договор», совпадение 21",
    "Перейди в Word и в Блокнот и найди в документе фразу тест",
    "Открой Блокнот и найди в документе «лето»",
    "Найди на странице «лето» и отправь мне", "Покажи в документе «»",
])
def test_invalid_find_is_not_rewritten_as_screenshot_task(pc, goal):
    assert run(pc, goal=goal)["status"] == "failed"
    pc.agent.confirmations.ask.assert_not_called()
    pc.grab.assert_not_called()
    assert not pc.sent


@pytest.mark.parametrize("minimized", [False, True])
def test_local_find_after_window_transition_has_no_screenshots(apps, monkeypatch, minimized):
    apps.iconic = minimized
    monkeypatch.setattr(windows, "minimized", lambda window: apps.iconic)

    def restore(source, dest, check):
        check()
        apps.iconic = False
        apps.win = dest._asdict()

    monkeypatch.setattr(windows, "restore", restore)
    monkeypatch.setattr(page, "navigate", Mock(return_value="Нужное совпадение видно"))
    assert run(apps, goal="Перейди в Блокнот и найди в документе «май»")["status"] == "done"
    assert page.navigate.call_args.args[0] == apps.destination
    assert [a.args[0] for a in apps.agent.confirmations.ask.await_args_list] == [
        "computer.find_restore" if minimized else "computer.find_switch", "computer.find"]
    apps.grab.assert_not_called()
    assert not apps.sent


def test_local_find_never_launches_missing_app(missing):
    assert run(missing, goal="Перейди в Блокнот и найди в документе «отчёт»")["status"] == "failed"
    gt.guided_launch.start.assert_not_called()
    missing.grab.assert_not_called()
    assert not missing.sent


TAB_GOAL = "Найди вкладку «Расписание» и найди и выдели на ней второе совпадение «экономика»"


@pytest.fixture
def browser(apps, monkeypatch):
    apps.destination = windows.Window(6, "chrome.exe", "Главная — Chrome", 79)
    other = windows.Window(8, "firefox.exe", "Справка — Firefox", 92)
    apps.match = tabs.Tab(apps.destination, "Расписание — Курс", (6, 12), 2)
    apps.tab = element(50019, apps.match.name)
    apps.agent.confirmations.choose_tab = AsyncMock(return_value=1)
    monkeypatch.setattr(tabs, "_windows", lambda: [other, apps.destination])
    monkeypatch.setattr(tabs, "_browser", lambda hwnd: apps.destination)

    def entries(window):
        if window == other:
            return [(tabs.Tab(other, "Расписание — Библиотека", (8, 11), 3), element(50019, "Библиотека"))]
        return [(apps.match, apps.tab)]

    def select():
        apps.tab.pattern.CurrentIsSelected = True
        apps.win["title"] = apps.match.name + " — Chrome"

    apps.tab.pattern.Select.side_effect = select
    monkeypatch.setattr(tabs, "_tabs", entries)
    monkeypatch.setattr(page, "navigate", Mock(return_value="Выделение проверено"))
    return apps


def test_choose_one_of_two_windows_then_search_without_screenshots(browser):
    result = run(browser, goal=TAB_GOAL)
    assert result["status"] == "done"
    assert browser.win["hwnd"] == 6
    choices = browser.agent.confirmations.choose_tab.await_args.args[0]
    assert len(choices) == 2 and "Chrome" in choices[1]["context"]
    assert [a.args[0] for a in browser.agent.confirmations.ask.await_args_list] == [
        "computer.tabs", "computer.find_switch", "computer.find"]
    browser.tab.pattern.Select.assert_called_once()
    assert page.navigate.call_args.args[1] == page.Search("экономика", 2, True)
    assert "Расписание" not in str(result) + str(gt.safety.recent())
    browser.grab.assert_not_called()
    gt.control.execute.assert_not_called()
    assert not browser.sent


@pytest.mark.parametrize("event", ["ok", "current", "deny", "switched", "pause", "disconnect", "password"])
def test_local_fill_after_tab_choice_never_exposes_values(browser, monkeypatch, event):
    edit = element(50004, "Поиск", CurrentHasKeyboardFocus=True)
    edit.pattern.CurrentValue = ""
    edit.pattern.SetValue.side_effect = lambda text: setattr(edit.pattern, "CurrentValue", text)
    field = fields.Field((1,), (2,), "Поиск", "query", "textbox")
    monkeypatch.setattr(fields, "_locate", lambda *_: (field, edit))
    goal = "Найди вкладку «Расписание» и введи в поле «Поиск» текст «Зелёный чай»"
    if event == "current":
        browser.win = browser.destination._asdict()
        goal = "На этой странице введи в поле «Поиск» текст «Зелёный чай»"

    def approve(kind, arg):
        if kind != "computer.fill":
            return True
        assert "Поиск" in arg and "Зелёный чай" in arg and "Chrome" in arg
        if event == "switched":
            browser.tab.pattern.CurrentIsSelected = False
        if event == "pause":
            monkeypatch.setitem(gt.safety.PAUSED, "on", True)
        if event == "disconnect":
            browser.link.on_disconnected()
        if event == "password":
            monkeypatch.setattr(gui, "has_password", lambda *_a, **_kw: True)
        return event != "deny"

    browser.agent.confirmations.ask.side_effect = approve
    result = run(browser, goal=goal)
    assert browser.agent.confirmations.ask.await_args.args[0] == "computer.fill"
    if event in ("ok", "current"):
        assert result["status"] == "done"
        edit.pattern.SetValue.assert_called_once_with("Зелёный чай")
    else:
        assert result["status"] == "failed"
        edit.pattern.SetValue.assert_not_called()
    assert "Зелёный чай" not in str(result) + str(gt.safety.recent())
    browser.grab.assert_not_called()
    page.navigate.assert_not_called()
    gt.control.execute.assert_not_called()
    assert not browser.sent


@pytest.mark.parametrize("goal", [
    "На странице введи в поле «Логин» текст «Олег»",
    "На этой странице в поле «Поиск» введи «стол» и нажми Enter",
    "Найди вкладку «Планы» и введи в поле «Тема» «https://example.org»",
])
def test_invalid_local_form_never_falls_back_to_planner(pc, goal):
    assert run(pc, goal=goal)["status"] == "failed"
    pc.agent.confirmations.ask.assert_not_called()
    pc.grab.assert_not_called()
    assert not pc.sent


@pytest.mark.parametrize("event", ["deny_scan", "denied", "invalid", "stale", "private", "window_changed", "closed",
                                   "wrong_title", "unselected", "different_tab", "pause", "disconnect"])
def test_no_tab_or_page_action_after_stale_choice(browser, monkeypatch, event):
    def choose(_):
        if event == "denied":
            return None
        if event == "invalid":
            return True
        if event == "stale":
            browser.match = tabs.Tab(browser.destination, "Расписание — Другое", (6, 38), 2)
        if event == "private":
            monkeypatch.setattr(browser.agent.vision, "private_list", lambda: ["Курс"])
        if event == "window_changed":
            browser.destination = browser.destination._replace(pid=81)
        if event == "closed":
            monkeypatch.setattr(tabs, "_tabs", lambda window: [])
        if event == "pause":
            monkeypatch.setitem(gt.safety.PAUSED, "on", True)
        if event == "disconnect":
            browser.link.on_disconnected()
        return 1

    def approve(kind, arg):
        if kind == "computer.find" and event == "different_tab":
            browser.tab.pattern.CurrentIsSelected = False
        return event != "deny_scan"

    if event == "wrong_title":
        browser.tab.pattern.Select.side_effect = lambda: browser.win.update(title="Другой раздел")
    if event == "unselected":
        browser.tab.pattern.Select.side_effect = lambda: browser.win.update(title=browser.match.name)
    browser.agent.confirmations.ask.side_effect = approve
    browser.agent.confirmations.choose_tab.side_effect = choose
    result = run(browser, goal=TAB_GOAL)
    assert result["status"] == "failed"
    if event not in ("wrong_title", "unselected", "different_tab"):
        browser.tab.pattern.Select.assert_not_called()
    if event == "deny_scan":
        browser.agent.confirmations.choose_tab.assert_not_called()
    page.navigate.assert_not_called()
    browser.grab.assert_not_called()
    assert not browser.sent


def test_selected_tab_no_repeat(browser):
    browser.tab.pattern.CurrentIsSelected = True
    browser.destination = browser.destination._replace(title=browser.match.name + " — Chrome")
    browser.match = tabs.Tab(browser.destination, browser.match.name, browser.match.runtime_id, 2)
    browser.win = browser.destination._asdict()
    assert run(browser, goal="Покажи вкладку Расписание")["status"] == "done"
    browser.tab.pattern.Select.assert_not_called()
    windows.activate.assert_not_called()
    page.navigate.assert_not_called()
    assert not browser.sent


@pytest.mark.parametrize("reason", ["disabled", "insecure", "private", "password", "terminal", "guest",
                                    "pause", "denied", "unconfirmed", "offline"])
def test_no_capture_without_permission(pc, reason, monkeypatch):
    if reason == "disabled":
        pc.allowed = False
    if reason == "insecure":
        pc.agent.transport.state["secure"] = False
    if reason == "private":
        pc.win["title"] = "Окно инкогнито"
    if reason == "password":
        pc.password = True
    if reason == "terminal":
        pc.win["process"] = "cmd.exe"
    if reason == "guest":
        pc.link.master = False
    if reason == "pause":
        monkeypatch.setitem(gt.safety.PAUSED, "on", True)
    if reason == "denied":
        pc.agent.confirmations.ask.return_value = False
    if reason == "offline":
        pc.link.on_disconnected()
    assert not run(pc, reason != "unconfirmed")["ok"]
    pc.grab.assert_not_called()
    assert not pc.sent


@pytest.mark.parametrize("action", [None, {"type": "key", "text": "enter"}, {"type": "click", "target": "Оплатить"},
                                    {"type": "type", "text": "x"}, {"type": "type", "target": "a|b", "text": "x"},
                                    {"type": "scroll", "target": "down:100"}, {"type": "shell"}])
def test_bad_proposal(pc, action):
    pc.actions = [action]
    assert run(pc)["status"] == "failed"
    gt.control.execute.assert_not_called()


@pytest.mark.parametrize("change", ["focus", "frame", "stop", "permission", "deny_step", "timeout"])
def test_stale_step(pc, change):
    def event():
        if change == "focus":
            pc.win["hwnd"] += 1
        if change == "frame":
            pc.color = "green"
        if change == "stop":
            pc.agent._window_task.cancelled = True
        if change == "permission":
            pc.allowed = False
        if change == "deny_step":
            pc.agent.confirmations.ask.return_value = False
        if change == "timeout":
            raise TimeoutError
        return dict(type="click", target="Справка")

    pc.actions = [event]
    assert run(pc)["status"] == "failed"
    gt.control.execute.assert_not_called()


def test_no_change_stops_without_another_request(pc, monkeypatch):
    pc.actions = [dict(type="scroll", target="down")]
    monkeypatch.setattr(gt.control, "execute", Mock(return_value={"status": "done"}))
    assert "нет видимого" in run(pc)["detail"]
    assert len(pc.sent) == 1


def test_already_done_is_not_an_action(pc):
    pc.actions = [{"type": "done"}]
    assert run(pc)["status"] == "noop"
    gt.control.execute.assert_not_called()


def test_exact_visible_enabled_unique(pc):
    button = element(50000, "More")
    pc.elements = [button]
    assert gui._unique(5, gui.Target("", "mo")) is None
    assert gui._unique(5, gui.Target("", "more")) == (gui.Target("button", "More"), button)
    pc.elements.append(button)
    with pytest.raises(gt.Stopped, match="несколько"):
        gui._unique(5, gui.Target("", "more"))
    pc.elements.pop()
    button.CurrentIsPassword = True
    assert gui._unique(5, gui.Target("", "more")) is None


@pytest.mark.parametrize("direction,amounts", [("down", (2, 3)), ("right", (3, 2)), ("up", (2, 0)), ("left", (0, 2))])
def test_scroll_uses_windows_amounts_and_guard(monkeypatch, direction, amounts):
    guard = Mock()
    pattern = Mock()
    el = NS(CurrentIsOffscreen=False, CurrentIsEnabled=True)
    monkeypatch.setattr(uia, "_gen", Mock())
    monkeypatch.setattr(uia, "_pattern", Mock(return_value=pattern))
    monkeypatch.setattr(uia, "_descendants", lambda: [el])
    assert uia.scroll(direction, guard=guard)
    pattern.Scroll.assert_called_once_with(*amounts)
    guard.assert_called_once()
    el.CurrentIsOffscreen = True
    assert not uia.scroll(direction, guard=guard)
    pattern.Scroll.assert_called_once()


@pytest.mark.parametrize("role,code", [("tab", 50019), ("item", 50007), ("tree", 50024), ("radio", 50013)])
def test_select_unique_role_after_rebuild(pc, monkeypatch, role, code):
    monkeypatch.setattr(gt.control, "execute", registry.execute)
    original = element(code, "Вид")
    current = element(code, "Вид")
    selected = element(code, "Вид")
    selected.pattern.CurrentIsSelected = True
    other = element(50000, "Вид")
    pc.elements = [original, other]
    pc.actions = [dict(type="click", target=f"[{role}] Вид"), dict(type="done")]

    def approve(kind, arg):
        if kind == "computer.element":
            assert "Вид" in arg
            pc.elements = [current, other]
        return True

    def replace():
        # После Select дерево на один запрос пусто. Повторять можно лишь чтение.
        monkeypatch.setattr(gui, "_elements", Mock(side_effect=[[], [other, selected]]))

    pc.agent.confirmations.ask.side_effect = approve
    current.pattern.Select.side_effect = replace
    assert run(pc)["status"] == "done"
    original.pattern.Select.assert_not_called()
    current.pattern.Select.assert_called_once()
    other.pattern.Invoke.assert_not_called()
    assert pc.sent[1]["history"][0]["result"] == "выбор проверен"
    assert pc.agent.confirmations.ask.await_count == 2


@pytest.mark.parametrize("role,code", [("button", 50000), ("menu", 50011), ("link", 50005)])
def test_invoke_needs_frame_change(pc, monkeypatch, role, code):
    monkeypatch.setattr(gt.control, "execute", registry.execute)
    control = element(code, "Справка")
    control.pattern.Invoke.side_effect = lambda: setattr(pc, "color", "blue")
    pc.elements = [control]
    pc.actions = [dict(type="click", target=f"[{role}] Справка"), dict(type="done")]
    assert run(pc)["status"] == "done"
    control.pattern.Invoke.assert_called_once()
    assert pc.sent[1]["history"][0]["result"] == "done"


@pytest.mark.parametrize("desired,initial", [("check", 0), ("uncheck", 1)])
def test_check_state_even_with_unchanged_thumbnail(pc, monkeypatch, desired, initial):
    monkeypatch.setattr(gt.control, "execute", registry.execute)
    box = element(50002, "Перенос строк")
    box.pattern.CurrentToggleState = initial
    box.pattern.Toggle.side_effect = lambda: setattr(box.pattern, "CurrentToggleState", 1 - initial)
    pc.elements = [box]
    pc.actions = [dict(type="click", target=f"[{desired}] Перенос строк"), dict(type="done")]
    assert run(pc)["status"] == "done"
    box.pattern.Toggle.assert_called_once()
    assert pc.sent[0]["screenshot"] == pc.sent[1]["screenshot"]
    assert pc.sent[1]["history"][0]["result"] == ("флажок снят" if initial else "флажок включён")
    label = pc.agent.confirmations.ask.await_args.args[1]
    assert ("Снять" if initial else "Включить") in label


@pytest.mark.parametrize("change", ["disabled", "password", "hidden", "duplicate", "changed", "focus", "pause"])
def test_never_use_stale_control_after_approval(pc, monkeypatch, change):
    monkeypatch.setattr(gt.control, "execute", registry.execute)
    box = element(50002, "Перенос строк")
    pc.elements = [box]
    pc.actions = [dict(type="click", target="[check] Перенос строк")]

    def approve(kind, arg):
        if kind == "computer.element":
            if change == "disabled":
                box.CurrentIsEnabled = False
            elif change == "password":
                box.CurrentIsPassword = True
            elif change == "hidden":
                box.CurrentIsOffscreen = True
            elif change == "duplicate":
                pc.elements.append(box)
            elif change == "changed":
                box.CurrentName = "Отправить"
            elif change == "focus":
                pc.win["hwnd"] += 1
            elif change == "pause":
                monkeypatch.setitem(gt.safety.PAUSED, "on", True)
        return True

    pc.agent.confirmations.ask.side_effect = approve
    assert run(pc)["status"] == "failed"
    assert pc.agent.confirmations.ask.await_count == 2
    box.pattern.Toggle.assert_not_called()


@pytest.mark.parametrize("state", [1, 2])
def test_no_blind_toggle(pc, monkeypatch, state):
    monkeypatch.setattr(gt.control, "execute", registry.execute)
    box = element(50002, "Нумерация")
    box.pattern.CurrentToggleState = state
    pc.elements = [box]
    pc.actions = [dict(type="click", target="[check] Нумерация")]
    assert "флаж" in run(pc)["detail"]
    box.pattern.Toggle.assert_not_called()


@pytest.mark.parametrize("target", ["Нумерация", "[item] Нумерация", "[check] Нум", "[wrong] Нумерация",
                                    "[edit] Нумерация", "[button] Отправить", "[button] Опубликовать",
                                    "[button] Run", "[link] Войти", "[button] ОК"])
def test_no_blind_action(pc, target):
    pc.elements = [element(50002, "Нумерация")]
    pc.actions = [dict(type="click", target=target)]
    assert run(pc)["status"] == "failed"
    assert pc.agent.confirmations.ask.await_count == 1
    gt.control.execute.assert_not_called()


@pytest.mark.parametrize("value", ["ghp-abcd", "1234 5678 9012 3456", "javascript:alert(1)", "cmd.exe"])
def test_do_not_type_credentials_or_commands(pc, value):
    pc.actions = [dict(type="type", target="[edit] Поиск", text=value)]
    assert run(pc)["status"] == "failed"
    gt.control.execute.assert_not_called()
    assert value not in str(pc.agent.confirmations.ask.await_args_list)


@pytest.mark.parametrize("failure", [False, "write", "verify"])
def test_verify_input_without_recording_or_replaying_text(pc, monkeypatch, failure):
    monkeypatch.setattr(gt.control, "execute", registry.execute)
    field = element(50004, "", CurrentLabeledBy=element(50020, "Поиск"))
    pc.elements = [field]
    value = "летний маршрут"
    pc.actions = [dict(type="type", target="[edit] Поиск", text=value), dict(type="done")]
    if failure == "write":
        field.pattern.SetValue.side_effect = OSError(value)
    elif not failure:
        field.pattern.SetValue.side_effect = lambda text: setattr(field.pattern, "CurrentValue", text)
    result = run(pc)
    assert result["status"] == ("failed" if failure else "done")
    field.pattern.SetValue.assert_called_once_with(value)
    assert value not in str(result) + str(pc.sent) + str(gt.safety.recent())
    assert value in pc.agent.confirmations.ask.await_args.args[1]
    if failure:
        assert len(pc.sent) == 1


def test_no_frame_with_unfocused_password(pc, monkeypatch):
    monkeypatch.setattr(gui, "has_password", lambda hwnd: True)
    assert "защищённое поле" in run(pc)["detail"]
    pc.grab.assert_not_called()
    assert not pc.sent


def test_stale_tree_once_before_approval(pc, monkeypatch):
    monkeypatch.setattr(gui, "_elements", Mock(side_effect=[OSError("stale"), pc.elements]))
    assert gui.prepare(5, gui.Target("", "Справка"), Mock()) == gui.Target("button", "Справка")
    assert gui._elements.call_count == 2
    pc.elements[1].pattern.Invoke.assert_not_called()


def test_no_partial_or_ambiguous_choice(pc):
    pc.elements = [element(50000, "Вид"), element(50019, "Вид")]
    pc.actions = [dict(type="click", target="Вид")]
    assert "несколько" in run(pc)["detail"]
    gt.control.execute.assert_not_called()


def test_guided_scroll_does_not_guess_region(pc, monkeypatch):
    monkeypatch.setattr(gt.control, "execute", registry.execute)
    regions = [element(50033, "Страница"), element(50033, "Каталог")]
    descendants = Mock(return_value=regions)
    monkeypatch.setattr(uia, "_descendants", descendants)
    pc.actions = [dict(type="scroll", target="down")]
    assert "области для прокрутки" in run(pc)["detail"]
    descendants.assert_called_once_with(pc.win["hwnd"])
    for region in regions:
        region.pattern.Scroll.assert_not_called()


def test_ctrl_f_rechecks_foreground_after_loading_keyboard(pc, monkeypatch):
    monkeypatch.setattr(gt.control, "execute", registry.execute)
    keys = Mock()

    class Keyboard:
        @property
        def hotkey(self):
            pc.win["hwnd"] += 1
            return keys

    monkeypatch.setattr(gt.Ctx, "default",
                        lambda: gt.Ctx(platform=NS(foreground_window=lambda: pc.win), keyboard=Keyboard()))
    pc.actions = [dict(type="key", text="ctrl+f")]
    assert run(pc)["status"] == "failed"
    keys.assert_not_called()


def test_no_replay_with_different_spelling(pc, monkeypatch):
    monkeypatch.setattr(gt.control, "execute", registry.execute)
    button = pc.elements[1]
    button.pattern.Invoke.side_effect = lambda: setattr(pc, "color", "blue")
    pc.actions = [dict(type="click", target="Справка"), dict(type="click", target="[button] справка")]
    assert "повтор" in run(pc)["detail"]
    button.pattern.Invoke.assert_called_once()


def test_limit_must_not_hide_duplicate(monkeypatch):
    client = Mock()
    root = client.ElementFromHandle.return_value
    root.FindAll.return_value.Length = uia._SCAN_LIMIT + 1
    monkeypatch.setattr(uia, "client", lambda: client)
    with pytest.raises(gt.Stopped, match="слишком много"):
        list(gui._elements(55))
    client.ElementFromHandle.assert_called_once_with(55)
    root.FindAll.return_value.GetElement.assert_not_called()


@pytest.mark.parametrize("event", ["focus", "pause"])
def test_guard_rechecks_after_slow_com_call(pc, monkeypatch, event):
    def change():
        if event == "focus":
            pc.win["hwnd"] += 1
        else:
            monkeypatch.setitem(gt.safety.PAUSED, "on", True)
        return False

    monkeypatch.setattr(uia, "focused_is_password", change)
    assert run(pc)["status"] == "failed"
    pc.agent.confirmations.ask.assert_not_called()
    pc.grab.assert_not_called()


GOAL = "Перейди в Блокнот и найди лето, затем вернись в окно «Example»"
SWITCH = {"type": "switch", "target": "Блокнот"}
RETURN = {"type": "switch", "target": "окно «Example»"}


@pytest.fixture
def apps(pc, monkeypatch):
    pc.source = windows.Window.from_info(pc.win)
    pc.destination = windows.Window(6, "notepad.exe", "Личные заметки — Блокнот", 79)

    def find(selector):
        if selector == ("title", "Example"):
            return pc.source
        assert selector == ("process", "notepad.exe")
        return pc.destination

    def activate(source, target, check):
        assert windows.Window.from_info(pc.win) == source
        check()
        pc.win = target._asdict()

    monkeypatch.setattr(windows, "find", Mock(side_effect=find))
    monkeypatch.setattr(windows, "activate", Mock(side_effect=activate))
    monkeypatch.setattr(windows, "minimized", lambda window: False)
    return pc


def test_switch_check_and_return_without_disclosing_window_list(apps, monkeypatch):
    monkeypatch.setattr(gt.control, "execute", registry.execute)
    field = apps.elements[0]
    writes = []

    def write(text):
        writes.append((apps.win["hwnd"], text))
        field.pattern.CurrentValue = text

    field.pattern.SetValue.side_effect = write
    apps.actions = [SWITCH, dict(type="type", target="[edit] Поиск", text="лето"), RETURN, {"type": "done"}]
    assert run(apps, goal=GOAL)["status"] == "done"
    assert writes == [(6, "лето")]
    assert windows.activate.call_count == 2
    assert apps.win == apps.source._asdict()
    assert {call.kwargs["window"] for call in apps.grab.call_args_list} == {5, 6}
    assert [a.args[0] for a in apps.agent.confirmations.ask.await_args_list] == [
        "computer.start", "computer.switch", "computer.type", "computer.switch"]
    assert apps.destination.title in apps.agent.confirmations.ask.await_args_list[1].args[1]
    assert apps.destination.title not in str(apps.sent) + str(gt.safety.recent())
    assert apps.destination.process not in str(apps.sent)
    assert apps.sent[0]["switch_targets"] == ["Блокнот"]
    assert apps.sent[1]["switch_targets"] == ["окно «Example»"]
    assert "switch_targets" not in apps.sent[-1]
    assert [item["type"] for item in apps.sent[-1]["history"]] == ["switch", "type", "switch"]
    assert len({msg["screenshot"] for msg in apps.sent}) == 1


@pytest.mark.parametrize("event", ["denied", "password", "private", "blocked", "noisy", "disconnected",
                                   "changed_title", "changed_process", "changed_pid", "changed_hwnd",
                                   "source_changed", "new_password", "pause", "stale_frame", "ambiguous"])
def test_before_switch_recheck_consent_and_destination(apps, monkeypatch, event):
    if event == "password":
        monkeypatch.setattr(gui, "has_password", lambda hwnd: hwnd == 6)
    if event == "private":
        apps.destination = apps.destination._replace(title="Вход в аккаунт")
    if event == "blocked":
        apps.destination = apps.destination._replace(process="cmd.exe")
    if event == "noisy":
        apps.destination = apps.destination._replace(title="Name\nPermit")

    def approve(kind, arg):
        if kind != "computer.switch":
            return True
        if event == "denied":
            return False
        if event.startswith("changed_"):
            key = event.removeprefix("changed_")
            value = "другое" if key in ("title", "process") else 138
            apps.destination = apps.destination._replace(**{key: value})
        if event == "new_password":
            monkeypatch.setattr(gui, "has_password", lambda hwnd: hwnd == 6)
        if event == "source_changed":
            apps.win["pid"] += 1
        if event == "stale_frame":
            apps.color = "red"
        if event == "disconnected":
            apps.link.on_disconnected()
        if event == "pause":
            monkeypatch.setitem(gt.safety.PAUSED, "on", True)
        if event == "ambiguous":
            windows.find.side_effect = gt.Stopped("несколько окон")
        return True

    apps.agent.confirmations.ask.side_effect = approve
    apps.actions = [SWITCH]
    assert run(apps, goal=GOAL)["status"] == "failed"
    windows.activate.assert_not_called()
    assert all(call.kwargs["window"] == 5 for call in apps.grab.call_args_list)
    assert len(apps.sent) == 1


@pytest.mark.parametrize("event", ["third_window", "new_process", "protected", "renamed", "cancelled"])
def test_wrong_focus_or_changed_destination_never_captured(apps, monkeypatch, event):
    def activate(source, target, check):
        apps.win = target._asdict()
        if event == "third_window":
            apps.win["hwnd"] = 700
        if event == "new_process":
            apps.win["pid"] += 1
        if event == "renamed":
            apps.win["title"] += "!"
        if event == "protected":
            monkeypatch.setattr(gui, "has_password", lambda hwnd: hwnd == target.hwnd)
        if event == "cancelled":
            apps.agent._window_task.cancelled = True

    windows.activate.side_effect = activate
    apps.actions = [SWITCH]
    assert run(apps, goal=GOAL)["status"] == "failed"
    windows.activate.assert_called_once()
    assert all(call.kwargs["window"] == 5 for call in apps.grab.call_args_list)
    assert len(apps.sent) == 1


@pytest.mark.parametrize("goal", [
    "Найди письмо", "Не переходи в Блокнот", "Введи «Перейди в Блокнот»",
    "Открой в Блокноты", "Перейди в Excel",
])
def test_model_cannot_expand_window_scope(apps, goal):
    apps.actions = [SWITCH]
    assert run(apps, goal=goal)["status"] == "failed"
    windows.find.assert_not_called()
    windows.activate.assert_not_called()
    assert apps.agent.confirmations.ask.await_count == 1


def test_no_repeat_after_switch_and_return(apps, monkeypatch):
    monkeypatch.setattr(gt.control, "execute", registry.execute)
    button = apps.elements[1]
    button.pattern.Invoke.side_effect = lambda: setattr(apps, "color", "blue")
    action = dict(type="click", target="Справка")
    apps.actions = [action, SWITCH, RETURN, action]
    assert "повтор" in run(apps, goal=GOAL)["detail"]
    button.pattern.Invoke.assert_called_once()


def test_no_repeated_transition(apps):
    apps.actions = [SWITCH, RETURN, SWITCH]
    assert "повтор перехода" in run(apps, goal=GOAL + ", затем в Блокнот")["detail"]
    assert windows.activate.call_count == 2


@pytest.mark.parametrize("steps", [[{"type": "done"}], [SWITCH, {"type": "done"}]])
def test_model_cannot_skip_requested_switch_or_return(apps, steps):
    apps.actions = list(steps)
    assert "не все указанные окна" in run(apps, goal=GOAL)["detail"]


def test_out_of_order_switch_is_not_available(apps):
    apps.actions = [SWITCH]
    assert "не предусмотрен" in run(apps, goal="Перейди в Excel и затем в Блокнот")["detail"]
    windows.find.assert_not_called()
    windows.activate.assert_not_called()


def test_select_unique_windows_by_process_or_exact_title(monkeypatch):
    from desktop.core.platform import windows as native

    items = {n: windows.Window(n, "notepad.exe", f"Отчёт {n}", 11) for n in (1, 2)}
    api = NS(EnumWindows=lambda visit, arg: [visit(h, arg) for h in items],
             GetWindowText=lambda h: items[h].title)
    monkeypatch.setattr(native, "win32gui", api)
    monkeypatch.setattr(windows, "_visible", lambda hwnd: True)
    monkeypatch.setattr(windows, "_describe", lambda hwnd: items[hwnd])
    assert windows.find(("title", "отчёт 2")) == items[2]
    with pytest.raises(gt.Stopped, match="несколько окон"):
        windows.find(("process", "notepad.exe"))
    with pytest.raises(gt.Stopped, match="не нашла"):
        windows.find(("title", "Отчёт"))
    monkeypatch.setattr(windows, "_describe", Mock(side_effect=[items[1], OSError()]))
    with pytest.raises(gt.Stopped, match="список окон"):
        windows.find(("process", "notepad.exe"))


@pytest.mark.parametrize("role,start,end", [("expand", 0, 1), ("collapse", 1, 0)])
def test_tree_navigation_is_verified(pc, monkeypatch, role, start, end):
    monkeypatch.setattr(gt.control, "execute", registry.execute)
    node = element(50024, "Разделы")
    pc.elements = [node]
    node.pattern.CurrentExpandCollapseState = start
    change = node.pattern.Expand if role == "expand" else node.pattern.Collapse
    change.side_effect = lambda: setattr(node.pattern, "CurrentExpandCollapseState", end)
    pc.actions = [dict(type="click", target=f"[{role}] Разделы"), dict(type="done")]
    assert run(pc)["status"] == "done"
    change.assert_called_once()
    node.pattern.Select.assert_not_called()
    assert pc.sent[1]["history"][0]["result"] == ("узел раскрыт" if end else "узел свёрнут")


@pytest.mark.parametrize("initial", [1, 2, 3])
def test_no_blind_tree_action(pc, monkeypatch, initial):
    monkeypatch.setattr(gt.control, "execute", registry.execute)
    node = element(50024, "Дом")
    pc.elements = [node]
    node.pattern.CurrentExpandCollapseState = initial
    pc.actions = [dict(type="click", target="[expand] Дом")]
    assert run(pc)["status"] == "failed"
    node.pattern.Expand.assert_not_called()


@pytest.mark.parametrize("event", ["ok", "denied", "password", "changed", "still_minimized"])
def test_restore_needs_distinct_approval_and_verified_state(apps, monkeypatch, event):
    apps.minimized = True
    monkeypatch.setattr(windows, "minimized", lambda window: apps.minimized and window.hwnd == 6)
    monkeypatch.setattr(gui, "has_password", lambda hwnd, **kw: event == "password" and kw.get("include_hidden"))

    def restore(source, dest, check):
        check()
        apps.minimized = event == "still_minimized"
        apps.win = dest._asdict()

    def approve(kind, arg):
        if kind == "computer.restore":
            if event == "changed":
                apps.minimized = False
            return event != "denied"
        return True

    monkeypatch.setattr(windows, "restore", Mock(side_effect=restore))
    apps.agent.confirmations.ask.side_effect = approve
    apps.actions = [SWITCH, {"type": "done"}]
    result = run(apps, goal="Восстанови Блокнот")
    assert result["status"] == ("done" if event == "ok" else "failed")
    assert windows.restore.call_count == int(event in ("ok", "still_minimized"))
    assert len(apps.sent) == (2 if event == "ok" else 1)
    assert apps.agent.confirmations.ask.await_args.args[0] == (
        "computer.start" if event == "password" else "computer.restore")
    windows.activate.assert_not_called()


@pytest.fixture
def missing(apps, monkeypatch):
    apps.child = None
    apps.focus = True
    apps.path = r"C:\Windows\System32\notepad.exe"

    def find(selector):
        if not apps.child:
            raise windows.MissingWindow("нет окна")
        return apps.destination

    def start(exe, expected, verify):
        assert exe == "notepad.exe" and expected == apps.path
        verify()
        apps.child = NS(pid=79)
        if apps.focus:
            apps.win = apps.destination._asdict()
        return apps.child

    windows.find.side_effect = find
    monkeypatch.setattr(gt.guided_launch, "prepare", Mock(return_value=apps.path))
    monkeypatch.setattr(gt.guided_launch, "start", Mock(side_effect=start))
    monkeypatch.setattr(gt.guided_launch, "check_process", Mock())
    return apps


@pytest.mark.parametrize("focus", [True, False])
def test_launch_then_confirm_new_window_and_continue(missing, focus, monkeypatch):
    monkeypatch.setattr(gt.control, "execute", registry.execute)
    missing.focus = focus
    missing.actions = [SWITCH, dict(type="click", target="[radio] Портрет"), dict(type="done")]
    radio = element(50013, "Портрет")
    radio.pattern.Select.side_effect = lambda: setattr(radio.pattern, "CurrentIsSelected", True)
    missing.elements = [radio]
    assert run(missing, goal="Запусти Блокнот и выбери вариант «Портрет»")["status"] == "done"
    assert [a.args[0] for a in missing.agent.confirmations.ask.await_args_list] == [
        "computer.start", "computer.launch", "computer.opened" if focus else "computer.switch", "computer.element"]
    gt.guided_launch.start.assert_called_once()
    gt.guided_launch.check_process.assert_called_with(missing.child, missing.path)
    radio.pattern.Select.assert_called_once()
    assert missing.path not in str(missing.sent)
    assert missing.destination.title not in str(missing.sent)


@pytest.mark.parametrize("goal", [
    "Перейди в Блокнот", "Найди в Блокноте", "Восстанови Блокнот", "Не запускай Блокнот",
    "Введи «открой Блокнот»", "Введи в поле поиска открой Блокнот", "Запусти Блокнот.exe",
    "Открой окно «Блокнот»", "Открой Word",
])
def test_no_launch_by_inference(missing, goal):
    missing.actions = [SWITCH]
    assert run(missing, goal=goal)["status"] == "failed"
    gt.guided_launch.prepare.assert_not_called()
    gt.guided_launch.start.assert_not_called()


def test_model_cannot_use_source_app_instead_of_launch(missing):
    missing.actions = [dict(type="click", target="Справка")]
    assert "сначала нужно перейти" in run(missing, goal="Открой Блокнот и выбери Справка")["detail"]
    gt.control.execute.assert_not_called()
    gt.guided_launch.start.assert_not_called()


@pytest.mark.parametrize("event", [
    "denied", "rejected_capture", "pause", "stale", "blocked", "password", "different_pid", "other_focus",
    "wrong_exe", "ambiguous", "insecure",
])
def test_no_capture_after_untrusted_launch(missing, monkeypatch, event):
    def approve(kind, arg):
        if kind == "computer.launch":
            if event == "stale":
                missing.color = "black"
            if event == "pause":
                monkeypatch.setitem(gt.safety.PAUSED, "on", True)
            if event == "insecure":
                missing.agent.transport.state["secure"] = False
            return event != "denied"
        if kind == "computer.opened":
            return event != "rejected_capture"
        return True

    if event == "ambiguous":
        windows.find.side_effect = gt.Stopped("несколько окон")
    if event == "wrong_exe":
        gt.guided_launch.check_process.side_effect = gt.Stopped("другой файл")
    if event == "password":
        monkeypatch.setattr(gui, "has_password", lambda hwnd: hwnd == 6)
    if event == "blocked":
        monkeypatch.setattr(missing.agent.vision, "private_list", lambda: ["notepad.exe"])
    if event == "different_pid":
        missing.destination = missing.destination._replace(pid=177)
        missing.focus = False
    if event == "other_focus":
        missing.destination = missing.destination._replace(process="reader.exe")
    missing.agent.confirmations.ask.side_effect = approve
    missing.actions = [SWITCH]
    assert run(missing, goal="Открой Блокнот")["status"] == "failed"
    assert all(call.kwargs["window"] == 5 for call in missing.grab.call_args_list)
    assert len(missing.sent) == 1
    assert missing.child is None if event in (
        "denied", "pause", "stale", "blocked", "ambiguous", "insecure") else missing.child is not None
