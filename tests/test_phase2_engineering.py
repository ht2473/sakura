"""Targeted unit tests for Phase 2 high-ROI engineering upgrades."""

import asyncio
from types import SimpleNamespace
from unittest.mock import AsyncMock

import config
from sakura_core import bridge, llm, prompt, registry
from sakura_core.dialog_context import DialogContext, DialogTurn
from sakura_core.nlu import IntentParse
from sakura_core.router import Router


def test_soul_layer_drops_soul_blocks_when_disabled(monkeypatch):
    monkeypatch.setattr(config, "SOUL_LAYER", False)
    with prompt._build_system_lock:
        prompt._build_system_cache.clear()
    labels_called = []

    import modules.state_arbiter as sa
    monkeypatch.setattr("modules.secret_diary.get_diary_mood_influence", lambda: labels_called.append("diary") or "грустный дневник")
    monkeypatch.setattr("modules.secret_diary.get_leak_hint", lambda: labels_called.append("leak") or "проболталась")
    monkeypatch.setattr("modules.emotional_memory.get_revenge_hint", lambda: labels_called.append("revenge") or "обиделась")
    monkeypatch.setattr("modules.relationship.get_closeness_hint", lambda: labels_called.append("close") or "очень близка")
    monkeypatch.setattr("modules.reflection.get_mood_arc", lambda: labels_called.append("arc") or "дуга")
    monkeypatch.setattr("memory.db.get_self_context", lambda: labels_called.append("self") or "САМОПАМЯТЬ_МАРКЕР")
    monkeypatch.setattr("modules.sakura_narrative.get_narrative_hint", lambda: labels_called.append("narrative") or "НАРРАТИВ_МАРКЕР")
    monkeypatch.setattr("memory.db.get_identity_model", lambda: labels_called.append("idmodel") or "МОДЕЛЬ_МАРКЕР")

    state_block = sa.get_state_block()
    assert "грустный дневник" not in state_block
    assert "обиделась" not in state_block
    assert "очень близка" not in state_block
    assert labels_called == []

    sys_text = asyncio.run(prompt._build_system(query="привет, как дела"))
    assert "САМОПАМЯТЬ_МАРКЕР" not in sys_text
    assert "НАРРАТИВ_МАРКЕР" not in sys_text
    assert "МОДЕЛЬ_МАРКЕР" not in sys_text
    assert "self" not in labels_called
    assert "narrative" not in labels_called
    assert "idmodel" not in labels_called


def test_registry_select_declarations_returns_full_desc():
    decls = registry.load()
    selected = registry.select_declarations(decls, "поставь громкость музыки на 50", limit=15)
    assert 0 < len(selected) <= 15
    ids = {d.id for d in selected}
    assert any(i.startswith(("system.volume", "music.")) for i in ids)

    catalog = registry.build_llm_catalog(decls, query="поставь громкость музыки", limit=15)
    lines = catalog.splitlines()
    assert len(lines) <= 15
    assert all(line.startswith("- ") for line in lines)
    # Two-stage catalog must keep full descriptions (>24 chars for normal descriptions)
    assert any(len(line.split(": ", 1)[1]) > 25 for line in lines if ": " in line)

    # Backward compatibility without query: includes every id
    full_catalog = registry.build_llm_catalog(decls)
    for d in decls:
        assert d.id in full_catalog


def test_router_clarifies_mid_confidence_and_keeps_low_as_chat():
    async def mid_conf(text, catalog, context=None):
        return IntentParse(actions=(("kettle.boil", None),), chat=False, confidence=0.58)

    router = Router(declarations=bridge._declarations, llm_parse=mid_conf)
    d = asyncio.run(router.route("хотелось бы чего-то горячего", source="laptop"))
    assert d.action is None
    assert d.source == "llm_clarify"
    assert d.pending_kind == "confirm"
    assert d.reply and "Уточню:" in d.reply
    assert router.session.pending_for("laptop") is not None

    # Confirming executes the clarified command
    d_yes = asyncio.run(router.route("да", source="laptop"))
    assert d_yes.action == "kettle.boil"
    assert d_yes.verdict == "confirm"

    # Below clarify floor (e.g. 0.45) stays conversation
    async def low_conf(text, catalog, context=None):
        return IntentParse(actions=(("kettle.boil", None),), chat=False, confidence=0.45)

    router2 = Router(declarations=bridge._declarations, llm_parse=low_conf)
    d_low = asyncio.run(router2.route("может быть потом чаю", source="laptop"))
    assert d_low.action is None and d_low.source == "conversation"


def test_router_passes_dynamic_catalog_and_experience_hint(monkeypatch):
    seen = {}

    async def capture(text, catalog, context=None):
        seen["catalog"] = catalog
        seen["context"] = context
        return IntentParse(actions=(), chat=True, confidence=0.9)

    monkeypatch.setattr("sakura_core.experience.trusted", lambda src, turn: True)
    monkeypatch.setattr("sakura_core.experience.hint", lambda src, q, anchor="": "предпочитает кратко")

    router = Router(declarations=bridge._declarations, llm_parse=capture)
    asyncio.run(router.route("сделай тише музыку на ноутбуке", source="laptop", turn=DialogTurn()))
    assert len(seen["catalog"].splitlines()) <= 25
    assert seen["context"].get("experience_hint") == "предпочитает кратко"


def test_dialog_context_save_load_roundtrip(tmp_path):
    path = tmp_path / "dialog_context.json"
    dc = DialogContext()
    turn = DialogTurn()
    dc.chat("laptop", "Мне нужно выбрать ноутбук для работы. У ThinkPad экран 14 дюймов", None, turn)
    assert dc.save(path) is True
    assert path.is_file()

    dc2 = DialogContext()
    loaded = dc2.load(path)
    assert loaded >= 1
    topics = dc2.topics("laptop")
    assert len(topics) == 1
    assert "ThinkPad" in topics[0].title or "ноутбук" in topics[0].title
    assert topics[0].purpose.goal
    assert dc2.current("laptop") is not None


def test_dialog_context_skips_intimate_on_save(tmp_path, monkeypatch):
    path = tmp_path / "dialog_context.json"
    monkeypatch.setattr("modules.intimacy_mode.is_intimate_content", lambda txt: "секрет18" in txt)
    dc = DialogContext()
    dc.chat("laptop", "обсуждаем секрет18 тему", None, DialogTurn())
    assert dc.save(path) is True
    dc2 = DialogContext()
    assert dc2.load(path) == 0


def test_run_action_tool_confirm_gate_and_search_actions():
    tools = llm._mind_tools()
    names = {fn.name for fn in tools[0].function_declarations}
    assert "search_actions" in names
    assert "run_action" in names
    assert "execute_action" in names
    assert llm.MAX_TOOL_STEPS >= 4

    found = asyncio.run(llm._run_mind_tool("search_actions", {"query": "громкость"}))
    assert "system.volume" in found

    blocked = asyncio.run(llm._run_mind_tool("run_action", {"action_id": "system.shutdown"}))
    assert "подтвержд" in blocked.lower()


def test_context_cache_helper_falls_back_gracefully(monkeypatch):
    monkeypatch.setattr(config, "GEMINI_CONTEXT_CACHE", False)
    assert llm._get_or_create_context_cache(SimpleNamespace(), "gemini-3.5-flash-lite", "x" * 6000) is None

    monkeypatch.setattr(config, "GEMINI_CONTEXT_CACHE", True)
    # Short prompt skipped
    assert llm._get_or_create_context_cache(SimpleNamespace(), "gemini-3.5-flash-lite", "short") is None

    # API error degrades cleanly to None
    class _BrokenCaches:
        def create(self, **kwargs):
            raise RuntimeError("unsupported")

    monkeypatch.setattr(llm, "_context_caches", {})
    res = llm._get_or_create_context_cache(
        SimpleNamespace(caches=_BrokenCaches()),
        "gemini-3.5-flash-lite",
        "a" * 5000,
    )
    assert res is None

    # Successful cache creation is reused
    calls = []

    class _OkCaches:
        def create(self, **kwargs):
            calls.append(kwargs)
            return SimpleNamespace(name="cachedContents/abc123")

    client = SimpleNamespace(caches=_OkCaches())
    n1 = llm._get_or_create_context_cache(client, "gemini-3.5-flash-lite", "b" * 5000)
    n2 = llm._get_or_create_context_cache(client, "gemini-3.5-flash-lite", "b" * 5000)
    assert n1 == "cachedContents/abc123" and n2 == "cachedContents/abc123"
    assert len(calls) == 1
