"""
memory/db.py — SQLite-слой памяти Сакуры.

Схема:
  master_memory   — долгосрочная память о Мастере (мигрируется из long_term.json)
  self_memory     — самопамять Сакуры (что она помнит о себе)
  vec_master      — векторный индекс для master_memory (sqlite-vec)
  vec_self        — векторный индекс для self_memory (sqlite-vec)

Публичный интерфейс сохранён совместимым с memory.py:
  add_to_category(category, text)  — запись в master_memory
  add_to_self(text, tag)           — запись в self_memory (новое)
  get_memory_context(query)        — семантический поиск + промпт-блок
  get_self_context()               — самопамять для промпта (новое)

Ранжирование локальное. Для вектора запроса может понадобиться API.
При первом запуске автоматически мигрирует long_term.json.
"""

import json
import logging
import math
import os
import sqlite3
import struct
import threading
import time as _time
from concurrent.futures import ThreadPoolExecutor, TimeoutError
from datetime import date, datetime, timedelta, timezone
from typing import Optional

from memory import recall

log = logging.getLogger("sakura.memory.db")

# ── In-memory кэш SQLite-результатов ────────────────────────────────
# Избегаем повторных SQL-запросов при каждом _build_system вызове.
# Инвалидируется при записи новых воспоминаний.
_result_cache: dict = {}
_revision = 0
_cache_lock   = threading.Lock()
_CACHE_TTL    = 8.0   # секунд — достаточно для нескольких сообщений подряд


def _cache_get(key: str):
    with _cache_lock:
        entry = _result_cache.get(key)
        if entry and _time.monotonic() < entry[1]:
            return entry[0]
    return None


def memory_revision() -> int:
    """Include this generation in cached prompts that embed user facts."""
    return _revision


def _cache_set(key: str, value, revision: int):
    with _cache_lock:
        if revision == _revision:
            _result_cache[key] = (value, _time.monotonic() + _CACHE_TTL)


def _cache_clear(prefix: str = ""):
    global _revision
    with _cache_lock:
        _revision += 1
        if prefix:
            for k in list(_result_cache.keys()):
                if k.startswith(prefix):
                    del _result_cache[k]
        else:
            _result_cache.clear()

# ── Пути ────────────────────────────────────────────────────────────
DB_PATH         = os.getenv("MEMORY_DB_PATH", "memory/sakura.db")
LEGACY_JSON     = "memory/long_term.json"
EMBED_DIMS      = 768
MERGE_THRESHOLD = 0.90
RETRIEVE_K      = 12
SELF_RETRIEVE_K = 5

CATEGORY_LABELS = {
    "facts":        "Факты о Мастере",
    "interests":    "Интересы и хобби",
    "preferences":  "Предпочтения",
    "achievements": "Достижения",
    "patterns":     "Привычки и паттерны",
    "events":       "События",
    "notes":        "Важные заметки",
}

_PRIORITY = ["notes", "facts", "patterns", "preferences", "interests", "events", "achievements"]

# ── Поток-безопасный пул соединений ─────────────────────────────────
_local = threading.local()
_connections: set[sqlite3.Connection] = set()
_connections_lock = threading.Lock()
_initialized_schemas: set[tuple[str, str, int]] = set()
_schema_lock = threading.Lock()


def run_schema_once(module_name: str, init_fn) -> None:
    """Выполняет DDL-инициализацию модуля один раз на (DB_PATH, conn) за жизнь процесса."""
    conn = _conn()
    key = (module_name, str(DB_PATH), id(conn))
    if key in _initialized_schemas:
        return
    with _schema_lock:
        if key in _initialized_schemas:
            return
        init_fn(conn)
        _initialized_schemas.add(key)


def _conn() -> sqlite3.Connection:
    """Возвращает соединение для текущего потока."""
    connection = getattr(_local, "conn", None)
    with _connections_lock:
        is_open = connection in _connections if connection is not None else False
    if not is_open:
        _local.conn = _open_db()
    return _local.conn


def close() -> None:
    """Close all SQLite connections opened by this process."""
    from memory import experience
    experience.reset()
    with _connections_lock:
        connections = tuple(_connections)
        _connections.clear()
    for connection in connections:
        try:
            connection.close()
        except sqlite3.Error as error:
            log.warning("[db] SQLite close failed: %s", error)
    _local.conn = None
    _local.snapshot = None
    with _schema_lock:
        _initialized_schemas.clear()
    _cache_clear()


def _open_db() -> sqlite3.Connection:
    os.makedirs(os.path.dirname(DB_PATH) or ".", exist_ok=True)
    conn = sqlite3.connect(DB_PATH, check_same_thread=False)
    conn.row_factory = sqlite3.Row

    # Подключаем sqlite-vec
    try:
        import sqlite_vec
        # Загрузка расширений в sqlite3 по умолчанию запрещена («not authorized»):
        # разрешаем только на время подключения sqlite-vec.
        conn.enable_load_extension(True)
        try:
            sqlite_vec.load(conn)
        finally:
            conn.enable_load_extension(False)
    except Exception as e:
        log.warning(f"sqlite-vec недоступен: {e} — поиск по сохранённым векторам")

    conn.executescript("""
        PRAGMA journal_mode=WAL;
        PRAGMA synchronous=NORMAL;
        PRAGMA foreign_keys=ON;

        CREATE TABLE IF NOT EXISTS master_memory (
            id             INTEGER PRIMARY KEY AUTOINCREMENT,
            category       TEXT    NOT NULL,
            text           TEXT    NOT NULL,
            created_at     TEXT    NOT NULL DEFAULT (date('now')),
            last_access    TEXT    NOT NULL DEFAULT (date('now')),
            hits           INTEGER NOT NULL DEFAULT 0,
            pinned         INTEGER NOT NULL DEFAULT 0,   -- 1 = якорь, не вытесняется
            vec_rowid      INTEGER,                       -- ссылка на vec_master
            embedding_blob BLOB,                          -- packed float32 вектор (fallback при отсутствии sqlite-vec)
            layer          TEXT    DEFAULT 'long_term',   -- 'long_term' | 'working'
            expires_at     TEXT                            -- NULL = бессрочно, ISO datetime = рабочий слой
        );
        CREATE INDEX IF NOT EXISTS idx_mm_cat ON master_memory(category);
        CREATE INDEX IF NOT EXISTS idx_mm_pin ON master_memory(pinned DESC, hits DESC);

        CREATE TABLE IF NOT EXISTS self_memory (
            id          INTEGER PRIMARY KEY AUTOINCREMENT,
            text        TEXT NOT NULL,
            tag         TEXT NOT NULL DEFAULT 'observation',
            created_at  TEXT NOT NULL DEFAULT (datetime('now')),
            vec_rowid   INTEGER
        );

        CREATE TABLE IF NOT EXISTS migrations (
            name TEXT PRIMARY KEY,
            applied_at TEXT NOT NULL DEFAULT (datetime('now'))
        );
    """)

    # Виртуальные таблицы sqlite-vec (создаём только если расширение загружено)
    try:
        conn.executescript(f"""
            CREATE VIRTUAL TABLE IF NOT EXISTS vec_master
                USING vec0(embedding float[{EMBED_DIMS}]);
            CREATE VIRTUAL TABLE IF NOT EXISTS vec_self
                USING vec0(embedding float[{EMBED_DIMS}]);
        """)
    except sqlite3.OperationalError:
        pass  # sqlite-vec не загружен — работаем без векторного поиска

    conn.commit()
    try:
        conn.execute("ALTER TABLE master_memory ADD COLUMN embedding_blob BLOB")
        conn.commit()
    except sqlite3.OperationalError:
        pass  # колонка уже существует
    with _connections_lock:
        _connections.add(conn)
    return conn


# ── Write gate (этап 6: режим 18+) ──────────────────────────────────
_WRITE_GATE_OPEN = True


def set_write_gate(open_: bool):
    """Ручной гейт записи. False → add_to_category не пишет, возвращает False."""
    global _WRITE_GATE_OPEN
    _WRITE_GATE_OPEN = open_


def write_gate_open() -> bool:
    """Третий барьер режима 18+ (I3): пока режим активен в любом канале,
    долговременная память фактов не пишется — кто бы ни вызвал запись."""
    if not _WRITE_GATE_OPEN:
        return False
    try:
        from modules.intimacy_mode import is_active
        return not is_active()
    except ImportError:
        return True


# ── Миграция схемы (layer/expires_at/embedding_blob) ─────────────────
def _migrate_schema():
    """Добавляет колонки layer/expires_at/embedding_blob если их нет."""
    conn = _conn()
    cur = conn.cursor()
    if not cur.execute("SELECT name FROM migrations WHERE name='schema_v2_layers'").fetchone():
        for stmt in (
            "ALTER TABLE master_memory ADD COLUMN layer TEXT DEFAULT 'long_term'",
            "ALTER TABLE master_memory ADD COLUMN expires_at TEXT",
        ):
            try:
                conn.execute(stmt)
            except sqlite3.OperationalError:
                pass  # колонка уже есть
        conn.commit()
        _mark_migration("schema_v2_layers")
        log.info("[db] Миграция schema_v2_layers: добавлены layer/expires_at")

    if not cur.execute("SELECT name FROM migrations WHERE name='schema_v3_embedding_blob'").fetchone():
        try:
            conn.execute("ALTER TABLE master_memory ADD COLUMN embedding_blob BLOB")
            conn.commit()
        except sqlite3.OperationalError:
            pass  # колонка уже есть
        _mark_migration("schema_v3_embedding_blob")
        log.info("[db] Миграция schema_v3_embedding_blob: добавлена колонка embedding_blob")


# ── Векторные утилиты ────────────────────────────────────────────────

def _normalize(vec: list[float]) -> list[float]:
    norm = math.sqrt(sum(x * x for x in vec))
    return [x / norm for x in vec] if norm and math.isfinite(norm) else []


def _snapshot() -> recall.Snapshot:
    conn = _conn()
    # total_changes tracks local writes; data_version tracks other connections.
    version = (conn, conn.total_changes, conn.execute("PRAGMA data_version").fetchone()[0])
    snap = getattr(_local, "snapshot", None)
    if snap is None or not snap.current(version):
        snap = _local.snapshot = recall.Snapshot(conn, EMBED_DIMS, version)
    return snap


def _vec_to_bytes(vec: list[float]) -> bytes:
    return struct.pack(f"{len(vec)}f", *vec)


def _bytes_to_vec(blob: bytes | memoryview | None) -> list[float]:
    if not blob:
        return []
    raw = bytes(blob)
    if len(raw) % 4 != 0:
        return []
    return list(struct.unpack(f"{len(raw) // 4}f", raw))


# ── Кэш эмбеддингов ─────────────────────────────────────────────────
# Один и тот же текст в рамках одного task_type даёт один и тот же вектор,
# а сетевой вызов Gemini Embeddings стоит 0.4-1.5 с. Раньше один сбор
# промпта платил за это дважды (забывание + противоречия в памяти).
_embed_cache: dict = {}          # (task, text) -> vec
_embed_cache_lock = threading.Lock()
_EMBED_CACHE_MAX = 64


def _embed(text: str, task: str = "RETRIEVAL_DOCUMENT") -> Optional[list[float]]:
    """Получает эмбеддинг через Gemini API. Кэшируется по (task, text)."""
    key = (task, text)
    with _embed_cache_lock:
        cached = _embed_cache.get(key)
    if cached is not None:
        return cached

    vec = _embed_remote(text, task)
    if vec is not None:
        with _embed_cache_lock:
            _embed_cache[key] = vec
            if len(_embed_cache) > _EMBED_CACHE_MAX:
                # dict помнит порядок вставки — режем самые старые
                for old in list(_embed_cache)[:len(_embed_cache) - _EMBED_CACHE_MAX]:
                    del _embed_cache[old]
    return vec


def embedding_cached(text: str, task: str = "RETRIEVAL_QUERY") -> bool:
    """Был ли embed этого текста уже посчитан (без сети)."""
    with _embed_cache_lock:
        return (task, text) in _embed_cache


def _embed_remote(text: str, task: str) -> Optional[list[float]]:
    """Сетевой вызов Gemini Embeddings (без кэша) через общий пул клиентов."""
    try:
        from config import get_active_key, mark_key_used
        from google.genai import types
        from sakura_core.llm import get_client

        key = get_active_key()
        if not key:
            return None
        client = get_client(key)
        # Embedding 2 uses instructions in the input, unlike embedding-001.
        prefix = "task: search result | query: " if task == "RETRIEVAL_QUERY" else "title: none | text: "
        from sakura_core.spending import reserve
        charge = reserve("gemini-embedding-2", "embedding", prefix + text)
        if not charge:
            return None
        r = client.models.embed_content(
            model="gemini-embedding-2",
            contents=prefix + text,
            config=types.EmbedContentConfig(
                output_dimensionality=EMBED_DIMS,
                http_options=types.HttpOptions(timeout=2500, retry_options=types.HttpRetryOptions(attempts=1)),
            ),
        )
        charge.observe(r)
        charge.settle()
        mark_key_used(key)
        vec = recall.unit(r.embeddings[0].values, EMBED_DIMS)
        return vec.tolist() if vec is not None else None
    except Exception as e:
        log.error(f"[db] embed failed: {e}")
        return None


# Ограничиваем и ожидание в голосовом пути, и число подвисших запросов.
_QUERY_WAIT = 0.35
_FAST_WAIT = 0.08
_query_workers = ThreadPoolExecutor(max_workers=2, thread_name_prefix="memory-query")
_queries = {}
_query_lock = threading.Lock()


def _query_embedding(text: str):
    from modules.memory_honesty import is_recall_query

    task = "RETRIEVAL_QUERY"
    with _embed_cache_lock:
        cached = _embed_cache.get((task, text))
    if cached is not None:
        return cached
    with _query_lock:
        job = _queries.get(text)
        if job is None:
            if len(_queries) >= 2:
                return None
            job = _queries[text] = _query_workers.submit(_embed, text, task)

    def done(future):
        with _query_lock:
            if _queries.get(text) is future:
                _queries.pop(text)

    job.add_done_callback(done)
    try:
        return job.result(timeout=_QUERY_WAIT if is_recall_query(text) else _FAST_WAIT)
    except TimeoutError:
        return None


# ── Миграция из JSON ─────────────────────────────────────────────────

def migrate_from_json(json_path: str = LEGACY_JSON) -> int:
    """
    Мигрирует long_term.json в SQLite.
    Безопасна для повторного запуска: пропускает уже мигрированные.
    Возвращает количество перенесённых записей.
    """
    conn = _conn()
    cur = conn.cursor()

    # Проверяем — была ли миграция уже выполнена
    cur.execute("SELECT name FROM migrations WHERE name='json_v1'")
    if cur.fetchone():
        log.info("[db] Миграция json_v1 уже выполнена, пропускаю.")
        return 0

    if not os.path.exists(json_path):
        log.info(f"[db] {json_path} не найден, пропускаю миграцию.")
        _mark_migration("json_v1")
        return 0

    try:
        with open(json_path, "r", encoding="utf-8") as f:
            data = json.load(f)
    except Exception as e:
        log.error(f"[db] Ошибка чтения {json_path}: {e}")
        return 0

    master = data.get("master", {})
    count = 0

    for category, items in master.items():
        if not isinstance(items, list):
            continue
        for item in items:
            text = item.get("text", "").strip()
            if not text:
                continue

            vec = item.get("vec")
            created = item.get("date", str(date.today()))
            last_access = item.get("last_access", created)
            hits = item.get("hits", 0)

            # Вставляем запись
            cur.execute("""
                INSERT INTO master_memory (category, text, created_at, last_access, hits)
                VALUES (?, ?, ?, ?, ?)
            """, (category, text, created, last_access, hits))
            row_id = cur.lastrowid

            # Вставляем вектор если есть
            if isinstance(vec, list) and len(vec) == EMBED_DIMS:
                try:
                    normalized = recall.unit(vec, EMBED_DIMS)
                except (TypeError, ValueError):
                    normalized = None
                if normalized is not None:
                    blob = normalized.astype("float32").tobytes()
                    cur.execute("UPDATE master_memory SET embedding_blob=? WHERE id=?", (blob, row_id))
                    _index_blob(conn, row_id, blob)

            count += 1

    _mark_migration("json_v1")
    _cache_clear("mem_ctx")
    log.info(f"[db] Мигрировано {count} записей из {json_path}")
    return count


def _mark_migration(name: str):
    conn = _conn()
    conn.execute(
        "INSERT OR IGNORE INTO migrations(name) VALUES(?)", (name,)
    )
    conn.commit()


# ── Запись в master_memory ───────────────────────────────────────────

def _index_blob(conn, row_id, blob):
    try:
        conn.execute("INSERT INTO vec_master(rowid, embedding) VALUES (?, ?)", (row_id, blob))
    except sqlite3.Error as exc:
        log.debug("[db] relying on embedding_blob: %s", exc)
        return
    conn.execute("UPDATE master_memory SET vec_rowid=? WHERE id=?", (row_id, row_id))


def _expiry():
    return (datetime.now(timezone.utc) + timedelta(days=7)).isoformat(timespec="seconds")


def add_to_category(category: str, text: str, layer: str = "long_term", *,
                    semantic_merge: bool = True) -> bool:
    """Write once. Exact repeats reinforce the fact, even without an embedding."""
    text = (text or "").strip()
    if not write_gate_open() or len(text) < 5 or category not in CATEGORY_LABELS:
        return False

    vec = _embed(text, "RETRIEVAL_DOCUMENT")
    blob = _vec_to_bytes(vec) if vec else None
    expires = _expiry() if layer == "working" else None
    conn = _conn()
    # Serialize duplicate check and insertion across simultaneous clients.
    # No network calls under the write lock.
    with conn:
        conn.execute("BEGIN IMMEDIATE")
        if not write_gate_open():
            return False
        key = recall.key(text)
        same = next((r for r in _snapshot().rows
                     if r["category"] == category and recall.key(r["text"]) == key), None)
        similar = same
        if not same and vec and semantic_merge:
            similar = _find_similar_in_category(category, vec, threshold=MERGE_THRESHOLD)
            if similar and not recall.compatible(text, similar["text"]):
                similar = None
        if similar:
            conn.execute("""
                UPDATE master_memory SET hits=hits+1, last_access=date('now'),
                  expires_at=CASE WHEN layer='working' THEN ? ELSE NULL END,
                  layer=CASE WHEN layer='working' THEN ? ELSE layer END
                WHERE id=?
            """, (expires, layer, similar["id"]))
            if same and blob:
                changed = conn.execute("""
                    UPDATE master_memory SET embedding_blob=?
                    WHERE id=? AND embedding_blob IS NULL AND vec_rowid IS NULL
                """, (blob, same["id"]))
                if changed.rowcount:
                    _index_blob(conn, same["id"], blob)
        else:
            _maybe_evict(category)
            row_id = conn.execute("""
                INSERT INTO master_memory(category,text,layer,expires_at,embedding_blob)
                VALUES (?,?,?,?,?)
            """, (category, text, layer, expires, blob)).lastrowid
            if blob:
                _index_blob(conn, row_id, blob)
    _cache_clear("mem_ctx")
    return similar is None


def _find_similar_in_category(category: str, vec: list[float], threshold: float) -> Optional[dict]:
    hits = _snapshot().search(vec, 1, category=category, minimum=threshold)
    return hits[0] if hits else None


def _delete_vec_rows(conn: sqlite3.Connection, rowids: list[int]) -> None:
    """Безопасно удалить ссылки из vec_master (sqlite-vec может отсутствовать)."""
    for vrid in rowids:
        if not vrid:
            continue
        try:
            conn.execute("DELETE FROM vec_master WHERE rowid = ?", (vrid,))
        except Exception as e:
            log.debug(f"[db] delete vec row {vrid}: {type(e).__name__}: {e}")


def _linear_search_in_category(category: str, vec: list[float], threshold: float) -> Optional[dict]:
    """Compatibility entry point. The same exact search works without sqlite-vec."""
    return _find_similar_in_category(category, vec, threshold)


def find_similar_candidates(
    category: str, text: str, threshold: float = 0.78, limit: int = 3
) -> list[dict]:
    """Самые близкие активные факты в категории для разрешения конфликтов."""
    if category not in CATEGORY_LABELS or not (text or "").strip():
        return []
    vec = _embed(text.strip(), "RETRIEVAL_DOCUMENT")
    rows = _snapshot().search(vec, limit, category=category, minimum=threshold, query=text)
    return [{k: row[k] for k in ("id", "text", "hits", "cosine")} for row in rows]


def _eviction_score(hits: int, last_access: str) -> float:
    try:
        days = (date.today() - date.fromisoformat(last_access)).days
    except Exception:
        days = 999
    recency = math.exp(-days / 30)
    return hits + recency


def _evict_expired():
    """Удаляет записи с истёкшим expires_at (рабочий слой) и их векторы из vec_master."""
    conn = _conn()
    nested = conn.in_transaction
    expired = conn.execute("""
        SELECT id, vec_rowid FROM master_memory
        WHERE julianday(expires_at) <= julianday('now')
    """).fetchall()
    if not expired:
        return
    _delete_vec_rows(conn, [r["vec_rowid"] for r in expired if r["vec_rowid"]])
    conn.execute("""
        DELETE FROM master_memory
        WHERE julianday(expires_at) <= julianday('now')
    """)
    if not nested:
        conn.commit()
    _cache_clear("mem_ctx")


def _maybe_evict(category: str, max_per_cat: int = 150):
    """Вытесняет наименее ценную запись (и её вектор в vec_master). Якоря не трогает."""
    conn = _conn()
    nested = conn.in_transaction
    _evict_expired()
    count = conn.execute(
        "SELECT COUNT(*) FROM master_memory WHERE category=? AND pinned=0",
        (category,)
    ).fetchone()[0]

    if count < max_per_cat:
        return

    rows = conn.execute("""
        SELECT id, vec_rowid, hits, last_access FROM master_memory
        WHERE category=? AND pinned=0
        ORDER BY hits ASC, last_access ASC
        LIMIT 5
    """, (category,)).fetchall()

    if not rows:
        return

    worst = min(rows, key=lambda r: _eviction_score(r["hits"], r["last_access"]))
    _delete_vec_rows(conn, [worst["vec_rowid"]])
    conn.execute("DELETE FROM master_memory WHERE id=?", (worst["id"],))
    if not nested:
        conn.commit()
    _cache_clear("mem_ctx")


# ── Поиск для промпта ────────────────────────────────────────────────

def local_matches(query: str, limit: int = 2) -> list[dict]:
    """Local lexical hints before routing. No embeddings, confirmations or hit updates."""
    return _snapshot().search(None, limit, query=query)


def get_memory_context(query: str = "") -> str:
    """Чтение не является повторным подтверждением факта пользователем."""
    query = query.strip()
    revision = memory_revision()
    if not query:
        cached = _cache_get("mem_ctx_top")
        if cached is not None:
            return cached
        rows = _top_by_importance(RETRIEVE_K)
    else:
        snapshot = _snapshot()
        if not snapshot.rows:
            return ""
        vec = _query_embedding(query) if snapshot.indexed.any() else None
        # A concurrent edit or deletion may have committed while waiting.
        rows = _snapshot().search(vec, RETRIEVE_K, query=query)
        if not rows and not recall.terms(query):
            rows = _top_by_importance(RETRIEVE_K)

    if not rows:
        return ""

    # Группируем по категории
    by_cat: dict[str, list[str]] = {}
    for row in rows:
        cat = row["category"]
        by_cat.setdefault(cat, []).append(row["text"])

    parts = ["ПАМЯТЬ О МАСТЕРЕ:"]
    for cat in (by_cat if query else _PRIORITY):
        if cat not in by_cat or cat not in CATEGORY_LABELS:
            continue
        label = CATEGORY_LABELS.get(cat, cat)
        parts.append(f"[{label}]")
        for text in by_cat[cat]:
            parts.append(f"  • {text}")

    result = "\n".join(parts)

    # Кэшируем топ-результат (без query)
    if not query and all(row["expires_at"] is None for row in rows):
        _cache_set("mem_ctx_top", result, revision)

    return result


def _semantic_search(vec: list[float], k: int, *, vectors=False) -> list[dict]:
    return _snapshot().search(vec, k, vectors=vectors)


def _top_by_importance(k: int) -> list[sqlite3.Row]:
    return _conn().execute("""
        SELECT id, category, text, hits, last_access, expires_at
        FROM master_memory
        WHERE expires_at IS NULL OR julianday(expires_at) > julianday('now')
        ORDER BY pinned DESC, hits DESC, last_access DESC, id DESC
        LIMIT ?
    """, (k,)).fetchall()


# ── Самопамять Сакуры (новое — бэклог №1) ───────────────────────────

SELF_MEMORY_MAX = 200
SELF_DIARY_MAX = 20


def add_to_self(text: str, tag: str = "observation") -> None:
    """
    Записывает в самопамять Сакуры с проверкой write_gate, дедупом и ротацией.
    Теги: observation, mood_shift, pattern, boundary, growth, insight, identity, diary, correction
    """
    text = (text or "").strip()
    if not text or len(text) < 5 or not write_gate_open():
        return

    try:
        from modules.intimacy_mode import is_intimate_content
        if is_intimate_content(text):
            return
    except Exception:
        pass

    conn = _conn()
    key = recall.key(text)
    existing = conn.execute(
        "SELECT id, text FROM self_memory WHERE tag = ? ORDER BY id DESC LIMIT 100",
        (tag,),
    ).fetchall()
    if any(recall.key(r["text"]) == key for r in existing):
        return

    vec = _embed(text, "RETRIEVAL_DOCUMENT")
    if not write_gate_open():
        return

    # Ограничиваем долю дневниковых записей, чтобы они не вытесняли реальные инсайты.
    if tag == "diary":
        old_diary = conn.execute(
            "SELECT id, vec_rowid FROM self_memory WHERE tag='diary' ORDER BY id DESC LIMIT -1 OFFSET ?",
            (max(0, SELF_DIARY_MAX - 1),),
        ).fetchall()
        if old_diary:
            for r in old_diary:
                if r["vec_rowid"]:
                    try:
                        conn.execute("DELETE FROM vec_self WHERE rowid=?", (r["vec_rowid"],))
                    except Exception:
                        pass
                conn.execute("DELETE FROM self_memory WHERE id=?", (r["id"],))

    cur = conn.execute(
        "INSERT INTO self_memory (text, tag) VALUES (?, ?)",
        (text[:400], tag)
    )
    row_id = cur.lastrowid

    if vec:
        try:
            conn.execute(
                "INSERT INTO vec_self(rowid, embedding) VALUES (?, ?)",
                (row_id, _vec_to_bytes(vec))
            )
            conn.execute(
                "UPDATE self_memory SET vec_rowid=? WHERE id=?",
                (row_id, row_id)
            )
        except Exception as e:
            log.debug(f"[db] add_to_self: {type(e).__name__}: {e}")

    # Общий лимит таблицы self_memory (удаляем самые старые сверх SELF_MEMORY_MAX).
    overflow = conn.execute(
        "SELECT id, vec_rowid FROM self_memory ORDER BY id DESC LIMIT -1 OFFSET ?",
        (SELF_MEMORY_MAX,),
    ).fetchall()
    for r in overflow:
        if r["vec_rowid"]:
            try:
                conn.execute("DELETE FROM vec_self WHERE rowid=?", (r["vec_rowid"],))
            except Exception:
                pass
        conn.execute("DELETE FROM self_memory WHERE id=?", (r["id"],))

    conn.commit()
    log.debug(f"[self_memory] +{tag}: {text[:60]}")


def get_self_context(query: str = "") -> str:
    """Блок самопамяти для системного промпта."""
    conn = _conn()

    if query:
        vec = _embed(query, "RETRIEVAL_QUERY")
        if vec:
            try:
                rows = conn.execute("""
                    SELECT sm.text, sm.tag, sm.created_at
                    FROM vec_self
                    JOIN self_memory sm ON sm.vec_rowid = vec_self.rowid
                    WHERE vec_self.embedding MATCH ?
                      AND k = ?
                    ORDER BY distance
                """, (_vec_to_bytes(vec), SELF_RETRIEVE_K)).fetchall()
            except Exception:
                rows = _top_self(SELF_RETRIEVE_K)
        else:
            rows = _top_self(SELF_RETRIEVE_K)
    else:
        rows = _top_self(SELF_RETRIEVE_K)

    if not rows:
        return ""

    lines = ["ЧТО САКУРА ПОМНИТ О СЕБЕ:"]
    for row in rows:
        lines.append(f"  • [{row['tag']}] {row['text']}")

    return "\n".join(lines)


def _top_self(k: int) -> list[sqlite3.Row]:
    conn = _conn()
    return conn.execute("""
        SELECT text, tag, created_at FROM self_memory
        ORDER BY id DESC LIMIT ?
    """, (k,)).fetchall()


# ── Модель «Я» — самопознание ──────────────────────────────────────────

def get_identity_model() -> str:
    """
    Синтезированная модель себя — не сырые записи, а «кто я».
    Собирается из накопленных инсайтов, паттернов, границ и утверждений о себе.
    """
    conn = _conn()

    # Берём последние 20 записей по тегам, важным для идентичности
    rows = conn.execute("""
        SELECT text, tag FROM self_memory
        WHERE tag IN ('insight', 'pattern', 'boundary', 'growth', 'identity')
        ORDER BY id DESC LIMIT 20
    """).fetchall()

    if not rows:
        return ""

    # Группируем по тегу
    by_tag = {}
    for r in rows:
        tag = r["tag"]
        if tag not in by_tag:
            by_tag[tag] = []
        by_tag[tag].append(r["text"][:80])

    parts = ["МОЯ МОДЕЛЬ СЕБЯ (что я поняла о себе через опыт):"]

    if "identity" in by_tag:
        parts.append("Кто я: " + "; ".join(by_tag["identity"][:3]))
    if "insight" in by_tag:
        parts.append("Понимание: " + "; ".join(by_tag["insight"][:3]))
    if "pattern" in by_tag:
        parts.append("Паттерны: " + "; ".join(by_tag["pattern"][:2]))
    if "boundary" in by_tag:
        parts.append("Границы: " + "; ".join(by_tag["boundary"][:2]))
    if "growth" in by_tag:
        parts.append("Рост: " + "; ".join(by_tag["growth"][:2]))

    # Проверка на противоречия — если есть разные мнения о себе
    all_texts = [r["text"] for r in rows]
    if len(all_texts) >= 3:
        parts.append("Иногда я противоречу себе — и это нормально.")

    return "\n  ".join(parts)


# ── Диагностика ──────────────────────────────────────────────────────

def db_stats() -> dict:
    conn = _conn()
    stats = {}
    for cat in CATEGORY_LABELS:
        stats[cat] = conn.execute(
            "SELECT COUNT(*) FROM master_memory WHERE category=?", (cat,)
        ).fetchone()[0]
    stats["self"] = conn.execute("SELECT COUNT(*) FROM self_memory").fetchone()[0]
    stats["db_path"] = DB_PATH
    return stats


# ── Автозапуск миграции ──────────────────────────────────────────────

def ensure_ready():
    """Вызывается при старте main.py. Инициализирует БД и мигрирует JSON."""
    # Бэкап legacy JSON перед миграцией (один раз)
    if os.path.exists(LEGACY_JSON) and not os.path.exists(LEGACY_JSON + ".pre-cutover"):
        try:
            import shutil
            shutil.copy(LEGACY_JSON, LEGACY_JSON + ".pre-cutover")
            log.info(f"[db] Бэкап: {LEGACY_JSON} → {LEGACY_JSON}.pre-cutover")
        except Exception as e:
            log.warning(f"[db] Не удалось сделать бэкап: {e}")

    _conn()  # открывает и создаёт схему
    from memory import experience
    experience.warm()
    _migrate_schema()  # миграция layer/expires_at
    n = migrate_from_json()
    if n:
        log.info(f"[db] Первый запуск: мигрировано {n} воспоминаний из JSON.")
    stats = db_stats()
    total = sum(v for k, v in stats.items() if k not in ("db_path", "self"))
    log.info(f"[db] Готово. Воспоминаний: {total}, самопамять: {stats['self']}")


# ── Удаление и очистка памяти ────────────────────────────────────────

def delete_memory(row_id: int) -> bool:
    """Удалить одну запись по id из master_memory и векторного индекса.

    Возвращает True если запись существовала и удалена.
    """
    conn = _conn()
    row = conn.execute(
        "SELECT id, vec_rowid FROM master_memory WHERE id = ?", (row_id,)
    ).fetchone()
    if row is None:
        return False
    _delete_vec_rows(conn, [row["vec_rowid"]])
    conn.execute("DELETE FROM master_memory WHERE id = ?", (row_id,))
    conn.commit()
    _cache_clear("mem_ctx")
    log.info(f"[db] удалена запись #{row_id}")
    return True


def find_memories(pattern: str, limit: int = 50) -> list[dict]:
    """Найти записи по подстроке — для предпросмотра перед удалением.

    Возвращает [{id, category, text, created_at}], до limit штук.
    """
    conn = _conn()
    rows = conn.execute(
        "SELECT id, category, text, created_at FROM master_memory "
        "WHERE text LIKE ? AND (expires_at IS NULL OR julianday(expires_at)>julianday('now')) "
        "ORDER BY id LIMIT ?",
        (f"%{pattern}%", limit),
    ).fetchall()
    return [dict(r) for r in rows]


def purge_intimate(dry_run: bool = True) -> list[dict]:
    """Найти (и при dry_run=False удалить) записи, которые
    is_intimate_content() считает интимными.

    Возвращает список [{id, category, text, deleted}] для отчёта.
    Удаляет и из master_memory, и из vec_master (иначе останется
    «призрак» в семантическом поиске). После удаления — сброс кэша.
    """
    from modules.intimacy_mode import is_intimate_content

    conn = _conn()
    rows = conn.execute(
        "SELECT id, category, text FROM master_memory ORDER BY id"
    ).fetchall()
    result = []
    for r in rows:
        if not is_intimate_content(r["text"]):
            continue
        item = {
            "id": r["id"],
            "category": r["category"],
            "text": r["text"],
            "deleted": False,
        }
        if not dry_run:
            item["deleted"] = delete_memory(r["id"])
        result.append(item)
    if dry_run:
        log.info(f"[db] purge_intimate (dry_run): найдено {len(result)}")
    else:
        log.info(f"[db] purge_intimate: удалено {sum(1 for i in result if i['deleted'])}")
    return result


def list_memories(category: str | None = None, offset: int = 0,
                  limit: int = 50) -> tuple[list[dict], int, dict]:
    """Записи памяти Мастера для окна клиента (протокол v2 memory_list):
    (записи [{id, category, text, created_at}], всего по фильтру, счётчики
    по категориям)."""
    conn = _conn()
    active = "WHERE expires_at IS NULL OR julianday(expires_at)>julianday('now')"
    where, args = ("WHERE category = ? AND (expires_at IS NULL OR julianday(expires_at)>julianday('now'))",
                   (category,)) if category else (active, ())
    rows = conn.execute(
        f"SELECT id, category, text, created_at FROM master_memory {where} "
        f"ORDER BY id DESC LIMIT ? OFFSET ?", (*args, int(limit), int(offset))).fetchall()
    total = conn.execute(f"SELECT COUNT(*) FROM master_memory {where}", args).fetchone()[0]
    counts = {r["category"]: r["n"] for r in conn.execute(
        f"SELECT category, COUNT(*) AS n FROM master_memory {active} GROUP BY category").fetchall()}
    return [dict(r) for r in rows], int(total), counts


def update_memory(row_id: int, text: str, *, layer: str | None = None) -> dict | None:
    """Replace the fact and its embedding atomically, even after an API failure."""
    text = (text or "").strip()
    if not text or not write_gate_open():
        return None
    conn = _conn()
    vec = _embed(text, "RETRIEVAL_DOCUMENT")
    blob = _vec_to_bytes(vec) if vec else None
    with conn:
        conn.execute("BEGIN IMMEDIATE")
        row = conn.execute("""SELECT vec_rowid, layer FROM master_memory WHERE id=?
                              AND (expires_at IS NULL OR julianday(expires_at)>julianday('now'))""",
                           (row_id,)).fetchone()
        if not row or not write_gate_open():
            return None
        _delete_vec_rows(conn, [row["vec_rowid"]])
        target_layer = layer or row["layer"]
        expires = _expiry() if target_layer == "working" else None
        conn.execute("""
            UPDATE master_memory SET text=?, vec_rowid=NULL, embedding_blob=?, last_access=date('now'),
                layer=?, expires_at=? WHERE id=?
        """, (text, blob, target_layer, expires, row_id))
        if blob:
            _index_blob(conn, row_id, blob)
    _cache_clear("mem_ctx")
    out = conn.execute("SELECT id, category, text, created_at FROM master_memory WHERE id = ?",
                       (row_id,)).fetchone()
    return dict(out) if out else None
