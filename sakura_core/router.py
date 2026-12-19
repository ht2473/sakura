"""Роутер v3 (этап 2) — порядок разрешения, обратный v2:

    1. session   — ждём подтверждения? короткий ответ принадлежит диалогу
    2. registry  — точное совпадение фразы
    3. registry  — по границам слов, самый длинный триггер
    4. conversation — разговорные механики (translate, word_game, fortune,
       calculator, fears, games, vip_message, remember_kv, clean_slate):
       смотрят на текст, не на Decision
    5. LLM       — каталог из реестра, только то, что не попало выше
    6. разговор

В v2 LLM-классификатор стоял первым и жёг раунд-трип даже там, где ответ лежал
в таблице. Теперь он последний. Роутер ВОЗВРАЩАЕТ решение, не исполняет
(исполнение — этап 3). Контекст приходит аргументом, сам роутер никуда
за ним не ходит.
"""

from __future__ import annotations

import asyncio
import logging
import time
from dataclasses import dataclass, replace
from typing import Awaitable, Callable, Optional, Union
from sakura_core.registry import (
    Declaration,
    TriggerIndex,
    build_index,
    build_llm_catalog,
    installed_apps,
    unquoted,
    load,
)
from sakura_core.session import Pending, Session, check_confirmation
from sakura_core.dialog_context import DialogTurn, reference, short_followup
from sakura_core.topic_search import TopicSearch
from sakura_core.object_memory import Description, ObjectMemory, mentions, references
from sakura_core.reasoning import review
from sakura_core.causality import Proposal, continues_goal, followup
from sakura_core import experience, planning, plan_results

from sakura_core.nlu import (
    IntentParse,
    LlmUnavailable,
    UnitGuard,
    find_delay,
    implied_context,
    is_cancellation,
    revision_parts,
    split_units,
    words,
)

log = logging.getLogger("sakura.router")

# LLM-классификатор (прежний контракт): (текст, каталог) → (id, param) | id | None.
LlmClassify = Callable[[str, str], Awaitable[Union[Optional[str], tuple[Optional[str], Optional[str]]]]]
# Структурированный разбор: (текст, каталог, контекст) → IntentParse.
# Сбой или таймаут — исключение LlmUnavailable (это НЕ вердикт «разговор»).
LlmParse = Callable[[str, str, Optional[dict]], Awaitable[IntentParse]]

# Действия, у которых после триггера идёт свободный текст, а параметра в
# реестре нет: аргумент разбирает capabilities/vps_arguments.py из фразы.
FREE_TAIL_ACTIONS = frozenset({
    "task.add", "task.done", "reminder.add", "memory.forget",
    "steam.playtime", "steam.progress", "steam.achievements",
    "music_stats.recent", "music_stats.top",
    "files.copy", "files.move", "ui.scroll",
})

# Необратимые действия питания: с отложенным временем («через час»)
# исполнять немедленно нельзя — таймера у них нет.
DEFER_SENSITIVE = {
    "system.shutdown": "Выключение",
    "system.restart": "Перезагрузку",
    "power.sleep": "Сон",
}


@dataclass(frozen=True)
class Step:
    """Один шаг плана: действие, параметр и часть фразы, из которой он взят."""

    action: str
    param: Optional[str] = None
    trigger: Optional[str] = None
    text: str = ""
    source: str = ""


@dataclass(frozen=True)
class Decision:
    """Решение роутера без исполнения."""

    action: Optional[str]                # канонический id или None (разговор)
    source: str                          # session | registry_exact | registry_fuzzy | registry_plan | registry_fallback | registry_deferred | llm | conversation
    trigger: Optional[str] = None        # сработавший триггер (если был)
    param: Optional[str] = None          # значение параметра (если declaration.param)
    verdict: Optional[str] = None        # confirm | deny — только для source="session"
    pending_kind: Optional[str] = None   # confirm | plan | clarify — для session
    reply: Optional[object] = None       # Reply разговорного слоя (этап 5, 3/3)
    # Подтверждённое «да» действие: payload ожидания (готовая команда агенту,
    # параметр, исходная фраза) — исполнить ровно то, о чём спрашивали.
    pending_payload: Optional[dict] = None
    # План из нескольких действий («включи музыку и сделай погромче») и
    # гибрид «команда + разговор». У обычного решения steps пуст; action и
    # param всегда равны первому шагу — прежний код читает их как раньше.
    steps: tuple[Step, ...] = ()
    chat_tail: Optional[str] = None      # разговорная часть гибридной фразы
    effective_text: str | None = None  # исправленная просьба для исполнителя
    topic: str | None = None
    answer: bool = False
    objects: tuple[Description, ...] = ()
    purpose: Proposal | None = None

    @property
    def plan(self) -> tuple[Step, ...]:
        """Шаги к исполнению: steps либо единственный шаг из action/param."""
        if self.steps:
            return self.steps
        if self.action:
            return (Step(self.action, self.param, self.trigger, "", self.source),)
        return ()

    @property
    def actions(self) -> tuple[str, ...]:
        return tuple(s.action for s in self.plan)

    @property
    def is_plan(self) -> bool:
        return len(self.steps) > 1

    @property
    def kind(self) -> str:
        """plan | hybrid | command | reply | conversation."""
        if self.is_plan:
            return "plan"
        if self.action and self.chat_tail:
            return "hybrid"
        if self.action:
            return "command"
        if self.reply is not None:
            return "reply"
        return "conversation"


def _norm_context(context) -> Optional[str]:
    """'playing:music' | {'playing': 'music'} | None → строка или None."""
    if context is None:
        return None
    if isinstance(context, str):
        return context
    if isinstance(context, dict):
        return ":".join(f"{k}:{v}" for k, v in context.items())
    raise TypeError(f"контекст должен быть строкой или словарём, получен {type(context).__name__}")


class Router:
    def __init__(self, declarations: Optional[list[Declaration]] = None, *,
                 session: Optional[Session] = None,
                 llm_classify: Optional[LlmClassify] = None,
                 llm_parse: Optional[LlmParse] = None,
                 topic_search: TopicSearch | None = None,
                 wake_words: tuple[str, ...] = ("сакура",),
                 conversation: Optional[Callable] = None):
        self._declarations = list(declarations) if declarations is not None else load()
        self._index: TriggerIndex = build_index(self._declarations)
        self._by_id = {d.id: d for d in self._declarations}
        self._exact: dict[str, list[Declaration]] = {}
        for d in self._declarations:
            for trigger in d.triggers:
                self._exact.setdefault(trigger.lower(), []).append(d)
        self._catalog = build_llm_catalog(self._declarations)
        self.session = session or Session()
        self._llm = llm_classify
        self._parse = llm_parse
        self._topic_search = topic_search
        self._guard = UnitGuard(self._declarations, FREE_TAIL_ACTIONS)
        self._wake = tuple(w.lower() for w in wake_words)
        # Разговорный слой (этап 5, 3/3): conversation.try_handle
        self._conversation = conversation

    # ── подготовка текста ────────────────────────────────────────────────

    def _strip_wake(self, text: str) -> str:
        """Убрать обращение-wake-слово с начала фразы: «сакура следующий трек»
        → «следующий трек». В v2 такая фраза уходила в LLM и жгла раунд-трип."""
        s = (text or "").strip()
        while True:
            low = s.lower()
            for w in self._wake:
                if low.startswith(w):
                    s = s[len(w):].lstrip(" ,.!:;-").strip()
                    break
            else:
                return s

    # ── шаги разрешения ──────────────────────────────────────────────────

    def _clarify_question(self, decl) -> str:
        """Сформулировать уточняющий вопрос для param с required='ask'."""
        if decl.param is not None and decl.param.ask:
            return decl.param.ask
        param_name = decl.param.name if decl.param else "параметр"
        # Маппинг имён параметров на вопросы
        questions = {
            "query": "Какой файл искать?",
            "module_name": "Как назвать модуль?",
            "description": "Опиши проблему подробнее.",
            "filepath": "Какой файл показать?",
            "message": "Какое сообщение коммита?",
            "temp": "До какой температуры нагреть?",
        }
        return questions.get(param_name, f"Укажи {param_name}.")

    def _match_exact(self, text: str, context: Optional[str]) -> Optional[tuple[str, Declaration]]:
        tl = text.lower().strip().rstrip("!?.,;")
        for d in self._exact.get(tl, []):
            if d.context is None or d.context == context:
                # resolve без списка приложений (агент не подключён) —
                # декларация не матчится, как в TriggerIndex.match.
                if d.param is not None and d.param.resolve and not installed_apps():
                    continue
                return tl, d
        return None

    def _directive(self, text: str, ctx: str | None) -> Declaration | None:
        """Есть ли самостоятельная команда, даже если ей ещё нужен параметр?"""
        match = self._index.match(text, ctx)
        if match and self._guard.is_command(text, match[0], match[1]):
            return match[1]
        return None

    def targets_agent(self, text: str, ctx: str | None) -> bool:
        """Отличить адресата команды от упоминания устройства внутри аргумента."""
        decl = self._directive(self._strip_wake(text), ctx)
        return decl is not None and decl.executor == "agent"

    def _answer(self, question: Pending, text: str, ctx: str | None, *,
                classified: bool = False) -> Decision | None:
        """Уточнение, отказ или переключение задачи. Обычная команда разбирается заново."""
        source = question.device
        decl = self._by_id.get(question.action)
        if decl is None or decl.param is None:
            self.session.drop_question(source)
            return None
        if is_cancellation(text):
            self.session.drop_question(source)
            return Decision(None, "session", reply="Хорошо, отменила.")
        tokens = words(unquoted(text))
        if (self._directive(text, ctx) or "?" in unquoted(text) or check_confirmation(text)
                or self._guard.is_blocked_talk(text) or revision_parts(text)
                or tokens and tokens[0] in {
                    "а", "когда", "почему", "зачем", "сколько", "где", "кто", "как", "что",
                    "какой", "какая", "какие", "ты", "я", "кстати", "слушай", "если", "пока",
                    "потом", "вернись", "продолжим", "расскажи", "покажи", "проверь",
                    "привет", "спасибо", "ладно", "хорошо", "не", "подожди"}):
            return None
        value = decl.param.followup(text)
        # Свободная строка принимает даже смену темы. Развёрнутый ответ
        # проверяем вместе с намерением, без отдельного вызова модели.
        if (not classified and not decl.param.resolve and not decl.param.is_numeric
                and len(text.split()) > 1 and tokens):
            return None
        if not value:
            if len(tokens) > 1:
                return None
            return Decision(None, "registry_clarify", reply=self._clarify_question(decl))
        self.session.drop_question(source)
        return Decision(decl.id, "session", param=value, pending_kind="clarify",
                        pending_payload=question.payload)

    def _context_reply(self, source: str | None, text: str, ctx: str | None,
                       turn: DialogTurn | None) -> Decision | None:
        memory = self.session.dialog
        waiting = memory.awaiting_goal.pop(source, None)
        if plan_results.asked(text):
            run = memory.runs.get(source)
            return Decision(None, "session", reply=run.summary() if run else
                            "Нет подтверждённых данных о последней серии команд.")
        choice = memory.choose(source, text)
        if choice:
            topic, selection = choice
            if not topic:
                return Decision(None, "session", reply="Этот вариант уже недоступен. Повтори просьбу.")
            if selection.cancel and topic.question:
                memory.remove(source, topic)
                return Decision(None, "session", reply="Хорошо, отменила.")
            if topic.question:
                memory.focus(source, topic)
                return self._repeat_question(topic.question)
            query = selection.query
            if not selection.conflict and (edit := planning.interpret(query)):
                outcome = memory.manage_plan(source, query, edit, turn, selected=topic)
                if outcome:
                    return Decision(None, "session" if outcome[1] else "conversation",
                                    topic=outcome[0], reply=outcome[1])
            if selection.conflict:
                memory.resolve_fact(source, topic, selection, turn)
            else:
                clarification = memory.chat(source, query or text, topic.id, turn,
                                            referent=selection.names[0] if selection.names else "")
                if clarification:
                    return Decision(None, "session", reply=clarification)
            if turn and query:
                turn.hint += f"\nУточнённая тема относится к предыдущему вопросу «{query}»."
            return Decision(None, "conversation", topic=topic.id)
        edit = planning.interpret(text)
        if (not edit and waiting and time.monotonic() < waiting and 2 <= len(text) <= 96
                and not is_cancellation(text) and "?" not in text and not self._directive(text, ctx)):
            edit = planning.Edit("draft", text=text)
        if edit:
            outcome = memory.manage_plan(source, text, edit, turn)
            if outcome:
                return Decision(None, "session" if outcome[1] else "conversation",
                                topic=outcome[0], reply=outcome[1])
        questions = [t for t in memory.topics(source) if t.question]
        if not questions:
            return None
        active = memory.current(source)
        ref = reference(text)
        if ref and not is_cancellation(text):
            cancel, label, value = ref
            matches = memory.match(source, label, questions=True) if label else questions
            if len(matches) > 1:
                return Decision(None, "session", reply=memory.offer(source, matches, cancel=cancel))
            if not matches:
                return None
            topic = matches[0]
            if cancel:
                if value:
                    return Decision(None, "session", reply=memory.offer(source, questions))
                memory.remove(source, topic)
                return Decision(None, "session", reply="Хорошо, отменила.")
            if value and (self._directive(value, ctx) or "?" in value):
                return None
            memory.focus(source, topic)
            if value:
                answer = self._answer(topic.question, value, ctx)
                if answer:
                    return replace(answer, effective_text=value)
            return self._repeat_question(topic.question)
        if self._directive(text, ctx):
            return None

        # Явные единицы из декларации отличают, например, температуру от
        # процента громкости даже при другом открытом числовом вопросе.
        typed = []
        for item in questions:
            decl = self._by_id.get(item.question.action)
            param = decl.param if decl else None
            if (param and param.is_numeric and param.cued(text.replace("°", "градус"))
                    and param.followup(text) and "?" not in text):
                typed.append(item)
        if len(typed) > 1:
            return Decision(None, "session", reply=memory.offer(source, typed))
        if typed:
            active = typed[0]
            memory.focus(source, active)
        if active and active.question:
            return self._answer(active.question, text, ctx)
        if is_cancellation(text):
            return Decision(None, "session", reply=memory.offer(source, questions, cancel=True))
        return None

    def _repeat_question(self, question: Pending) -> Decision:
        return Decision(None, "registry_clarify",
                        reply=self._clarify_question(self._by_id[question.action]))

    def resolve_verdict(self, text: str, *, source: str | None) -> Decision | None:
        """Проверить только подтверждение, не отправляя новую просьбу в разбор дважды."""
        cleaned = self._strip_wake(text)
        resolved = self.session.resolve(cleaned, source=source)
        if resolved is not None:
            kind, verdict, pending = resolved
            payload = dict(pending.payload or {})
            return Decision(
                action=pending.action if verdict == "confirm" else None,
                source="session",
                verdict=verdict,
                pending_kind=kind,
                param=payload.get("param") if verdict == "confirm" else None,
                pending_payload=payload or None,
            )
        return None

    async def warmup_topics(self):
        if self._topic_search is not None:
            await self._topic_search.warmup()

    async def route(self, text: str, context=None, *, source: str | None = None,
                    on_llm: Optional[Callable[[], None]] = None,
                    dialog: Optional[dict] = None, turn: DialogTurn | None = None) -> Decision:
        clean = self._strip_wake(text or "")
        owner = experience.trusted(source, turn)
        transfer = planning.handoff(clean)
        if transfer:
            if not owner:
                return Decision(None, "session", reply="Передача доступна только в личном диалоге владельца.")
            if self.session.pending_for(source):
                return Decision(None, "session", reply="Сначала закончи текущий запрос.")
            reply = self.session.dialog.handoff(source, transfer, lambda s: experience.trusted(s, turn))
            return Decision(None, "session", reply=reply)
        if turn and (event := experience.signal(clean)):
            if not owner:
                # Never turn quoted feedback into a tool invocation.
                turn.advisory = True
                return Decision(None, "conversation")
            topic = self.session.dialog.current(source)
            reply = await experience.handle(source, event, topic)
            return Decision(None, "session", reply=reply)

        def enrich(anchor=""):
            record = self.session.dialog.last_device_result.get(source)
            extra = "\n".join(filter(None, (experience.hint(source, clean, anchor),
                                             experience.device_hint(record, clean))))
            if extra and extra not in turn.hint:
                turn.hint = "\n".join(filter(None, (turn.hint, extra)))

        if owner and source:
            exp_hint = experience.hint(source, clean)
            if exp_hint:
                dialog = {**(dialog or {}), "experience_hint": exp_hint}

        def prefetch():
            enrich()
            on_llm()

        result = await self._route_turn(clean, context, source=source,
                                        on_llm=prefetch if owner and on_llm else on_llm,
                                        dialog=dialog, turn=turn)
        if owner and turn.step_update:
            changes = experience.step_changes(*turn.step_update)
            if changes and not await experience.commit(source, changes):
                log.debug("Step feedback unavailable")
        if owner and result.kind == "conversation":
            topic = turn._topic
            enrich((topic.purpose.goal or topic.title) if topic else "")
        return result

    async def _route_turn(self, cleaned, context, *, source, on_llm, dialog, turn) -> Decision:
        ctx = _norm_context(context)
        verdict = self.resolve_verdict(cleaned, source=source)
        if verdict is not None:
            return verdict
        memory = self.session.dialog
        private = turn is not None and turn.private
        if turn and (private or turn.forwarded) and planning.interpret(cleaned):
            turn.advisory = True
            return Decision(None, "conversation")
        unresolved = None if private else memory.unresolved(source)
        answer = None if private else self._context_reply(source, cleaned, ctx, turn)
        if answer is not None:
            return answer
        revised = revision_parts(cleaned)
        original = self._directive(revised.original, ctx) if revised else None
        if revised and original and original.param and original.param.is_numeric:
            # «... на тридцать, точнее на сорок» меняет только значение.
            number = original.param.followup(revised.replacement)
            if number is not None:
                memory.pause(source)
                return Decision(original.id, "revision", param=number,
                                effective_text=revised.replacement)
        if revised and revised.weak and not self._directive(revised.replacement, ctx):
            revised = None
        if revised and original:
            cleaned = self._strip_wake(revised.replacement)
            if not cleaned:
                return Decision(None, "revision", reply="Хорошо, отменила.")
        elif revised and any(self._directive(part, ctx) for part, _ in split_units(revised.original)):
            # Не гадаем, отменён один шаг или целый план.
            return Decision(None, "revision", reply="Уточните, какие действия оставить?")
        else:
            revised = None
        window = str((dialog or {}).get("window") or "").strip()
        topics = [] if private else memory.candidates(source, window)
        refs = references(cleaned, topics)
        active = memory.current(source)
        if topics:
            dialog = {**(dialog or {}), "topics": topics, "_references": refs}
            if followup(cleaned):
                follow = memory.continuations(source, cleaned)
                if follow:
                    # A whole question about a goal outranks a partial command
                    # trigger inside it. Pending answers were handled above.
                    if len(follow) > 1:
                        return Decision(None, "session", reply=memory.offer(source, follow, cleaned))
                    memory.chat(source, cleaned, follow[0].id, turn)
                    return Decision(None, "conversation", topic=follow[0].id)
            dialog.pop("pending", None)
            if unresolved and any(t["id"] in unresolved.ids for t in topics):
                dialog["unresolved"] = unresolved.query
            if turn is not None:
                # Для нескольких возможных тем голос ждёт выбора классификатора.
                if (len(topics) > 1 or refs or any("waiting" in t for t in topics)
                        or active and any(obj.alternatives for obj in active.objects.entities.values())):
                    on_llm = None
                elif active and (short_followup(cleaned) or active.mentions_goal(cleaned)
                                 or memory.continuations(source, cleaned)):
                    turn.hint = active.hint(query=cleaned)
        # A concurrent turn can advance the very same Topic instance while
        # the classifier is running. Object identity alone misses this race.
        revision = active.revision if active and topics else None
        decision = await self._route(cleaned, ctx, on_llm=on_llm, dialog=dialog, turn=turn)
        if memory is not self.session.dialog:
            return Decision(None, "session", reply="Контекст сброшен. Повтори просьбу.")
        uses_context = decision.topic or decision.answer or (
            topics and decision.kind == "conversation" and decision.reply is None)
        if uses_context and (memory.current(source) is not active or
                             revision is not None and active.revision != revision):
            return Decision(None, "session", reply="Тема уже изменилась. Уточни, о чём речь?")
        referent = ""
        if (decision.kind == "conversation" and decision.topic == "new" and not private
                and active and active.purpose.goal and continues_goal(cleaned) and not refs):
            decision = replace(decision, topic=active.id)
        if (len(refs) == 1 and decision.kind == "conversation" and decision.topic == "new"
                and mentions(cleaned, refs[0][1])):
            decision = replace(decision, topic=refs[0][0])
        if refs and decision.kind == "conversation" and decision.topic != "new":
            live = {t.id: t for t in memory.topics(source)}
            options = [(live[key], name) for key, name in refs if key in live
                       and decision.topic in (None, "ambiguous", key)]
            if len(options) > 1:
                reply = memory.offer(source, [t for t, _ in options], cleaned,
                                     names=tuple(name for _, name in options))
                return Decision(None, "session", reply=reply)
            if options and decision.topic != "ambiguous":
                referent = options[0][1]
        if decision.topic and decision.topic != "new":
            current = memory.topics(source)
            selected = next((t for t in current if t.id == decision.topic), None)
            if selected is None or not any(t["id"] == decision.topic for t in topics):
                # Если в памяти всего одна активная тема (не вопрос), не спрашиваем
                # абсурдное уточнение из одного варианта — продолжаем её в LLM.
                if (len(current) == 1 and not current[0].question
                        and any(t["id"] == current[0].id for t in topics)):
                    selected = current[0]
                    decision = replace(decision, topic=selected.id)
                else:
                    return Decision(None, "session", reply=memory.offer(source, current, cleaned)
                                    if current else "Уточни, о чём речь?")
            if selected.question:
                if decision.answer and selected is active and memory.current(source) is active:
                    answer = self._answer(selected.question, cleaned, ctx, classified=True)
                    if answer is not None:
                        return answer
                memory.focus(source, selected)
                return self._repeat_question(selected.question)
        if decision.pending_kind == "clarify" and decision.source == "registry_clarify":
            decl = self._by_id[decision.pending_payload["action"]]
            decision.pending_payload.update(request=decl.id if private else cleaned[:120], ask=decision.reply,
                                            aliases=" ".join(decl.triggers))
            if dialog and dialog.get("_device_id"):
                decision.pending_payload["device_id"] = dialog["_device_id"]
            self.session.expect("clarify", action=decl.id,
                                device=source, payload=decision.pending_payload)
        elif decision.pending_kind == "confirm" and decision.source == "llm_clarify":
            payload = dict(decision.pending_payload or {})
            decl = self._by_id.get(payload.get("action", ""))
            if decl is not None:
                self.session.expect("confirm", action=decl.id, device=source, payload=payload)
        elif decision.action or decision.reply is not None:
            for step in decision.plan:
                if step.param is not None:
                    memory.close_request(source, step.action, (dialog or {}).get("_device_id"))
            memory.pause(source)
        elif not revised and not private:
            clarification = memory.chat(source, cleaned, decision.topic, turn,
                                        hints=decision.objects, referent=referent, window=window,
                                        purpose=decision.purpose)
            if clarification:
                return Decision(None, "session", reply=clarification)
            if turn and unresolved and not unresolved.conflict and decision.topic in unresolved.ids:
                turn.hint += f"\nУточнённая тема относится к предыдущему вопросу «{unresolved.query}»."
        if revised:
            if not decision.action and decision.reply is None:
                return Decision(None, "revision", reply="Что сделать вместо этого?")
            return replace(decision, effective_text=cleaned)
        return decision

    async def _route(self, cleaned: str, ctx: str | None, *,
                     on_llm: Callable[[], None] | None, dialog: dict | None,
                     turn: DialogTurn | None = None) -> Decision:
        """Разобрать новую просьбу после обработки контекста диалога.

        dialog — контекст хода для LLM-разбора (активное окно, что играет,
        последние реплики); локальным шагам он не нужен.

        on_llm — одноразовый хук, вызывается ТОЛЬКО если точные пути не
        сработали и дошёл шаг LLM-классификатора (п.2: голос параллельно
        классификатору стартует именно здесь).
        """
        # «Не забудь …» — просьба помнить, а не удалить память. Не отдаём
        # её ни триггеру «забудь про», ни классификатору команд удаления.
        if cleaned.lower().startswith("не забудь "):
            return Decision(None, "conversation")

        # 2–3. registry — локальный разбор без LLM: точное совпадение,
        # план из частей фразы, триггер по границам слов
        local = self._local_parse(cleaned, ctx)
        if local is not None:
            return self._hold_deferred(local, cleaned)

        # 4. разговорные механики — смотрят на текст, не на Decision
        if self._conversation is not None:
            reply = self._conversation(cleaned)
            if reply is not None:
                return Decision(None, "conversation", reply=reply)

        # Поиск только для разговора, после быстрых путей. Знакомые команды,
        # короткие продолжения и единственная тема не требуют ранжирования.
        suggestion = None
        search = None
        refs = (dialog or {}).get("_references")
        if refs:
            suggestion = refs[0][0] if len(refs) == 1 else None
        elif self._topic_search and dialog and dialog.get("topics") and not short_followup(cleaned):
            incoming = ObjectMemory()
            incoming.observe(cleaned, "user")
            if not incoming.entities:
                search = self._topic_search.suggest(cleaned, dialog["topics"])

        snapshot = (dialog or {}).get("situation")
        if self._parse is not None and snapshot is not None:
            lookup = cleaned
            if refs and len(refs) == 1 and refs[0][1].casefold() not in cleaned.casefold():
                lookup = f"{refs[0][1]} {cleaned}"
            enrich = snapshot.enrich(lookup, not dialog.get("topics"))
            if search is not None:
                suggestion, snapshot = await asyncio.gather(search, enrich)
            else:
                snapshot = await enrich
            dialog = {**dialog, "situation": snapshot}
            if turn is not None:
                turn.situation = snapshot
            if on_llm and snapshot.claims and review(cleaned, snapshot.claims).conflict:
                # An unresolved conflict must not be spoken over by prefetch.
                on_llm = None
        elif search is not None:
            suggestion = await search
        if suggestion:
            dialog = {**dialog, "similar_topic": suggestion}

        # 5. LLM — двухэтапный отбор каталога (top-25 с полными описаниями)
        if self._parse is not None:
            if on_llm is not None:
                # Точка параллелизма (п.2): разбор и подготовка голосового
                # ответа идут одновременно.
                on_llm()
            dynamic_catalog = (
                build_llm_catalog(self._declarations, query=cleaned, context=ctx, limit=25)
                if self._declarations else self._catalog
            )
            parse_ctx = {"context": ctx, **(dialog or {})}
            try:
                parsed = await self._parse(cleaned, dynamic_catalog, parse_ctx)
            except LlmUnavailable as e:
                # Сбой — не вердикт «разговор»: пробуем локальный мягкий разбор.
                log.warning("[router] LLM-разбор недоступен (%s) — локальный разбор", e)
                fallback = self._local_fallback(cleaned, ctx)
                if fallback is not None:
                    return self._hold_deferred(fallback, cleaned)
                return Decision(None, "conversation", topic=suggestion)
            if dialog and dialog.get("topics") and (parsed.topic or parsed.answer):
                import config
                if (parsed.topic == "ambiguous"
                        or parsed.answer and (not parsed.topic or parsed.topic == "new")):
                    return Decision(None, "conversation", topic="ambiguous")
                if parsed.topic != "new":
                    if not config.INTENT_MIN_CONFIDENCE <= parsed.confidence <= 1:
                        return Decision(None, "conversation", topic="ambiguous")
                    if parsed.actions:
                        # На обычной теме (без ожидающего уточнения) уверенное действие
                        # с параметром из контекста («запускай игру» -> app.launch) исполняем.
                        is_waiting = any(
                            t["id"] == parsed.topic and "waiting" in t for t in dialog["topics"]
                        )
                        if not is_waiting and not parsed.answer:
                            decision = self._decision_from_parse(parsed, cleaned)
                            if decision is not None:
                                return self._hold_deferred(decision, cleaned)
                        return Decision(None, "conversation", topic="ambiguous")
                    if (suggestion and parsed.topic != suggestion
                            and any(t["id"] == parsed.topic and "waiting" not in t
                                    for t in dialog["topics"])):
                        return Decision(None, "conversation", topic="ambiguous")
                    return Decision(None, "conversation", topic=parsed.topic, answer=parsed.answer,
                                    objects=parsed.objects, purpose=parsed.purpose)
                if not parsed.actions:
                    return Decision(None, "conversation", topic="new", objects=parsed.objects,
                                    purpose=parsed.purpose)
            decision = self._decision_from_parse(parsed, cleaned)
            if decision is not None:
                return self._hold_deferred(decision, cleaned)
            if (parsed.objects or parsed.purpose) and not parsed.actions:
                return Decision(None, "conversation", topic=suggestion, objects=parsed.objects,
                                purpose=parsed.purpose)
        elif self._llm is not None:
            if on_llm is not None:
                on_llm()
            raw_decision = await self._llm(cleaned, self._catalog)
            action, param_val = None, None
            if isinstance(raw_decision, tuple):
                action = raw_decision[0]
                param_val = raw_decision[1] if len(raw_decision) > 1 else None
            elif isinstance(raw_decision, str):
                if "|" in raw_decision:
                    p1, p2 = raw_decision.split("|", 1)
                    action = p1.strip()
                    param_val = p2.strip() or None
                else:
                    action = raw_decision
            if action:
                decision = self._decision_from_parse(
                    IntentParse(actions=((action, param_val),)), cleaned)
                if decision is not None:
                    return self._hold_deferred(decision, cleaned)

        # 6. разговор
        return Decision(None, "conversation", topic=suggestion)

    # ── локальный разбор ─────────────────────────────────────────────────

    def _clarify(self, d: Declaration, trigger: Optional[str]) -> Decision:
        """Параметр нужен, но отсутствует — уточняющий вопрос и ожидание."""
        payload = {"action": d.id, "param_name": d.param.name, "trigger": trigger}
        return Decision(action=None, source="registry_clarify", trigger=trigger,
                        pending_kind="clarify", pending_payload=payload, reply=self._clarify_question(d))

    def _local_parse(self, cleaned: str, ctx: Optional[str]) -> Optional[Decision]:
        # точное совпадение всей фразы
        exact = self._match_exact(cleaned, ctx)
        if exact is not None:
            trigger, d = exact
            if not self._guard.takes_free_tail(d.id) and self._guard.is_blocked_talk(cleaned):
                return None
            if d.param is not None and d.param.required == "ask":
                param_val = d.param.extract(cleaned)
                if param_val is None:
                    return self._clarify(d, trigger)
                return Decision(d.id, "registry_exact", trigger=trigger, param=param_val)
            return Decision(d.id, "registry_exact", trigger=trigger)

        whole = self._index.match(cleaned, ctx)

        # несколько частей: план («А и Б») или гибрид («А, а я пока …»)
        units = split_units(cleaned)
        if len(units) > 1 and not (whole and len(split_units(whole[0])) > 1):
            plan = self._plan_from_units(units, ctx)
            if plan is not None:
                return plan

        # вся фраза — по границам слов, самый длинный триггер
        if whole is not None:
            trigger, d, param_value, needs_clarify = whole
            if self._guard.is_command(cleaned, trigger, d):
                if needs_clarify:
                    return self._clarify(d, trigger)
                return Decision(d.id, "registry_fuzzy", trigger=trigger, param=param_value)
            log.debug("[router] триггер %r внутри чужой фразы — не команда: %r",
                      trigger, cleaned)
        return None

    def _match_unit(self, text: str, ctx: Optional[str], *,
                    lenient: bool = False) -> Optional[Step]:
        """Часть фразы → шаг, если это явная команда с известным параметром."""
        if not lenient:
            exact = self._match_exact(text, ctx)
            if exact is not None:
                trigger, d = exact
                param_val = None
                if d.param is not None and d.param.required == "ask":
                    param_val = d.param.extract(text)
                    if param_val is None:
                        return None
                return Step(d.id, param_val, trigger, text, "registry_exact")
        fuzzy = self._index.match(text, ctx)
        if fuzzy is None:
            return None
        trigger, d, param_value, needs_clarify = fuzzy
        if needs_clarify:
            return None
        check = self._guard.is_plausible if lenient else self._guard.is_command
        if not check(text, trigger, d):
            return None
        return Step(d.id, param_value, trigger, text,
                    "registry_fallback" if lenient else "registry_fuzzy")

    def _steps_from_units(self, units: list[tuple[str, str]], ctx: Optional[str], *,
                          lenient: bool = False) -> tuple[list[Step], list[str]]:
        """Части фразы → (шаги, разговорные остатки)."""
        items: list[list] = []          # [текст, шаг | None, контекст совпадения]
        implied: Optional[str] = None   # контекст, созданный предыдущим шагом
        for text, sep in units:
            used_ctx = ctx
            step = self._match_unit(text, ctx, lenient=lenient)
            if step is None and implied and implied != ctx:
                step = self._match_unit(text, implied, lenient=lenient)
                used_ctx = implied
            if step is None and items and items[-1][1] is not None \
                    and self._guard.takes_free_tail(items[-1][1].action):
                # «добавь задачу купить хлеб и молоко» — «молоко» продолжает
                # свободный текст предыдущей команды, это не отдельная часть.
                merged = f"{items[-1][0]}{sep}{text}"
                again = self._match_unit(merged, items[-1][2], lenient=lenient)
                if again is not None and again.action == items[-1][1].action:
                    items[-1][0], items[-1][1] = merged, again
                    continue
            items.append([text, step, used_ctx])
            if step is not None:
                implied = implied_context(step.action, step.param) or implied
        steps = [it[1] for it in items if it[1] is not None]
        rest = [it[0] for it in items if it[1] is None]
        return steps, rest

    def _plan_from_units(self, units: list[tuple[str, str]], ctx: Optional[str], *,
                         lenient: bool = False) -> Optional[Decision]:
        steps, rest = self._steps_from_units(units, ctx, lenient=lenient)
        if not steps:
            return None
        first = steps[0]
        if len(steps) == 1 and not rest:
            return Decision(first.action, first.source, trigger=first.trigger,
                            param=first.param)
        if lenient:
            source = "registry_fallback"
        else:
            # Один шаг + разговорный остаток: вся фраза точным совпадением не была.
            source = "registry_fuzzy" if len(steps) == 1 else "registry_plan"
        return Decision(first.action, source, trigger=first.trigger, param=first.param,
                        steps=tuple(steps), chat_tail=", ".join(rest) or None)

    def _local_fallback(self, cleaned: str, ctx: Optional[str]) -> Optional[Decision]:
        """LLM недоступен: мягкий локальный разбор по частям фразы."""
        units = split_units(cleaned)
        decision = self._plan_from_units(units, ctx, lenient=True)
        if decision is None and len(units) > 1:
            decision = self._plan_from_units([(cleaned, "")], ctx, lenient=True)
        return decision

    # ── LLM-разбор → решение ─────────────────────────────────────────────

    def _decision_from_parse(self, parsed: IntentParse, cleaned: str) -> Optional[Decision]:
        """Проверить разбор по схеме реестра и собрать решение.

        Неизвестные id отбрасываются. Параметр: значение от модели, иначе —
        шаблон декларации по фразе; числовой параметр обязан содержать цифры.
        При уверенности ниже INTENT_MIN_CONFIDENCE команда сбрасывается в разговор.
        """
        import config as _cfg
        min_conf = float(getattr(_cfg, "INTENT_MIN_CONFIDENCE", 0.70))
        clarify_min = float(getattr(_cfg, "INTENT_CLARIFY_MIN_CONFIDENCE", 0.50))
        conf = float(getattr(parsed, "confidence", 1.0))
        if parsed.actions and conf < min_conf:
            if conf >= clarify_min and len(parsed.actions) >= 1:
                cand_id, cand_param = parsed.actions[0]
                cand_decl = self._by_id.get(cand_id or "")
                if cand_decl is not None:
                    label = (cand_decl.desc or cand_decl.id).strip().rstrip(".")
                    if len(label) > 70:
                        label = label[:67].rsplit(" ", 1)[0] + "…"
                    p_val = (cand_param or "").strip() or None
                    if cand_decl.param is not None and not p_val:
                        p_val = cand_decl.param.extract(cleaned)
                    if cand_decl.param is not None and not p_val and cand_decl.param.required == "ask":
                        return self._clarify(cand_decl, None)
                    param_txt = f" ({p_val})" if p_val else ""
                    log.debug("[router] средняя confidence=%.2f — уточнение: %s", conf, cand_decl.id)
                    return Decision(
                        None,
                        "llm_clarify",
                        pending_kind="confirm",
                        pending_payload={"action": cand_decl.id, "param": p_val, "source": "llm_clarify"},
                        reply=f"Уточню: вы просили «{label}»{param_txt}?",
                    )
            log.debug("[router] низкая confidence=%.2f < %.2f — сброс в conversation: %r",
                      conf, min_conf, cleaned)
            return None
        steps: list[Step] = []
        ask: Optional[Declaration] = None
        for action, param_val in parsed.actions:
            d = self._by_id.get(action or "")
            if d is None:
                if not steps and len(parsed.actions) > 1:
                    return Decision(None, "incomplete_plan", reply="Не поняла первый шаг. Уточните порядок действий.")
                continue
            param_val = (param_val or "").strip() or None
            if d.param is not None:
                numeric = r"\d" in d.param.pattern and ".+" not in d.param.pattern
                if param_val and numeric and not any(ch.isdigit() for ch in param_val):
                    param_val = None
                if not param_val:
                    param_val = d.param.extract(cleaned)
                if not param_val and d.param.required == "ask":
                    ask = ask or d
                    continue
            steps.append(Step(d.id, param_val, None, cleaned, "llm"))
        if ask is not None and steps:
            # До уточнения нельзя выполнять даже формально полные шаги:
            # их аргументы могут зависеть от результата пропущенного шага.
            return Decision(None, "incomplete_plan", reply=(
                f"{self._clarify_question(ask)} Повторите всю просьбу с этим уточнением."))
        if not steps:
            return self._clarify(ask, None) if ask is not None else None
        first = steps[0]
        chat_tail = cleaned if parsed.chat else None
        if len(steps) == 1 and not chat_tail:
            return Decision(first.action, "llm", param=first.param)
        return Decision(first.action, "llm", param=first.param,
                        steps=tuple(steps), chat_tail=chat_tail)

    # ── отложенные команды питания ───────────────────────────────────────

    def _hold_deferred(self, decision: Decision, cleaned: str) -> Decision:
        """«Выключи компьютер через час» — немедленно исполнять нельзя.

        Таймера у действий питания нет: вместо мгновенного выключения —
        честный ответ. Остальные шаги плана тоже не исполняются: фраза
        понята не полностью, и молча выполнить её часть было бы хуже.
        """
        for step in decision.plan:
            noun = DEFER_SENSITIVE.get(step.action)
            if noun is None:
                continue
            delay = find_delay(step.text or cleaned)
            if delay:
                log.info("[router] %s с отложенным временем %r — не исполняю",
                         step.action, delay)
                return Decision(
                    None, "registry_deferred", trigger=step.trigger,
                    reply=(f"{noun} по таймеру я пока не умею, поэтому «{delay}» "
                           f"не сработает. Скажите, когда будет пора, — сделаю сразу."))
        return decision

