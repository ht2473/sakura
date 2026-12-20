"""Тесты режима наушников/колонок (headphones_mode) и защиты от самоперебивания/ложных underrun."""
import asyncio
import base64
import json
import threading
from types import SimpleNamespace

import numpy as np
import websockets

from desktop.core import config
from desktop.core.agent import Agent
from desktop.core.api.server import LocalApiServer
from desktop.core.events import EventBus
from desktop.core.service import CoreService
from desktop.core.voice import Player


class _FakeSettings:
    def __init__(self, initial=None):
        self.data = dict(initial or {})

    def items(self):
        return dict(self.data)

    def get(self, k, default=None):
        return self.data.get(k, default)

    def set(self, k, v):
        self.data[k] = v


class _FakeAgent:
    def __init__(self, bus, server_link=None):
        self.bus, self.server_link = bus, server_link
        self.hearing = SimpleNamespace(mic_enabled=True, wake_sensitivity="auto", wake_word_enabled=True)
        self.player = SimpleNamespace(interrupted=0)
        self.player.interrupt = lambda: setattr(self.player, "interrupted", self.player.interrupted + 1)

    def set_state(self, s):
        self.state = s


def test_service_toggles_headphones_mode(monkeypatch):
    monkeypatch.setattr(config, "HEADPHONES_MODE", False)

    async def go():
        api = LocalApiServer(token="tok")
        settings = _FakeSettings()
        svc = CoreService(agent_factory=_FakeAgent, api=api, settings=settings, hands=SimpleNamespace())
        await svc.api.start()
        try:
            ws = await websockets.connect(f"ws://127.0.0.1:{svc.api.port}", additional_headers={"Origin": "file://"})
            await ws.send(json.dumps({"type": "hello", "token": "tok", "client": "ui"}))
            snap = [json.loads(await asyncio.wait_for(ws.recv(), 2)) for _ in range(4)]
            assert snap[2]["settings"]["headphones_mode"] is False

            await ws.send(
                json.dumps({"type": "settings_set", "request_id": "h1", "key": "headphones_mode", "value": True})
            )
            while True:
                msg = json.loads(await asyncio.wait_for(ws.recv(), 2))
                if msg.get("type") == "reply" and msg.get("request_id") == "h1":
                    assert msg["ok"] is True
                    assert msg["result"]["settings"]["headphones_mode"] is True
                    break
            assert config.HEADPHONES_MODE is True
            assert settings.data["headphones_mode"] is True

            await ws.send(
                json.dumps({"type": "settings_set", "request_id": "h2", "key": "headphones_mode", "value": False})
            )
            while True:
                msg = json.loads(await asyncio.wait_for(ws.recv(), 2))
                if msg.get("type") == "reply" and msg.get("request_id") == "h2":
                    assert msg["ok"] is True
                    assert msg["result"]["settings"]["headphones_mode"] is False
                    break
            assert config.HEADPHONES_MODE is False
            await ws.close()
        finally:
            await svc.api.stop()

    asyncio.run(go())


def test_player_interrupt_fadeout_has_no_false_underrun():
    """После interrupt() 10 мс fade-out должны доиграть без ложного underrun на оставшиеся 75 мс блока."""
    p = object.__new__(Player)
    p._rate = 24000
    p._buf = bytearray((np.ones(4800, dtype=np.int16) * 5000).tobytes())  # 200 мс звука
    p._cable_buf = bytearray()
    p._lock = threading.Lock()
    p._preroll_bytes = 0
    p._resuming_from_underrun = False
    p._reset_response()
    p._started = True

    p.interrupt()
    assert len(p._buf) == int(24000 * 0.010) * 2
    assert p._started is True
    assert p._ended is True

    out = bytearray(2048 * 2)  # 85 мс блок
    p._callback(out, 2048, None, None)
    assert len(p._buf) == 0
    assert p._ur_count == 0
    assert p._ur_total == 0


def test_agent_interrupt_speech_drops_trailing_chunks_of_same_turn():
    """После interrupt_speech() запоздалые tts_chunk/tts_end прерванного хода игнорируются, а новый ход играет."""
    agent = object.__new__(Agent)
    agent.bus = EventBus()
    agent._state = "idle"
    agent._state_since = 0.0
    agent._turn_gen = 0
    agent._active_tts_turn = None
    agent._interrupted_tts_turns = []
    agent._tts_suppressed_until = 0.0
    agent._seen_kinds = set()
    agent._state_lock = threading.Lock()
    agent.server_link = None

    fed = []
    flushed = []
    interrupted = []
    agent.player = SimpleNamespace(
        feed=lambda pcm, rate=None, fmt="json": fed.append((pcm, rate, fmt)),
        feed_binary=lambda raw: fed.append((raw, None, "binary")),
        flush=lambda: flushed.append(True),
        interrupt=lambda: interrupted.append(True),
        buffer_bytes=lambda: 0,
        is_drained=lambda: True,
    )

    chunk_b64 = base64.b64encode(b"\x01\x02" * 16).decode("ascii")

    class _FakeWS:
        def __init__(self, msgs):
            self._msgs = list(msgs)

        def __aiter__(self):
            return self

        async def __anext__(self):
            if not self._msgs:
                raise StopAsyncIteration
            item = self._msgs.pop(0)
            if callable(item):
                item()
                return await self.__anext__()
            return json.dumps(item)

    agent._ws = _FakeWS([
        {"type": "tts_chunk", "turn_id": "turn-1", "audio": chunk_b64, "sample_rate": 24000},
        lambda: agent.interrupt_speech(),
        {"type": "tts_chunk", "turn_id": "turn-1", "audio": chunk_b64, "sample_rate": 24000},
        {"type": "tts_end", "turn_id": "turn-1"},
        {"type": "tts_chunk", "turn_id": "turn-2", "audio": chunk_b64, "sample_rate": 24000},
    ])

    asyncio.run(agent._recv_loop())

    # Сыграли только первый чанк turn-1 и первый чанк turn-2; запоздалые чанк и tts_end turn-1 отброшены.
    assert len(fed) == 2
    assert len(flushed) == 0
    assert agent._active_tts_turn == "turn-2"
