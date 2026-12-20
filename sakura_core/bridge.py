"""Мост v2 → v3 (этап 3): быстрый путь реестра для переехавших доменов.

Временный модуль (сверх задания — без него новый путь недостижим из v2,
не переписывая handle_message / handle_voice_command): оба хендлера дергают
v3_fast_path до своей диспетчеризации. На этапе 5 переехали ВСЕ домены
(у каждого из 67 id реестра есть хендлер), поэтому исполняется любое
решение реестра; старые ветки в хендлерах — мёртвый путь для реестровых
формулировок. На этапе 6, когда ветки старого пути вынуты, мост удаляется.
"""

from __future__ import annotations

import dataclasses
import logging
import re
import config

from sakura_core.executor import ExecutionContext, Executor, get_handler
from sakura_core.dialog_context import DialogTurn
from sakura_core.situation import Situation
from sakura_core.topic_search import TopicSearch
from sakura_core.llm import make_llm_parse
from sakura_core.registry import load as _load_registry, unquoted
from sakura_core.router import Decision, Router

import conversation as conversation_layer

log = logging.getLogger("sakura.bridge")

_router: Router | None = None
_executor: Executor | None = None

# Загрузка таблиц actions (этап 5): без этого Executor._HANDLERS пуст и
# быстрый путь реестра не исполняет ничего (регистрация — на импорте модуля).
# Список обязан совпадать с доменами реестра: забытый домен — не «домен
# работает иначе», а восемь мёртвых id, о которых узнаёшь из отчёта
# (находка этапа 6). Проверку сторожит _load_registry() ниже.
def _load_capabilities() -> None:
    try:
        import capabilities.browser      # noqa: F401
        import capabilities.browser_agent  # noqa: F401
        import capabilities.calendar     # noqa: F401
        import capabilities.coding       # noqa: F401
        import capabilities.ext          # noqa: F401
        import capabilities.files        # noqa: F401
        import capabilities.kettle       # noqa: F401
        import capabilities.music        # noqa: F401
        import capabilities.pc_control   # noqa: F401
        import capabilities.schedule     # noqa: F401
        import capabilities.computer     # noqa: F401
        import capabilities.system       # noqa: F401
        import capabilities.vps_domains  # noqa: F401
        import capabilities.vision       # noqa: F401
        import capabilities.youtube      # noqa: F401
        import capabilities.companion    # noqa: F401
        import capabilities.scrap_mechanic  # noqa: F401
        import capabilities.snowrunner   # noqa: F401
    except Exception:
        log.exception("[v3] не удалось загрузить таблицы доменов")


_load_capabilities()

# Стартовая проверка достижимости (этап 7): load() валидирует реестр с
# require_handlers=True — декларация без хендлера роняет импорт моста, а не
# уходит тихо на старый путь в бою. Импорт capabilities.* выше обязан быть
# до этой строки: пустая таблица также считается отсутствием исполнения.
BROWSER_AGENT_IDS = ("browser.task", "browser.stop")


def _gate(decls) -> tuple:
    out = []
    for d in decls:
        # computer.do — только при COMPUTER_USE=1: иначе фразы до него не доходят.
        if d.id == "computer.do" and not config.COMPUTER_USE:
            continue
        # browser agent — только при BROWSER_AGENT=1; подтверждение запуска —
        # за флагом BROWSER_CONFIRM_SENSITIVE (как и действий внутри задачи).
        if d.id in BROWSER_AGENT_IDS:
            if not config.BROWSER_AGENT:
                continue
            if d.id == "browser.task":
                d = dataclasses.replace(d, confirm=bool(config.BROWSER_CONFIRM_SENSITIVE))
        out.append(d)
    return tuple(out)


_declarations = _gate(_load_registry())


def get_router() -> Router:
    """Роутер: реестр → clarify → разговор → LLM-классификатор → разговор."""
    global _router
    if _router is None:
        _router = Router(
            declarations=_declarations,
            # Структурированный разбор намерений: план действий с параметрами.
            # Сбой или таймаут — LlmUnavailable, роутер уходит на локальный разбор.
            llm_parse=make_llm_parse(timeout=config.INTENT_TIMEOUT_S),
            topic_search=TopicSearch.installed(),
            conversation=conversation_layer.try_handle,
        )
        _router.session.dialog.bind_persistence(config.DIALOG_CONTEXT_PATH)
    return _router


def get_executor() -> Executor:
    """Исполнитель с сессией роутера: confirm-действия ставят ожидание
    в ту же сессию, которую route() опрашивает на первом шаге."""
    global _executor
    if _executor is None:
        _executor = Executor(session=get_router().session, declarations=_declarations)
    return _executor


def _track_actively_playing(track: dict | None) -> bool:
    """True только если музыка реально играет (не на паузе и не остановлена).

    Если поле status отсутствует целиком (наследие/старые юнит-фикстуры с
    {"title": "..."}), считаем трек активным; если status задан явно
    (например «пауза» / «stopped»), контекст playing:music НЕ выдаётся.
    """
    if not track or not track.get("title"):
        return False
    status = str(track.get("status") or "").strip().lower()
    if not status:
        return True
    return status in ("играет", "playing")


def resolve_context(active_window: str = "", current_track: dict | None = None):
    """Контекст для реестра: реально играющая музыка → активное окно.

    Музыка на паузе НЕ даёт playing:music: управление уходит в window:youtube /
    window:browser по активному окну.
    """
    if _track_actively_playing(current_track):
        return "playing:music"
    win = (active_window or "").lower()
    if "youtube" in win:
        return "window:youtube"
    if any(b in win for b in ("chrome", "opera", "firefox", "edge", "браузер")):
        return "window:browser"
    return None


async def execute_decision(decision, *, device_ws, device_id, register_command,
                           text="", source: str | None = None):
    """Исполнить решение, если у его id есть хендлер (этап 5 — все 67).

    Возвращает (True, результат_хендлера) — исполнено; (False, None) — нет.
    Результат VPS-хендлеров — (текст, ok); агентных AgentCommand — cmd_id.
    """
    if not decision.action:
        return False, None
    if get_handler(decision.action) is None:
        return False, None
    payload = decision.pending_payload or {}
    orig_text = payload.get("text") if decision.source == "session" else None
    effective_param = decision.param if decision.param is not None else payload.get("param")
    ctx = ExecutionContext(device_ws=device_ws, device_id=device_id or "",
                           register_command=register_command,
                           extra={"text": (orig_text or text or ""),
                                  "source": source or payload.get("source"),
                                  # «да» из диалога подтверждения — исполнять
                                  # без повторного вопроса (executor).
                                  "confirmed": decision.source == "session" and decision.verdict == "confirm",
                                  "prepared_command": payload.get("command")})
    result = await get_executor().execute(decision.action, ctx,
                                          param=effective_param)
    pending = get_router().session.pending
    if (pending is not None and pending.kind == "confirm"
            and pending.action == decision.action):
        log.info(f"[v3] ожидает подтверждения: {decision.action} ({decision.source})")
    else:
        log.info(f"[v3] исполнено: {decision.action} ({decision.source})")
        if (isinstance(result, tuple) and len(result) == 2 and type(result[1]) is bool
                and not decision.action.startswith("browser.")):
            from memory import worklog
            from sakura_core.tasks import spawn
            spawn(worklog.action(source or device_id, decision.action, "done" if result[1] else "failed"),
                  name="worklog-server")
    return True, result


_WORK_LAPTOP = re.compile(
    r"[,\s]*на\s+рабоч(?:ем|ий)\s+(?:ноутбуке|ноуте|компьютере|компе|пк)\b", re.IGNORECASE)
_DEVICE_LOCATION = r"на\s+(компьютере|пк|десктопе|ноутбуке|телефоне|смартфоне)"
_DEVICE_SUFFIX = re.compile(r"\s+" + _DEVICE_LOCATION + r"[.!?]*$", re.IGNORECASE)
_DEVICE_PREFIX = re.compile(r"^(?:сакура[,\s]+)?" + _DEVICE_LOCATION + r"[,\s]+", re.IGNORECASE)


def target_device(text: str) -> tuple[str, str | None]:
    """Извлечь явную цель из фразы, не затрагивая цитаты.

    Без уточнения — (фраза, None): команда уходит устройству в фокусе
    (голос — источнику, Telegram — активному)."""
    from modules.device_manager import parse_device_from_text
    visible = unquoted(text or "")
    match = _WORK_LAPTOP.search(visible)
    if match:
        return (text[:match.start()] + text[match.end():]).strip(), config.WORK_LAPTOP_DEVICE
    match = _DEVICE_PREFIX.match(visible)
    if match:
        return text[match.end():].strip(), parse_device_from_text(match[1])
    match = _DEVICE_SUFFIX.search(visible)
    if match:
        return text[:match.start()].strip(), parse_device_from_text(match[1])
    return text, None


_PC_AGENT_PREFIXES = (
    "system.", "power.", "app.", "process.", "music.", "volume.", "media.",
    "browser.", "youtube.", "window.", "hotkey.", "screenshot.", "input.",
    "clipboard.", "game_mode", "ext.", "open.", "type_text", "focus_window",
)


def _resolve_pc_for_agent(action: str | None, device_ws, device_id: str | None):
    """When a PC agent command arrives from a phone/watch without explicit target, route it to the online PC."""
    if not action or not action.startswith(_PC_AGENT_PREFIXES):
        return device_ws, device_id
    decl = next((d for d in _declarations if d.id == action), None)
    if decl is None or getattr(decl, "executor", None) != "agent":
        return device_ws, device_id
    try:
        from sakura_core import proto_devices, proto_mobile
        if device_id and proto_devices.device(device_id).get("kind") == "pc":
            return device_ws, device_id
        pc_id, pc_ws = proto_mobile._pick_target_pc("auto")
        if pc_ws is not None and pc_id:
            log.info(f"[v3] агентная команда с {device_id or 'watch'} → {pc_id}: {action}")
            return pc_ws, pc_id
    except Exception as _pc_route_err:
        log.debug(f"[v3] pc route skipped: {type(_pc_route_err).__name__}: {_pc_route_err}")
    return device_ws, device_id


async def v3_fast_path(text, *, data, device_ws, device_id, register_command,
                       ack=None, speak=None, resolve_reply=None,
                       on_llm=None, on_command=None, on_agent_command=None,
                       on_chat=None, source: str | None = None,
                       turn: DialogTurn | None = None) -> bool:
    """Быстрый путь: реестр (без LLM) → исполнение переехавших доменов.

    False — решение не для v3 (разговор или id без хендлера), старый путь
    продолжает в обычном порядке. ack — ответчик Telegram, speak — озвучка
    голосовой поверхности. resolve_reply — async-обработчик ответа
    разговорного слоя (LLM-подтверждения, отправки, steam): его даёт
    вызывающий хендлер со своими зависимостями; без него доставляется
    только готовый Reply.text. VPS-действие с текстовым результатом отвечает
    найденным текстом; по агентным командам «Готово.» — только в ack
    (Telegram): голос молчит, его ответ придёт через command_result.
    Ни один из ответчиков не обязателен.
    on_llm — хук Router.route: вызывается в момент старта LLM-классификатора
    (п.2: голосовой стрим стартует параллельно классификации).
    on_command — async-хук: вердикт «команда» (у решения есть action) или
    готовый ответ разговорного слоя (reply); зовётся до исполнения и
    озвучки — голосовой prefetch снимается сразу, а не после ответа
    (иначе шлюз открылся бы по таймауту и стрим звучал поверх).
    on_agent_command(decision, cmd_id) — async-хук: команда ушла агенту
    (результат исполнения — cmd_id); голос «вооружает» подтверждение.
    on_chat(text) — async-хук гибридной фразы («поставь чайник, а я пока
    расскажу…»): команды уже исполнены, вызывающий отвечает на реплику
    разговорной моделью; что сделано, она узнаёт из sakura_core/action_note.
    Без хука гибрид исполняется как обычный план, разговорная часть опускается.

    План из нескольких действий (decision.steps) исполняется по порядку,
    ответы собираются в один.
    """
    from modules.state import connected_devices, device_track
    from sakura_core.send import is_share_request
    from sakura_core.planning import handoff, interpret

    from sakura_core.experience import signal, trusted
    from sakura_core.work_requests import wants_llm_orchestration
    from sakura_core.reply_checks import ambiguous, discussion
    if discussion(text) or ambiguous(text):
        if turn is not None:
            turn.advisory = True
        if ambiguous(text) and (ack or speak):
            await _deliver("Что именно ты имеешь в виду?", ack, speak)
            return True
        return False
    clean = re.sub(r"^сакура[ ,.!:;-]+", "", text.strip(), flags=re.I)
    planning_turn = interpret(text) is not None or bool(handoff(clean) or turn and signal(clean))
    if not planning_turn and wants_llm_orchestration(text):
        log.info("[v3] файл/доставка/multi-intent/самопоправка → напрямую в ask_gemini()")
        return False
    if not planning_turn and is_share_request(text):
        # «Скинь в телегу …» — явная просьба: мимо роутера и разговорного слоя
        # (страхи, шутки), её обрабатывает ветка отправки в Telegram вызывающего.
        log.info("[v3] просьба прислать в Telegram → ветка отправки")
        return False

    original_device = device_id
    remaining, target = (text, None) if planning_turn else target_device(text)
    if target:
        # Упоминание места в задаче или напоминании — часть её текста.
        target_ctx = resolve_context((data or {}).get("active_window", "") if target == device_id else "",
                                     device_track(target))
        if get_router().targets_agent(remaining, target_ctx):
            text = remaining
        else:
            target = None
    if target and target != device_id:
        target_ws = connected_devices.get(target)
        if target_ws is None:
            from modules.device_manager import device_name
            name = "Рабочий ноутбук" if target == config.WORK_LAPTOP_DEVICE else device_name(target)
            msg = f"{name} сейчас не в сети."
            await _deliver(msg, ack, speak)
            return True
        log.info(f"[v3] устройство из фразы: {target} (вместо {device_id})")
        device_ws, device_id = target_ws, target

    situation = Situation.capture(data, device_id, source, remote=original_device != device_id)
    context = resolve_context(situation.window, dict(situation.track))
    route_source = {"source": source} if source is not None else {}
    decision = None if planning_turn else _vision_intent(text, situation.window, source=source, situation=situation)
    if decision is None:
        router = get_router()
        if _accepts_dialog(router):
            route_source["dialog"] = _dialog_context(data, device_id, source=source, situation=situation)
            if turn is not None and turn.private:
                route_source["dialog"] = {"_device_id": device_id}
            elif turn is not None:
                turn.situation = situation
            if turn is not None:
                route_source["turn"] = turn
        decision = await router.route(text, context, on_llm=on_llm, **route_source)
    text = getattr(decision, "effective_text", None) or text
    if getattr(decision, "pending_kind", None) == "clarify" and decision.pending_payload:
        if decision.source != "registry_clarify":
            dest = decision.pending_payload.get("device_id")
            if dest and dest != device_id:
                device_ws = connected_devices.get(dest)
                if device_ws is None:
                    await _deliver("Устройство сейчас не в сети.", ack, speak)
                    return True
                device_id = dest
    if on_command is not None and (decision.action or decision.reply is not None):
        await on_command()
    if isinstance(decision.reply, str):
        # Готовая фраза роутера: уточняющий вопрос, отказ от отложенной команды.
        await _deliver(decision.reply, ack, speak)
        return True
    # getattr: подменные решения в тестах старого контракта не знают о плане.
    if getattr(decision, "is_plan", False) or getattr(decision, "chat_tail", None):
        return await _run_plan(decision, text=text, device_ws=device_ws,
                               device_id=device_id, register_command=register_command,
                               ack=ack, speak=speak, on_agent_command=on_agent_command,
                               on_chat=on_chat, source=source, private=bool(turn and (turn.private or turn.forwarded)),
                               remember_device=trusted(source, turn))
    if decision.reply is not None:
        if resolve_reply is not None:
            await resolve_reply(decision.reply)
        elif decision.reply.text:
            for deliver in (ack, speak):
                if deliver is None:
                    continue
                try:
                    await deliver(decision.reply.text)
                    break
                except Exception as e:
                    log.debug(f"[v3] ответ не доставлен: {type(e).__name__}: {e}")
        return True
    if not target:
        device_ws, device_id = _resolve_pc_for_agent(decision.action, device_ws, device_id)
    executed, result = await execute_decision(
        decision, device_ws=device_ws, device_id=device_id,
        register_command=register_command, text=text, source=source,
    )
    if not executed:
        return False
    from sakura_core import power_confirm
    if result is power_confirm.DELIVERED:
        return True                        # вопрос о питании уже задан там, где Мастер
    if trusted(source, turn) and isinstance(result, str) and result:
        from sakura_core.plan_results import Receipt, Run
        from modules.state import _pending_commands
        entry = _pending_commands.get(result)
        memory = getattr(get_router().session, "dialog", None)
        if memory is not None and entry and entry.get("device") == device_id:
            label = next((d.desc for d in _declarations if d.id == decision.action), decision.action)
            step = Receipt(label, entry.get("plan_outcome", "sent"))
            entry["plan_step"] = step
            memory.last_device_result[source] = (device_id, Run([step]))
    if on_agent_command is not None and isinstance(result, str) and result:
        await on_agent_command(decision, result)

    # «Готово» звучит только тогда, когда после него НЕ последует ответ
    # от модели: followup == ack (реестр). При llm ответ придёт через
    # command_result, и «Готово» перед ним — регрессия (два ответа).
    # ack (Telegram) без speak «Готово» нужен всегда: результата
    # с компьютера пользователь не видит.
    from sakura_core.registry import followup_for
    from sakura_core.stylize import humanize_command_reply
    reply: str | None = None
    if isinstance(result, tuple) and len(result) == 2 and isinstance(result[0], str):
        reply = result[0]
        if result[1] is True:
            reply = await humanize_command_reply(reply, action=decision.action)
    if reply:
        confirm_listen = None
        router = get_router()
        session = getattr(router, "session", None)
        pending = session.pending if session is not None else None
        if speak is not None and pending is not None and pending.kind == "confirm":
            confirm_listen = config.CONFIRM_LISTEN_SEC
        if ack is not None:
            try:
                await ack(reply)
            except Exception as e:
                log.debug(f"[v3] ответ не доставлен: {type(e).__name__}: {e}")
        elif speak is not None:
            try:
                await speak(reply, listen=confirm_listen)
            except TypeError:
                await speak(reply)
            except Exception as e:
                log.debug(f"[v3] ответ не доставлен: {type(e).__name__}: {e}")
    elif ack is not None and (speak is None or followup_for(decision.action) == "ack"):
        try:
            from modules.state import _pending_commands
            pending_id = isinstance(result, str) and result in _pending_commands
            await ack("Команда отправлена." if pending_id else "Готово.")
        except Exception as e:
            log.debug(f"[v3] ответ не доставлен: {type(e).__name__}: {e}")
    return True


async def _deliver(text: str, ack, speak, **speak_kw) -> None:
    """Отдать фразу первым доступным ответчиком (Telegram → голос)."""
    for deliver in (ack, speak):
        if deliver is None:
            continue
        try:
            if deliver is speak and speak_kw:
                try:
                    await deliver(text, **speak_kw)
                except TypeError:
                    await deliver(text)
            else:
                await deliver(text)
            return
        except Exception as e:
            log.debug(f"[v3] ответ не доставлен: {type(e).__name__}: {e}")


def _accepts_dialog(router) -> bool:
    """Роутер принимает контекст хода (dialog)? Подменные роутеры со старой
    сигнатурой route() продолжают работать без него."""
    import inspect
    try:
        return "dialog" in inspect.signature(router.route).parameters
    except (TypeError, ValueError):
        return False


def _dialog_context(data, device_id, *, source: str | None = None,
                    situation: Situation | None = None) -> dict:
    """Live fields only. Slow sources are fetched after the local command path."""
    out = (situation or Situation.capture(data, device_id, source)).dialogue()
    if source and source != "telegram":
        import os as _os
        if not _os.getenv("INTENT_MODEL_CHAIN", "").strip():
            out["_chain"] = config.VOICE_MODEL_CHAIN
    try:
        pending = get_router().session.pending_for(source)
        if pending is not None:
            parts = [pending.kind or "confirm"]
            if pending.action:
                parts.append(pending.action)
            p_val = (pending.payload or {}).get("param")
            if p_val:
                parts.append(str(p_val))
            out["pending"] = ": ".join(parts)
    except Exception as e:
        log.debug(f"[v3] контекст разбора (pending): {type(e).__name__}: {e}")
    return out


async def _run_plan(decision, *, text, device_ws, device_id, register_command,
                    ack, speak, on_agent_command, on_chat, source, private=False, remember_device=False) -> bool:
    """Исполнить план по шагам и ответить один раз.

    Текстовые результаты (погода, расписание) склеиваются в один ответ;
    статусы команд устройства уточняются по ID. При ошибке отправки или
    запросе подтверждения последующие шаги автоматически не запускаются.
    """
    from sakura_core import action_note, power_confirm, plan_results
    from sakura_core.registry import followup_for

    texts: list[str] = []
    done: list[str] = []
    last_agent = None
    stopped_on_confirm = False
    by_id = {d.id: d for d in _declarations}
    run = plan_results.Run([plan_results.Receipt(by_id[s.action].desc if s.action in by_id else s.action)
                            for s in decision.plan])
    memory = getattr(get_router().session, "dialog", None)
    if memory is not None and not private:
        memory.runs[source] = run
        if remember_device:
            memory.last_device_result[source] = (device_id, run)
    for step, receipt in zip(decision.plan, run.steps):
        sub = Decision(step.action, decision.source, trigger=step.trigger, param=step.param)
        label = receipt.label
        try:
            step_ws, step_dev = _resolve_pc_for_agent(sub.action, device_ws, device_id)
            executed, result = await execute_decision(
                sub, device_ws=step_ws, device_id=step_dev,
                register_command=register_command, text=step.text or text, source=source)
        except Exception as e:
            log.warning(f"[v3] шаг плана {step.action}: {type(e).__name__}: {e}")
            receipt.status = "failed"
            break
        if not executed:
            receipt.status = "unsupported"
            break
        if result is power_confirm.DELIVERED:
            receipt.status = "confirm"
            return True
        pending = get_router().session.pending
        if pending is not None and pending.kind == "confirm" and pending.action == step.action:
            receipt.status = "confirm"
            stopped_on_confirm = True
            if isinstance(result, tuple) and result and isinstance(result[0], str):
                texts.append(result[0])
            break
        if isinstance(result, tuple) and len(result) == 2 and isinstance(result[0], str):
            receipt.status = "response"
            texts.append(result[0])
            done.append(f"— {label}: {result[0]}")
        elif isinstance(result, str) and result:
            run.attach(receipt, result, device_id)
            if receipt.status not in ("sent", "done"):
                break
            last_agent = (sub, result)
            done.append(f"— {label}: команда отправлена на устройство")
        else:
            receipt.status = "unknown"
            break
    log.info(f"[v3] обработан план: {', '.join(decision.actions)} ({decision.source})"
             + (" + разговор" if decision.chat_tail else ""))

    if any(item.status in ("failed", "unsupported", "unknown", "noop") for item in run.steps):
        await _deliver(" ".join([*texts, run.summary()]), ack, speak)
        return True

    if decision.chat_tail and on_chat is not None and not stopped_on_confirm:
        action_note.set_note("\n".join(done))
        try:
            await on_chat(text)
        except Exception as e:
            log.warning(f"[v3] разговорная часть гибрида: {type(e).__name__}: {e}")
            await _deliver(" ".join(texts) or run.summary(), ack, speak)
        finally:
            action_note.clear()
        return True

    reply = " ".join(t.strip() for t in texts if t and t.strip())
    if reply:
        listen = config.CONFIRM_LISTEN_SEC if (stopped_on_confirm and speak is not None) else None
        await _deliver(reply, ack, speak, **({"listen": listen} if listen else {}))
    elif last_agent is not None and on_agent_command is not None:
        await on_agent_command(*last_agent)
    elif ack is not None and (speak is None or last_agent is None
                              or followup_for(last_agent[0].action) == "ack"):
        try:
            await ack(run.summary())
        except Exception as e:
            log.debug(f"[v3] ответ не доставлен: {type(e).__name__}: {e}")
    return True


def _vision_intent(text: str, active_window: str | None, *, source=None, situation=None):
    """Вопрос про игру во время игры → vision.ask до классификатора
    (sakura_core/vision/intent.py). Висит вопрос подтверждения — не трогаем:
    «да/нет» решает роутер."""
    try:
        if get_router().session.pending is not None:
            return None
        from sakura_core.vision.intent import wants_screen
        game = dict(situation.game).get("game_name") if situation else None
        foreground = bool(game and active_window and game.casefold() in active_window.casefold())
        if not wants_screen(text, active_window, device_id=situation.device if situation else None,
                            active_game=foreground):
            return None
        # A game in the background is not sufficient to hijack a return to
        # another named object or a pending disambiguation.
        memory = getattr(get_router().session, "dialog", None)
        if memory is not None:
            from sakura_core.object_memory import references
            if (memory.unresolved(source) or references(text, memory.candidates(source))
                    or memory.continuations(source, text)):
                return None
    except Exception as e:
        log.debug(f"[v3] vision intent: {type(e).__name__}: {e}")
        return None
    from sakura_core.router import Decision
    log.info("[v3] вопрос про игру → vision.ask (до классификатора)")
    return Decision(action="vision.ask", source="vision_intent")


def confirms_via_executor(action: str | None) -> bool:
    """Единый контур подтверждения: все v3-действия подтверждаются через Executor."""
    return bool(action)


async def handle_v3_confirm(text, *, source: str | None = None,
                            on_execute=None, on_cancel=None, on_error=None,
                            on_execute_decision=None):
    """Handle v3 session confirm/deny dialog.

    Returns True if the text was handled by the v3 session, False otherwise.
    on_execute_decision(decision) — единый путь исполнения подтверждённых v3-действий
    через execute_decision(..., extra={"confirmed": True}) (и VPS, и агентских).
    on_execute(action) — устаревший fallback для старых вызовов без on_execute_decision.
    on_cancel() — called when user denies.
    on_error(err) — called on exception (optional).
    """
    try:
        router = get_router()
        pending = router.session.pending_for(source)
        # Уточнение параметра проходит обычный путь ровно один раз.
        if pending is None or pending.kind == "clarify":
            return False
        dec = router.resolve_verdict(text, source=source)
        if dec is None:
            return False
        action = pending.action or dec.action or "unknown"
        if dec.verdict == "wrong_source":
            log.info("[confirm] отклонено: другой источник")
            return True
        if dec.verdict == "confirm" and dec.action:
            log.info(f"[confirm] принято: action={action} фраза={text!r}")
            if on_execute_decision is not None:
                await on_execute_decision(dec)
            elif on_execute is not None:
                await on_execute(dec.action)
        else:
            log.info(f"[confirm] отклонено: action={action} фраза={text!r}")
            if on_cancel is not None:
                await on_cancel()
        return True
    except Exception as e:
        if on_error:
            await on_error(e)
        else:
            log.debug(f"[v3] confirm: {type(e).__name__}: {e}")
        return False


async def resolve_conv_reply(reply, *, text, deliver, ask_gemini_fn,
                              get_active_ws_fn, clean_slate_fn,
                              strip_tone_fn=None, on_photo=None,
                              send_vip_fn=None, request_chain=None,
                              send_draft_card_fn=None,
                              rewrite_draft_fn=None,
                              short_send_ack: bool = False):
    """Resolve conversation-layer reply: clean slate, WS commands, steam, VIP, text.

    deliver(text) — send text to the user.
    on_photo(url) — optional, send a photo (TG-only).
    strip_tone_fn(text) — optional, strip tone for VIP sends.
    send_vip_fn(vip_id, text) — optional, send to VIP/contact in Telegram.
    send_draft_card_fn(draft_id) — optional, send inline confirmation card (TG-only).
    rewrite_draft_fn(draft) — optional, rewrite draft in Sakura's voice.
    short_send_ack — speak/send only a short 'Отправила <Имя>.' without reading the full message aloud.
    """
    if reply.run_clean_slate:
        await clean_slate_fn()
    if reply.ws_command:
        _ws, _dev = get_active_ws_fn()
        if not _ws:
            await deliver(reply.fallback_text or "Ноутбук оффлайн.")
            return
        import json as _json
        await _ws.send(_json.dumps(
            {"type": "command", "action": reply.ws_command}))
    composed = None
    if reply.prompt:
        composed = await ask_gemini_fn(
            reply.prompt, save_history=False,
            chain=request_chain or config.MODEL_CHAIN,
        )
    for _act in reply.actions:
        if _act[0] == "steam_recommend":
            from modules.steam_integration import recommend_games
            games = await recommend_games(limit=5)
            if games:
                game_list = "\n".join(
                    f"• {g['name']} ({g.get('playtime_forever', 0) // 60}ч)"
                    for g in games)
                reply_text = await ask_gemini_fn(
                    f"Мастер спрашивает во что поиграть. Вот его библиотека:\n{game_list}\n\n"
                    f"Порекомендуй 2-3 игры с коротким объяснением почему именно они. "
                    f"В своём стиле, не как список.")
                if reply_text:
                    await deliver(reply_text)
            return
        if _act[0] == "steam_guide":
            from modules.steam_integration import (
                _current_game, find_guide, get_library)
            game_name = _current_game.get("name") if _current_game else None
            if not game_name:
                for g in get_library():
                    if g["name"].lower() in text.lower():
                        game_name = g["name"]
                        break
            if game_name:
                guide = await find_guide(game_name, text)
                if guide["text"]:
                    guide_reply = await ask_gemini_fn(
                        f"Перескажи этот гайд по игре {game_name} своими словами, "
                        f"в своём стиле:\n{guide['text']}")
                    if guide_reply:
                        await deliver(guide_reply)
                    for img_url in guide.get("images", [])[:2]:
                        if on_photo:
                            await on_photo(img_url)
            return
        if _act[0] == "msg_auto_send":
            from sakura_core import message_requests as _mr
            draft = _mr.get_pending(_act[1])
            if draft is None:
                await deliver("Эта просьба уже устарела.")
                return
            _mr.clear_pending()
            if not send_vip_fn:
                await deliver(f"Не получилось отправить {draft.recipient_name}: Telegram недоступен.")
                return
            try:
                if draft.mode == "sakura":
                    rw = rewrite_draft_fn or _mr.rewrite_draft_as_sakura
                    draft.draft_text = await rw(draft)
                sent = await _mr.deliver_draft(draft, send_vip_fn)
                if short_send_ack:
                    await deliver("Отправила.")
                else:
                    await deliver(f"✅ Отправила {draft.recipient_name}:\n«{sent}»")
            except Exception as e:
                log.error(f"conv msg_auto_send FAIL: {e}")
                await deliver(f"Не получилось отправить {draft.recipient_name}.")
            return
        if _act[0] == "msg_rewrite_draft":
            from sakura_core import message_requests as _mr
            draft = _mr.get_pending(_act[1])
            if draft is None:
                await deliver("Эта просьба уже устарела.")
                return
            rw = rewrite_draft_fn or _mr.rewrite_draft_as_sakura
            draft.mode = "sakura"
            draft.draft_text = await rw(draft)
            draft.state = "confirm"
            if send_draft_card_fn:
                draft.source = "telegram"
                draft.until = __import__("time").monotonic() + _mr.TG_DRAFT_TTL_S
                await send_draft_card_fn(draft.id)
            else:
                await deliver(_mr.voice_preview_text(draft))
            return
    if getattr(reply, "send_draft_id", None):
        from sakura_core import message_requests as _mr
        draft = _mr.get_pending(reply.send_draft_id)
        if draft is not None and send_draft_card_fn:
            draft.source = "telegram"
            draft.until = __import__("time").monotonic() + _mr.TG_DRAFT_TTL_S
            if await send_draft_card_fn(draft.id):
                return
        if reply.text:
            await deliver(reply.text)
        return
    if reply.send_tg:
        vip_id, raw, vip_name = reply.send_tg
        try:
            to_send = strip_tone_fn(composed) if (raw is None and strip_tone_fn) else (composed if raw is None else raw)
            if send_vip_fn:
                await send_vip_fn(int(vip_id), to_send)
            try:
                import asyncio as _asyncio
                from modules.users import add_guest_message
                await _asyncio.to_thread(add_guest_message, int(vip_id), "model", to_send, name=vip_name)
            except Exception as _he:
                log.debug(f"conv reply->contact history save failed: {_he}")
            if short_send_ack:
                await deliver("Отправила.")
            else:
                await deliver(reply.text or (f"Передала {vip_name.capitalize()}: «{to_send}»" if strip_tone_fn
                              else f"Передала {vip_name}."))
        except Exception as e:
            log.error(f"conv reply->vip SEND FAIL: {e}")
            await deliver("Не получилось отправить.")
        return
    _out = composed if composed is not None else reply.text
    if _out:
        await deliver(_out)
