"""Локальная форма браузера. Все вызовы UI Automation подставные."""
from types import SimpleNamespace as NS
from unittest.mock import Mock

import pytest

from desktop.core.control.confirm import label
from desktop.core.platform import guided_fields as fields
from desktop.core.platform import guided_tabs as tabs
from desktop.core.platform import guided_windows as windows
from desktop.core.platform import uia

WINDOW = windows.Window(5, "chrome.exe", "Каталог — Chrome", 20)
REQUEST = fields.Entry("Поиск", "Зелёный чай")


@pytest.mark.parametrize("goal", [
    "На открытой странице введи в поле «Поиск» текст «Зелёный чай».",
    "На странице в пустое поле „Поиск“ впиши „Зелёный чай“",
    'На этой странице заполни поле "Поиск" текстом "Зелёный чай"',
    'На странице, заполни поле «Поиск»: «Зелёный чай»',
])
def test_standalone_entry(goal):
    assert fields.parse(goal) == REQUEST
    assert "Сайт может сразу получить текст" in label("computer.fill", "Поиск")


def test_tab_request_keeps_user_text():
    request = tabs.parse("Покажи вкладку Каталог, затем на ней введи в поле «Поиск» текст «Зелёный чай»")
    assert request.title == "Каталог" and request.entry == REQUEST and request.search is None
    assert fields.parse("В поле «Поиск» введи «слово»") is None


@pytest.mark.parametrize("query", [
    "введи в поле «Логин» текст «Утро»", "в поле Поиск введи чай",
    "введи в поле «Поиск» «чай» и отправь", "заполни поле «Поиск» «платёж»",
    "введи в поле «Поиск» «1234»", "введи в поле «Поиск» «А12 34»",
    "введи в поле «Поиск» «https://test»", "введи в поле «Поиск» «email@example.org»",
    "введи в поле «Заметка» «строка\nEnter»", "введи в поле «Поиск» «A\u202eB»",
])
def test_invalid_or_private_request(query):
    with pytest.raises(fields.Stopped):
        fields.parse("На этой странице " + query)
    with pytest.raises(fields.Stopped):
        tabs.parse("Найди вкладку Каталог и " + query)


def _items(*items):
    return NS(Length=len(items), GetElement=items.__getitem__)


@pytest.fixture
def form(monkeypatch):
    client = Mock()
    root = client.ElementFromHandle.return_value
    frame = NS(left=0, right=900, top=20, bottom=700)
    doc = Mock(CurrentIsEnabled=True, CurrentIsPassword=False, CurrentIsOffscreen=False, CurrentName="Каталог",
               CurrentProcessId=20, CurrentBoundingRectangle=frame)
    doc.GetRuntimeId.return_value = (1, 2)
    root.FindAll.return_value = _items(doc)
    edit = Mock(CurrentName="Поиск", CurrentIsOffscreen=False, CurrentIsEnabled=True, CurrentIsPassword=False,
                CurrentIsKeyboardFocusable=True, CurrentHasKeyboardFocus=False, CurrentProcessId=20,
                CurrentAriaRole="textbox", CurrentAriaProperties="multiline=false", CurrentAutomationId="query",
                CurrentControlType=50004, CurrentBoundingRectangle=NS(left=10, right=150, top=45, bottom=65))
    edit.GetRuntimeId.return_value = (1, 3)
    doc.FindAll.return_value = _items(edit)
    pat = Mock(CurrentIsReadOnly=False, CurrentValue="")
    edit.SetFocus.side_effect = lambda: setattr(edit, "CurrentHasKeyboardFocus", True)
    pat.SetValue.side_effect = lambda text: setattr(pat, "CurrentValue", text)
    monkeypatch.setattr(uia, "client", lambda: client)
    monkeypatch.setattr(uia, "_pattern", lambda *_: pat)
    monkeypatch.setattr(uia, "_gen", Mock())
    monkeypatch.setattr(tabs, "_browser", lambda hwnd: WINDOW)
    monkeypatch.setattr(fields.time, "sleep", Mock())
    return NS(client=client, root=root, doc=doc, edit=edit, pattern=pat, guard=Mock())


def test_only_named_page_field_gets_focus_and_one_verified_write(form):
    field = fields.prepare(WINDOW, REQUEST, form.guard)
    form.edit.SetFocus.assert_not_called()
    fields.fill(WINDOW, REQUEST, field, form.guard)
    form.edit.SetFocus.assert_called_once()
    form.pattern.SetValue.assert_called_once_with(REQUEST.text)
    form.client.CreatePropertyCondition.assert_any_call(30003, 50004)
    form.client.CreatePropertyCondition.assert_any_call(30003, 50030)
    with pytest.raises(fields.Stopped):
        fields.fill(WINDOW, REQUEST, field, form.guard)
    form.pattern.SetValue.assert_called_once()


@pytest.mark.parametrize("failure", [
    "hidden", "outside", "password", "readonly", "disabled", "multiline", "no_keyboard", "sensitive",
    "role", "pid", "blocked", "changed_name", "duplicate", "not_found", "missing_id", "id",
    "nested", "document", "filled", "unknown", "pause", "stale",
])
def test_unsafe_changes_between_approval_and_focus(form, failure):
    field = fields.prepare(WINDOW, REQUEST, form.guard)
    edit = form.edit
    if failure == "hidden":
        edit.CurrentIsOffscreen = True
    elif failure == "outside":
        edit.CurrentBoundingRectangle.top = 0
    elif failure == "password":
        edit.CurrentIsPassword = True
    elif failure == "readonly":
        form.pattern.CurrentIsReadOnly = True
    elif failure == "disabled":
        edit.CurrentIsEnabled = False
    elif failure == "multiline":
        edit.CurrentAriaProperties = "multiline=true"
    elif failure == "no_keyboard":
        edit.CurrentIsKeyboardFocusable = False
    elif failure == "sensitive":
        edit.CurrentAutomationId = "credit-card"
    elif failure == "role":
        edit.CurrentAriaRole = "combobox"
    elif failure == "pid":
        edit.CurrentProcessId = 21
    elif failure == "blocked":
        form.doc.CurrentName = "Вход в банк"
    elif failure == "changed_name":
        edit.CurrentName = "Заголовок"
    elif failure == "duplicate":
        form.doc.FindAll.return_value = _items(edit, edit)
    elif failure == "not_found":
        form.doc.FindAll.return_value = _items()
    elif failure == "missing_id":
        edit.GetRuntimeId.return_value = ()
    elif failure == "id":
        edit.GetRuntimeId.return_value = (99,)
    elif failure == "nested":
        form.root.FindAll.return_value = _items(form.doc, form.doc)
    elif failure == "document":
        form.doc.GetRuntimeId.return_value = (9, 9)
    elif failure == "filled":
        form.pattern.CurrentValue = "Здесь уже есть текст"
    elif failure == "unknown":
        form.pattern.CurrentValue = None
    elif failure == "pause":
        form.guard.side_effect = fields.Stopped("пауза")
    elif failure == "stale":
        form.doc.FindAll.side_effect = OSError("private")
    with pytest.raises(fields.Stopped) as info:
        fields.fill(WINDOW, REQUEST, field, form.guard)
    assert "private" not in str(info.value)
    edit.SetFocus.assert_not_called()
    form.pattern.SetValue.assert_not_called()


@pytest.mark.parametrize("event", ["no_focus", "autofill", "replaced", "pause"])
def test_focus_does_not_authorize_wrong_field_or_overwrite(form, event):
    field = fields.prepare(WINDOW, REQUEST, form.guard)

    def focus():
        form.edit.CurrentHasKeyboardFocus = event != "no_focus"
        if event == "autofill":
            form.pattern.CurrentValue = "автозаполнение"
        if event == "replaced":
            form.edit.GetRuntimeId.return_value = (1, 8)
        if event == "pause":
            form.guard.side_effect = fields.Stopped("пауза")

    form.edit.SetFocus.side_effect = focus
    with pytest.raises(fields.Stopped):
        fields.fill(WINDOW, REQUEST, field, form.guard)
    form.edit.SetFocus.assert_called_once()
    form.pattern.SetValue.assert_not_called()


@pytest.mark.parametrize("event", ["exception", "ignored", "focus", "page"])
def test_uncertain_write_not_replayed(form, event):
    field = fields.prepare(WINDOW, REQUEST, form.guard)
    form.edit.CurrentHasKeyboardFocus = True

    def write(text):
        if event == "exception":
            raise OSError("private")
        if event != "ignored":
            form.pattern.CurrentValue = text
        if event == "focus":
            form.edit.CurrentHasKeyboardFocus = False
        if event == "page":
            form.doc.GetRuntimeId.return_value = (2, 99)

    form.pattern.SetValue.side_effect = write
    with pytest.raises(fields.Stopped) as info:
        fields.fill(WINDOW, REQUEST, field, form.guard)
    assert "private" not in str(info.value)
    form.pattern.SetValue.assert_called_once()
    form.edit.SetFocus.assert_not_called()
