"""Тесты маршрутизатора доставки sakura_core/delivery_router.py и HTTP-эндпоинта."""

from __future__ import annotations

import asyncio
import base64
import hashlib
import json
from pathlib import Path
from types import SimpleNamespace

from aiohttp.test_utils import TestClient, TestServer

from sakura_core.artifact_store import ArtifactStore
from sakura_core.artifacts_http import make_app
from sakura_core.delivery_router import DeliveryRouter, DeviceEntry


class _FakeBot:
    def __init__(self):
        self.docs = []
        self.messages = []

    async def send_document(self, chat_id, doc, caption=None):
        self.docs.append((chat_id, doc, caption))

    async def send_message(self, chat_id, text):
        self.messages.append((chat_id, text))


class _FakeWS:
    def __init__(self):
        self.sent = []

    async def send(self, raw):
        self.sent.append(json.loads(raw))


def _make_devices(online_pc: bool):
    return lambda _conn: [
        DeviceEntry("telegram", "telegram", "Telegram", ("tg", "current_chat"), True),
        DeviceEntry("pc", "pc", "Игровой ПК", ("windows", "пк"), online_pc),
        DeviceEntry("laptop", "laptop", "Ноутбук", ("ноут",), False),
    ]


def test_deliver_telegram_and_oversize_fallback(tmp_path: Path):
    store = ArtifactStore(db_path=tmp_path / "a.db", artifacts_dir=tmp_path / "f")
    bot = _FakeBot()
    router = DeliveryRouter(
        store=store,
        connected_fn=lambda: {},
        devices_fn=_make_devices(False),
        bot_provider=lambda: bot,
        public_url="https://sakura.example",
        tg_max_bytes=50,
    )
    small = store.save_artifact(filename="ok.txt", fmt="txt", data=b"hi", description="Тест")
    res = asyncio.run(router.deliver(small, "telegram", chat_id=12345))
    assert res["telegram"]["status"] == "delivered"
    assert len(bot.docs) == 1 and bot.docs[0][0] == 12345

    # Несжимаемый большой zip > лимита -> временная ссылка
    big = store.save_artifact(filename="huge.zip", fmt="zip", data=b"X" * 100, description="Большой")
    res_big = asyncio.run(router.deliver(big, "tg", chat_id=12345))
    assert res_big["telegram"]["status"] == "delivered"
    assert res_big["telegram"]["via"] == "download_link"
    assert "https://sakura.example/artifacts/download/" in bot.messages[0][1]


def test_deliver_online_pc_http_and_ack_security(tmp_path: Path):
    store = ArtifactStore(db_path=tmp_path / "a.db", artifacts_dir=tmp_path / "f")
    ws = _FakeWS()
    router = DeliveryRouter(
        store=store,
        connected_fn=lambda: {"pc": ws},
        devices_fn=_make_devices(True),
        bot_provider=_FakeBot,
        public_url="https://sakura.example",
    )
    payload_bytes = b"report-data-123"
    art = store.save_artifact(filename="report.pdf", fmt="pdf", data=payload_bytes)
    res = asyncio.run(router.deliver(art, "pc", target_folder="desktop", open_after_save=True))
    assert res["pc"]["status"] == "sending"
    assert res["pc"]["via"] == "http"
    msg = ws.sent[0]
    assert msg["type"] == "deliver_file"
    assert msg["sha256"] == hashlib.sha256(payload_bytes).hexdigest()
    assert msg["download_url"].startswith("https://sakura.example/artifacts/download/")
    assert msg["target_subdir"] == "desktop"
    assert msg["open_after_save"] is True

    # Чужое устройство не может подтвердить чужой delivery_id
    assert router.handle_ack("laptop", {"delivery_id": msg["delivery_id"], "ok": True}) is False
    assert store.get_delivery(msg["delivery_id"]).status == "sending"

    # Целевое устройство подтверждает доставку
    assert router.handle_ack(
        "pc",
        {"delivery_id": msg["delivery_id"], "ok": True, "final_path": r"C:\Users\Test\Desktop\Sakura\report.pdf"},
    ) is True
    updated = store.get_delivery(msg["delivery_id"])
    assert updated.status == "delivered"
    assert updated.final_path.endswith("report.pdf")


def test_deliver_offline_queue_issues_token_on_reconnect(tmp_path: Path):
    now = [1000.0]
    store = ArtifactStore(db_path=tmp_path / "a.db", artifacts_dir=tmp_path / "f", clock=lambda: now[0])
    connected = {}
    router = DeliveryRouter(
        store=store,
        connected_fn=lambda: connected,
        devices_fn=lambda c: _make_devices("pc" in c)(c),
        bot_provider=_FakeBot,
        public_url="https://sakura.example",
        token_ttl_s=60,
    )
    art = store.save_artifact(filename="notes.md", fmt="md", data=b"# Hi")
    res = asyncio.run(router.deliver(art, "pc"))
    assert res["pc"]["status"] == "queued_offline"
    delivery_id = res["pc"]["delivery_id"]

    # Токен НЕ должен выпускаться при постановке в очередь
    with store._connect() as conn:
        assert conn.execute("SELECT COUNT(*) FROM download_tokens").fetchone()[0] == 0

    # Проходит 2 часа — ПК возвращается в сеть
    now[0] += 7200.0
    ws = _FakeWS()
    connected["pc"] = ws
    sent = asyncio.run(router.flush_pending_for_device("pc", ws))
    assert sent == 1
    msg = ws.sent[0]
    assert msg["delivery_id"] == delivery_id
    token = msg["download_url"].rsplit("/", 1)[-1]
    # Свежевыпущенный токен валиден!
    assert store.consume_download_token(token) is not None


def test_inline_fallback_without_public_url(tmp_path: Path):
    store = ArtifactStore(db_path=tmp_path / "a.db", artifacts_dir=tmp_path / "f")
    ws = _FakeWS()
    router = DeliveryRouter(
        store=store,
        connected_fn=lambda: {"pc": ws},
        devices_fn=_make_devices(True),
        bot_provider=_FakeBot,
        public_url="",
        inline_max_bytes=1024,
    )
    data = b"small inline payload"
    art = store.save_artifact(filename="tiny.txt", fmt="txt", data=data)
    res = asyncio.run(router.deliver(art, "pc"))
    assert res["pc"]["via"] == "inline"
    assert base64.b64decode(ws.sent[0]["content_b64"]) == data


def test_multi_delivery_all(tmp_path: Path):
    store = ArtifactStore(db_path=tmp_path / "a.db", artifacts_dir=tmp_path / "f")
    bot = _FakeBot()
    ws = _FakeWS()
    router = DeliveryRouter(
        store=store,
        connected_fn=lambda: {"pc": ws},
        devices_fn=_make_devices(True),
        bot_provider=lambda: bot,
        public_url="",
    )
    art = store.save_artifact(filename="both.txt", fmt="txt", data=b"hello")
    res = asyncio.run(router.deliver(art, ["telegram", "pc"], chat_id=99))
    assert res["telegram"]["status"] == "delivered"
    assert res["pc"]["status"] == "sending"
    assert len(bot.docs) == 1 and len(ws.sent) == 1


def test_http_endpoint_streams_and_consumes_token(tmp_path: Path):
    store = ArtifactStore(db_path=tmp_path / "a.db", artifacts_dir=tmp_path / "f")
    art = store.save_artifact(filename="отчёт.txt", fmt="txt", data="Привет HTTP".encode("utf-8"))
    tok = store.issue_download_token(art.file_id)

    async def _run():
        app = make_app(store=store)
        async with TestClient(TestServer(app)) as client:
            r1 = await client.get(f"/artifacts/download/{tok}")
            assert r1.status == 200
            body = await r1.read()
            assert body == "Привет HTTP".encode("utf-8")
            assert r1.headers["X-Sakura-SHA256"] == art.sha256
            assert r1.headers["X-Content-Type-Options"] == "nosniff"
            r2 = await client.get(f"/artifacts/download/{tok}")
            assert r2.status == 404

    asyncio.run(_run())
