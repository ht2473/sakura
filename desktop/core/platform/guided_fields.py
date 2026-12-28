"""Подтверждённый ввод в одно пустое поле страницы. Без клавиатуры и отправки формы."""
from __future__ import annotations

import re
import time
from dataclasses import dataclass

from desktop.core.platform import guided_uia, uia
from desktop.core.platform.guided_uia import Stopped, Target

_PAGE = re.compile(r"^на (?:(?:этой|текущей|открытой) )?странице[,:]? +", re.I)
_VERB = re.compile(r"^(?:введи|впиши|заполни|в (?:пустое )?поле)\b", re.I)
_QUOTED = r'(?:«[^«»]+»|„[^„“]+“|"[^"]+")'
_ENTRY = re.compile(
    rf"(?:(?:введи|впиши) в (?:пустое )?поле (?P<label>{_QUOTED})"
    rf"|в (?:пустое )?поле (?P<before>{_QUOTED}) (?:введи|впиши)"
    rf"|заполни (?:пустое )?поле (?P<fill>{_QUOTED}))"
    rf"(?::? +)(?:(?:текст(?:ом)?|значение) +)?(?P<value>{_QUOTED})", re.I)
_LABELS = {
    "поиск", "поиск по сайту", "поиск по каталогу", "запрос", "фильтр", "название",
    "название задачи", "заголовок", "тема", "заметка", "описание", "название проекта",
    "search", "search query", "filter", "title", "task title", "subject", "note", "description",
}
_RESTRICTED = re.compile(
    r"парол|секрет|почт|код|оплат|банк|сч[её]т|карт[аыу]|телефон|адрес|сообщени|чат\b|токен|"
    r"вход|регистраци|логин|войти|заказ|кошел[её]к|плат[её]ж|паспорт|снилс|\bинн\b|"
    r"passw|passcode|secret|token|payment|credit|bank|card|sign.?in|log.?in|email|address|"
    r"checkout|message|phone|otp|verification|account|wallet|auth|cvv|cvc|(?:^|[^a-z])pin\b", re.I)


@dataclass(frozen=True)
class Entry:
    label: str
    text: str


def parse(goal, *, after_tab=False):
    goal = goal.lstrip(" :—–-").rstrip(".!")
    page = _PAGE.match(goal)
    if page:
        goal = goal[page.end():]
    elif after_tab:
        goal = re.sub(r"^на ней +", "", goal, flags=re.I)
    else:
        return None
    if not _VERB.match(goal):
        return None
    match = _ENTRY.fullmatch(goal)
    if not match:
        raise Stopped("укажи в кавычках подпись поля и текст без дополнительных действий")
    label = (match["label"] or match["before"] or match["fill"])[1:-1]
    text = match["value"][1:-1]
    if label.casefold() not in _LABELS:
        raise Stopped("могу заполнить только обычное поле поиска, фильтра, заголовка или заметки")
    if (text != text.strip() or not re.fullmatch(r"[а-яёa-z0-9 ,!?\-–—()]{1,100}", text, re.I)
            or not any(c.isalpha() for c in text) or sum(c.isdigit() for c in text) > 3
            or _RESTRICTED.search(text) or re.search(r"\w{25}", text)):
        raise Stopped("для ввода нужен короткий обычный текст без адресов, кодов и личных данных")
    return Entry(label, text)


@dataclass(frozen=True)
class Field:
    document: tuple[int, ...]
    control: tuple[int, ...]
    name: str
    automation_id: str
    role: str


def _id(element):
    identity = tuple(element.GetRuntimeId() or ())
    if not identity:
        raise Stopped("браузер не предоставляет устойчивый идентификатор элемента")
    return identity


def _locate(window, label):
    from desktop.core.platform import guided_tabs

    if (guided_tabs._browser(window.hwnd) != window or not window.title.strip() or len(window.title) > 180
            or guided_tabs._PRIVATE.search(window.title) or _RESTRICTED.search(window.title)):
        raise Stopped("нужно обычное открытое окно браузера без личных или платёжных данных")
    client = uia.client()
    root = client.ElementFromHandle(window.hwnd)
    docs = root.FindAll(4, client.CreatePropertyCondition(30003, 50030))  # Document
    if docs.Length != 1:
        raise Stopped("для ввода нужна одна страница без вложенных документов")
    doc = docs.GetElement(0)
    if (doc.CurrentProcessId != window.pid or doc.CurrentIsPassword or doc.CurrentIsOffscreen
            or not doc.CurrentIsEnabled or _RESTRICTED.search(doc.CurrentName or "")):
        raise Stopped("не удалось подтвердить обычную страницу браузера")
    # Ищем только внутри страницы. Панель браузера и адресная строка сюда не входят.
    edits = doc.FindAll(4, client.CreatePropertyCondition(30003, 50004))  # Edit
    if edits.Length > 60:
        raise Stopped("на странице слишком много полей")
    target = Target("edit", label)
    found = None
    for i in range(edits.Length):
        el = edits.GetElement(i)
        if el.CurrentIsPassword:
            raise Stopped("на странице есть защищённое поле")
        actual = guided_uia._match(el, target)
        if not actual:
            continue
        if found:
            raise Stopped("несколько полей с такой подписью, выбери нужное вручную")
        role = el.CurrentAriaRole or ""
        key = el.CurrentAutomationId or ""
        if (el.CurrentProcessId != window.pid or not el.CurrentIsEnabled or not el.CurrentIsKeyboardFocusable
                or role not in ("textbox", "searchbox") or _RESTRICTED.search(key)
                or "multiline=true" in (el.CurrentAriaProperties or "").lower()):
            raise Stopped("для ввода подходит только обычное однострочное поле")
        frame, rect = doc.CurrentBoundingRectangle, el.CurrentBoundingRectangle
        if (rect.left < frame.left or rect.top < frame.top or rect.right > frame.right
                or rect.bottom > frame.bottom):
            raise Stopped("покажи поле целиком на странице")
        found = Field(_id(doc), _id(el), actual.name, key, role), el
    if not found:
        raise Stopped("не нашла на странице видимое поле с точной подписью")
    return found


def _read(window, label, guard, expected=None):
    guard()
    field, el = _locate(window, label)
    if expected and field != expected:
        raise Stopped("страница или поле изменились, повтори запрос")
    pattern = guided_uia._pattern(el, "edit")
    guard()
    return field, el, pattern


def prepare(window, entry, guard):
    try:
        field, _, _ = _read(window, entry.label, guard)
        return field
    except Stopped:
        raise
    except Exception:  # noqa: BLE001 — не раскрывать ошибки страницы или COM
        raise Stopped("браузер не подтвердил доступность поля") from None


def _empty(el, pattern):
    if el.CurrentIsPassword or pattern.CurrentIsReadOnly or pattern.CurrentValue != "":
        raise Stopped("поле защищено или уже заполнено, заменять текст не буду")


def fill(window, entry, field, guard):
    """Фокус и SetValue максимум по одному разу, повторяются только проверки."""
    try:
        _, el, pattern = _read(window, entry.label, guard, field)
        _empty(el, pattern)
        if not el.CurrentHasKeyboardFocus:
            el.SetFocus()
        for attempt in range(4):
            if attempt:
                time.sleep(.12)
            _, el, pattern = _read(window, entry.label, guard, field)
            _empty(el, pattern)
            if el.CurrentHasKeyboardFocus:
                break
        else:
            raise Stopped("не удалось подтвердить фокус в нужном поле")
        pattern.SetValue(entry.text)
        for _ in range(3):
            time.sleep(.15)
            _, el, pattern = _read(window, entry.label, guard, field)
            if el.CurrentIsPassword or not el.CurrentHasKeyboardFocus:
                raise Stopped("после ввода изменилось поле или фокус, проверь результат вручную")
            if pattern.CurrentValue == entry.text:
                guard()
                return
        raise Stopped("не удалось подтвердить введённый текст, проверь поле вручную")
    except Stopped:
        raise
    except Exception:  # noqa: BLE001 — не повторять действие после ошибки провайдера
        raise Stopped("браузер не подтвердил действие, проверь поле вручную") from None
