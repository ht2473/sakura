"""Inspect Sakura's fact vectors locally. Repairs require a new copy, never the source."""
from __future__ import annotations

import argparse
import json
import sqlite3
import sys
from contextlib import closing
from pathlib import Path

import numpy as np

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))


def valid(blob, dims):
    if not isinstance(blob, bytes) or len(blob) != dims * 4:
        return False
    values = np.frombuffer(blob, dtype=np.float32)
    return bool(np.isfinite(values).all() and np.any(values))


def inspect_vectors(conn, *, repair=False):
    from memory.db import EMBED_DIMS

    cols = {r[1] for r in conn.execute("PRAGMA table_info(master_memory)")}
    if not {"id", "text", "vec_rowid"} <= cols:
        raise ValueError("Ожидалась база Sakura с таблицей master_memory")
    indexed = conn.execute("SELECT 1 FROM sqlite_master WHERE name='vec_master'").fetchone()
    if indexed:
        import sqlite_vec
        conn.enable_load_extension(True)
        try:
            sqlite_vec.load(conn)
        finally:
            conn.enable_load_extension(False)

    result = dict(total=0, usable_blob=0, index_only=0, no_vector=0, invalid_blob=0, copied=0)
    column = "embedding_blob" if "embedding_blob" in cols else "NULL"
    if repair and column == "NULL":
        conn.execute("ALTER TABLE master_memory ADD COLUMN embedding_blob BLOB")
    rows = conn.execute(f"SELECT id, vec_rowid, {column} FROM master_memory").fetchall()
    for row_id, ref, blob in rows:
        result["total"] += 1
        if valid(blob, EMBED_DIMS):
            result["usable_blob"] += 1
            continue
        if blob is not None:
            result["invalid_blob"] += 1
            continue  # Preserve suspect data for inspection.
        match = None
        if indexed and ref is not None:
            match = conn.execute("SELECT embedding FROM vec_master WHERE rowid=?", (ref,)).fetchone()
        if not match or not valid(match[0], EMBED_DIMS):
            result["no_vector"] += 1
            continue
        result["index_only"] += 1
        if repair:
            conn.execute("UPDATE master_memory SET embedding_blob=? WHERE id=?", (match[0], row_id))
            result["copied"] += 1
    return result


def recover(source: Path, destination: Path | None = None):
    uri = source.resolve(strict=True).as_uri() + "?mode=ro"
    with closing(sqlite3.connect(uri, uri=True)) as src:
        src.execute("PRAGMA query_only=ON")
        if destination is None:
            return inspect_vectors(src)
        with destination.open("xb"):
            pass
        with closing(sqlite3.connect(destination)) as copy:
            src.backup(copy)
            with copy:
                report = inspect_vectors(copy, repair=True)
                if copy.execute("PRAGMA quick_check").fetchone()[0] != "ok":
                    raise ValueError("Не пройдена проверка целостности копии")
            return report


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description="Проверить векторы без вывода текстов и вызовов API")
    parser.add_argument("source", type=Path, help="Существующая база Sakura")
    parser.add_argument("--copy", type=Path, help="Создать новую копию и дополнить её векторами из индекса")
    options = parser.parse_args()
    print(json.dumps(recover(options.source, options.copy), ensure_ascii=False))
