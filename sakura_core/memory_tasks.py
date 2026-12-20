"""Фоновые задачи памяти: батч-экстракция с Mem0-разрешением конфликтов, суммаризация, daily_analysis.

Перенесено из main.py (stage 7D).
"""

from __future__ import annotations

import asyncio
import json
import logging
import re
import threading
from datetime import datetime

import config
from config import get_active_key, mark_key_used, MAIN_MODEL, BACKGROUND_MODEL_CHAIN  # noqa: F401 (compat for tests)
from memory.memory import (
    get_history, clear_history,
    needs_daily_analysis, mark_analysis_done,
    save_session_summary, clear_session_summary,
)
from modules.jsonio import save_json
from modules.threads import extract_threads
from memory.db import (
    add_to_category as db_add_to_category,
    delete_memory,
    find_similar_candidates,
    update_memory,
    write_gate_open,
)

log = logging.getLogger(__name__)

_REMEMBER_TRIGGER_RE = re.compile(r"\b(запомни|запиши|не\s+забудь)\b", re.IGNORECASE)
_TRIVIAL_TURN_RE = re.compile(
    r"^(привет\w*|хай|здравствуй\w*|здаров\w*|ку|доброе\s+утро|добрый\s+день|"
    r"добрый\s+вечер|спокойной\s+ночи|пока|ок|окей|ok|да|нет|ага|угу|"
    r"спасибо|спс|благодарю|понятно|ясно|хорошо|ладно|круто|класс|супер)[!.,?\s]*$",
    re.IGNORECASE,
)

_buffer_lock = threading.Lock()
_extract_buffer: list[tuple[str, str]] = []
_idle_flush_timer: asyncio.TimerHandle | None = None


def _parse_json_dict(raw: str) -> dict | None:
    if not raw or not isinstance(raw, str):
        return None
    text = raw.strip()
    if text.startswith("```"):
        text = re.sub(r"^```[a-zA-Z]*\s*|\s*```$", "", text).strip()
    m = re.search(r"\{.*\}", text, re.DOTALL)
    if not m:
        return None
    try:
        data = json.loads(m.group(0))
        return data if isinstance(data, dict) else None
    except ValueError:
        return None


def _extract_response_schema():
    from google.genai import types as _t
    str_arr = _t.Schema(type="ARRAY", items=_t.Schema(type="STRING"))
    return _t.Schema(
        type="OBJECT",
        required=[
            "facts", "interests", "preferences", "achievements",
            "patterns", "events", "notes", "entities", "relations",
        ],
        properties={
            "facts": str_arr,
            "interests": str_arr,
            "preferences": str_arr,
            "achievements": str_arr,
            "patterns": str_arr,
            "events": str_arr,
            "notes": str_arr,
            "entities": _t.Schema(
                type="ARRAY",
                items=_t.Schema(
                    type="OBJECT",
                    required=["name", "type"],
                    properties={
                        "name": _t.Schema(type="STRING"),
                        "type": _t.Schema(type="STRING"),
                        "date": _t.Schema(type="STRING", nullable=True),
                    },
                ),
            ),
            "relations": _t.Schema(
                type="ARRAY",
                items=_t.Schema(
                    type="OBJECT",
                    required=["from", "to", "rel"],
                    properties={
                        "from": _t.Schema(type="STRING"),
                        "to": _t.Schema(type="STRING"),
                        "rel": _t.Schema(type="STRING"),
                    },
                ),
            ),
        },
    )


def _mem0_decision_schema():
    from google.genai import types as _t
    return _t.Schema(
        type="OBJECT",
        required=["ops"],
        properties={
            "ops": _t.Schema(
                type="ARRAY",
                items=_t.Schema(
                    type="OBJECT",
                    required=["op"],
                    properties={
                        "op": _t.Schema(type="STRING", enum=["ADD", "UPDATE", "DELETE", "NOOP"]),
                        "target_id": _t.Schema(type="INTEGER", nullable=True),
                        "text": _t.Schema(type="STRING", nullable=True),
                    },
                ),
            ),
        },
    )


def _summarize_response_schema():
    from google.genai import types as _t
    return _t.Schema(
        type="OBJECT",
        required=["summary"],
        properties={"summary": _t.Schema(type="STRING")},
    )


def _daily_response_schema():
    from google.genai import types as _t
    str_arr = _t.Schema(type="ARRAY", items=_t.Schema(type="STRING"))
    return _t.Schema(
        type="OBJECT",
        required=["patterns", "preferences"],
        properties={
            "patterns": str_arr,
            "preferences": str_arr,
        },
    )


def _is_explicit_remember(text: str) -> bool:
    return bool(_REMEMBER_TRIGGER_RE.search(text or ""))


def _is_trivial_turn(user_message: str) -> bool:
    s = (user_message or "").strip()
    return not s or bool(_TRIVIAL_TURN_RE.match(s))


async def clean_slate():
    """Полный сброс памяти Сакуры (SQLite + chat.db + JSON + буфер)."""
    from sakura_core.bridge import get_router
    get_router().session.cancel()
    clear_history()
    clear_session_summary()
    with _buffer_lock:
        _take_buffer()

    def _wipe_dbs():
        try:
            from memory.db import _conn, _cache_clear
            conn = _conn()
            for tbl in ("master_memory", "self_memory", "secret_diary", "entities", "edges",
                        "episodes", "conversation_threads", "sakura_capsules", "capsules"):
                try:
                    conn.execute(f"DELETE FROM {tbl}")
                except Exception:
                    pass
            for vtbl in ("vec_master", "vec_self"):
                try:
                    conn.execute(f"DELETE FROM {vtbl}")
                except Exception:
                    pass
            conn.commit()
            _cache_clear()
        except Exception as e:
            log.warning("[clean_slate] sakura.db: %s", e)
        try:
            from modules import chat_log
            if hasattr(chat_log, "clear"):
                chat_log.clear()
        except Exception as e:
            log.debug("[clean_slate] chat.db: %s", e)

    await asyncio.to_thread(_wipe_dbs)

    from memory.memory import MEMORY_FILE, _atomic_write
    empty = {
        "master":        {k: [] for k in ["facts","interests","preferences","achievements","patterns","events","notes"]},
        "last_updated":  str(datetime.now()),
        "last_analysis": None,
    }
    _atomic_write(MEMORY_FILE, empty)

    empty_rules = {
        "address":     None,
        "style":       [],
        "permissions": [],
        "behaviors":   [],
        "updated":     str(datetime.now()),
    }
    save_json("memory/rules.json", empty_rules)
    save_json("memory/timeline.json", [])

    log.info("[Протокол] Чистый лист выполнен.")


def guarded_add(cat: str, item: str):
    """Обёртка для reflection_loop: два барьера."""
    from modules.intimacy_mode import consume_check, is_intimate_content
    if consume_check():
        log.info("[memory] reflection write skipped: intimacy in window")
        return False
    if is_intimate_content(item):
        log.info("[memory] интимный фильтр (reflection): cat=%s, %d симв.", cat, len(item))
        return False
    return db_add_to_category(cat, item)


async def _resolve_mem0_fact(cat: str, item: str, layer: str) -> str:
    """Mem0-разрешение конфликтов с существующей памятью: ADD | UPDATE(id) | DELETE(id) | NOOP."""
    from sakura_core.llm import generate as _llm_generate
    from google.genai import types
    from modules.memory_validator import get_contradiction_candidates, validate_fact
    from modules.intimacy_mode import is_intimate_content

    if not write_gate_open() or is_intimate_content(item) or not validate_fact(item, cat)[0]:
        return ""

    candidates = await asyncio.to_thread(find_similar_candidates, cat, item, 0.78, 3)
    seen_ids = {c["id"] for c in candidates}
    for cand in await asyncio.to_thread(get_contradiction_candidates, item, cat, 3):
        if cand["id"] not in seen_ids:
            candidates.append(cand)
            seen_ids.add(cand["id"])
        if len(candidates) >= 3:
            break

    if not candidates:
        ok = await asyncio.to_thread(db_add_to_category, cat, item, layer)
        return f"ADD:{cat}" if ok is not False else ""

    existing_json = json.dumps(
        [{"id": c["id"], "text": c["text"]} for c in candidates[:3]],
        ensure_ascii=False,
    )
    prompt = (
        f"Категория: {cat}\n"
        f"Новый факт: {item}\n"
        f"Похожие существующие факты: {existing_json}\n\n"
        "Определи операции над памятью (Mem0):\n"
        "- NOOP — факт уже полностью отражён, менять ничего не нужно.\n"
        "- UPDATE — новый факт уточняет/исправляет существующий id (укажи target_id и обновлённый text).\n"
        "- DELETE — существующий факт id устарел или противоречит новому (укажи target_id; можно дополнить ADD нового).\n"
        "- ADD — новый независимый факт, добавить (укажи text).\n"
        'Верни JSON строго вида {"ops":[{"op":"ADD|UPDATE|DELETE|NOOP","target_id":null,"text":null}]}.'
    )
    try:
        schema = _mem0_decision_schema()
    except Exception:
        schema = None
    try:
        raw = await _llm_generate(
            [types.Content(role="user", parts=[types.Part(text=prompt)])],
            model=MAIN_MODEL,
            chain=BACKGROUND_MODEL_CHAIN,
            temperature=0.0,
            max_tokens=200,
            response_mime_type="application/json",
            response_schema=schema,
        )
        parsed = _parse_json_dict(raw)
    except Exception as e:
        log.debug(f"[memory] mem0 resolve fallback: {type(e).__name__}: {e}")
        parsed = None

    ops = (parsed or {}).get("ops") if isinstance(parsed, dict) else None
    if not isinstance(ops, list) or not ops:
        # A failed conflict check must not silently discard a new date or number.
        ok = await asyncio.to_thread(db_add_to_category, cat, item, layer, semantic_merge=False)
        return f"ADD:{cat}" if ok is not False else ""

    actions_done: list[str] = []
    valid_ids = {c["id"] for c in candidates[:3]}
    for entry in ops:
        if not isinstance(entry, dict):
            continue
        op = str(entry.get("op") or "").strip().upper()
        target_id = entry.get("target_id")
        new_text = str(entry.get("text") or item).strip()
        if not write_gate_open() or op == "NOOP":
            continue
        if op in ("UPDATE", "ADD") and (
            not validate_fact(new_text, cat)[0] or is_intimate_content(new_text)
        ):
            continue
        if op == "UPDATE" and type(target_id) is int and target_id in valid_ids:
            res = await asyncio.to_thread(update_memory, target_id, new_text, layer=layer)
            if res:
                actions_done.append(f"UPDATE#{target_id}:{cat}")
        elif op == "DELETE" and type(target_id) is int and target_id in valid_ids:
            if await asyncio.to_thread(delete_memory, target_id):
                actions_done.append(f"DELETE#{target_id}:{cat}")
        elif op == "ADD":
            # A resolved ADD is independent even if its vector is nearly identical.
            ok = await asyncio.to_thread(db_add_to_category, cat, new_text, layer, semantic_merge=False)
            if ok is not False:
                actions_done.append(f"ADD:{cat}")
    return ", ".join(actions_done)


async def _process_extract_batch(turns: list[tuple[str, str]]) -> None:
    if not turns:
        return
    if not write_gate_open():
        log.info("[memory] batch extraction skipped: write gate closed")
        return
    if not get_active_key():
        return
    try:
        from sakura_core.llm import generate as _llm_generate
        from google.genai import types
        from modules.intimacy_mode import is_intimate_content
        from modules.memory_validator import validate_fact

        dialogue_text = "\n---\n".join(
            f"Мастер: {u}\nСакура: {r}" for u, r in turns
        )
        prompt = (
            f"Фрагмент диалога ({len(turns)} реплик):\n{dialogue_text}\n\n"
            "Извлеки ТОЛЬКО то что Мастер явно сказал о себе. "
            "НЕ домысливай, НЕ делай выводов, НЕ интерпретируй. "
            "Только прямые факты из его слов. "
            "Игровой контекст (LEGO, Minecraft, GTA и т.д.) — это игра, не реальность. "
            "Команды ассистенту (следующий трек, пауза, открой и т.д.) — не записывать.\n"
            "Каждый факт помечай префиксом слоя:\n"
            "[L] — устойчивое: предпочтения, факты о Мастере, повторяющиеся паттерны, важные события жизни;\n"
            "[W] — временное: текущие задачи, состояния на этой неделе, незакрытые дела;\n"
            "Сиюминутное НЕ выводи вовсе: эмоции момента, обсуждения кода и архитектуры Sakura, "
            "разовые бытовые события, темы одного разговора.\n"
            'Верни JSON: {"facts":[],"interests":[],"preferences":[],'
            '"achievements":[],"patterns":[],"events":[],"notes":[],'
            '"entities":[{"name":"","type":"person|project|place|game|org|event|thing","date":""}],'
            '"relations":[{"from":"","to":"","rel":""}]}\n'
            "entities — люди/проекты/места/игры/события упомянутые в диалоге; "
            "date заполняй только для type=event в формате YYYY-MM-DD.\n"
            "relations — связи между ними.\n"
            "Если ничего нового — все массивы пустые. Максимум 3 пункта на массив."
        )
        try:
            schema = _extract_response_schema()
        except Exception:
            schema = None
        r = await _llm_generate(
            [types.Content(role="user", parts=[types.Part(text=prompt)])],
            model=MAIN_MODEL,
            chain=BACKGROUND_MODEL_CHAIN,
            response_mime_type="application/json",
            response_schema=schema,
        )
        if not r or not r.strip():
            log.warning("[memory] extraction skipped: LLM returned no response")
            return
        extracted = _parse_json_dict(r)
        if not extracted:
            return

        ents = extracted.pop("entities", []) or []
        rels = extracted.pop("relations", []) or []
        if ents or rels:
            try:
                from modules.graph import ingest as graph_ingest
                await asyncio.to_thread(graph_ingest, ents, rels)
            except Exception as _ge:
                log.debug(f"graph ingest: {_ge}")

        saved = []
        for cat, items in extracted.items():
            if not isinstance(items, list):
                continue
            for item in items:
                if not item or not isinstance(item, str):
                    continue
                layer = "long_term"
                if item.startswith("[L]"):
                    layer = "long_term"
                    item = item[3:].strip()
                elif item.startswith("[W]"):
                    layer = "working"
                    item = item[3:].strip()

                is_valid, reason = validate_fact(item, cat)
                if not is_valid:
                    log.debug(f"[memory] пропущено ({reason}): {item[:40]}")
                    continue
                if is_intimate_content(item):
                    log.info("[memory] интимный контент отфильтрован: cat=%s, %d симв.", cat, len(item))
                    continue
                res = await _resolve_mem0_fact(cat, item, layer)
                if res:
                    saved.append(f"{res}: {item[:40]}")
        if saved:
            log.info(f"[memory] батч({len(turns)}) обработан: {saved}")
        else:
            log.info(f"[memory] батч({len(turns)}): ничего нового не извлечено")

        for u, rep in turns:
            try:
                await asyncio.to_thread(extract_threads, u, rep)
            except Exception as _te:
                log.debug(f"threads: {_te}")

            try:
                from modules.capsules import should_create_sakura_capsule, create_sakura_capsule
                hint = should_create_sakura_capsule(u, rep)
                if hint:
                    await asyncio.to_thread(
                        create_sakura_capsule,
                        hint["observation"], hint["days"],
                        u[:80],
                    )
            except Exception as _ce:
                log.debug(f"sakura capsule: {_ce}")
    except Exception as e:
        log.error(f"Memory extraction error: {e}")


def _take_buffer():
    """Called under _buffer_lock. A scheduled timer never owns dialogue data."""
    global _idle_flush_timer
    if _idle_flush_timer is not None:
        _idle_flush_timer.cancel()
        _idle_flush_timer = None
    turns = list(_extract_buffer)
    _extract_buffer.clear()
    return turns


async def flush_memory_batch() -> None:
    with _buffer_lock:
        turns = _take_buffer()
    if turns:
        await _process_extract_batch(turns)


def _schedule_idle_flush() -> None:
    global _idle_flush_timer
    idle_s = float(getattr(config, "MEMORY_EXTRACT_IDLE_S", 300.0) or 0.0)
    if _idle_flush_timer is not None:
        _idle_flush_timer.cancel()
    if idle_s <= 0:
        return

    def fire():
        from sakura_core.tasks import spawn
        with _buffer_lock:
            if _idle_flush_timer is not timer:
                return
            turns = _take_buffer()
        if turns:
            spawn(_process_extract_batch(turns), name="memory-batch-idle-flush")

    timer = asyncio.get_running_loop().call_later(idle_s, fire)
    _idle_flush_timer = timer


async def extract_and_remember(user_message: str, reply: str, *, force: bool = False):
    """Буферизует содержательные реплики и запускает батч-экстракцию раз в N реплик или сразу по «запомни»."""
    from sakura_core.dialogue_sources import hypothetical
    if hypothetical(user_message):
        return False
    from modules.intimacy_mode import is_active as _im_active, is_intimate_content
    if _im_active() or not write_gate_open() or is_intimate_content(user_message) or is_intimate_content(reply):
        log.info("[memory] extraction skipped: intimacy mode, write gate or content")
        return False

    explicit = _is_explicit_remember(user_message)
    if not force and not explicit and _is_trivial_turn(user_message):
        return False

    batch_size = max(1, int(getattr(config, "MEMORY_EXTRACT_BATCH_SIZE", 6) or 6))
    ready_turns: list[tuple[str, str]] | None = None
    with _buffer_lock:
        _extract_buffer.append((user_message, reply))
        if force or explicit or len(_extract_buffer) >= batch_size:
            ready_turns = _take_buffer()
        else:
            _schedule_idle_flush()
            return False

    await _process_extract_batch(ready_turns)
    return True


async def summarize_session():
    from modules.intimacy_mode import is_active as _im_active
    from memory.memory import load_session_summary, get_turns_since_summary
    if _im_active():
        log.info("[memory] summarize_session skipped: intimacy mode active")
        return
    history = await asyncio.to_thread(get_history)
    if len(history) < 10:
        return
    if not get_active_key():
        return
    try:
        from sakura_core.llm import generate as _llm_generate
        from google.genai import types

        prev_summary = await asyncio.to_thread(load_session_summary)
        new_count = await asyncio.to_thread(get_turns_since_summary)
        slice_n = max(10, min(40, new_count + 4 if new_count else 24))
        hist_text = "\n".join([
            f"{'Мастер' if m['role'] == 'user' else 'Сакура'}: {m['parts'][0]}"
            for m in history[-slice_n:]
        ])
        prev_block = f"Предыдущее резюме:\n{prev_summary}\n\n" if prev_summary else ""
        try:
            schema = _summarize_response_schema()
        except Exception:
            schema = None
        r = await _llm_generate(
            [types.Content(role="user", parts=[types.Part(
                text=(
                    f"{prev_block}Сделай краткое резюме диалога (инкрементально обнови, "
                    f"сохранив важные прошлые факты, макс 300 слов). Верни JSON {{\"summary\":\"...\"}}:\n{hist_text}"
                )
            )])],
            model=MAIN_MODEL,
            chain=BACKGROUND_MODEL_CHAIN,
            response_mime_type="application/json",
            response_schema=schema,
        )
        parsed = _parse_json_dict(r)
        summary = (parsed.get("summary") if parsed else None) or (r or "").strip()
        if summary:
            await asyncio.to_thread(save_session_summary, summary)
            log.info("Резюме сессии обновлено (инкрементально, %d ходов)", slice_n)
    except Exception as e:
        log.error(f"Summarize error: {e}")


def _is_russian_user_fact(item: str) -> bool:
    """Отсекает английские мета-описания самой Сакуры из daily_analysis."""
    text = (item or "").strip()
    if len(text) < 8:
        return False
    cyr = sum(1 for ch in text if "а" <= ch.lower() <= "я" or ch.lower() == "ё")
    lat = sum(1 for ch in text if "a" <= ch.lower() <= "z")
    if cyr < 5 or lat > cyr:
        return False
    low = text.lower()
    self_meta = (
        "maintains a", "provides direct", "uses informal", "adopts a",
        "часто использует", "сакура ", "ассистент ", "как модель", "роль спутниц",
    )
    return not any(p in low for p in self_meta)


async def daily_analysis():
    while True:
        await asyncio.sleep(3600)
        from modules.intimacy_mode import is_active as _im_active_daily, is_intimate_content
        from modules.memory_validator import validate_fact
        if _im_active_daily() or not write_gate_open():
            log.info("[memory] daily analysis skipped: intimacy mode / write gate")
            continue
        if not await asyncio.to_thread(needs_daily_analysis):
            continue
        if not get_active_key():
            continue
        now = datetime.now().timestamp()
        history = [row for row in await asyncio.to_thread(get_history)
                   if row.get("role") == "user" and isinstance(row.get("at"), (float, int))
                   and now - 86400 < row["at"] <= now and row.get("parts")]
        if len(history) < 4:
            continue
        try:
            from sakura_core.llm import generate as _llm_generate
            from google.genai import types

            hist_text = "\n".join([f"{m['role']}: {m['parts'][0]}" for m in history[-40:]])
            try:
                schema = _daily_response_schema()
            except Exception:
                schema = None
            r = await _llm_generate(
                [types.Content(role="user", parts=[types.Part(
                    text=(
                        "Выдели только факты и предпочтения САМОГО МАСТЕРА (НЕ описывай стиль/персону Сакуры!). "
                        "Пиши строго ПО-РУССКИ, коротко и конкретно:\n"
                        f"{hist_text}\n"
                        'Верни JSON: {"patterns":[],"preferences":[]}'
                    )
                )])],
                model=MAIN_MODEL,
                chain=BACKGROUND_MODEL_CHAIN,
                response_mime_type="application/json",
                response_schema=schema,
            )
            data = _parse_json_dict(r) or {}
            saved = 0
            for cat in ("patterns", "preferences"):
                for item in data.get(cat, []) or []:
                    if not (item and isinstance(item, str)):
                        continue
                    item = item.strip()
                    if not _is_russian_user_fact(item):
                        continue
                    if is_intimate_content(item) or not validate_fact(item, cat)[0]:
                        continue
                    if await _resolve_mem0_fact(cat, item, "long_term"):
                        saved += 1
            await asyncio.to_thread(mark_analysis_done)
            log.info(f"[memory] daily analysis: saved={saved}")
        except Exception as e:
            log.error(f"Daily analysis error: {e}")
