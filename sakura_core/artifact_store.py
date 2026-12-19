"""Централизованный реестр артефактов и очередь кросс-девайсной доставки на VPS.

Использует лёгкую SQLite-БД (data/artifacts.db) и выделенную директорию файлов
(data/artifacts/), не затрагивая memory/sakura.db и memory/worklog.py.

Безопасность:
- Одноразовые токены скачивания выпускаются ТОЛЬКО в момент фактической отправки
  (прямой push или flush_pending_for_device), а не при постановке в очередь.
- В БД хранится только SHA-256 от токена.
- Путь к файлу всегда проверяется через Path.resolve().is_relative_to(artifacts_dir).
"""

from __future__ import annotations

import hashlib
import logging
import os
import re
import secrets
import sqlite3
import threading
import time
import uuid
from dataclasses import dataclass
from pathlib import Path
from typing import Optional

import config
from sakura_core.file_generator import ensure_filename_extension, mime_for_format, normalize_format

log = logging.getLogger("sakura.artifacts")

SCHEMA = """
CREATE TABLE IF NOT EXISTS artifacts (
    file_id TEXT PRIMARY KEY,
    filename TEXT NOT NULL,
    format TEXT NOT NULL,
    mime_type TEXT NOT NULL,
    size_bytes INTEGER NOT NULL,
    sha256 TEXT NOT NULL,
    storage_path TEXT NOT NULL,
    created_at REAL NOT NULL,
    expires_at REAL NOT NULL,
    source_chat_id TEXT,
    description TEXT NOT NULL DEFAULT ''
);
CREATE INDEX IF NOT EXISTS idx_artifacts_created ON artifacts(created_at DESC);
CREATE INDEX IF NOT EXISTS idx_artifacts_chat ON artifacts(source_chat_id, created_at DESC);
CREATE INDEX IF NOT EXISTS idx_artifacts_expires ON artifacts(expires_at);

CREATE TABLE IF NOT EXISTS deliveries (
    delivery_id TEXT PRIMARY KEY,
    file_id TEXT NOT NULL,
    target_device TEXT NOT NULL,
    target_folder TEXT NOT NULL DEFAULT 'downloads',
    open_after_save INTEGER NOT NULL DEFAULT 0,
    status TEXT NOT NULL,
    final_path TEXT,
    error TEXT,
    created_at REAL NOT NULL,
    updated_at REAL NOT NULL,
    FOREIGN KEY(file_id) REFERENCES artifacts(file_id) ON DELETE CASCADE
);
CREATE INDEX IF NOT EXISTS idx_deliveries_device_status
    ON deliveries(target_device, status, updated_at);

CREATE TABLE IF NOT EXISTS download_tokens (
    token_hash TEXT PRIMARY KEY,
    file_id TEXT NOT NULL,
    delivery_id TEXT,
    created_at REAL NOT NULL,
    expires_at REAL NOT NULL,
    used_at REAL,
    FOREIGN KEY(file_id) REFERENCES artifacts(file_id) ON DELETE CASCADE
);
CREATE INDEX IF NOT EXISTS idx_tokens_expires ON download_tokens(expires_at);
"""


@dataclass(frozen=True)
class ArtifactRecord:
    file_id: str
    filename: str
    fmt: str
    mime_type: str
    size_bytes: int
    sha256: str
    storage_path: str
    created_at: float
    expires_at: float
    source_chat_id: str | None
    description: str

    def to_dict(self) -> dict:
        return {
            "file_id": self.file_id,
            "filename": self.filename,
            "format": self.fmt,
            "mime_type": self.mime_type,
            "size_bytes": self.size_bytes,
            "sha256": self.sha256,
            "created_at": self.created_at,
            "expires_at": self.expires_at,
            "source_chat_id": self.source_chat_id,
            "description": self.description,
        }


@dataclass(frozen=True)
class DeliveryRecord:
    delivery_id: str
    file_id: str
    target_device: str
    target_folder: str
    open_after_save: bool
    status: str
    final_path: str | None
    error: str | None
    created_at: float
    updated_at: float


def _hash_token(raw_token: str) -> str:
    return hashlib.sha256((raw_token or "").encode("utf-8")).hexdigest()


def _safe_storage_name(file_id: str, fmt: str) -> str:
    safe_ext = re.sub(r"[^a-z0-9]", "", (fmt or "bin").lower())[:12] or "bin"
    return f"{file_id}.{safe_ext}"


class ArtifactStore:
    def __init__(
        self,
        *,
        db_path: str | Path | None = None,
        artifacts_dir: str | Path | None = None,
        ttl_days: int | None = None,
        clock=time.time,
    ) -> None:
        self.db_path = Path(db_path if db_path is not None else config.ARTIFACTS_DB_PATH)
        self.artifacts_dir = Path(
            artifacts_dir if artifacts_dir is not None else config.ARTIFACTS_DIR
        ).resolve()
        self.ttl_days = int(ttl_days if ttl_days is not None else config.ARTIFACTS_TTL_DAYS)
        self._clock = clock
        self._lock = threading.RLock()
        self._init_storage()

    def _connect(self) -> sqlite3.Connection:
        self.db_path.parent.mkdir(parents=True, exist_ok=True)
        conn = sqlite3.connect(str(self.db_path), timeout=10.0, check_same_thread=False)
        conn.row_factory = sqlite3.Row
        conn.execute("PRAGMA journal_mode=WAL")
        conn.execute("PRAGMA foreign_keys=ON")
        # SQLite LOWER() работает только с ASCII — добавляем Unicode casefold для кириллицы.
        conn.create_function("py_lower", 1, lambda s: ("" if s is None else str(s)).casefold())
        return conn

    def _init_storage(self) -> None:
        self.artifacts_dir.mkdir(parents=True, exist_ok=True)
        with self._lock:
            with self._connect() as conn:
                conn.executescript(SCHEMA)

    def resolve_safe_path(self, storage_path: str) -> Path:
        base = self.artifacts_dir.resolve()
        target = Path(storage_path).resolve()
        if not target.is_relative_to(base):
            raise ValueError("Путь артефакта выходит за пределы разрешённой директории.")
        return target

    @staticmethod
    def _row_to_artifact(row: sqlite3.Row) -> ArtifactRecord:
        return ArtifactRecord(
            file_id=row["file_id"],
            filename=row["filename"],
            fmt=row["format"],
            mime_type=row["mime_type"],
            size_bytes=int(row["size_bytes"]),
            sha256=row["sha256"],
            storage_path=row["storage_path"],
            created_at=float(row["created_at"]),
            expires_at=float(row["expires_at"]),
            source_chat_id=row["source_chat_id"],
            description=row["description"] or "",
        )

    @staticmethod
    def _row_to_delivery(row: sqlite3.Row) -> DeliveryRecord:
        return DeliveryRecord(
            delivery_id=row["delivery_id"],
            file_id=row["file_id"],
            target_device=row["target_device"],
            target_folder=row["target_folder"],
            open_after_save=bool(row["open_after_save"]),
            status=row["status"],
            final_path=row["final_path"],
            error=row["error"],
            created_at=float(row["created_at"]),
            updated_at=float(row["updated_at"]),
        )

    def save_artifact(
        self,
        *,
        filename: str,
        fmt: str,
        data: bytes,
        mime_type: str | None = None,
        source_chat_id: str | int | None = None,
        description: str = "",
        ttl_days: int | None = None,
    ) -> ArtifactRecord:
        norm_fmt = normalize_format(fmt, filename)
        safe_filename = ensure_filename_extension(filename, norm_fmt)
        mime = mime_type or mime_for_format(norm_fmt, safe_filename)
        digest = hashlib.sha256(data).hexdigest()
        file_id = f"f_{uuid.uuid4().hex[:10]}"
        now = float(self._clock())
        days = int(ttl_days if ttl_days is not None else self.ttl_days)
        expires_at = now + max(1, days) * 86400.0
        chat_key = None if source_chat_id is None else str(source_chat_id)

        dest = self.artifacts_dir / _safe_storage_name(file_id, norm_fmt)
        tmp = dest.with_suffix(dest.suffix + ".tmp")
        self.artifacts_dir.mkdir(parents=True, exist_ok=True)
        with open(tmp, "wb") as fh:
            fh.write(data)
            fh.flush()
            os.fsync(fh.fileno())
        os.replace(tmp, dest)

        record = ArtifactRecord(
            file_id=file_id,
            filename=safe_filename,
            fmt=norm_fmt,
            mime_type=mime,
            size_bytes=len(data),
            sha256=digest,
            storage_path=str(dest.resolve()),
            created_at=now,
            expires_at=expires_at,
            source_chat_id=chat_key,
            description=(description or "").strip()[:500],
        )
        with self._lock:
            with self._connect() as conn:
                conn.execute(
                    """INSERT INTO artifacts
                       (file_id, filename, format, mime_type, size_bytes, sha256,
                        storage_path, created_at, expires_at, source_chat_id, description)
                       VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)""",
                    (
                        record.file_id, record.filename, record.fmt, record.mime_type,
                        record.size_bytes, record.sha256, record.storage_path,
                        record.created_at, record.expires_at, record.source_chat_id,
                        record.description,
                    ),
                )
        return record

    def get(self, file_id: str) -> Optional[ArtifactRecord]:
        now = float(self._clock())
        with self._lock:
            with self._connect() as conn:
                row = conn.execute(
                    "SELECT * FROM artifacts WHERE file_id = ? AND expires_at > ?",
                    (file_id, now),
                ).fetchone()
        if row is None:
            return None
        return self._row_to_artifact(row)

    def get_latest(self, source_chat_id: str | int | None = None) -> Optional[ArtifactRecord]:
        now = float(self._clock())
        with self._lock:
            with self._connect() as conn:
                if source_chat_id is not None:
                    row = conn.execute(
                        """SELECT * FROM artifacts
                           WHERE source_chat_id = ? AND expires_at > ?
                           ORDER BY created_at DESC LIMIT 1""",
                        (str(source_chat_id), now),
                    ).fetchone()
                    if row is not None:
                        return self._row_to_artifact(row)
                row = conn.execute(
                    "SELECT * FROM artifacts WHERE expires_at > ? ORDER BY created_at DESC LIMIT 1",
                    (now,),
                ).fetchone()
        return self._row_to_artifact(row) if row is not None else None

    def find(
        self,
        file_ref: str,
        *,
        source_chat_id: str | int | None = None,
    ) -> Optional[ArtifactRecord]:
        ref = (file_ref or "").strip()
        if not ref or ref.lower() in ("latest", "last", "последний"):
            return self.get_latest(source_chat_id=source_chat_id)
        exact = self.get(ref)
        if exact is not None:
            return exact
        hits = self.list_artifacts(limit=1, query=ref, source_chat_id=source_chat_id)
        if hits:
            return hits[0]
        hits = self.list_artifacts(limit=1, query=ref)
        return hits[0] if hits else None

    def list_artifacts(
        self,
        *,
        limit: int = 10,
        query: str | None = None,
        source_chat_id: str | int | None = None,
    ) -> list[ArtifactRecord]:
        now = float(self._clock())
        cap = max(1, min(100, int(limit or 10)))
        clauses = ["expires_at > ?"]
        params: list[object] = [now]
        if source_chat_id is not None:
            clauses.append("source_chat_id = ?")
            params.append(str(source_chat_id))
        if query and query.strip():
            like = f"%{query.strip().casefold()}%"
            clauses.append("(py_lower(filename) LIKE ? OR py_lower(description) LIKE ? OR py_lower(format) LIKE ?)")
            params.extend((like, like, like))
        params.append(cap)
        sql = f"SELECT * FROM artifacts WHERE {' AND '.join(clauses)} ORDER BY created_at DESC LIMIT ?"
        with self._lock:
            with self._connect() as conn:
                rows = conn.execute(sql, params).fetchall()
        return [self._row_to_artifact(r) for r in rows]

    def read_bytes(self, record: ArtifactRecord) -> bytes:
        path = self.resolve_safe_path(record.storage_path)
        if not path.is_file():
            raise FileNotFoundError(f"Файл артефакта {record.file_id} не найден на диске.")
        return path.read_bytes()

    # ── Очередь доставки (Offline Queue) ─────────────────────────────

    def create_delivery(
        self,
        *,
        file_id: str,
        target_device: str,
        target_folder: str = "downloads",
        open_after_save: bool = False,
        status: str = "pending",
    ) -> DeliveryRecord:
        now = float(self._clock())
        delivery_id = f"d_{uuid.uuid4().hex[:12]}"
        with self._lock:
            with self._connect() as conn:
                conn.execute(
                    """INSERT INTO deliveries
                       (delivery_id, file_id, target_device, target_folder,
                        open_after_save, status, final_path, error, created_at, updated_at)
                       VALUES (?, ?, ?, ?, ?, ?, NULL, NULL, ?, ?)""",
                    (
                        delivery_id, file_id, target_device, target_folder or "downloads",
                        1 if open_after_save else 0, status, now, now,
                    ),
                )
                row = conn.execute(
                    "SELECT * FROM deliveries WHERE delivery_id = ?", (delivery_id,)
                ).fetchone()
        return self._row_to_delivery(row)

    def get_delivery(self, delivery_id: str) -> Optional[DeliveryRecord]:
        with self._lock:
            with self._connect() as conn:
                row = conn.execute(
                    "SELECT * FROM deliveries WHERE delivery_id = ?", (delivery_id,)
                ).fetchone()
        return self._row_to_delivery(row) if row is not None else None

    def update_delivery(
        self,
        delivery_id: str,
        *,
        status: str,
        final_path: str | None = None,
        error: str | None = None,
    ) -> Optional[DeliveryRecord]:
        now = float(self._clock())
        with self._lock:
            with self._connect() as conn:
                conn.execute(
                    """UPDATE deliveries
                       SET status = ?, final_path = COALESCE(?, final_path),
                           error = ?, updated_at = ?
                       WHERE delivery_id = ?""",
                    (status, final_path, error, now, delivery_id),
                )
                row = conn.execute(
                    "SELECT * FROM deliveries WHERE delivery_id = ?", (delivery_id,)
                ).fetchone()
        return self._row_to_delivery(row) if row is not None else None

    def pending_for_device(
        self,
        target_device: str,
        *,
        stale_sending_s: float | None = None,
    ) -> list[DeliveryRecord]:
        """Возвращает pending-задачи и «зависшие» в sending старше stale_sending_s."""
        now = float(self._clock())
        stale_s = float(
            stale_sending_s
            if stale_sending_s is not None
            else getattr(config, "ARTIFACTS_SENDING_STALE_S", 180)
        )
        cutoff = now - max(1.0, stale_s)
        with self._lock:
            with self._connect() as conn:
                rows = conn.execute(
                    """SELECT d.* FROM deliveries d
                       JOIN artifacts a ON a.file_id = d.file_id
                       WHERE d.target_device = ?
                         AND a.expires_at > ?
                         AND (d.status = 'pending' OR (d.status = 'sending' AND d.updated_at <= ?))
                       ORDER BY d.created_at ASC""",
                    (target_device, now, cutoff),
                ).fetchall()
        return [self._row_to_delivery(r) for r in rows]

    # ── Одноразовые токены скачивания ────────────────────────────────

    def issue_download_token(
        self,
        file_id: str,
        *,
        delivery_id: str | None = None,
        ttl_s: int | None = None,
    ) -> str:
        raw = secrets.token_urlsafe(32)
        now = float(self._clock())
        ttl = int(ttl_s if ttl_s is not None else getattr(config, "ARTIFACTS_TOKEN_TTL_S", 900))
        with self._lock:
            with self._connect() as conn:
                conn.execute(
                    """INSERT INTO download_tokens
                       (token_hash, file_id, delivery_id, created_at, expires_at, used_at)
                       VALUES (?, ?, ?, ?, ?, NULL)""",
                    (_hash_token(raw), file_id, delivery_id, now, now + max(10, ttl)),
                )
        return raw

    def consume_download_token(self, raw_token: str) -> Optional[ArtifactRecord]:
        """Атомарно погашает одноразовый токен и возвращает ArtifactRecord либо None."""
        if not raw_token:
            return None
        thash = _hash_token(raw_token)
        now = float(self._clock())
        with self._lock:
            with self._connect() as conn:
                cur = conn.execute(
                    """UPDATE download_tokens
                       SET used_at = ?
                       WHERE token_hash = ? AND used_at IS NULL AND expires_at > ?""",
                    (now, thash, now),
                )
                if cur.rowcount != 1:
                    return None
                row = conn.execute(
                    """SELECT a.* FROM artifacts a
                       JOIN download_tokens t ON t.file_id = a.file_id
                       WHERE t.token_hash = ? AND a.expires_at > ?""",
                    (thash, now),
                ).fetchone()
        if row is None:
            return None
        rec = self._row_to_artifact(row)
        try:
            self.resolve_safe_path(rec.storage_path)
        except ValueError:
            return None
        return rec

    # ── TTL-очистка ──────────────────────────────────────────────────

    def cleanup_expired(self) -> int:
        now = float(self._clock())
        removed = 0
        paths_to_delete: list[str] = []
        with self._lock:
            with self._connect() as conn:
                rows = conn.execute(
                    "SELECT file_id, storage_path FROM artifacts WHERE expires_at <= ?",
                    (now,),
                ).fetchall()
                paths_to_delete = [r["storage_path"] for r in rows]
                cur = conn.execute("DELETE FROM artifacts WHERE expires_at <= ?", (now,))
                removed = int(cur.rowcount or 0)
                conn.execute(
                    "DELETE FROM download_tokens WHERE expires_at <= ? OR used_at IS NOT NULL",
                    (now,),
                )
        for sp in paths_to_delete:
            try:
                p = self.resolve_safe_path(sp)
                if p.is_file():
                    p.unlink()
            except (OSError, ValueError) as exc:
                log.debug("[artifacts] не удалось удалить %s: %s", sp, exc)
        if removed:
            log.info("[artifacts] очищено просроченных артефактов: %d", removed)
        return removed


_default_store: Optional[ArtifactStore] = None
_default_lock = threading.Lock()


def get_store() -> ArtifactStore:
    global _default_store
    if _default_store is None:
        with _default_lock:
            if _default_store is None:
                _default_store = ArtifactStore()
    return _default_store


def set_store(store: Optional[ArtifactStore]) -> None:
    """Подмена хранилища для тестов."""
    global _default_store
    with _default_lock:
        _default_store = store
