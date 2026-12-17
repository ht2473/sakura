"""Protocol-level watch -> phone -> server -> desktop acknowledgements (no real I/O)."""
import asyncio
import json

import pytest

import modules.state as st
from sakura_core import proto_mobile, proto_v2, ws_protocol


class Socket:
    def __init__(self):
        self.sent = []
        self.ready = asyncio.Event()

    async def send(self, raw):
        self.sent.append(json.loads(raw))
        self.ready.set()


def wake(target="pc", rid="phone-1"):
    return dict(type="remote_command", target=target, request_id=rid, device_id="phone",
                action="voice.listen_now", arg="watch_gesture", confirmed=True, await_result=True)


@pytest.fixture()
def pair(monkeypatch):
    phone, pc = Socket(), Socket()
    monkeypatch.setattr(st, "connected_devices", {"phone": phone, "pc": pc})
    monkeypatch.setattr(proto_v2, "_is_master", lambda device: device == "phone")
    monkeypatch.setattr(proto_v2, "connection_secure", lambda ws: True)
    monkeypatch.setattr(proto_v2.config, "PROTO_V2", True)
    monkeypatch.setattr(proto_mobile, "_mic_waiters", {})
    yield phone, pc
    assert not proto_mobile._mic_waiters


@pytest.mark.parametrize("status", ["done", "failed", "noop", "unsupported"])
def test_wake_requires_desktop_result(pair, status):
    async def run():
        phone, pc = pair
        await proto_v2.handle(phone, wake(), {})
        assert not phone.sent
        cmd, = pc.sent
        assert cmd["action"] == "voice.listen_now" and cmd["arg"] == "watch_gesture"
        ack = dict(id=cmd["id"], device_id="pc", status=status, ok=status in ("done", "noop"), detail="detail")
        await ws_protocol.handle_command_result(Socket(), ack, {})
        await ws_protocol.handle_command_result(pc, dict(ack, device_id="laptop"), {})
        await ws_protocol.handle_command_result(pc, dict(ack, id="watch_mic_stale"), {})
        assert not proto_mobile._mic_waiters[cmd["id"]][2].done()
        await ws_protocol.handle_command_result(pc, ack, {})
        await asyncio.wait_for(phone.ready.wait(), 1)
        await ws_protocol.handle_command_result(pc, ack, {})
        reply, = phone.sent
        assert reply["request_id"] == "phone-1"
        if status == "done":
            assert reply["type"] == "remote_command_ok" and reply["ok"] and reply["status"] == "done"
        else:
            assert reply["code"] == "mic_rejected" and reply["message"] == "detail"
    asyncio.run(run())


def test_overlapping_wake_and_replaced_connection(pair, monkeypatch):
    async def run():
        phone, pc = pair
        monkeypatch.setattr(proto_mobile, "_MIC_TIMEOUT", 0.02)
        await proto_v2.handle(phone, wake(), {})
        await proto_v2.handle(phone, wake(rid="second"), {})
        assert len(pc.sent) == 1
        assert phone.sent[0]["code"] == "busy"
        phone.ready.clear()
        st.connected_devices["pc"] = Socket()
        await ws_protocol.handle_command_result(pc, dict(id=pc.sent[0]["id"], device_id="pc", status="done"), {})
        await asyncio.wait_for(phone.ready.wait(), 1)
        assert phone.sent[1]["code"] == "mic_unconfirmed"
        assert phone.sent[1]["request_id"] == "phone-1"
    asyncio.run(run())


def test_failed_dispatch_cleans_up_and_never_redirects(pair):
    async def run():
        phone, pc = pair
        async def broken(raw):
            raise ConnectionError("closed")
        pc.send = broken
        await proto_v2.handle(phone, wake(), {})
        assert phone.sent[0]["code"] == "offline"
        await proto_v2.handle(phone, wake("phone"), {})
        assert phone.sent[1]["code"] == "bad_request"
    asyncio.run(run())


def test_old_phone_immediate_receipt_unchanged(pair):
    phone, pc = pair
    asyncio.run(proto_v2.handle(phone, dict(wake(), await_result=False), {}))
    assert phone.sent[0]["id"] == pc.sent[0]["id"]
    assert "status" not in phone.sent[0]


def test_fast_ack_during_send_and_two_different_desktops(pair):
    async def run():
        phone, pc = pair
        laptop = st.connected_devices["laptop"] = Socket()
        def sender(device, peer):
            async def send(raw):
                await ws_protocol.handle_command_result(peer, dict(id=json.loads(raw)["id"],
                                                                  device_id=device, status="done", ok=True), {})
            return send
        pc.send = sender("pc", pc)
        laptop.send = sender("laptop", laptop)
        await asyncio.gather(proto_v2.handle(phone, wake(), {}),
                             proto_v2.handle(phone, wake("laptop", "phone-2"), {}))
        for _ in range(10):
            if len(phone.sent) == 2:
                break
            await asyncio.sleep(0)
        assert {m["request_id"]: m["target"] for m in phone.sent} == {"phone-1": "pc", "phone-2": "laptop"}
    asyncio.run(run())
