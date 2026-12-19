"""Тесты реестра артефактов sakura_core/artifact_store.py."""

from __future__ import annotations

from pathlib import Path

from sakura_core.artifact_store import ArtifactStore


def test_save_find_latest_and_search(tmp_path: Path):
    now = [1000.0]
    store = ArtifactStore(
        db_path=tmp_path / "artifacts.db",
        artifacts_dir=tmp_path / "files",
        ttl_days=7,
        clock=lambda: now[0],
    )
    a1 = store.save_artifact(
        filename="budget.xlsx", fmt="xlsx", data=b"sheet1",
        source_chat_id="100", description="Бюджет на май",
    )
    now[0] += 10.0
    a2 = store.save_artifact(
        filename="report.pdf", fmt="pdf", data=b"%PDF-fake",
        source_chat_id="100", description="Квартальный отчёт",
    )
    now[0] += 10.0
    a3 = store.save_artifact(
        filename="other.txt", fmt="txt", data=b"other",
        source_chat_id="200", description="Другой чат",
    )

    assert store.get(a1.file_id).filename == "budget.xlsx"
    assert store.find("latest", source_chat_id="100").file_id == a2.file_id
    assert store.find("latest", source_chat_id="200").file_id == a3.file_id
    assert store.find("бюджет", source_chat_id="100").file_id == a1.file_id
    assert store.read_bytes(a2) == b"%PDF-fake"


def test_ttl_cleanup_and_one_time_token(tmp_path: Path):
    now = [10_000.0]
    store = ArtifactStore(
        db_path=tmp_path / "artifacts.db",
        artifacts_dir=tmp_path / "files",
        ttl_days=1,
        clock=lambda: now[0],
    )
    art = store.save_artifact(filename="temp.txt", fmt="txt", data=b"hello")
    tok = store.issue_download_token(art.file_id, ttl_s=60)
    # Первый раз токен успешно гасится
    consumed = store.consume_download_token(tok)
    assert consumed is not None and consumed.file_id == art.file_id
    # Повторно использовать одноразовый токен нельзя
    assert store.consume_download_token(tok) is None

    # Истёкший токен не принимается
    tok2 = store.issue_download_token(art.file_id, ttl_s=60)
    now[0] += 120.0
    assert store.consume_download_token(tok2) is None

    # После истечения TTL файл удаляется с диска и из БД
    now[0] += 86400.0
    removed = store.cleanup_expired()
    assert removed == 1
    assert store.get(art.file_id) is None
    assert not Path(art.storage_path).exists()


def test_pending_includes_stale_sending(tmp_path: Path):
    now = [5000.0]
    store = ArtifactStore(
        db_path=tmp_path / "artifacts.db",
        artifacts_dir=tmp_path / "files",
        clock=lambda: now[0],
    )
    art = store.save_artifact(filename="doc.txt", fmt="txt", data=b"abc")
    d_pending = store.create_delivery(file_id=art.file_id, target_device="pc", status="pending")
    d_fresh = store.create_delivery(file_id=art.file_id, target_device="pc", status="sending")
    now[0] += 200.0
    d_new = store.create_delivery(file_id=art.file_id, target_device="pc", status="sending")

    due = [d.delivery_id for d in store.pending_for_device("pc", stale_sending_s=180)]
    assert d_pending.delivery_id in due
    assert d_fresh.delivery_id in due
    assert d_new.delivery_id not in due
