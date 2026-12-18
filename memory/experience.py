"""Small, per-source feedback store. Reads use immutable in-process snapshots."""
from __future__ import annotations

import logging
import sqlite3
import threading
import time
from pathlib import Path
from dataclasses import dataclass, field, replace

from memory import db

log = logging.getLogger("sakura.experience")
LIMIT = 96
LIFETIME = 90 * 86400
_lock = threading.Lock()
_snapshot = {}
_connection = None


@dataclass(frozen=True)
class Note:
    subject: str
    slot: str
    kind: str
    value: str
    stamp: int = 0
    keys: frozenset[str] = field(init=False, repr=False)

    def __post_init__(self):
        object.__setattr__(self, "keys", frozenset(self.subject.split()))


def reset():
    global _snapshot, _connection
    with _lock:
        if _connection is not None:
            _connection.close()
            _connection = None
        _snapshot = {}


def _open():
    """Caller holds _lock. A separate file keeps master_memory's data_version stable."""
    global _connection, _snapshot
    if _connection is not None:
        return _connection
    path = ":memory:" if db.DB_PATH == ":memory:" else f"{db.DB_PATH}.experience.db"
    Path(path).parent.mkdir(parents=True, exist_ok=True)
    conn = sqlite3.connect(path, check_same_thread=False, timeout=.035)
    try:
        conn.executescript("""
            PRAGMA journal_mode=WAL;
            PRAGMA synchronous=NORMAL;
            CREATE TABLE IF NOT EXISTS experience (
                id INTEGER PRIMARY KEY,
                source TEXT NOT NULL,
                subject TEXT NOT NULL,
                slot TEXT NOT NULL,
                kind TEXT NOT NULL,
                value TEXT NOT NULL,
                stamp INTEGER NOT NULL,
                UNIQUE(source, subject, slot)
            );
        """)
        _snapshot = _read(conn)
    except Exception:
        conn.close()
        raise
    _connection = conn
    return conn


def _read(conn):
    latest = {}
    for row in conn.execute(
        "SELECT source,subject,slot,kind,value,stamp FROM experience "
        "WHERE subject='' OR stamp>=? ORDER BY id DESC", (int(time.time()) - LIFETIME,)
    ):
        notes = latest.setdefault(row[0], [])
        if row[3] == "correct" and any(n.subject == row[1] and n.kind == "correct" for n in notes):
            continue
        if len(notes) < LIMIT:
            notes.append(Note(*row[1:]))
    return {source: tuple(notes) for source, notes in latest.items()}


def warm():
    global _snapshot
    with _lock:
        try:
            _open()
        except (sqlite3.Error, OSError):
            _snapshot = {}
            log.warning("Experience unavailable at startup")


def notes(source):
    return _snapshot.get(source, ())


def unchanged(source, changes):
    """Only reuse recent, committed notes. A later correction must still replace them."""
    if _lock.locked():
        return False
    since = time.time() - 86400
    return all(any(n.subject == c.subject and n.slot == c.slot and n.kind == c.kind
                   and n.value == c.value and n.stamp > since for n in notes(source)) for c in changes)


def save(source, changes=(), *, clear=False):
    """Called in a worker. Publish only committed changes, even for corrections."""
    global _snapshot
    with _lock:
        if not db.write_gate_open():
            return False
        try:
            now = int(time.time())
            conn = _open()
            changes = tuple({(n.subject, n.slot): n for n in changes}.values())
            corrections = {n.subject: n for n in changes if n.kind == "correct"}
            changes = tuple(n for n in changes if n.kind != "correct" or corrections[n.subject] == n)
            # Keep the read path independent of SQLite and other devices.
            previous = notes(source)
            changed = {(n.subject, n.slot) for n in changes}
            updated = [replace(n, stamp=now) for n in reversed(changes) if n.value]
            updated.extend(n for n in previous if (n.subject, n.slot) not in changed
                           and not (n.kind == "correct" and n.subject in corrections)
                           and (not n.subject or n.stamp >= now - LIFETIME))
            if len(updated) > LIMIT:
                updated.sort(key=lambda n: bool(n.subject))
                del updated[LIMIT:]
            with conn:
                if clear:
                    conn.execute("DELETE FROM experience WHERE source=?", (source,))
                else:
                    conn.execute("DELETE FROM experience WHERE subject<>'' AND stamp<?", (now - LIFETIME,))
                    for subject in corrections:
                        conn.execute("DELETE FROM experience WHERE source=? AND subject=? AND kind='correct'",
                                     (source, subject))
                    for note in changes:
                        conn.execute("DELETE FROM experience WHERE source=? AND subject=? AND slot=?",
                                     (source, note.subject, note.slot))
                        if note.value:
                            conn.execute(
                                "INSERT INTO experience(source,subject,slot,kind,value,stamp) VALUES(?,?,?,?,?,?)",
                                (source, note.subject, note.slot, note.kind, note.value, now))
                    conn.execute(
                        "DELETE FROM experience WHERE source=? AND id NOT IN "
                        "(SELECT id FROM experience WHERE source=? ORDER BY (subject='') DESC, id DESC LIMIT ?)",
                        (source, source, LIMIT))
            _snapshot = {**_snapshot, source: () if clear else tuple(updated)}
            return True
        except (sqlite3.Error, OSError):
            log.warning("Experience update failed")
            return False
