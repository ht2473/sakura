"""UI Automation для одного одобренного окна. Дерево и значения полей остаются на ПК."""
from __future__ import annotations

import re
import time
from dataclasses import dataclass

from desktop.core.platform import uia

# UIA_ControlTypePropertyId. Не разрешаем Invoke у произвольных Custom/Document.
ROLES = {50000: "button", 50002: "check", 50004: "edit", 50005: "link",
         50007: "item", 50011: "menu", 50013: "radio", 50019: "tab", 50024: "tree"}
LABELS = {"button": "Кнопка", "link": "Ссылка", "tab": "Вкладка", "item": "Пункт списка",
          "tree": "Выбрать узел дерева", "expand": "Раскрыть узел", "collapse": "Свернуть узел",
          "radio": "Выбрать вариант",
          "menu": "Пункт меню", "edit": "Поле", "check": "Включить флажок", "uncheck": "Снять флажок"}
SELECTION = {"tab", "item", "radio", "tree"}
TREE_STATE = {"expand": 1, "collapse": 0}


class Stopped(Exception):
    """Причина остановки для владельца, без имён элементов и текста полей."""


@dataclass(frozen=True)
class Target:
    role: str
    name: str

    @classmethod
    def parse(cls, raw, *, typing):
        raw = raw.strip()
        role = "edit" if typing else ""
        if raw.startswith("["):
            m = re.fullmatch(r"\[([a-z]+)\] +(.+)", raw, re.I)
            if not m or m[1].lower() not in LABELS or (m[1].lower() == "edit") != typing:
                raise Stopped("неподходящая роль элемента")
            role, raw = m[1].lower(), m[2].strip()
        if not raw or raw.startswith("["):
            raise Stopped("нужна точная подпись элемента")
        return cls(role, raw)

    @property
    def label(self):
        return f"{LABELS[self.role]} «{self.name}»"


def has_password(hwnd, *, include_hidden=False):
    """Защита кадра и при фокусе в другом поле формы авторизации."""
    try:
        client = uia.client()
        password = client.CreatePropertyCondition(30019, True)  # IsPassword
        if not include_hidden:
            visible = client.CreatePropertyCondition(30022, False)  # IsOffscreen
            password = client.CreateAndCondition(visible, password)
        return bool(client.ElementFromHandle(hwnd).FindFirst(4, password))
    except Exception:  # noqa: BLE001 — даже при ошибке COM не снимаем окно
        raise Stopped("не удалось проверить окно на наличие защищённых полей") from None


def _elements(hwnd):
    client = uia.client()
    root = client.ElementFromHandle(hwnd)
    condition = None
    for role in ROLES:
        part = client.CreatePropertyCondition(30003, role)
        condition = part if condition is None else client.CreateOrCondition(condition, part)
    controls = root.FindAll(4, condition)  # TreeScope_Descendants
    if controls.Length > uia._SCAN_LIMIT:
        raise Stopped("слишком много элементов, сузь область поиска на ПК")
    for i in range(controls.Length):
        yield controls.GetElement(i)


def _match(el, target):
    if el.CurrentIsOffscreen or el.CurrentIsPassword:
        return None
    role = ROLES.get(el.CurrentControlType)
    wanted = {"uncheck": "check", "expand": "tree", "collapse": "tree"}.get(target.role, target.role)
    if not role or (wanted and role != wanted):
        return None
    name = el.CurrentName or ""
    if not name and role == "edit":
        label = el.CurrentLabeledBy
        if label and not label.CurrentIsOffscreen and not label.CurrentIsPassword:
            name = label.CurrentName or ""
    if not name.isprintable() or name.strip().casefold() != target.name.casefold():
        return None
    rect = el.CurrentBoundingRectangle
    if rect.right <= rect.left or rect.bottom <= rect.top:
        raise Stopped("у элемента нет видимой области")
    return Target(target.role or role, name.strip())


def _unique(hwnd, target):
    found = None
    for el in _elements(hwnd):
        actual = _match(el, target)
        if actual is None:
            continue
        if found is not None:
            raise Stopped("несколько элементов с такой подписью, уточни роль или выбери вручную")
        found = (actual, el)
    if not found:
        return None
    actual, el = found
    if not target.role and actual.role in ("edit", "check"):
        raise Stopped("для поля укажи ввод текста, для флажка — включить или снять")
    if not target.role and actual.role in ("radio", "tree"):
        raise Stopped("для переключателя или узла дерева укажи роль и нужное действие")
    if not el.CurrentIsEnabled:
        raise Stopped("элемент сейчас недоступен")
    return found


def _pattern(el, role):
    g = uia._gen()
    if role == "edit":
        pattern = uia._pattern(el, uia._VALUE, g.IUIAutomationValuePattern)
        if pattern and pattern.CurrentIsReadOnly:
            raise Stopped("поле только для чтения")
    elif role in ("check", "uncheck"):
        pattern = uia._pattern(el, uia._TOGGLE, g.IUIAutomationTogglePattern)
    elif role in TREE_STATE:
        pattern = uia._pattern(el, 10005, g.IUIAutomationExpandCollapsePattern)
    elif role in SELECTION:
        pattern = uia._pattern(el, uia._SELECTION_ITEM, g.IUIAutomationSelectionItemPattern)
    else:
        pattern = uia._pattern(el, uia._INVOKE, g.IUIAutomationInvokePattern)
    if not pattern:
        raise Stopped("приложение не поддерживает это действие через UI Automation")
    return pattern


def _read(hwnd, target, guard):
    """COM-ссылки действуют лишь в текущем потоке. Повторяем только чтение."""
    for attempt in range(2):
        if attempt:
            time.sleep(.15)
        guard()
        try:
            found = _unique(hwnd, target)
            if found:
                actual, el = found
                return actual, el, _pattern(el, actual.role)
        except Stopped:
            raise
        except Exception:  # noqa: BLE001 — перестроение дерева или ошибка провайдера
            if attempt:
                raise Stopped("не удалось проверить элементы окна") from None
    raise Stopped("не нашла видимый элемент с точной подписью и ролью")


def prepare(hwnd, target, guard):
    """В другое задание рабочего потока передаём только одобренную подпись и роль."""
    actual, _, _ = _read(hwnd, target, guard)
    guard()
    return actual


def _verified(hwnd, target, guard, text):
    for attempt in range(4):
        if attempt:
            time.sleep(.14)
        guard()
        try:
            found = _unique(hwnd, target)
            if not found:
                continue
            actual, el = found
            pat = _pattern(el, actual.role)
            guard()
            if actual != target or _match(el, target) != target:
                raise Stopped("элемент изменился при проверке результата")
            if target.role == "edit":
                if pat.CurrentValue == text:
                    return "текст проверен"
            elif target.role in ("check", "uncheck"):
                if pat.CurrentToggleState == int(target.role == "check"):
                    return "флажок включён" if target.role == "check" else "флажок снят"
            elif target.role in TREE_STATE:
                if pat.CurrentExpandCollapseState == TREE_STATE[target.role]:
                    return "узел раскрыт" if target.role == "expand" else "узел свёрнут"
            elif pat.CurrentIsSelected:
                return "выбор проверен"
        except Stopped:
            raise
        except Exception:  # noqa: BLE001 — только повторная проверка, без повторного ввода
            continue
    raise Stopped("не удалось подтвердить результат, проверь окно вручную")


def perform(hwnd, target, guard, text=None):
    actual, el, pat = _read(hwnd, target, guard)
    role = actual.role
    if actual != target or not target.role:
        raise Stopped("элемент изменился после подтверждения")
    guard()
    if not el.CurrentIsEnabled or _match(el, actual) != target:
        raise Stopped("элемент больше недоступен")
    if role in ("check", "uncheck"):
        state = pat.CurrentToggleState
        if state not in (0, 1):
            raise Stopped("неопределённое состояние флажка, нужен ручной выбор")
        if state == int(role == "check"):
            raise Stopped("флажок уже в нужном состоянии, переключение не выполняла")
    if role in TREE_STATE:
        state = pat.CurrentExpandCollapseState
        if state not in (0, 1):
            raise Stopped("не удалось определить состояние ветки дерева")
        if state == TREE_STATE[role]:
            raise Stopped("узел дерева уже в нужном состоянии")
    if role in SELECTION and pat.CurrentIsSelected:
        raise Stopped("этот элемент уже выбран, повторный выбор не выполняла")
    guard()
    try:
        if role == "edit":
            pat.SetValue(text)
        elif role in SELECTION:
            pat.Select()
        elif role == "expand":
            pat.Expand()
        elif role == "collapse":
            pat.Collapse()
        elif role in ("check", "uncheck"):
            pat.Toggle()
        else:
            pat.Invoke()
            return None  # успех нужно подтвердить изменением кадра
    except Exception:  # noqa: BLE001 — неизвестно, успело ли приложение выполнить действие
        raise Stopped("приложение не подтвердило действие, не повторяю") from None
    return _verified(hwnd, actual, guard, text)
