"""Подставной TextPattern, без доступа к окнам пользователя."""
from types import SimpleNamespace as NS
from unittest.mock import Mock, call

import pytest

from desktop.core.platform import guided_find as page
from desktop.core.platform import guided_windows, uia

WINDOW = guided_windows.Window(7, "reader.exe", "Document", 123)


@pytest.fixture
def doc(monkeypatch):
    element = NS(CurrentIsOffscreen=False, CurrentIsPassword=False, CurrentIsEnabled=True,
                 CurrentBoundingRectangle=NS(left=50, top=20, right=900, bottom=600))
    client = Mock()
    elements = client.ElementFromHandle.return_value.FindAll.return_value
    elements.Length = 1
    elements.GetElement.return_value = element
    monkeypatch.setattr(uia, "client", lambda: client)
    monkeypatch.setattr(uia, "_gen", Mock())
    pattern = Mock(SupportedTextSelection=1)
    monkeypatch.setattr(uia, "_pattern", Mock(return_value=pattern))
    remaining = pattern.DocumentRange.Clone.return_value
    remaining.CompareEndpoints.return_value = -4
    hit = remaining.FindText.return_value
    hit.GetEnclosingElement.return_value.CurrentIsPassword = False
    hit.GetBoundingRectangles.return_value = (65, 50, 20, 10)
    hit.GetText.return_value = "Срок"
    selected = pattern.GetSelection.return_value
    selected.Length = 1
    selected.GetElement.return_value.Compare.return_value = True
    return NS(element=element, elements=elements, client=client, pattern=pattern, remaining=remaining,
              hit=hit, selected=selected, guard=Mock())


def test_find_and_select_after_scroll_and_rebuilt_document(doc):
    after = Mock()
    after.GetEnclosingElement.return_value.CurrentIsPassword = False
    after.GetBoundingRectangles.return_value = (75, 120, 10, 10)
    after.GetText.return_value = "Срок"
    doc.hit.GetBoundingRectangles.return_value = ()
    doc.remaining.FindText.side_effect = [doc.hit, OSError("element stale"), after, after]
    request = page.parse("найди и выдели в документе срок")
    assert "выделила" in page.navigate(WINDOW, request, doc.guard)
    doc.hit.ScrollIntoView.assert_called_once_with(True)
    doc.hit.Select.assert_not_called()
    after.Select.assert_called_once()
    doc.selected.GetElement.return_value.Compare.assert_called_once_with(after)
    assert doc.client.ElementFromHandle.call_args_list == [call(7)] * 4
    assert all(c.args == (4,) for c in after.GetText.call_args_list)
    doc.remaining.GetText.assert_not_called()


def test_second_non_overlapping_occurrence(doc):
    request = page.parse("Найди на странице «срок», совпадение номер 2")
    assert "видно" in page.navigate(WINDOW, request, doc.guard)
    doc.remaining.MoveEndpointByRange.assert_called_once_with(0, doc.hit, 1)
    assert doc.remaining.FindText.call_args_list == [call("срок", False, True)] * 2
    doc.hit.Select.assert_not_called()
    doc.hit.ScrollIntoView.assert_not_called()


def test_find_last_occurrence_backwards(doc):
    request = page.parse("Покажи на текущей странице последнее вхождение „срок“")
    page.navigate(WINDOW, request, doc.guard)
    doc.remaining.FindText.assert_called_once_with("срок", True, True)


@pytest.mark.parametrize("goal", [
    "Найди мне «Срок оплаты» в открытом документе.",
    "Найди фразу „Срок оплаты“ на этой странице",
    "Покажи на текущей странице Срок оплаты",
])
def test_russian_phrase_order(goal):
    assert page.parse(goal) == page.Search("Срок оплаты", 1, False)


def test_browser_first_and_last_mention():
    search = page.parse("В Chrome, выдели последнее упоминание «График» на странице")
    assert search.destination.selector == ("process", "chrome.exe")
    assert search.index == -1 and search.select and search.text == "График"


@pytest.mark.parametrize("condition", ["multiple", "hidden", "password", "enclosed_password", "no_pattern",
                                      "no_selection", "not_found", "mismatch", "stuck", "stale"])
def test_failure_never_scrolls_or_selects(doc, condition):
    if condition == "multiple":
        doc.elements.Length = 2
    if condition == "hidden":
        doc.element.CurrentIsOffscreen = True
    if condition == "password":
        doc.element.CurrentIsPassword = True
    if condition == "enclosed_password":
        doc.hit.GetEnclosingElement.return_value.CurrentIsPassword = True
    if condition == "no_pattern":
        uia._pattern.return_value = None
    if condition == "no_selection":
        doc.pattern.SupportedTextSelection = 0
    if condition == "not_found":
        doc.remaining.FindText.return_value = None
    if condition == "mismatch":
        doc.hit.GetText.return_value = "старое значение"
    if condition == "stuck":
        doc.remaining.CompareEndpoints.return_value = 0
    if condition == "stale":
        doc.guard.side_effect = [None, None, page.Stopped("пауза")]
    with pytest.raises(page.Stopped):
        page.navigate(WINDOW, page.Search("срок", 1, True), doc.guard)
    doc.hit.Select.assert_not_called()
    doc.hit.ScrollIntoView.assert_not_called()


@pytest.mark.parametrize("error", ["view", "scroll_exception", "selection", "selection_exception"])
def test_no_replay_after_failure(doc, error):
    if error in ("view", "scroll_exception"):
        doc.hit.GetBoundingRectangles.return_value = (5000, 1000, 30, 20)
    if error == "scroll_exception":
        doc.hit.ScrollIntoView.side_effect = OSError("ambiguous")
    if error == "selection":
        doc.selected.GetElement.return_value.Compare.return_value = False
    if error == "selection_exception":
        doc.hit.Select.side_effect = OSError("ambiguous")
    with pytest.raises(page.Stopped):
        page.navigate(WINDOW, page.Search("срок", 1, True), doc.guard)
    assert doc.hit.Select.call_count + doc.hit.ScrollIntoView.call_count == 1


CHROME = guided_windows.Window(7, "chrome.exe", "Document", 123)


@pytest.fixture
def chromium(doc):
    a, b = [Mock(CurrentIsPassword=False) for _ in range(2)]
    doc.element.FindAll = Mock(return_value=NS(Length=2, GetElement=[a, b].__getitem__))
    first = Mock()
    first.FindText.side_effect = [first.hit, None] * 3
    first.CompareEndpoints.return_value = -4
    doc.pattern.RangeFromChild.side_effect = {a: first, b: doc.remaining}.__getitem__
    doc.a, doc.b, doc.first = a, b, first
    doc.item = Mock()
    uia._pattern.side_effect = lambda el, *_: doc.item if el is b else doc.pattern
    return doc


def test_chromium_scrolls_to_second_text_block_and_checks_selection(chromium):
    doc = chromium
    doc.hit.GetBoundingRectangles.side_effect = [(), (65, 50, 20, 10), (65, 50, 20, 10)]
    page.navigate(CHROME, page.Search("срок", 2, True), doc.guard)
    doc.item.ScrollIntoView.assert_called_once_with()
    doc.hit.ScrollIntoView.assert_not_called()
    doc.hit.Select.assert_called_once()
    doc.first.hit.Select.assert_not_called()
    doc.pattern.DocumentRange.Clone.assert_not_called()
    assert doc.pattern.RangeFromChild.call_args_list == [call(doc.a), call(doc.b)] * 3


@pytest.mark.parametrize("error", ["other_start", "extra_text", "other_rect", "protected", None])
def test_chromium_equivalent_end_of_line_requires_exact_selection(chromium, error):
    doc = chromium
    selected = doc.selected.GetElement.return_value
    selected.Compare.return_value = False
    selected.CompareEndpoints.return_value = int(error == "other_start")
    selected.GetText.return_value = "Сроки" if error == "extra_text" else "Срок"
    selected.GetBoundingRectangles.return_value = (65, 50, 20, 10) if error != "other_rect" else ()
    selected.GetEnclosingElement.return_value.CurrentIsPassword = error == "protected"
    query = page.Search("срок", -1, True)
    if error:
        with pytest.raises(page.Stopped, match="подтвердило выделение"):
            page.navigate(CHROME, query, doc.guard)
    else:
        assert "выделила" in page.navigate(CHROME, query, doc.guard)
    doc.hit.Select.assert_called_once()
    doc.first.FindText.assert_not_called()


def test_chromium_rejects_protected_text_blocks(chromium):
    chromium.a.CurrentIsPassword = True
    with pytest.raises(page.Stopped, match="защищённом"):
        page.navigate(CHROME, page.Search("срок", 1, True), chromium.guard)
    chromium.pattern.RangeFromChild.assert_not_called()
