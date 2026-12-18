"""Google API budget in micro-USD per UTC month. Reserve before dispatch.
On interruption retain the estimate. Never store messages, keys or media.
"""
from __future__ import annotations

import asyncio
import logging
import os
import sqlite3
import threading
from contextlib import asynccontextmanager
from datetime import datetime, timezone
from decimal import Decimal
from pathlib import Path

log = logging.getLogger(__name__)
# Cents per million tokens. https://aistudio.google.com/docs/pricing
RATES = {
    "gemini-3.5-flash-lite": (30, 250),
    "gemini-3.1-flash-lite": (25, 150),
    "gemini-embedding-2": (20, 0),
    "gemini-4-live": (75, 1200),
    "gemini-3.8-live": (75, 1200),
    "gemini-2.5-flash-native-audio-latest": (50, 1200),
}
FREE = {"gemma-4-26b-a4b-it", "gemma-4-31b-it"}
ledger = None  # initialized at service startup


def month():
    return datetime.now(timezone.utc).strftime("%Y-%m")


def _size(x):
    """Estimate input locally without encoding large media into strings."""
    if x is None:
        return 0
    if isinstance(x, str):
        return len(x.encode())
    if isinstance(x, bytes):
        return max(4096, len(x) // 32)
    if isinstance(x, (list, tuple)):
        return sum(_size(part) + 8 for part in x)
    if isinstance(x, dict):
        return sum(_size(k) + _size(v) for k, v in x.items())
    if getattr(x, "parts", None):
        return _size(x.parts)
    if getattr(x, "inline_data", None):
        return _size(x.inline_data.data)
    if getattr(x, "text", None):
        return _size(x.text)
    return len(str(x).encode())


class Ticket:
    def __init__(self, owner=None, key=None, rates=None, inputs=0, reserved=0):
        self.owner, self.key, self.rates = owner, key, rates
        self.inputs, self.reserved = inputs, reserved
        self.usage = None
        self.pcm = 0
        self.turn_complete = False
        self.embedding_tokens = 0
        self._settle_lock = threading.Lock()
        self._settled = False

    def observe(self, response):
        if not self.owner:
            return
        # Streaming snapshots are cumulative.
        self.usage = getattr(response, "usage_metadata", None) or self.usage
        if self.key[1] == "embedding":
            vectors = getattr(response, "embeddings", None) or ()
            self.embedding_tokens = sum(int(getattr(getattr(v, "statistics", None),
                                                      "token_count", 0) or 0) for v in vectors)
        if self.key[1].endswith("tts"):
            self.pcm += len(getattr(response, "data", None) or b"")
            self.turn_complete |= bool(getattr(getattr(response, "server_content", None), "turn_complete", False))

    def settle(self):
        if not self.owner:
            return
        u = self.usage
        inputs = getattr(u, "prompt_token_count", 0) or self.embedding_tokens
        candidates = getattr(u, "candidates_token_count", 0) or 0
        thoughts = getattr(u, "thoughts_token_count", 0) or 0
        total = getattr(u, "total_token_count", 0) or 0
        if any(isinstance(n, bool) or not isinstance(n, int) or n < 0
               for n in (inputs, candidates, thoughts, total)):
            return  # malformed usage must never refund a reservation
        outputs = max(candidates + thoughts, total - inputs)
        if self.key[1].endswith("tts") and not self.turn_complete:
            return  # consumer closed before the end of the audio turn
        if self.key[1].endswith("tts") and self.pcm:
            # PCM16 mono 24 kHz, 25 audio tokens/s.
            outputs = max(outputs, (self.pcm + 1919) // 1920)
        if not outputs and (not inputs or self.rates[1]):
            return
        amount = ((inputs or self.inputs) * self.rates[0] + outputs * self.rates[1] + 99) // 100
        # A retry of the same completion must not release another concurrent
        # request's reserve. Failed database writes may safely be retried.
        with self._settle_lock:
            if self._settled:
                return
            try:
                self.owner.adjust(self.key, amount - self.reserved)
            except sqlite3.Error:
                log.exception("API reconciliation failed, retaining reservation")
            else:
                self._settled = True


class Ledger:
    def __init__(self, path, limit=10_000_000, opening_month="", opening=0):
        self.limit, self.opening_month, self.opening = limit, opening_month, opening
        self.lock = threading.Lock()
        self.db = sqlite3.connect(path, timeout=0.05, check_same_thread=False)
        self.db.execute("PRAGMA journal_mode=WAL")
        self.db.execute("PRAGMA synchronous=NORMAL")
        self.db.execute("""CREATE TABLE IF NOT EXISTS charges(
            month TEXT, route TEXT, model TEXT, amount INTEGER, calls INTEGER, pending INTEGER,
            PRIMARY KEY(month, route, model))""")

    def initial(self, period):
        return self.opening if self.opening_month == period else 0

    def used(self, period):
        used, = self.db.execute("SELECT COALESCE(SUM(amount),0) FROM charges WHERE month=?", (period,)).fetchone()
        return self.initial(period) + used

    def cap(self, route):
        return self.limit * (80 if route in {"background", "background_tts"} else 95) // 100

    def room(self, route, minimum):
        # Advisory only. A dispatch still needs an atomic reservation.
        try:
            with self.lock:
                return self.used(month()) + minimum <= self.cap(route)
        except sqlite3.Error:
            return False

    def reserve(self, model, route, contents, max_tokens):
        model = model.removeprefix("models/")
        if model in FREE:
            return Ticket()
        if model not in RATES:
            log.warning("No API price for model %s, skipping", model)
            return None
        rates = RATES[model]
        if model == "gemini-3.1-flash-lite" and route == "audio":
            rates = (50, 150)
        inputs = _size(contents) + 128
        if rates[1] and (not max_tokens or max_tokens < 0):
            return None
        estimated = (inputs * rates[0] + max_tokens * rates[1] + 99) // 100
        period = month()
        key = (period, route, model)
        try:
            with self.lock, self.db:
                self.db.execute("BEGIN IMMEDIATE")
                if self.used(period) + estimated > self.cap(route):
                    log.info("API budget hold: %s %s", route, model)
                    return None
                self.db.execute("""INSERT INTO charges VALUES(?,?,?,?,1,1)
                    ON CONFLICT(month,route,model) DO UPDATE SET
                    amount=amount+excluded.amount,calls=calls+1,pending=pending+1""", (*key, estimated))
        except sqlite3.Error:
            log.exception("API ledger unavailable, skipping paid request")
            return None
        return Ticket(self, key, rates, inputs, estimated)

    def adjust(self, key, delta):
        with self.lock, self.db:
            self.db.execute("""UPDATE charges SET amount=amount+?,pending=pending-1
                WHERE month=? AND route=? AND model=?""", (delta, *key))

    def totals(self):
        """Only numeric aggregates, including reservations, for diagnostics."""
        period = month()
        with self.lock:
            amount, calls, pending = self.db.execute(
                "SELECT SUM(amount), SUM(calls), SUM(pending) FROM charges WHERE month=?",
                (period,)).fetchone()
        return self.initial(period) + (amount or 0), self.limit, calls or 0, pending or 0

    def report(self):
        period = month()
        with self.lock:
            rows = self.db.execute("""SELECT route,model,amount,calls,pending FROM charges
                WHERE month=? ORDER BY amount DESC""", (period,)).fetchall()
        total = self.initial(period) + sum(r[2] for r in rows)
        lines = [f"Оценка за {period} UTC  {total/1e6:.6f} / {self.limit/1e6:.2f} USD (с резервами)",
                 f"Фон до {self.limit*0.8/1e6:.2f} USD, диалог до {self.limit*0.95/1e6:.2f} USD",
                 f"До запуска учтено {self.initial(period)/1e6:.6f} USD"]
        lines.extend(f"{route} {model}  {cost/1e6:.6f} USD  вызовов {count}, без сверки {pending}"
                     for route, model, cost, count, pending in rows)
        return "\n".join(lines)


def configure():
    global ledger
    path = Path(os.getenv("SAKURA_API_DB", "data/api_spending.db"))
    path.parent.mkdir(parents=True, exist_ok=True)
    limit = int(Decimal(os.getenv("SAKURA_API_MONTHLY_USD", "10")) * 1_000_000)
    initial = int(Decimal(os.getenv("SAKURA_API_OPENING_USD", "0")) * 1_000_000)
    period = os.getenv("SAKURA_API_OPENING_MONTH", "")
    if min(initial, limit) < 0 or (initial and datetime.strptime(period, "%Y-%m").strftime("%Y-%m") != period):
        raise ValueError("Check API budget and opening month (YYYY-MM)")
    ledger = Ledger(path, limit, period, initial)
    return ledger


async def room(route, minimum=1):
    return ledger is None or await asyncio.to_thread(ledger.room, route, minimum)


def reserve(model, route, contents, max_tokens=0):
    if ledger is None:
        return Ticket()
    return ledger.reserve(model, route, contents, max_tokens)


@asynccontextmanager
async def meter(model, route, contents, max_tokens=0):
    if ledger is None or model in FREE:
        yield Ticket()
        return
    ticket = await asyncio.to_thread(reserve, model, route, contents, max_tokens)
    yield ticket
    if ticket:
        await asyncio.to_thread(ticket.settle)


if __name__ == "__main__":
    from dotenv import load_dotenv
    load_dotenv()
    print(configure().report())
