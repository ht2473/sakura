"""Видимые подтверждения опасных действий: окно спрашивает «Разрешить?», ответ — ядру.

Опасное действие (confirm в реестре) пришло без confirmed: true — ядро показывает запрос в окне
(событие confirm_request) и ждёт ответа до TIMEOUT_S; нет ответа — отказ. Текст запроса описывает
действие. Для computer.type предложенная замена видна в локальном подтверждении.
"""
import asyncio
import itertools
import time

TIMEOUT_S = 60.0

LABELS = {
    "computer.tabs": lambda a: (f"Найти вкладки по названию «{a}» в окнах браузера на этом ПК? "
                                 "Без снимков. Вернись в текущее окно за 8 секунд."),
    "computer.find": lambda a: (f"{a}? Поиск на ПК, без снимков. Вернись в это окно за 8 секунд."),
    "computer.fill": lambda a: (f"Выбрать пустое поле {a}? Без снимков и нажатия Enter. "
                                "Сайт может сразу получить текст. Проверь страницу и вернись в окно за 8 секунд."),
    "computer.find_switch": lambda a: (f"Перейти в окно {a} для локального поиска без снимков? "
                                       "Сначала вернись в исходное окно за 8 секунд."),
    "computer.find_restore": lambda a: (f"Восстановить окно {a} для локального поиска без снимков? "
                                        "Сначала вернись в исходное окно за 8 секунд."),
    "computer.start": lambda a: f"Разрешить отправку снимков окна модели для задачи «{a}»? Вернись в окно за 8 секунд.",
    "computer.switch": lambda a: (f"Перейти в окно {a} и разрешить отправку его снимков модели до конца задачи? "
                                   "Сначала вернись в исходное окно. Если Windows запретит переход, "
                                   "выбери указанное окно вручную за 8 секунд."),
    "computer.restore": lambda a: (f"Восстановить свёрнутое окно {a} и разрешить отправку его снимков модели? "
                                   "Сначала вернись в исходное окно. Если Windows не переключит фокус, "
                                   "выбери указанное окно вручную за 8 секунд."),
    "computer.launch": lambda a: (f"Запустить приложение {a} без параметров? Возможен возврат к прошлой сессии. "
                                  "Для снимков спрошу отдельно. Вернись в исходное окно за 8 секунд."),
    "computer.opened": lambda a: (f"Приложение запущено. Разрешить отправку модели снимков окна {a}? "
                                  "После подтверждения вернись в это окно за 8 секунд."),
    "computer.click": lambda a: f"Нажать «{a}»? После подтверждения вернись в окно за 8 секунд.",
    "computer.element": lambda a: f"{a}. Разрешить это действие? Вернись в окно за 8 секунд.",
    "computer.type": lambda a: (f"Заменить содержимое поля «{a.partition('|')[0]}» на «{a.partition('|')[2]}»? "
                                "Вернись в окно за 8 секунд."),
    "power.sleep": lambda a: "Перевести компьютер в спящий режим",
    "process.kill": lambda a: f"Завершить процесс {a}",
    "net.wifi": lambda a: f"Wi-Fi: {'включить' if a.strip().lower() in ('on', 'вкл') else 'выключить'}",
    "files.move": lambda a: "Переместить файл: " + " → ".join(p.strip() for p in a.split("|")),
    "files.delete": lambda a: f"Удалить в корзину: {a}",
}


def label(action: str, arg: str) -> str:
    fn = LABELS.get(action)
    return fn(arg or "") if fn else f"Выполнить {action}"


class Confirmations:
    def __init__(self, emit, clock=time.time, timeout=TIMEOUT_S):
        self._emit = emit
        self._clock = clock
        self._timeout = timeout
        self._ids = itertools.count(1)
        self._pending: dict[str, dict] = {}

    def pending(self) -> list[dict]:
        return [{k: v for k, v in p.items() if k != "future"} for p in self._pending.values()]

    async def ask(self, action: str, arg: str) -> bool:
        return await self._request(action, label(action, arg)) is True

    async def choose_tab(self, options: list[dict]) -> int | None:
        if not 1 <= len(options) <= 12:
            return None
        return await self._request("computer.choose_tab",
                                   "Выбери открытую вкладку. После подтверждения вернись в исходное окно "
                                   "за 8 секунд. Названия остаются на ПК.", options)

    async def _request(self, action, text, options=None):
        cid = f"c{next(self._ids)}"
        fut = asyncio.get_running_loop().create_future()
        item = {"id": cid, "action": action, "label": text, "ts": self._clock(),
                "expires": self._clock() + self._timeout, "future": fut}
        if options is not None:
            item["options"] = options
        self._pending[cid] = item
        self._emit("confirm_request", **{k: v for k, v in item.items() if k != "future"})
        try:
            return await asyncio.wait_for(fut, self._timeout)
        except asyncio.TimeoutError:
            return None
        finally:
            self._pending.pop(cid, None)
            self._emit("confirm_done", id=cid)

    def answer(self, cid: str, yes: bool, choice=None) -> bool:
        item = self._pending.get(cid)
        if item is None or item["future"].done():
            return False
        if "options" in item:
            if yes and (type(choice) is not int or not 0 <= choice < len(item["options"])):
                return False
            item["future"].set_result(choice if yes is True else None)
        else:
            if choice is not None:
                return False
            item["future"].set_result(yes is True)
        return True
