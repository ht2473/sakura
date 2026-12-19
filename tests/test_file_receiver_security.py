"""Тесты безопасности приёмника файлов на Windows-клиенте desktop/core/file_receiver.py."""

from __future__ import annotations

import asyncio
import base64
import hashlib
from pathlib import Path

import pytest

from desktop.core.file_receiver import (
    FileReceiveError,
    receive_file,
    resolve_safe_destination,
    sanitize_filename,
)


def test_sanitize_filename_rejects_traversal_and_strips_bad_chars():
    with pytest.raises(FileReceiveError):
        sanitize_filename("../../Windows/System32/evil.exe", reject_traversal=True)

    with pytest.raises(FileReceiveError):
        sanitize_filename(r"..\..\Windows\System32\evil.exe", reject_traversal=True)

    with pytest.raises(FileReceiveError):
        sanitize_filename(r"C:\Windows\System32\cmd.exe", reject_traversal=True)

    assert sanitize_filename('bad<>:"|?*name.txt') == "bad_______name.txt"
    assert sanitize_filename("CON.txt") == "_CON.txt"
    assert sanitize_filename("NUL") == "_NUL"
    assert sanitize_filename("com1.log") == "_com1.log"


def test_collision_handling_without_overwrite(tmp_path: Path):
    base = tmp_path / "Sakura"
    base.mkdir()
    p0 = resolve_safe_destination(base, "report.pdf")
    assert p0.name == "report.pdf"
    p0.write_bytes(b"first")

    p1 = resolve_safe_destination(base, "report.pdf")
    assert p1.name == "report (1).pdf"
    p1.write_bytes(b"second")

    p2 = resolve_safe_destination(base, "report.pdf")
    assert p2.name == "report (2).pdf"
    assert p0.read_bytes() == b"first"
    assert p1.read_bytes() == b"second"


def test_receive_file_blocks_traversal_and_bad_sha(tmp_path: Path):
    base = tmp_path / "Downloads"
    raw = b"hello world"
    b64 = base64.b64encode(raw).decode("ascii")
    good_sha = hashlib.sha256(raw).hexdigest()

    # Path traversal отклоняется
    r_bad = asyncio.run(receive_file(
        {
            "delivery_id": "d_1",
            "filename": "../../Windows/System32/evil.exe",
            "content_b64": b64,
            "size_bytes": len(raw),
            "sha256": good_sha,
        },
        base_dir=base,
    ))
    assert r_bad.ok is False
    assert "traversal" in (r_bad.error or "").lower()

    # Несовпадение sha256 отклоняется и временный файл удаляется
    r_sha = asyncio.run(receive_file(
        {
            "delivery_id": "d_2",
            "filename": "report.txt",
            "content_b64": b64,
            "size_bytes": len(raw),
            "sha256": "0" * 64,
        },
        base_dir=base,
    ))
    assert r_sha.ok is False
    assert "sha-256" in (r_sha.error or "").lower()
    assert not any(base.rglob("*"))

    # Корректный файл сохраняется, а при повторной доставке получает (1)
    opened = []
    r_ok1 = asyncio.run(receive_file(
        {
            "delivery_id": "d_3",
            "filename": "report.txt",
            "content_b64": b64,
            "size_bytes": len(raw),
            "sha256": good_sha,
            "open_after_save": True,
        },
        base_dir=base,
        open_fn=opened.append,
    ))
    assert r_ok1.ok is True
    assert Path(r_ok1.final_path).name == "report.txt"
    assert Path(r_ok1.final_path).read_bytes() == raw
    assert opened == [r_ok1.final_path]

    # Для исполняемых расширений open_after_save игнорируется
    opened.clear()
    r_exec = asyncio.run(receive_file(
        {
            "delivery_id": "d_4",
            "filename": "tool.exe",
            "content_b64": b64,
            "size_bytes": len(raw),
            "sha256": good_sha,
            "open_after_save": True,
        },
        base_dir=base,
        open_fn=opened.append,
    ))
    assert r_exec.ok is True
    assert opened == []
