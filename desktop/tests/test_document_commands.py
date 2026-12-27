"""Исполняем команды из защищённого соединения на синтетических документах."""
import asyncio
import base64
import hashlib
import io
import json
import os
import uuid
import zipfile
from datetime import date
from types import SimpleNamespace as NS
from unittest.mock import AsyncMock, Mock

import pytest
from securechannel.frames import MAX_MESSAGE

from desktop.core.agent import Agent
from desktop.core.control import documents as D
from desktop.core.control import safety
from desktop.core.control.document_text import Query, extract


@pytest.fixture
def pc(monkeypatch, tmp_path):
    root = tmp_path / "Documents" / "Учёба"
    root.mkdir(parents=True)
    monkeypatch.setenv("USERPROFILE", str(tmp_path))
    monkeypatch.delenv("OneDrive", raising=False)
    monkeypatch.setenv("SAKURA_DOCUMENT_ROOTS", str(root))
    monkeypatch.setitem(safety.PAUSED, "on", False)
    agent = Agent.__new__(Agent)
    agent._ws = NS(send=AsyncMock())
    agent.bus = NS(emit=Mock())
    agent.transport = NS(state=dict(secure=True, transport="noise"))
    agent.server_link = NS(online=True, master=True)
    return NS(root=root, agent=agent)


def command(pc, arg, action="documents.search", confirmed=False, job_id=None):
    agent = pc.agent
    job_id = job_id or "job_" + uuid.uuid4().hex
    agent._ws.send.reset_mock()
    asyncio.run(agent._receive_command(agent._ws, action, job_id, arg, confirmed))
    agent._ws.send.assert_awaited_once()
    wire = agent._ws.send.await_args.args[0]
    assert len(wire.encode()) < MAX_MESSAGE
    msg = json.loads(wire)
    assert (msg["action"], msg["id"], msg["type"]) == (action, job_id, "command_result")
    assert str(pc.root) not in str(msg)
    return msg


def fetch(pc, token, confirmed=True):
    return command(pc, token, "documents.fetch", confirmed)


def test_settings_check_returns_only_flags(pc, monkeypatch):
    monkeypatch.delenv("SAKURA_DOCUMENT_SEMANTIC", raising=False)
    pc.agent.vision = NS(settings={"computer_control_allowed": True})
    reply = command(pc, "", "pc.check")
    assert reply["ok"] and reply["diagnostics"] == {
        "folder": True, "text": False, "visual": False, "windows": True,
    }
    assert not command(pc, "лишнее", "pc.check")["ok"]
    pc.agent.server_link.master = False
    assert "diagnostics" not in command(pc, "", "pc.check")


def test_advertised_features(pc, monkeypatch):
    a = pc.agent
    a._current_track = a._last_window = None
    a._pc_presence_snapshot = lambda: ("AT_DESK", 0, False, "", False)
    monkeypatch.setattr("desktop.core.agent.get_active_window", lambda: "Test")
    monkeypatch.setattr("desktop.core.presence.get_extended_system_info", lambda: {})
    monkeypatch.setattr("desktop.core.presence.get_activity_level", lambda: 0)
    expected = {"pc.health", "process.check", "documents.search", "documents.fetch"}
    monkeypatch.setattr(D, "semantic_configured", lambda: False)
    assert set(a._payload("register")["features"]) >= expected
    assert "documents.semantic" not in a._payload("register")["features"]
    monkeypatch.setattr(D, "semantic_configured", lambda: True)
    assert "documents.semantic" in a._payload("register")["features"]
    monkeypatch.delenv("SAKURA_DOCUMENT_ROOTS")
    features = a._payload("register")["features"]
    assert "process.check" in features and not any(k.startswith("documents.") for k in features)


def test_semantic_wire_and_authorization(pc, monkeypatch):
    monkeypatch.delenv("SAKURA_DOCUMENT_SEMANTIC", raising=False)
    msg = command(pc, "лечение зубов", "documents.semantic")
    assert not msg["ok"] and msg["reason"] == "model_unavailable"
    local = Mock(return_value=dict(ok=True, status="done", detail="нашла", files=[], partial=True,
                                   visual=True, text=False))
    monkeypatch.setattr(D.Offers, "semantic", local)
    msg = command(pc, "фото пляж", "documents.semantic")
    assert msg["ok"] and msg["visual"] and not msg["text"] and msg["partial"]
    assert local.call_count == 1
    pc.agent.transport.state["secure"] = False
    assert not command(pc, "фото пляж", "documents.semantic")["ok"]
    assert local.call_count == 1


def test_select_confirm_once(pc):
    data = "введение в экономику".encode()
    file = pc.root / "Работа №2.txt"
    file.write_bytes(data)
    msg = command(pc, "найди документ по экономике")
    assert msg["ok"] and not msg["partial"] and "введение" not in str(msg)
    (item,) = msg["files"]
    assert item == {"name": file.name, "size": len(data), "mtime": int(file.stat().st_mtime),
                    "match": "содержимое", "token": item["token"]}
    assert not fetch(pc, item["token"], False)["ok"]
    assert not fetch(pc, str(file))["ok"]
    result = fetch(pc, item["token"])
    assert result["ok"] and result["document"] == {
        "name": file.name, "size": len(data), "sha256": hashlib.sha256(data).hexdigest(),
        "data": base64.b64encode(data).decode(),
    }
    assert not fetch(pc, item["token"])["ok"]
    assert item["token"] not in str(pc.agent.bus.emit.call_args_list)
    assert result["document"]["data"] not in str(pc.agent.bus.emit.call_args_list)


@pytest.mark.parametrize("reason", ["disabled", "outside", "invalid_id", "not_master", "insecure",
                                    "ws", "offline", "paused"])
def test_access_denied(pc, monkeypatch, reason):
    (pc.root / "example.txt").write_text("ok")
    if reason == "disabled":
        monkeypatch.delenv("SAKURA_DOCUMENT_ROOTS")
    if reason == "outside":
        monkeypatch.setenv("SAKURA_DOCUMENT_ROOTS", str(pc.root.parent.parent))
    if reason == "not_master":
        pc.agent.server_link.master = False
    if reason == "insecure":
        pc.agent.transport.state.update(secure=False)
    if reason == "ws":
        pc.agent.transport.state.update(transport="ws")
    if reason == "offline":
        pc.agent.server_link.online = False
    if reason == "paused":
        monkeypatch.setitem(safety.PAUSED, "on", True)
    monkeypatch.setattr(D, "_read", Mock(side_effect=AssertionError))
    msg = command(pc, "example", job_id="ordinary" if reason == "invalid_id" else None)
    assert not msg["ok"] and "files" not in msg
    D._read.assert_not_called()


@pytest.mark.parametrize("change", ["rewrite", "reconnect", "expired", "missing", "new_roots", "hardlink"])
def test_fetch_rechecks_offer(pc, monkeypatch, change):
    file = pc.root / "example.txt"
    file.write_bytes(b"good")
    token = command(pc, "example")["files"][0]["token"]
    if change == "rewrite":
        info = file.stat()
        file.write_bytes(b"evil")
        os.utime(file, ns=(info.st_atime_ns, info.st_mtime_ns))
    if change == "reconnect":
        pc.agent._ws = NS(send=AsyncMock())
    if change == "expired":
        pc.agent._job_session.documents.offers[token] = (0, None)
    if change == "missing":
        file.unlink()
    if change == "new_roots":
        other = pc.root.parent / "Новая"
        other.mkdir()
        monkeypatch.setenv("SAKURA_DOCUMENT_ROOTS", str(other))
    if change == "hardlink":
        os.link(file, pc.root.parent / "out.txt")
    msg = fetch(pc, token)
    assert not msg["ok"] and "document" not in msg


def test_restricted_files(pc):
    (pc.root / "пароли.txt").write_bytes(b"example")
    (pc.root / "a.txt").write_bytes(b"example WS_TOKEN=xxxx")
    (pc.root / "b.txt").write_bytes(b"example\0")
    (pc.root / "example.md").write_bytes(b"X" * (D.MAX_SIZE + 1))
    (pc.root / "example.exe").write_bytes(b"x")
    (pc.root / "example.docx").write_bytes(b"fake")
    (pc.root.parent / "example.txt").write_bytes(b"x")
    os.link(pc.root.parent / "example.txt", pc.root / "example.txt")
    (pc.root / ".private").mkdir()
    (pc.root / ".private" / "example.csv").write_bytes(b"x")
    msg = command(pc, "example")
    assert not msg["ok"] and msg["files"] == [] and msg["partial"]


def test_time_filter_and_depth(pc, monkeypatch):
    yesterday = pc.root / "вчера.txt"
    yesterday.write_bytes(b"example")
    os.utime(yesterday, (1_600_000_000, 1_600_000_000))
    today = pc.root / "проект.txt"
    today.write_bytes(b"example")
    assert [i["name"] for i in command(pc, "текстовый файл example сегодня")["files"]] == [today.name]
    monkeypatch.setattr(D, "MAX_ENTRIES", 1)
    assert command(pc, "example")["partial"]


@pytest.mark.skipif(os.name != "nt", reason="NTFS")
def test_junction(pc):
    import _winapi

    outside = pc.root.parent / "outside"
    outside.mkdir()
    (outside / "example.txt").write_bytes(b"example")
    _winapi.CreateJunction(str(outside), str(pc.root / "junction"))
    assert not command(pc, "example")["ok"]


def test_wire_size_and_limit(pc):
    for i in range(5):
        (pc.root / f"файл {i}.txt").write_bytes(b"x" * D.CHUNK_SIZE)
    msg = command(pc, "txt")
    assert len(msg["files"]) == 3
    assert fetch(pc, msg["files"][0]["token"])["document"]["size"] == D.CHUNK_SIZE


@pytest.mark.parametrize(("description", "start", "end"), [
    ("за прошлую неделю", date(2026, 12, 14), date(2026, 12, 21)),
    ("за прошлый месяц", date(2026, 11, 1), date(2026, 12, 1)),
    ("за вчера", date(2026, 12, 24), date(2026, 12, 25)),
    ("01.11.2026", date(2026, 11, 1), date(2026, 11, 2)),
])
def test_date_filters(description, start, end):
    q = Query("найди таблицу по экономике " + description, today=date(2026, 12, 25))
    assert q.dates == (start, end) and q.formats == {"csv", "xlsx"}
    assert q.words == {"экономик"}


def package(parts):
    out = io.BytesIO()
    with zipfile.ZipFile(out, "w", zipfile.ZIP_DEFLATED) as z:
        z.writestr("[Content_Types].xml", "<types/>")
        for path, body in parts.items():
            z.writestr(path, body)
    return out.getvalue()


@pytest.mark.parametrize(("ext", "part", "query"), [
    ("docx", "word/document.xml", "word инфляция"),
    ("xlsx", "xl/workbook.xml", "таблица про инфляцию"),
    ("pptx", "ppt/presentation.xml", "презентация инфляция"),
])
def test_office(pc, ext, part, query):
    paths = {part: "<root><t>инфляция</t></root>"}
    if ext == "pptx":
        paths["ppt/printerSettings/printerSettings1.bin"] = "printer"
    (pc.root / ("study." + ext)).write_bytes(package(paths))
    (pc.root / "study.txt").write_text("инфляция", encoding="utf-8")
    (item,) = command(pc, query)["files"]
    assert item["name"] == "study." + ext


@pytest.mark.parametrize("parts", [
    {"word/vbaProject.bin": "macro"},
    {"word/document.xml": "<!DOCTYPE a><a/>"},
    {"word/document.xml": "<root>" + "а" * 2500000 + "</root>"},
    {"word/header.xml": "<root>пароль: xxx</root>"},
    {"word/_rels/doc.xml.rels": '<r TargetMode="External"/>'},
])
def test_unsafe_office(parts):
    with pytest.raises(ValueError):
        extract(package({"word/document.xml": "<a/>", **parts}), "docx")


@pytest.mark.parametrize(("arg", "names", "state"), [
    ("Demo.exe", ["secret.exe", "DEMO.EXE"], True),
    ("Demo.exe", ["", "secret.exe", "OtherDemo.exe"], False),
    ("demo.exe", ["secret.exe", None], None),
    ("demo.exe", [], None),
    ("demo", ["demo"], None),
    ("a.exe && secret.exe", ["secret.exe"], None),
    (r"C:\a.exe", ["a.exe"], None),
])
def test_process_probe(pc, monkeypatch, arg, names, state):
    import psutil

    processes = [NS(name=Mock(return_value=name)) for name in names]
    monkeypatch.setattr(psutil, "process_iter", Mock(return_value=processes))
    monkeypatch.delenv("SAKURA_DOCUMENT_ROOTS")
    msg = command(pc, arg, "process.check")
    assert msg.get("running") is state and msg["ok"] == (state is not None)
    assert "secret.exe" not in str(msg)


def test_abort_discards_result(pc, monkeypatch):
    (pc.root / "example.txt").write_bytes(b"hello")
    token = command(pc, "example")["files"][0]["token"]
    original = D._read

    def abort(path, roots):
        pc.agent._job_session = None
        return original(path, roots)

    monkeypatch.setattr(D, "_read", abort)
    msg = fetch(pc, token)
    assert not msg["ok"] and "document" not in msg


@pytest.mark.parametrize("busy", [True, False])
def test_health_report(pc, monkeypatch, busy):
    import psutil

    from desktop.core.control import health

    def snapshot(seconds, stamp):
        names = ["editor.exe", "editor.exe", r"C:\personal\secret.exe", "secret.exe", "reused.exe"]
        rows = []
        for i, name in enumerate(names):
            ratio = 1 if i < 2 else 4
            data = dict(name=name, cpu_times=NS(user=seconds * ratio, system=0),
                        create_time=stamp if i == 4 else 42, memory_info=NS(rss=1024**2 * ratio))
            rows.append(NS(pid=i, as_dict=Mock(return_value=data)))
        return rows

    monkeypatch.setattr(health, "time", NS(monotonic=Mock(side_effect=[10, 11])))
    monkeypatch.setattr(psutil, "process_iter", Mock(side_effect=[snapshot(0, 0), snapshot(int(busy), 1)]))
    monkeypatch.setattr(psutil, "cpu_percent", Mock(return_value=90 if busy else 10))
    monkeypatch.setattr(psutil, "cpu_count", Mock(return_value=4))
    monkeypatch.setattr(psutil, "virtual_memory", Mock(return_value=NS(percent=92 if busy else 25, available=2**30)))
    monkeypatch.setattr(psutil, "disk_usage", Mock(return_value=NS(free=2**30)) if busy else Mock(side_effect=OSError))
    msg = command(pc, "", "pc.health")
    assert msg["ok"] and len(msg["detail"]) <= 480
    assert "secret" not in str(msg) and "personal" not in str(msg)
    if busy:
        assert "editor.exe (около 50%)" in msg["detail"] and "нехватка памяти" in msg["detail"]
        assert "мало места" in msg["detail"]
    else:
        assert "не видно" in msg["detail"] and "Не удалось проверить диск" in msg["detail"]


def test_health_checks_access(pc, monkeypatch):
    monkeypatch.setattr("desktop.core.control.health.diagnose", Mock(side_effect=AssertionError))
    assert not command(pc, "run", "pc.health")["ok"]
    pc.agent.server_link.master = False
    assert not command(pc, "", "pc.health")["ok"]
    from desktop.core.control import health
    health.diagnose.assert_not_called()
