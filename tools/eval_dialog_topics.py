"""Offline contrast set. Each probe starts with the same three known topics."""
import asyncio
import os
import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]

# Expected answer: index into topics (zero based), "new" or "ask".
CASES = [
    ([
        ("Присматриваю щенка", "Подумай о лабрадоре."),
        ("Как испечь хлеб?", "Попробуй рецепт на закваске."),
        ("Ищу монитор для игр", "Есть вариант с диагональю 27 дюймов."),
    ], [
        ("Как часто его нужно выгуливать?", 0),
        ("Чем кормить в первые месяцы?", 0),
        ("А тесто сколько должно подниматься?", 1),
        ("При какой температуре ставить в духовку?", 1),
        ("Сколько герц он выдаёт?", 2),
        ("А битые пиксели как проверить?", 2),
        ("Сколько он стоит?", "ask"),
        ("Как добраться до Эрмитажа?", "new"),
    ]),
    ([
        ("Когда вылет в Тбилиси?", "Рейс в четверг в семь утра."),
        ("Хочу завести фикус", "Лучше поставить его рядом с окном."),
        ("Как мне научиться играть на гитаре?", "Начни с простых аккордов."),
    ], [
        ("Ручная кладь входит в тариф?", 0),
        ("За сколько открывается регистрация на борт?", 0),
        ("Листья желтеют, что делать?", 1),
        ("Зимой тоже поливать раз в неделю?", 1),
        ("Как правильно зажимать баррэ?", 2),
        ("А струны лучше нейлоновые?", 2),
        ("А с ним что?", "ask"),
        ("Почему ночью видно звёзды?", "new"),
    ]),
    ([
        ("Выбираю квартиру в центре", "Нашёлся вариант на пятом этаже."),
        ("Я начал бегать по утрам", "Первые тренировки делай короткими."),
        ("Помоги с базой данных", "Для этого проекта подойдёт PostgreSQL."),
    ], [
        ("А коммуналка входит в аренду?", 0),
        ("Дом с лифтом?", 0),
        ("В каком темпе преодолеть первые пять километров?", 1),
        ("Какие кроссовки брать для асфальта?", 1),
        ("Как ускорить запрос через индекс?", 2),
        ("Как настроить репликацию таблиц?", 2),
        ("Он надёжный?", "ask"),
        ("Где зимуют ласточки?", "new"),
    ]),
]


# Additional scenarios written after choosing the thresholds.
CHECK = [
    ([
        ("Планирую поход на Алтай", "Ночевать будем в палатке."),
        ("Пытаюсь выучить испанский", "Начни с простых диалогов."),
        ("Делаю ремонт в ванной", "Остановились на керамической плитке."),
    ], [
        ("А какой спальник брать в горы?", 0),
        ("Как тренировать произношение?", 1),
        ("Сколько будет стоить укладка за квадратный метр?", 2),
        ("Клей влагостойкий нужен?", 2),
        ("А с ним что?", "ask"),
        ("Кто написал Войну и мир?", "new"),
    ]),
    ([
        ("Ищу электрический самокат", "Присмотрись к Ninebot."),
        ("У меня кофемашина сломалась", "Возможно, засорился фильтр."),
        ("Хочу открыть интернет-магазин", "Можно начать с маркетплейса."),
    ], [
        ("А как далеко я уеду на одном заряде?", 0),
        ("По брусчатке он нормально едет?", 0),
        ("Как избавиться от накипи?", 1),
        ("Сколько процентов с каждой продажи берут?", 2),
        ("Он дорогой?", "ask"),
        ("Какая высота у Эвереста?", "new"),
    ]),
]


async def evaluate(cases, pipeline=False):
    from sakura_core.dialog_context import DialogTurn
    from sakura_core.router import Router
    from sakura_core.topic_search import TopicSearch

    options = {}
    if pipeline:
        from sakura_core import bridge
        from sakura_core.nlu import LlmUnavailable

        async def offline(*args):
            raise LlmUnavailable("offline evaluation")

        options = dict(declarations=bridge._declarations, conversation=bridge.conversation_layer.try_handle,
                       llm_parse=offline)
    else:
        options = dict(declarations=[])
    model = TopicSearch.installed()
    if model is None:
        raise SystemExit("Run python tools/install_dialog_model.py first")
    for engine in (None, model):
        counts = {"correct": 0, "ask_instead": 0, "missed": 0, "wrong_link": 0}
        print("E5" if engine else "Local baseline")
        for topics, probes in cases:
            for text, expected in probes:
                router = Router(**options, topic_search=engine)
                memory = router.session.dialog
                ids = {}
                for i, (q, response) in enumerate(topics):
                    turn = DialogTurn()
                    memory.chat("pc", q, "new", turn)
                    turn.remember(response)
                    ids[memory.current("pc").id] = i
                result = await router.route(text, source="pc", turn=DialogTurn())
                if result.actions or (result.reply and result.source != "session"):
                    raise AssertionError(f"Unexpected diversion: {text!r} -> {result.source}, {result.actions}")
                current = memory.current("pc")
                actual = "ask" if result.reply else ids.get(current.id, "new")
                outcome = ("correct" if actual == expected else "ask_instead" if actual == "ask"
                           else "missed" if actual == "new" else "wrong_link")
                counts[outcome] += 1
                print(f"{text}  expected={expected} actual={actual}")
        print(counts)
    if model._model is None or model._disabled:
        raise RuntimeError("The encoder was unavailable")


if __name__ == "__main__":
    sys.path.insert(0, str(ROOT))
    os.environ.update(PYTHON_DOTENV_DISABLED="1", MASTER_ID="123456789",
                      TELEGRAM_TOKEN="123456789:offline", GEMINI_KEY_1="offline",
                      WS_SECRET="offline-test-only")
    asyncio.run(evaluate(CHECK if "--check" in sys.argv else CASES, "--pipeline" in sys.argv))
