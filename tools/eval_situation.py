"""Offline bridge timing. Never execute commands or contact a remote model."""
import asyncio
import os
import statistics
import sys
import tempfile
import time
from contextlib import chdir
from pathlib import Path
from unittest.mock import patch

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))


async def run():
    def offline(event, args):
        if event in {"socket.connect", "socket.getaddrinfo", "socket.sendto"}:
            raise RuntimeError("offline test")

    sys.addaudithook(offline)
    from memory import db
    from modules import chat_log, game_sessions, state
    from sakura_core import bridge, llm, prompt
    from sakura_core.session import Session
    from sakura_core.dialog_context import DialogTurn
    from sakura_core.nlu import IntentParse
    from sakura_core.router import Router

    calls = 0

    async def predict(text, catalog, context):
        nonlocal calls
        calls += 1
        llm._intent_context_block(context)
        return IntentParse(chat=True, confidence=.99, topic="t1" if context.get("topics") else "new")

    async def execute(decision, **kwargs):
        return bool(decision.action), None

    state.set_device_track("pc", {"title": "Signal", "status": "playing"})
    state.record_active_window("pc", "YouTube")
    game_sessions.set_game_state("pc", {"game_name": "SnowRunner", "summary": "В пути"})
    data = {"active_window": "SnowRunner", "context": ["Видео на паузе"]}
    conn = db._conn()
    learning = (Path(__file__).resolve().parents[1] / "memory" / "experience.py").exists()
    if learning:
        from memory import experience
        experience.warm()
    with conn:
        conn.executemany("INSERT INTO master_memory(category,text) VALUES ('facts',?)",
                         [(f"Заметка номер {i}",) for i in range(349)] + [("Телескоп Сириус",)])
    for i in range(4):
        chat_log.append("user", "text", f"Тема номер {i}", device="pc")
    try:
        with patch.object(bridge, "execute_decision", execute), patch.object(db, "_embed_remote", return_value=None):
            bridge._router = Router(bridge._declarations, llm_parse=predict)
            for text, stage in (("следующий трек", "route"), ("Как называется мой телескоп?", "route"),
                                ("Как называется мой телескоп?", "prompt"),
                                ("Какая масса у Nexo?", "consistent"), ("Какая масса у Nexo?", "conflict"),
                                ("С чего начать?", "goal"), ("Почему?", "cause"),
                                ("Почему доставка остановилась?", "specific"),
                                ("Составь план поездки", "draft"),
                                ("Шаг 1 готов", "progress"), ("Что осталось по плану?", "status"),
                                ("Как настроить микрофон?", "experience"),
                                ("Отвечай кратко", "preference"),
                                ("Отвечай подробно", "change"), ("Шаг 1 готов", "step_change")):
                # Final stages include a full feedback store on builds that support it.
                if stage == "experience" and learning:
                    sample = [experience.Note(f"проект {n}", "prefer", "prefer", "таблицы")
                              for n in range(experience.LIMIT - 1)]
                    sample.append(experience.Note("микрофон настроить", "answer:gain",
                                                  "worked", "Проверить уровень входного сигнала"))
                    assert experience.save("pc", sample)
                elapsed = []
                handled_count = 0
                for i in range(151):
                    if stage == "change":
                        text = "Отвечай кратко" if i % 2 else "Отвечай подробно"
                    if stage == "step_change":
                        text = "Шаг 1 готов" if i % 2 else "Шаг 1 не удался"
                    bridge._router.session = Session()
                    if stage in ("consistent", "conflict"):
                        dialog = bridge._router.session.dialog
                        dialog.chat("pc", "У Nexo масса 5 кг.", "new", DialogTurn())
                        second = "8 кг" if stage == "conflict" else "5000 г"
                        dialog.chat("pc", f"У Nexo масса {second}.", "t1", DialogTurn())
                    elif stage in ("goal", "cause", "specific"):
                        dialog = bridge._router.session.dialog
                        dialog.chat("pc", "Хочу получить посылку, но без доплаты.", "new", DialogTurn())
                        if stage != "goal":
                            dialog.chat("pc", "Платёж задержался, потому что банк закрыт.", "t1", DialogTurn())
                            dialog.chat("pc", "Доставка остановилась, потому что платёж задержался.", "t1", DialogTurn())
                    elif stage in ("progress", "status", "step_change"):
                        dialog = bridge._router.session.dialog
                        previous = DialogTurn()
                        if hasattr(dialog, "manage_plan"):
                            from sakura_core.planning import interpret
                            request = "Составь план поездки"
                            dialog.manage_plan("pc", request, interpret(request), previous)
                        else:
                            dialog.chat("pc", "Составь план поездки", "new", previous)
                        previous.remember("1. Уточнить даты\n2. Сравнить маршруты\n3. Проверить билеты")
                    turn = DialogTurn()
                    start = time.perf_counter()
                    handled = await bridge.v3_fast_path(
                        text, data=data, device_ws=None, device_id="pc", source="pc",
                        register_command=None, turn=turn)
                    if stage == "prompt":
                        snapshot = getattr(turn, "situation", None)
                        kw = {"situation": snapshot} if snapshot else {}
                        system = await prompt._build_system(query=text, profile="light", channel="voice", **kw)
                        assert "Сириус" in system
                    elapsed.append((time.perf_counter() - start) * 1000)
                    if stage in ("goal", "cause", "specific") and hasattr(dialog.current("pc"), "purpose"):
                        assert ("suggest_next_step" if stage == "goal" else "reported_path") in turn.hint
                    handled_count += int(handled)
                    if stage == "experience" and learning:
                        assert "уровень входного сигнала" in turn.hint and not handled
                    elif stage in ("preference", "change") and learning:
                        assert handled and not calls
                    elif stage in ("status", "progress", "step_change") and hasattr(dialog, "manage_plan"):
                        assert handled and not calls
                    elif stage != "conflict":
                        assert handled == (text == "следующий трек")
                print(text, stage, f"cold={elapsed[0]:.3f} median={statistics.median(elapsed[1:]):.3f} "
                      f"p95={sorted(elapsed[1:])[142]:.3f} ms, classifier={calls} handled={handled_count}")
                calls = 0
    finally:
        db.close()
        chat_log.close()


if __name__ == "__main__":
    with tempfile.TemporaryDirectory(prefix="sakura-turn-") as tmp, chdir(tmp):
        os.environ.update(PYTHON_DOTENV_DISABLED="1", MASTER_ID="123456789",
                          TELEGRAM_TOKEN="123456789:offline", GEMINI_KEY_1="offline",
                          WS_SECRET="offline-test-only", MEMORY_DB_PATH="memory/test.db",
                          CHAT_DB_PATH="memory/chat.db", SECURE_DIR="memory/secure",
                          PERSONA_DIR="memory/persona", BROWSER_AGENT="0", COMPUTER_USE="0")
        Path("memory").mkdir()
        asyncio.run(run())
