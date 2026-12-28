"""Проба с локальными скопированными файлами, закрытым почтовым архивом и имитацией Telegram."""
import asyncio
from email.message import EmailMessage

import pytest

from desktop.core.control import document_sources
from sakura_core import errands, goal_files, job_devices, job_search
from sakura_core.job_requests import Request, for_history, parse
from tests import test_goal_delivery, test_owner_autonomy

desktop_bridge = test_owner_autonomy.desktop_bridge
scenario = test_owner_autonomy.scenario


def save(path, name="Смета.txt", body=b"Report 451"):
    msg = EmailMessage()
    msg["Subject"] = "Закрытая переписка"
    msg["From"] = "secret@example.org"
    msg.set_content("Повествование")
    msg.add_attachment(body, maintype="application", subtype="octet-stream", filename=name)
    path.write_bytes(msg.as_bytes())


@pytest.fixture
def local(scenario, monkeypatch):
    s = scenario
    peer, = job_devices.candidates("documents.search")
    job_devices.register("pc", peer.socket, [*peer.features, "documents.source"])
    s.root = s.file.parent
    s.mail = s.root / "Letters"
    s.sync = s.root / "Cloud"
    s.mail.mkdir()
    s.sync.mkdir()
    monkeypatch.setenv("SAKURA_MAIL_ROOTS", str(s.mail))
    monkeypatch.setenv("SAKURA_SYNC_ROOTS", str(s.sync))
    monkeypatch.setattr(goal_files, "_options", {})
    s.letter = s.mail / "Personal.eml"
    save(s.letter)
    return s


def test_source_commands():
    for text, action in [("Найди во вложениях смету", "mail"), ("Поищи в облаке смету", "sync")]:
        assert parse(text) == Request(action, "смету")
        assert for_history(text) == "Поиск файла на ПК"
    assert parse("/find_in @pc mail весна") == Request("mail", "весна", "pc")
    assert parse("/find_in other весна").action == "jobs_help"
    assert for_history("/find_in @pc mail\nx") == "Поиск файла на ПК"


def test_source_check_verifies_every_directory_without_file_names(local, monkeypatch):
    from sakura_core import device_check

    peer, = job_devices.candidates("documents.search")
    job_devices.register("pc", peer.socket, [*peer.features, "pc.check"])
    monkeypatch.setenv("SAKURA_MAIL_ROOTS", f"{local.mail};{local.root / 'Missing'}")
    text = asyncio.run(device_check.inspect_pair(parse("/selfcheck"), detailed=True))
    assert "SAKURA_MAIL_ROOTS" in text and "/find_in sync смета" in text
    assert "Missing" not in text and "Personal" not in text and str(local.root) not in text


@pytest.mark.parametrize("event", ["ok", "modified", "revoked", "large", "repeat"])
def test_only_selected_attachment_is_given_out(local, monkeypatch, event):
    s = local
    content = b"Report 451" + (b" " * 540000 if event == "large" else b"")
    save(s.letter, body=content)

    async def run():
        await errands.handle(parse("/find_in mail Report"))
        assert (await s.tick()).status == "done"
        text = s.bot.send_message.await_args.args[1]
        assert "Смета.txt" in text and "вложен" in text
        for word in ("Personal", "Закрытая", "Повествование", "example.org", "451"):
            assert word not in text
        call = test_goal_delivery.choice(s)
        if event == "modified":
            save(s.letter, body=b"new contents")
        if event == "revoked":
            monkeypatch.delenv("SAKURA_MAIL_ROOTS")
        await errands.callback(call, s.bot)
        if event == "repeat":
            await errands.callback(call, s.bot)
        if event in ("modified", "revoked"):
            s.bot.send_document.assert_not_awaited()
        else:
            s.bot.send_document.assert_awaited_once()
            sent = s.bot.send_document.await_args.args[1]
            assert sent.filename == "Смета.txt" and sent.data == content

    asyncio.run(run())


@pytest.mark.parametrize(("name", "body"), [
    ("../Смета.txt", b"xx"), ("пароли.txt", b"xx"), ("Смета.exe", b"xx"),
    ("Смета.txt", b"password=xx"), ("Смета.txt", b"\x00bad"),
])
def test_private_or_unsupported_attachment(local, name, body):
    save(local.letter, name, body)
    asyncio.run(errands.handle(parse("/find_in mail Смета")))
    assert asyncio.run(local.tick()).status == "failed"
    local.bot.send_message.assert_not_awaited()


def test_source_never_expands_roots_or_refine(local):
    s = local
    assert not document_sources.select("mail", (s.sync,))

    async def run():
        await errands.handle(parse("/find_in sync инфляции"))
        assert (await s.tick()).status == "failed"
        assert job_search.refine("за май")[0].args["source"] == "sync"
        (s.sync / "Анализ.txt").write_text("Данные об инфляции", encoding="utf-8")
        await errands.handle(parse("/refine вместо инфляции"))
        assert (await s.tick()).status == "done"
        text = s.bot.send_message.await_args.args[1]
        assert "Анализ.txt" in text and "Практика.txt" not in text
        await errands.handle(parse("/find_in mail повествование"))
        assert (await s.tick()).status == "failed"
        assert all(cmd["action"] == "documents.source" for cmd in s.sent)

    asyncio.run(run())


def test_conditional_switch_from_pc_to_mail_needs_choice(local):
    s = local

    async def run():
        await test_owner_autonomy.enable("send")
        req = parse("/plan @pc найди Смета.txt, если не найдёшь, поищи во вложениях Смета.txt, затем пришли мне")
        await errands.handle(req)
        assert (await s.tick()).status == "queued"
        assert (await s.tick()).status == "paused"
        assert [c["action"] for c in s.sent] == ["documents.search", "documents.source"]
        s.bot.send_document.assert_not_awaited()
        await errands.callback(test_goal_delivery.choice(s), s.bot)
        assert (await s.tick()).status == "done"
        s.bot.send_document.assert_awaited_once()

    asyncio.run(run())
