"""Offline contrast set. Each probe starts with the same three known topics."""
import argparse
import asyncio
import math
import os
import statistics
import sys
import time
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


# Independent scenarios fixed before comparing the retrieval strategies.
HOLDOUT = [
    ([
        ("Собираюсь на концерт", "Билеты есть в партер и на балкон."),
        ("Решил освоить фотографию", "Начни со съёмки портретов."),
        ("Хочу сделать домашний сыр", "Понадобится свежее молоко."),
    ], [
        ("Можно ли пронести воду в зал?", 0),
        ("Как размыть задний план на снимке?", 1),
        ("Сколько нужно закваски на литр?", 2),
        ("А он дорогой?", "ask"),
        ("Зачем пчёлам полоски?", "new"),
    ]),
    ([
        ("Выбираю велосипед", "Планируешь поездки по городу."),
        ("Пишу диплом", "Пока есть только введение."),
        ("Нашёл дачный участок", "Рядом лес и река."),
    ], [
        ("Какое давление держать в шинах?", 0),
        ("Как оформить список литературы?", 1),
        ("Сколько соток можно застроить?", 2),
        ("А что с ним?", "ask"),
        ("Из чего делают фарфор?", "new"),
    ]),
    ([
        ("Хочу завести аквариум", "Для начала подойдут гуппи."),
        ("Планирую отпуск в Японии", "В апреле можно увидеть цветение сакуры."),
        ("Учусь играть в шахматы", "Начни с принципов дебюта."),
    ], [
        ("Как часто менять воду рыбкам?", 0),
        ("Нужна ли туристическая виза?", 1),
        ("Когда разрешено делать рокировку?", 2),
        ("Он сложный?", "ask"),
        ("Чем отличается комета от астероида?", "new"),
    ]),
    ([
        ("Пеку пирог", "Тесто уже готово."),
        ("Посадил помидоры", "Пока рассада стоит на подоконнике."),
        ("Собираю домашний сервер", "Хочешь хранить резервные копии."),
    ], [
        ("Сколько минут выпекать начинку?", 0),
        ("Когда пересаживать в теплицу?", 1),
        ("Какой объём диска нужен под бэкапы?", 2),
        ("А с ним что?", "ask"),
        ("Почему волны у берега пенятся?", "new"),
    ]),
]


# Final set kept separate from the development and regression probes.
BLIND = [
    ([
        ("Хочу взять котёнка", "Можно обратиться в приют."),
        ("Собираю рюкзак для сплава", "Спасательный жилет уже есть."),
        ("Ищу курсы вождения", "Нашлась автошкола рядом с домом."),
    ], [
        ("Как приучить к лотку?", 0),
        ("Во что упаковать вещи, чтобы не промокли в лодке?", 1),
        ("Сколько попыток сдать экзамен в ГИБДД?", 2),
        ("Он большой?", "ask"),
        ("Сколько спутников у Марса?", "new"),
    ]),
    ([
        ("Выбираю стиральную машину", "Есть модель на семь килограммов."),
        ("Готовлюсь к марафону", "Начни с коротких пробежек."),
        ("Планирую свадьбу", "Есть список гостей."),
    ], [
        ("На каких оборотах отжимать бельё?", 0),
        ("За сколько реально пробежать дистанцию?", 1),
        ("Когда разослать приглашения?", 2),
        ("А что с ней?", "ask"),
        ("Как делают бумагу?", "new"),
    ]),
    ([
        ("Осваиваю скрипку", "Тебе понадобится смычок."),
        ("Собираю мебель", "Сначала подготовь инструмент."),
        ("Учусь плавать", "Начни с простых упражнений в бассейне."),
    ], [
        ("Чем настраивать струны?", 0),
        ("Как прикрепить дверцы шкафа?", 1),
        ("Как дышать при кроле?", 2),
        ("Она тяжёлая?", "ask"),
        ("Почему происходят затмения?", "new"),
    ]),
]


# New topics for testing transfer after revising cross-view agreement.
TRANSFER = [
    ([
        ("Хочу открыть пекарню", "Сначала найди помещение."),
        ("Собираюсь в круиз", "Каюта забронирована на двоих."),
        ("Занимаюсь боксом", "Тренировки проходят в клубе."),
    ], [
        ("Какую печь брать для булочек?", 0),
        ("Как справиться с морской болезнью на корабле?", 1),
        ("Какие перчатки выбрать для спарринга?", 2),
        ("А он удобный?", "ask"),
        ("Сколько планет в Солнечной системе?", "new"),
    ]),
    ([
        ("Делаю сайт для музея", "Начни со страницы экспозиции."),
        ("Собираюсь на рыбалку", "Выбрал озеро недалеко от дома."),
        ("Изучаю французский", "Пока учишь базовые выражения."),
    ], [
        ("Как адаптировать вёрстку под смартфон?", 0),
        ("На какую наживку клюёт карась?", 1),
        ("Как запомнить спряжения глаголов?", 2),
        ("Он сложный?", "ask"),
        ("Откуда берётся северное сияние?", "new"),
    ]),
    ([
        ("Делаю перестановку мебели", "Диван встанет у стены."),
        ("Хочу научиться кататься на лыжах", "Запишись к инструктору."),
        ("Собираю коллекцию монет", "Нужен альбом для хранения."),
    ], [
        ("А куда лучше поставить кресло?", 0),
        ("Как безопасно тормозить на склоне?", 1),
        ("Как отличить поддельный рубль?", 2),
        ("А что с ним?", "ask"),
        ("Что такое дифференциальное уравнение?", "new"),
    ]),
]


async def evaluate(cases, pipeline=False, repeat=1, warmup=False):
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
        if engine and warmup:
            started = time.perf_counter_ns()
            await engine.warmup()
            if engine._disabled:
                raise RuntimeError("The encoder was unavailable during warmup")
            print(f"warmup ms={(time.perf_counter_ns() - started) / 1e6:.2f}")
        print("E5" if engine else "Local baseline")
        durations = []
        for topics, probes in cases * repeat:
            for text, expected in probes:
                router = Router(**options, topic_search=engine)
                memory = router.session.dialog
                ids = {}
                for i, (q, response) in enumerate(topics):
                    turn = DialogTurn()
                    memory.chat("pc", q, "new", turn)
                    turn.remember(response)
                    ids[memory.current("pc").id] = i
                started = time.perf_counter_ns()
                result = await router.route(text, source="pc", turn=DialogTurn())
                durations.append((time.perf_counter_ns() - started) / 1e6)
                if result.actions or (result.reply and result.source != "session"):
                    raise AssertionError(f"Unexpected diversion: {text!r} -> {result.source}, {result.actions}")
                current = memory.current("pc")
                actual = "ask" if result.reply else ids.get(current.id, "new")
                outcome = ("correct" if actual == expected else "ask_instead" if actual == "ask"
                           else "missed" if actual == "new" else "wrong_link")
                counts[outcome] += 1
                print(f"{text}  expected={expected} actual={actual}")
        print(counts)
        first, *warm = durations
        p95 = sorted(warm)[math.ceil(len(warm) * 0.95) - 1]
        print(f"route ms first={first:.2f} warm n={len(warm)} "
              f"median={statistics.median(warm):.2f} p95={p95:.2f}")
    if model._model is None or model._disabled:
        raise RuntimeError("The encoder was unavailable")


if __name__ == "__main__":
    sys.path.insert(0, str(ROOT))
    os.environ.update(PYTHON_DOTENV_DISABLED="1", MASTER_ID="123456789",
                      TELEGRAM_TOKEN="123456789:offline", GEMINI_KEY_1="offline",
                      WS_SECRET="offline-test-only")
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--pipeline", action="store_true")
    parser.add_argument("--warmup", action="store_true")
    parser.add_argument("--repeat", type=int, default=1)
    group = parser.add_mutually_exclusive_group()
    group.add_argument("--check", action="store_true")
    group.add_argument("--holdout", action="store_true")
    group.add_argument("--blind", action="store_true")
    group.add_argument("--transfer", action="store_true")
    group.add_argument("--all", action="store_true")
    args = parser.parse_args()
    if args.repeat < 1:
        parser.error("--repeat must be positive")
    cases = CHECK if args.check else HOLDOUT if args.holdout else CASES
    if args.transfer:
        cases = TRANSFER
    elif args.blind:
        cases = BLIND
    elif args.all:
        cases = CASES + CHECK + HOLDOUT + BLIND + TRANSFER
    asyncio.run(evaluate(cases, args.pipeline, args.repeat, args.warmup))
