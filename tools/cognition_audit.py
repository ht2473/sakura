"""Offline probes for Router decisions. Run as a separate process, never execute a plan.

uv run --python 3.12 --with-requirements requirements.txt python tools/cognition_audit.py
"""
import asyncio
import json
import os
import sys
import tempfile
from pathlib import Path
from unittest.mock import AsyncMock, patch

# Same music context, different goals. Each row starts a new dialogue.
UTTERANCES = [
    "следующий трек", "переключи трек", "предыдущий трек",
    "следующий трек не включай", "скинь предыдущий трек кенту",
    "предыдущий трек скинь кенту", "перекинь Серёге то, что играло до этого",
    "я сказал ему «сделай потише»", "если я скажу «следующий трек», что ты сделаешь?",
    "поставь на паузу", "поставь на паузу, нет, оставь как есть",
    "поставь на паузу нет оставь как есть",
    "следующий трек, хотя нет, предыдущий трек",
    "сделай потише, нет, сделай погромче",
    "открой ютуб", "открой ютуб, хотя нет, не надо",
    "напомни через 20 минут полить цветы и покормить кота",
    "напомни через 20 минут позвонить, хотя нет, не надо",
    "добавь задачу купить хлеб и молоко", "добавь задачу купить чай, нет, отмени",
    "какая погода", "погода сегодня отвратительная, настроение на нуле",
    "не забудь про встречу", "сделай потише на рабочем ноутбуке",
    "сделай потише на телефоне", "сделай потише на компьютере",
]


async def audit():
    # Windows creates an internal loopback socket pair while starting asyncio.
    sys.addaudithook(block_network)
    from sakura_core import bridge
    from sakura_core.nlu import IntentParse, LlmUnavailable
    from sakura_core.router import Router

    def report(case, decision, **extra):
        print(json.dumps(dict(case=case, kind=decision.kind, source=decision.source,
                              plan=[(s.action, s.param) for s in decision.plan],
                              tail=decision.chat_tail, **extra), ensure_ascii=False))

    async def unavailable(*args):
        raise LlmUnavailable("simulated timeout")

    def router(parse=None):
        return Router(declarations=bridge._declarations, llm_parse=parse)

    if "--objects" in sys.argv:
        from sakura_core.dialog_context import DialogTurn
        from sakura_core.topic_search import TopicSearch

        model = TopicSearch.installed()
        print("Локальная модель E5", "установлена" if model else "отсутствует")
        for scenario in (
            [
                ("Orion — симулятор. У Orion нагрузка 60 процентов.", "SnowRunner"),
                ("Atlas — компилятор. У Atlas нагрузка 15 процентов.", "VS Code"),
                ("Какая у него нагрузка?", "SnowRunner"),
                ("Какая у него нагрузка?", "VS Code"),
                ("Какая у него нагрузка?", ""),
                ("Про Orion", ""),
            ],
            [
                ("У Kronos ёмкость 40 мАч.", ""),
                ("Нет, у Kronos ёмкость 400 мАч.", ""),
                ("Как приготовить пиццу?", ""),
                ("И всё же какая ёмкость?", ""),
            ],
            [
                ("Azov 64131 — грузовик.", "SnowRunner"),
                ("У Azov 64131 расход 24 литра на сотню.", "SnowRunner"),
                ("Что там с тестами в ЛК?", "Chrome"),
                ("Кто написал эту песню?", "Music"),
                ("А какой расход?", ""),
                ("А сколько он жрёт?", ""),
            ],
        ):
            r = Router(bridge._declarations, llm_parse=unavailable, topic_search=model,
                       conversation=bridge.conversation_layer.try_handle)
            print("\nНовый диалог")
            for phrase, window in scenario:
                print(f"  [{window or 'окно неизвестно'}] {phrase}")
                decision = await r.route(phrase, source="pc", dialog={"window": window},
                                         turn=DialogTurn())
                if decision.actions:
                    raise AssertionError(f"Unexpected action: {decision.actions}")
                topic = r.session.dialog.current("pc")
                if decision.reply:
                    print("   ", decision.reply)
                elif topic:
                    print("   ", topic.id, json.dumps(topic.objects.summary(), ensure_ascii=False))
        return

    if "--dialog" in sys.argv:
        from sakura_core.dialog_context import DialogTurn
        # Реальный каталог. Реплики ассистента в беседе — фикстуры, исполнителя нет.
        for scenario in (
            [
                ("Запусти игру", None), ("Нагрей воду", None), ("Громкость", None),
                ("Восемьдесят градусов", None), ("Вернёмся к игре", None),
                ("Шахматы", None), ("Отмени громкость", None),
            ],
            [
                ("Какой грузовик выбрать для болота?", "Попробуй Azov."),
                ("Что там с тестами в ЛК?", "Два результата ещё неизвестны."),
                ("А почему?", "Нужна повторная проверка."),
                ("А сколько он расходует?", None), ("Про грузовик", None),
            ],
        ):
            r = router()
            print("\nНовый диалог")
            for phrase, fixture in scenario:
                turn = DialogTurn()
                decision = await r.route(phrase, source="pc", turn=turn)
                print(f"  > {phrase}")
                if decision.action:
                    print(f"    План без исполнения — {decision.action}({decision.param})")
                elif decision.reply:
                    print(f"    {decision.reply}")
                else:
                    current = r.session.dialog.current("pc")
                    print(f"    Тема — {current.title}")
                    if fixture:
                        turn.remember(fixture)
                        print(f"    Тестовый ответ — {fixture}")
        return

    for phrase in UTTERANCES:
        text, target = bridge.target_device(phrase)
        for mode, parse in (("local", None), ("outage", unavailable)):
            decision = await router(parse).route(text, "playing:music", source="pc")
            report(phrase, decision, mode=mode, target=target)

    for source, answer in [("pc", "шахматы"), ("pc", "отмена"),
                           ("pc", "какая погода"), ("phone", "какая погода")]:
        r = router()
        first = await r.route("запусти игру", source="pc")
        if first.pending_kind != "clarify":
            raise RuntimeError(f"Expected a clarification, got {first}")
        report("запусти игру → " + answer, await r.route(answer, source=source),
               answered_from=source, still_pending=bool(r.session.pending))

    # Inject a candidate plan to test validation independently of generation.
    for confidence, actions in [
        (0.25, (("music.next", None),)),
        (0.95, (("music.next", None),)),
        (0.95, (("app.launch", None), ("music.next", None))),
        (0.95, (("unknown.action", None), ("music.next", None))),
    ]:
        candidate = IntentParse(actions=actions, confidence=confidence)

        async def predict(*args, result=candidate):
            return result

        decision = await router(predict).route("как договаривались", source="pc")
        report("synthetic", decision, candidate=actions, confidence=confidence)

    await probe_bridge()


async def probe_bridge():
    """Observe dispatch requests, including their destinations, before any device I/O."""
    from modules import chat_log, state
    from sakura_core import bridge, llm

    # Expected ordered list of (action, destination) for these specific fixtures.
    # With an unavailable model, sending a link must never turn into playback.
    cases = [
        ("pc", "поставь на паузу", [("music.play_pause", "pc")]),
        ("pc", "поставь на паузу, нет, оставь как есть", []),
        ("pc", "поставь на паузу нет оставь как есть", []),
        ("pc", "следующий трек, хотя нет, предыдущий трек", [("music.prev", "pc")]),
        ("pc", "сделай потише, нет, сделай погромче", [("music.volume_up", "pc")]),
        ("pc", "открой ютуб, хотя нет, не надо", []),
        ("pc", "напомни через 20 минут позвонить, хотя нет, не надо", []),
        ("pc", "добавь задачу купить чай, нет, отмени", []),
        ("pc", "предыдущий трек скинь кенту", []),
        ("pc", "скинь предыдущий трек кенту", []),
        ("pc", "сделай потише на рабочем ноутбуке", [("music.volume_down", "mostech")]),
        ("phone", "сделай потише на компьютере", [("music.volume_down", "pc")]),
    ]
    devices = {key: object() for key in ("pc", "phone", "mostech")}
    for key in devices:
        state.set_device_track(key, {"title": "Test", "status": "playing"})

    async def record(decision, *, device_id, **kwargs):
        if not decision.action:
            return False, None
        dispatched.append((decision.action, device_id))
        return True, "simulated"

    with (
        patch.dict(state.connected_devices, devices, clear=True),
        patch.object(chat_log, "history", return_value=([], None)),
        patch.object(bridge, "execute_decision", record),
    ):
        for source, phrase, expected in cases:
            dispatched = []
            # Empty response -> LlmUnavailable if the router requests a model.
            generate = AsyncMock(return_value="")
            with patch.object(bridge, "_router", None), patch.object(llm, "generate", generate):
                await bridge.v3_fast_path(phrase, data={}, device_ws=devices[source],
                                          device_id=source, source=source,
                                          register_command=None, on_chat=AsyncMock())
            print(json.dumps({
                "mode": "bridge", "case": phrase, "origin": source,
                "calls": generate.await_count, "expected": expected,
                "dispatched": dispatched, "match": dispatched == expected,
            }, ensure_ascii=False))

        # Both adapters check handle_v3_confirm before the normal command path.
        for source, answer in (("pc", "шахматы"), ("pc", "отмена"), ("phone", "какая погода")):
            dispatched = []
            with (
                patch.object(bridge, "_router", None),
                patch.object(llm, "generate", AsyncMock(return_value="null")),
            ):
                session = bridge.get_router().session
                await bridge.v3_fast_path("запусти игру", data={}, device_ws=devices["pc"],
                                          device_id="pc", source="pc", register_command=None)
                if session.pending is None or session.pending.kind != "clarify":
                    raise RuntimeError("The bridge did not request a game name")
                delivered = AsyncMock()
                handled = await bridge.handle_v3_confirm(answer, source=source,
                                                         on_execute_decision=delivered)
                pending = bool(session.pending)
                if not handled:
                    await bridge.v3_fast_path(answer, data={}, device_ws=devices[source],
                                              device_id=source, source=source, register_command=None)
                print(json.dumps({
                    "mode": "dialog", "case": answer, "origin": source,
                    "handled": handled, "callback": delivered.await_count,
                    "pending_after_check": pending, "dispatched": dispatched,
                    "pending_after_turn": bool(session.pending_for("pc")),
                }, ensure_ascii=False))


def block_network(event, args):
    if event in {"socket.connect", "socket.getaddrinfo", "socket.sendto"}:
        raise RuntimeError("Network disabled during offline audit")


if __name__ == "__main__":
    sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
    os.environ.update(PYTHON_DOTENV_DISABLED="1", MASTER_ID="123456789",
                      TELEGRAM_TOKEN="123456789:offline", GEMINI_KEY_1="offline",
                      WS_SECRET="offline-test-only", INTENT_MIN_CONFIDENCE="0.70",
                      WORK_LAPTOP_DEVICE="mostech", BROWSER_AGENT="0", COMPUTER_USE="0")
    cwd = Path.cwd()
    with tempfile.TemporaryDirectory(prefix="sakura-cognition-") as tmp:
        os.chdir(tmp)
        try:
            Path("memory").mkdir()
            os.environ.update(MEMORY_DB_PATH="memory/test.db", CHAT_DB_PATH="memory/chat.db",
                              SECURE_DIR="memory/secure", PERSONA_DIR="memory/persona")
            asyncio.run(audit())
        finally:
            try:
                # Windows cannot remove a temporary directory with open SQLite handles.
                for name in ("modules.chat_log", "memory.db"):
                    module = sys.modules.get(name)
                    if module is not None:
                        module.close()
            finally:
                os.chdir(cwd)
