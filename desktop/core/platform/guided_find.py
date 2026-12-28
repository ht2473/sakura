"""Локальный поиск в текущем документе Windows через UIA TextPattern."""
from __future__ import annotations

import re
import time
from dataclasses import dataclass

from desktop.core.platform import guided_windows, uia
from desktop.core.platform.guided_uia import Stopped

_VERB = r"\b(?P<verb>найди(?: и выдели)?|покажи|выдели) (?:мне )?"
_AREA = r"(?:на (?:(?:этой|текущей|открытой) )?странице|в (?:(?:этом|текущем|открытом) )?документе)\b"
_REQUEST = re.compile(_VERB + _AREA, re.I)
_REVERSED = re.compile(_VERB + r"(?P<query>.+?) +" + _AREA + r"$", re.I)
_ORDINALS = {"первое": 1, "второе": 2, "третье": 3, "последнее": -1}
_ORDER = (r"(?:(?:первое|второе|третье|последнее) (?:совпадение|вхождение|упоминание)"
          r"|(?:совпадение|вхождение|упоминание) (?:номер )?\d+)")
_QUOTE = re.compile(r'«([^«»]+)»|„([^„“]+)“|"([^"]+)"')


@dataclass(frozen=True)
class Search:
    text: str
    index: int
    select: bool
    destination: guided_windows.Destination | None = None

    @property
    def description(self):
        order = "последнее совпадение" if self.index == -1 else f"совпадение №{self.index}"
        verb = "Найти и выделить" if self.select else "Показать"
        return f"{verb} {order} для «{self.text}»"


def parse(goal):
    """Некорректная локальная просьба не должна переходить к отправке кадров."""
    goal = goal.lstrip(" :—–-").rstrip(".!")
    request = _REQUEST.search(goal) or _REVERSED.search(goal)
    if not request:
        return None
    prefix = goal[:request.start()].strip()
    destination = None
    if prefix:
        m = (re.fullmatch(r"(?:перейди|переключись) (?:в|на) (.+?)(?:,? (?:и|затем)|,)", prefix, re.I)
             or re.fullmatch(r"в (.+?),?", prefix, re.I))
        if not m:
            raise Stopped("укажи только поиск на странице или переход в одно окно перед поиском")
        route = guided_windows.route("в " + m[1])
        if len(route) != 1 or route[0].label != m[1] or route[0].launch:
            raise Stopped("укажи одно открытое приложение или точный заголовок окна")
        destination = route[0]
    query = (request.groupdict().get("query") or goal[request.end():]).strip(" :")
    order = None
    if m := re.match(r"(" + _ORDER + r")[:,]? +", query, re.I):
        order = m[1]
        query = query[m.end():]
    elif m := re.search(r",? +(" + _ORDER + r")$", query, re.I):
        order = m[1]
        query = query[:m.start()]
    index = 1
    if order:
        first, *rest = order.casefold().split()
        index = _ORDINALS[first] if first in _ORDINALS else int(rest[-1])
    query = re.sub(r"^(?:слово|фразу|текст) +", "", query, flags=re.I)
    if quoted := _QUOTE.fullmatch(query):
        query = next(value for value in quoted.groups() if value)
    elif re.search(r'["«»„“]|\b(?:затем|потом|и (?:отправь|покажи|открой|нажми))\b', query, re.I):
        raise Stopped("возьми в кавычки только фразу, которую нужно найти")
    if not query.strip() or len(query) > 120 or (index != -1 and not 1 <= index <= 20):
        raise Stopped("нужна фраза до 120 символов и совпадение от 1 до 20 или последнее")
    return Search(query, index, "выдели" in request["verb"].casefold(), destination)


def _document(window):
    client = uia.client()
    condition = client.CreatePropertyCondition(30003, 50030)  # Document
    if window.process == "notepad.exe":
        condition = client.CreateOrCondition(condition, client.CreatePropertyCondition(30003, 50004))
    docs = client.ElementFromHandle(window.hwnd).FindAll(4, condition)
    if docs.Length > 32:
        raise Stopped("слишком много областей документа, открой одну страницу отдельно")
    doc = None
    for i in range(docs.Length):
        el = docs.GetElement(i)
        if el.CurrentIsOffscreen:
            continue
        if el.CurrentIsPassword or not el.CurrentIsEnabled:
            raise Stopped("защищённая или недоступная область документа")
        if doc is not None:
            raise Stopped("вижу несколько документов в окне, открой нужный отдельно")
        doc = el
    if doc is None:
        return None
    pattern = uia._pattern(doc, 10014, uia._gen().IUIAutomationTextPattern)
    if not pattern:
        raise Stopped("приложение не поддерживает поиск через UI Automation")
    return doc, pattern


def _find(pattern, search, guard):
    remaining = pattern.DocumentRange.Clone()
    for number in range(abs(search.index)):
        guard()
        match = remaining.FindText(search.text, search.index == -1, True)
        if not match:
            return None
        # Начало следующего поиска с конца совпадения. Не учитываем перекрытия.
        if remaining.CompareEndpoints(0, match, 1) >= 0:
            raise Stopped("приложение не подтвердило границы совпадения")
        if number + 1 < abs(search.index):
            remaining.MoveEndpointByRange(0, match, 1)
    return match


def _visible(doc, match):
    rect = doc.CurrentBoundingRectangle
    coords = match.GetBoundingRectangles()
    if not coords or len(coords) % 4 or rect.right <= rect.left or rect.bottom <= rect.top:
        return False
    for i in range(0, len(coords), 4):
        x, y, width, height = coords[i:i + 4]
        if (width > 0 and height > 0 and x < rect.right and y < rect.bottom
                and x + width > rect.left and y + height > rect.top):
            return True
    return False


def _read(window, search, guard, *, visible=False, selected=False):
    """Провайдер может пересоздать документ. Восстанавливаем диапазон по запросу, без повтора действия."""
    reason = "не удалось проверить документ через UI Automation"
    for attempt in range(3):
        if attempt:
            time.sleep(.15)
        guard()
        try:
            page = _document(window)
            if not page:
                reason = "нет доступного документа в активном окне"
                continue
            doc, pattern = page
            if search.select and not pattern.SupportedTextSelection:
                raise Stopped("здесь нельзя выделить текст, попробуй поиск без выделения")
            hit = _find(pattern, search, guard)
            if not hit:
                reason = "не нашла запрошенное совпадение в доступном тексте документа"
                continue
            enclosing = hit.GetEnclosingElement()
            if not enclosing or enclosing.CurrentIsPassword:
                raise Stopped("нельзя проверить безопасность найденной области")
            # Не читаем соседний текст или весь документ. UIA считает длину в единицах UTF-16.
            if hit.GetText(len(search.text.encode("utf-16-le")) // 2).casefold() != search.text.casefold():
                reason = "найденный фрагмент изменился"
                continue
            shown = _visible(doc, hit)
            if visible and not shown:
                reason = "не подтвердила видимость совпадения после прокрутки"
                continue
            if selected:
                selection = pattern.GetSelection()
                if selection.Length != 1 or not selection.GetElement(0).Compare(hit):
                    reason = "приложение не подтвердило выделение нужного фрагмента"
                    continue
            guard()
            return hit, shown
        except Stopped:
            raise
        except Exception:  # noqa: BLE001 — провайдер заменил элементы или не отдал диапазон
            reason = "не удалось обновить диапазон текста в документе"
    raise Stopped(reason)


def navigate(window, search, guard):
    try:
        hit, shown = _read(window, search, guard)
        if not shown:
            hit.ScrollIntoView(True)
            hit, _ = _read(window, search, guard, visible=True)
        if search.select:
            hit.Select()
            _read(window, search, guard, visible=True, selected=True)
    except Stopped:
        raise
    except Exception:  # noqa: BLE001 — не повторять прокрутку или выделение при неопределённом исходе
        raise Stopped("не смогла подтвердить действие в документе, проверь окно") from None
    return "Показала и выделила нужное совпадение." if search.select else "Нужное совпадение видно в окне."
