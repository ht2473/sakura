"""Owner-scoped, bounded record of work. Synchronous API for worker threads only."""

from __future__ import annotations

import asyncio
import hashlib
import json
import sqlite3
import time
from contextlib import contextmanager
from pathlib import Path

from memory import db

MAX_FILE = 4 * 1024**2
QUOTA = 32 * 1024**2
TTL = 30 * 86400


def enabled():
    from modules import chat_log

    return not chat_log.is_paused()


async def action(device, code, status):
    """Keep only the operation identifier, never text, parameters, screenshots or tokens."""
    import re

    import config

    if not isinstance(code, str) or not re.fullmatch(r"[a-zA-Z0-9._:-]{1,80}", code):
        return
    if await asyncio.to_thread(enabled):
        await asyncio.to_thread(
            record,
            str(config.MASTER_ID),
            "action",
            str(device or "server"),
            code,
            status,
            state=status,
        )


SCHEMA = """
CREATE TABLE IF NOT EXISTS jobs(
 id INTEGER PRIMARY KEY AUTOINCREMENT, owner TEXT NOT NULL, kind TEXT NOT NULL,
 device TEXT NOT NULL, title TEXT NOT NULL, state TEXT NOT NULL,
 result TEXT NOT NULL, stamp INTEGER NOT NULL, parent INTEGER, name TEXT, digest TEXT,
 delivery TEXT, content BLOB);
CREATE INDEX IF NOT EXISTS by_owner ON jobs(owner,id);
CREATE TABLE IF NOT EXISTS records(
 owner TEXT, source TEXT, account TEXT, item TEXT, stamp INTEGER, fields TEXT,
 PRIMARY KEY(owner,source,account,item));
CREATE TABLE IF NOT EXISTS changes(
 id INTEGER PRIMARY KEY, owner TEXT, source TEXT, account TEXT, item TEXT, stamp INTEGER, fields TEXT);
CREATE INDEX IF NOT EXISTS by_date ON changes(owner,source,account,stamp);
"""


@contextmanager
def session():
    if str(db.DB_PATH) == ":memory:":
        raise ValueError("Для журнала нужен постоянный путь")
    path = Path(str(db.DB_PATH) + ".work.db")
    path.parent.mkdir(parents=True, exist_ok=True)
    conn = sqlite3.connect(path, timeout=1.5)
    conn.row_factory = sqlite3.Row
    try:
        conn.executescript(SCHEMA)
        with conn:
            yield conn
    finally:
        conn.close()


def _prune(c, owner):
    c.execute(
        "UPDATE jobs SET content=NULL WHERE owner=? AND stamp<? AND content IS NOT NULL",
        (owner, int(time.time()) - TTL),
    )
    c.execute(
        """UPDATE jobs SET content=NULL WHERE id IN (
       SELECT id FROM (SELECT id, sum(length(content)) OVER (ORDER BY id DESC) n
       FROM jobs WHERE owner=? AND content IS NOT NULL) WHERE n>?)""",
        (owner, QUOTA),
    )
    c.execute(
        """DELETE FROM jobs WHERE owner=? AND id NOT IN
              (SELECT id FROM jobs WHERE owner=? ORDER BY id DESC LIMIT 1000)""",
        (owner, owner),
    )


def record(
    owner,
    kind,
    device,
    title,
    result,
    *,
    state="done",
    parent=None,
    name=None,
    content=None,
):
    if not owner or (content is not None and not 0 < len(content) <= MAX_FILE):
        raise ValueError("Некорректный владелец или размер файла")
    digest = hashlib.sha256(content).hexdigest() if content else None
    with session() as c:
        cursor = c.execute(
            """INSERT INTO jobs
          (owner,kind,device,title,state,result,stamp,parent,name,digest,content)
          VALUES(?,?,?,?,?,?,?,?,?,?,?)""",
            (
                owner,
                kind,
                device,
                title[:540],
                state,
                result[:500],
                int(time.time()),
                parent,
                name,
                digest,
                content,
            ),
        )
        _prune(c, owner)
        return cursor.lastrowid


def delivered(owner, job, ok):
    with session() as c:
        c.execute(
            "UPDATE jobs SET delivery=? WHERE owner=? AND id=?",
            ("sent" if ok else "failed", owner, job),
        )


def history(owner, limit=10):
    with session() as c:
        return [
            dict(row)
            for row in c.execute(
                """SELECT id,kind,device,title,state,result,stamp,
                parent,name,delivery FROM jobs WHERE owner=? ORDER BY id DESC LIMIT ?""",
                (owner, min(1000, max(1, limit))),
            )
        ]


def artifact(owner, number=None):
    with session() as c:
        _prune(c, owner)
        row = c.execute(
            """SELECT id,name,digest,content,kind,title FROM jobs
            WHERE owner=? AND name IS NOT NULL AND (? IS NULL OR id=?) ORDER BY id DESC LIMIT 1""",
            (owner, number, number),
        ).fetchone()
        if not row or not row["content"]:
            return None
        if hashlib.sha256(row["content"]).hexdigest() != row["digest"]:
            raise ValueError("Контрольная сумма файла не совпала")
        return dict(row)


def forget(owner):
    with session() as c:
        for table in ("jobs", "records", "changes"):
            c.execute(f"DELETE FROM {table} WHERE owner=?", (owner,))


def update(owner, source, account, entries, stamp=None, preserve=()):
    """Atomic delta for any module. Omission does not mean deletion."""
    stamp = int(time.time()) if stamp is None else stamp
    if not owner or not source or not account:
        raise ValueError("Не удалось определить учётную запись")
    with session() as c:
        c.execute("BEGIN IMMEDIATE")
        for identity, item in entries:
            key = (owner, source, account, str(identity))
            old = c.execute(
                "SELECT stamp,fields FROM records WHERE owner=? AND source=? AND account=? AND item=?",
                key,
            ).fetchone()
            if old and old["stamp"] > stamp:
                continue
            if old and preserve:
                prev = json.loads(old["fields"])
                item = dict(item)
                for field in preserve:
                    if field in prev and field not in item:
                        item[field] = prev[field]
            fields = json.dumps(
                item, sort_keys=True, ensure_ascii=False, allow_nan=False
            )
            values = (*key, stamp, fields)
            if not old or old["fields"] != fields:
                c.execute(
                    "INSERT INTO changes(owner,source,account,item,stamp,fields) VALUES(?,?,?,?,?,?)",
                    values,
                )
            c.execute("INSERT OR REPLACE INTO records VALUES(?,?,?,?,?,?)", values)
        c.execute(
            """DELETE FROM changes WHERE owner=? AND source=? AND account=? AND id NOT IN
                  (SELECT id FROM changes WHERE owner=? AND source=? AND account=? ORDER BY id DESC LIMIT 5000)""",
            (owner, source, account, owner, source, account),
        )


def records(owner, source, account=None, since=None):
    with session() as c:
        accounts = [
            r[0]
            for r in c.execute(
                "SELECT DISTINCT account FROM records WHERE owner=? AND source=?",
                (owner, source),
            )
        ]
        if not account and len(accounts) > 1:
            raise ValueError(
                "Уточни профиль по номеру, например «МУИВ профиль 42». Доступны "
                + ", ".join(sorted(accounts))
            )
        if not account and accounts:
            account = accounts[0]
        if since is None:
            rows = c.execute(
                "SELECT * FROM records WHERE owner=? AND source=? AND account=? ORDER BY item",
                (owner, source, account),
            )
        else:
            rows = c.execute(
                "SELECT * FROM changes WHERE owner=? AND source=? AND account=? AND stamp>=? ORDER BY id",
                (owner, source, account, since),
            )
        return [
            dict(json.loads(row["fields"]), stamp=row["stamp"], account=row["account"])
            for row in rows
        ]


def observe(owner, account, rows, stamp=None):
    update(
        owner,
        "muiv",
        account,
        ((r["quiz"], r) for r in rows),
        stamp,
        preserve=("agent_attempt", "agent_score", "agent_stamp"),
    )


def grades(owner, account=None, since=None):
    return records(owner, "muiv", account, since)
