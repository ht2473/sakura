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
from desktop.core.platform import uia
from desktop.core.server_link import ServerLink
from desktop.core.vision_capture import VisionCapture


@pytest.fixture
def pc(monkeypatch):
    agent = Agent.__new__(Agent)
    agent.bus = NS(emit=Mock())
    agent.transport = NS(state={"secure": True, "transport": "noise"})
    agent.confirmations = NS(ask=AsyncMock(return_value=True))
    agent._ws = NS(send=AsyncMock())
    link = agent.server_link = ServerLink(auth=lambda: {"device_id": "test"})
    scene = NS(agent=agent, link=link, win=dict(hwnd=5, title="Example", process="reader.exe"),
               color="white", actions=[], sent=[], allowed=True, password=False)
    agent.vision = VisionCapture(NS(get=lambda k: scene.allowed, get_list=lambda k, d: d), foreground=lambda: scene.win)
    scene.grab = Mock(side_effect=lambda *, window: Image.new("RGB", (450, 320), scene.color))
    monkeypatch.setattr(ImageGrab, "grab", scene.grab)
    monkeypatch.setattr(uia, "focused_is_password", lambda: scene.password)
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


def run(pc, confirmed=True):
    agent = pc.agent
    asyncio.run(agent._receive_command(agent._ws, "computer.do", "t", "Поиск", confirmed))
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


def test_exact_visible_enabled_unique(monkeypatch):
    element = NS(CurrentName="More", CurrentIsOffscreen=False, CurrentIsEnabled=True, CurrentIsPassword=False)
    elements = [element]
    monkeypatch.setattr(uia, "_descendants", lambda: iter(elements))
    assert gt._exact("mo") is None
    assert gt._exact("more") is element
    elements.append(element)
    assert gt._exact("more") is None
    elements.pop()
    element.CurrentIsPassword = True
    assert gt._exact("more") is None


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
