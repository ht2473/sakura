"""Интеграционные тесты инструментов генерации/доставки файлов в sakura_core/llm.py."""

from __future__ import annotations

import asyncio
import json
from pathlib import Path

from sakura_core import artifact_store, delivery_router, llm


class _DummyBot:
    def __init__(self):
        self.docs = []

    async def send_document(self, chat_id, doc, caption=None):
        self.docs.append((chat_id, doc, caption))


def test_mind_tools_declare_file_tools():
    tools = llm._mind_tools()
    names = {fn.name for t in tools for fn in t.function_declarations}
    assert {
        "generate_file",
        "send_file_to_device",
        "list_generated_files",
        "list_available_devices",
    } <= names


def test_mind_tool_lifecycle_with_turn_context(tmp_path: Path):
    store = artifact_store.ArtifactStore(
        db_path=tmp_path / "artifacts.db",
        artifacts_dir=tmp_path / "files",
    )
    bot = _DummyBot()
    router = delivery_router.DeliveryRouter(
        store=store,
        connected_fn=lambda: {},
        devices_fn=lambda _c: [
            delivery_router.DeviceEntry("telegram", "telegram", "Telegram", ("tg",), True),
            delivery_router.DeviceEntry("pc", "pc", "Игровой ПК", ("windows", "пк"), False),
        ],
        bot_provider=lambda: bot,
    )
    old_store = artifact_store._default_store
    old_router = delivery_router._default_router
    artifact_store.set_store(store)
    delivery_router.set_router(router)
    tok = llm._TURN_CONTEXT.set({"channel": "tg_private", "chat_id": 777})
    try:
        gen_raw = asyncio.run(llm._run_mind_tool("generate_file", {
            "filename": "notes.txt",
            "format": "txt",
            "content": "Привет с телефона!",
            "description": "Тестовая заметка",
        }))
        gen = json.loads(gen_raw)
        assert gen["file_id"].startswith("f_")
        # Дефолтная доставка из tg_private ушла в telegram с chat_id=777
        assert gen["delivery_results"]["telegram"]["status"] == "delivered"
        assert bot.docs[0][0] == 777

        listed = asyncio.run(llm._run_mind_tool("list_generated_files", {"limit": 5}))
        assert gen["file_id"] in listed and "notes.txt" in listed

        sent_raw = asyncio.run(llm._run_mind_tool("send_file_to_device", {
            "file_ref": "latest",
            "target_devices": ["pc"],
        }))
        sent = json.loads(sent_raw)
        assert sent["file_id"] == gen["file_id"]
        assert sent["delivery_results"]["pc"]["status"] == "queued_offline"

        devs_raw = asyncio.run(llm._run_mind_tool("list_available_devices", {}))
        devs = json.loads(devs_raw)
        ids = {d["device_id"] for d in devs}
        assert {"telegram", "pc"} <= ids
    finally:
        llm._TURN_CONTEXT.reset(tok)
        artifact_store.set_store(old_store)
        delivery_router.set_router(old_router)
