"""Локальный выбор существующей вкладки. Только панель браузера, без чтения страницы и URL."""
from __future__ import annotations

import re
from dataclasses import dataclass

from desktop.core.platform import guided_fields, guided_find, guided_uia, guided_windows, uia
from desktop.core.platform.guided_uia import Stopped

_REQUEST = re.compile(
    r"^(?:(?:найди|покажи) (?:мне )?вкладку(?: браузера)?|(?:перейди на|выбери|открой) вкладку браузера)\b",
    re.I)
_NEXT = re.compile(r"(?:,? (?:и|затем) |, )(?=(?:на ней )?"
                   r"(?:найди|покажи|выдели|введи|впиши|заполни|в (?:пустое )?поле)\b)", re.I)
_PRIVATE = re.compile(r"://|www\.|@|\b(?:incognito|приватн|инкогнито|inprivate)|[a-z0-9_-]{32}", re.I)
_BROWSERS = {"chrome.exe": "Chrome", "msedge.exe": "Edge", "firefox.exe": "Firefox",
             "browser.exe": "Яндекс Браузер", "brave.exe": "Brave", "opera.exe": "Opera"}


@dataclass(frozen=True)
class Request:
    title: str
    search: guided_find.Search | None
    entry: guided_fields.Entry | None = None


def parse(goal):
    goal = goal.lstrip(" :—–-").rstrip(".!")
    request = _REQUEST.match(goal)
    if not request:
        return None
    tail = goal[request.end():].strip(" :")
    title, *rest = _NEXT.split(tail, maxsplit=1)
    title = re.sub(r"^(?:с названием|по названию) +", "", title, flags=re.I)
    if quoted := guided_find._QUOTE.fullmatch(title):
        title = next(value for value in quoted.groups() if value)
    elif any(c in title for c in '"«»„“'):
        raise Stopped("укажи название вкладки в кавычках, затем запрос на странице")
    if not 2 <= len(title.strip()) <= 100 or _PRIVATE.search(title):
        raise Stopped("укажи от 2 до 100 символов названия вкладки без адреса")
    search = None
    if rest:
        entry = guided_fields.parse(rest[0], after_tab=True)
        if entry:
            return Request(title.strip(), None, entry)
        query = re.sub(r"\bна ней\b", "на странице", rest[0], count=1, flags=re.I)
        search = guided_find.parse(query)
        if not search or search.destination:
            raise Stopped("после выбора вкладки можно найти фразу или заполнить пустое поле")
    return Request(title.strip(), search)


@dataclass(frozen=True)
class Tab:
    window: guided_windows.Window
    name: str
    runtime_id: tuple[int, ...]
    number: int

    def option(self):
        browser = _BROWSERS[self.window.process]
        return {"name": self.name, "context": f"{browser} · вкладка {self.number} · окно «{self.window.title}»"}


def _browser(hwnd):
    from desktop.core.platform.windows import win32gui

    if not guided_windows._visible(hwnd):
        return None
    cls = win32gui.GetClassName(hwnd)
    if cls not in ("Chrome_WidgetWin_1", "MozillaWindowClass"):
        return None
    win = guided_windows._describe(hwnd)
    if win.process not in _BROWSERS or (win.process == "firefox.exe") != (cls == "MozillaWindowClass"):
        return None
    return win


def _windows():
    from desktop.core.platform.windows import win32gui

    found = []

    def visit(hwnd, _):
        try:
            win = _browser(hwnd)
            if win:
                found.append(win)
        except Exception:  # noqa: BLE001 — окно закрылось или недоступно
            pass
        return True

    win32gui.EnumWindows(visit, None)
    if len(found) > 16:
        raise Stopped("слишком много окон браузера, закрой лишние перед поиском")
    return found


def _tab_strip(client, root, el):
    """Веб-страница тоже может рисовать TabItem. Отсекаем всё под Document."""
    walker = client.ControlViewWalker
    has_strip = False
    for _ in range(24):
        el = walker.GetParentElement(el)
        if not el:
            break
        if client.CompareElements(el, root):
            return has_strip
        if el.CurrentControlType == 50030:  # Document
            return False
        if el.CurrentControlType == 50018:  # Tab
            has_strip = True
    return False


def _tabs(window):
    client = uia.client()
    root = client.ElementFromHandle(window.hwnd)
    items = root.FindAll(4, client.CreatePropertyCondition(30003, 50019))  # TabItem
    if items.Length > 250:
        return
    minimized = guided_windows.minimized(window)
    number = 0
    for i in range(items.Length):
        el = items.GetElement(i)
        if el.CurrentProcessId != window.pid or not _tab_strip(client, root, el):
            continue
        number += 1
        if el.CurrentIsPassword or not el.CurrentIsEnabled or (el.CurrentIsOffscreen and not minimized):
            continue
        name = (el.CurrentName or "").strip()
        if not name or len(name) > 160 or not name.isprintable() or _PRIVATE.search(name):
            continue
        rid = tuple(el.GetRuntimeId() or ())
        if rid:
            yield Tab(window, name, rid, number), el


def _norm(name):
    return " ".join(name.casefold().replace("ё", "е").split())


def search(title, guard, privacy):
    matches = []
    needle = _norm(title)
    for window in _windows():
        guard()
        if not window.title.strip() or len(window.title) > 180 or _PRIVATE.search(window.title):
            continue
        try:
            privacy(window.title, window.process)
            if guided_uia.has_password(window.hwnd, include_hidden=True):
                continue
            tabs = [tab for tab, _ in _tabs(window) if needle in _norm(tab.name)]
        except Exception:  # noqa: BLE001 — не предлагать неподтверждённое или приватное окно
            continue
        for tab in tabs:
            try:
                privacy(tab.name, window.process)
            except Stopped:
                continue
            matches.append(tab)
            if len(matches) > 12:
                raise Stopped("слишком много вкладок с такой подписью, уточни название")
    guard()
    if not matches:
        raise Stopped("не нашла такую вкладку среди доступных окон браузера")
    if len({(tab.name, tab.option()["context"]) for tab in matches}) != len(matches):
        raise Stopped("окна и вкладки выглядят одинаково, сначала закрой дубликат или выбери вкладку вручную")
    return sorted(matches, key=lambda tab: _norm(tab.name) != needle)


def bound_window(choice):
    if _browser(choice.window.hwnd) != choice.window:
        raise Stopped("выбранное окно браузера изменилось")
    return choice.window


def validate_choice(choice):
    found = [(tab, el) for tab, el in _tabs(choice.window) if tab.runtime_id == choice.runtime_id]
    if len(found) != 1 or found[0][0] != choice:
        raise Stopped("вкладка изменилась или закрылась, повтори поиск")
    el = found[0][1]
    pat = uia._pattern(el, uia._SELECTION_ITEM, uia._gen().IUIAutomationSelectionItemPattern)
    if not pat:
        raise Stopped("браузер не поддерживает выбор вкладки через UI Automation")
    return pat


def select(choice, guard):
    bound_window(choice)
    pat = validate_choice(choice)
    guard()
    if not pat.CurrentIsSelected:
        try:
            pat.Select()
        except Exception:  # noqa: BLE001 — при сомнении не повторять
            raise Stopped("браузер не подтвердил выбор вкладки, проверь окно") from None


def selected(choice, window):
    before = choice.window
    if (window.hwnd, window.pid, window.process) != (before.hwnd, before.pid, before.process):
        raise Stopped("во время выбора изменилось окно браузера")
    return _norm(choice.name) in _norm(window.title) and bool(validate_choice(choice).CurrentIsSelected)
