"""Контракт локального выбора вкладки и граница между панелью браузера и веб-страницей."""
import asyncio
from types import SimpleNamespace as NS
from unittest.mock import Mock

import pytest

from desktop.core.control.confirm import Confirmations
from desktop.core.platform import guided_tabs as tabs
from desktop.core.platform import guided_windows as windows
from desktop.core.platform import uia
from desktop.core.service import CoreService


def test_choice_cannot_be_approved_as_boolean_or_replayed():
    async def scenario():
        prompts = Confirmations(Mock())
        service = NS(_agent=NS(confirmations=prompts))
        task = asyncio.create_task(prompts.choose_tab([{"name": "План", "context": "Chrome"}]))
        await asyncio.sleep(0)
        request, = prompts.pending()
        cid = request["id"]
        for invalid in [None, False, True, 1, -1, "0"]:
            assert not prompts.answer(cid, True, invalid)
        result = await CoreService.cmd_confirm_answer(service, {"id": cid, "yes": True, "choice": 0})
        assert result == {"ok": True}
        assert not prompts.answer(cid, True, 0)
        assert await task == 0
        assert prompts.pending() == []
        task = asyncio.create_task(prompts.ask("computer.type", "field|value"))
        await asyncio.sleep(0)
        cid = prompts.pending()[0]["id"]
        assert not prompts.answer(cid, True, 0)
        assert prompts.answer(cid, False)
        assert not await task

    asyncio.run(scenario())


def test_choice_timeout_does_not_select_first_entry():
    prompts = Confirmations(Mock(), timeout=.01)
    assert asyncio.run(prompts.choose_tab([{"name": "План", "context": "Chrome"}])) is None
    assert prompts.pending() == []


@pytest.mark.parametrize("goal", [
    "Найди вкладку «План» и покажи на странице «Срок»",
    "Перейди на вкладку браузера «План», затем найди на ней Срок",
    "Найди мне вкладку по названию План и найди Срок в документе",
])
def test_local_tab_then_page(goal):
    request = tabs.parse(goal)
    assert request.title == "План" and request.search.text == "Срок"


@pytest.mark.parametrize("goal", [
    "Найди вкладку", "Найди вкладку «План» и нажми кнопку", "Найди вкладку https://example.org",
    "Найди вкладку «План» и найди в Блокноте адрес", "Покажи вкладку «План",
])
def test_invalid_local_tab_task_fails_closed(goal):
    with pytest.raises(tabs.Stopped):
        tabs.parse(goal)


@pytest.mark.parametrize("goal", ["Выбери вкладку «Вид»", "Открой вкладку Вставка", "Найди на странице «План»"])
def test_general_commands_do_not_turn_into_browser_actions(goal):
    assert tabs.parse(goal) is None


@pytest.mark.parametrize("web,strip,protected,other_pid,expected", [
    (False, True, False, False, 1), (False, False, False, False, 0), (True, True, False, False, 0),
    (False, True, True, False, 0), (False, True, False, True, 0),
])
def test_page_tab_is_not_browser_tab(monkeypatch, web, strip, protected, other_pid, expected):
    window = windows.Window(50, "chrome.exe", "Главная", 123)
    client = Mock()
    root = client.ElementFromHandle.return_value
    parent = NS(CurrentControlType=50030, parent=root) if web else root
    if strip:
        parent = NS(CurrentControlType=50018, parent=parent)
    el = NS(CurrentName="План", CurrentProcessId=124 if other_pid else 123, CurrentIsEnabled=True,
            CurrentIsOffscreen=False, CurrentIsPassword=protected, parent=parent, GetRuntimeId=lambda: (1, 2))
    client.ControlViewWalker.GetParentElement.side_effect = lambda e: e.parent
    client.CompareElements.side_effect = lambda a, b: a is b
    root.FindAll.return_value.Length = 1
    root.FindAll.return_value.GetElement.return_value = el
    monkeypatch.setattr(uia, "client", lambda: client)
    monkeypatch.setattr(windows, "minimized", lambda w: False)
    assert len(list(tabs._tabs(window))) == expected


def test_private_windows_and_titles_are_not_options(monkeypatch):
    private = windows.Window(5, "chrome.exe", "Инкогнито", 123)
    public = windows.Window(6, "chrome.exe", "Обычное", 123)
    monkeypatch.setattr(tabs, "_windows", lambda: [private, public])
    monkeypatch.setattr(tabs.guided_uia, "has_password", lambda hwnd, **kwargs: False)
    entries = Mock(return_value=[
        (tabs.Tab(public, "План доступа", (1, 2), 1), None), (tabs.Tab(public, "План", (1, 3), 2), None)])
    monkeypatch.setattr(tabs, "_tabs", entries)

    def privacy(title, process):
        if "доступа" in title:
            raise tabs.Stopped("личное")

    assert [tab.name for tab in tabs.search("план", Mock(), privacy)] == ["План"]
    entries.assert_called_once_with(public)
