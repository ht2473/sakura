"""Квоты Gemma для browser agent (S2/S3): RPM, RPD и блокировки после 429.

На каждую модель — свой token bucket (ёмкость GEMMA_RPM, пополнение
GEMMA_RPM/60 в секунду), бакет токенов в минуту (GEMMA_TPM: перед вызовом
резервируется оценка — медиана последних фактических расходов модели, после
ответа резерв правится по usage) и суточный счётчик GEMMA_RPD. Сутки квоты Gemini API
считаются по тихоокеанскому времени: счётчик сбрасывается в полночь
America/Los_Angeles и хранится в data/gemma_quota.json (переживает рестарт).

После 429 модель блокируется на retry delay из ответа, иначе 4→8→16→32 с;
пятый 429 подряд (или RPD) — модель «исчерпана» до сброса суток (квота на
сутки) или минимум на минуту (квота на минуту). 500/503 — так же, но
5→10→20 с и потом модель выведена на SERVER_BLOCK_S (причина unavailable). Решение о переходе по
цепочке — у вызывающего (sakura_core/llm.generate_agent).

Лимитер ничего не ждёт сам: wait(model) говорит, сколько секунд до
возможности вызова (0 — можно сейчас), take(model) забирает токен.
"""

from __future__ import annotations

import asyncio
import datetime as dt
import json
import logging
import os
import threading
import time
from pathlib import Path
from zoneinfo import ZoneInfo

import config

log = logging.getLogger("sakura.rate_limiter")


class _PacificFallback(dt.tzinfo):
    """Тихоокеанское время США без базы tzdata: PST (UTC−8) зимой, PDT
    (UTC−7) со второго воскресенья марта по первое воскресенье ноября.
    Нужен только если в системе нет зон (Windows без пакета tzdata)."""

    _STD = dt.timedelta(hours=-8)
    _HOUR = dt.timedelta(hours=1)

    @staticmethod
    def _nth_sunday(year: int, month: int, n: int) -> dt.datetime:
        first = dt.datetime(year, month, 1)
        return first + dt.timedelta(days=(6 - first.weekday()) % 7 + 7 * (n - 1))

    def _is_dst_utc(self, utc: dt.datetime) -> bool:
        # Переходы — в 2:00 местного: 10:00 UTC весной (из PST), 9:00 UTC осенью (из PDT).
        start = self._nth_sunday(utc.year, 3, 2) + dt.timedelta(hours=10)
        end = self._nth_sunday(utc.year, 11, 1) + dt.timedelta(hours=9)
        return start <= utc < end

    def fromutc(self, when: dt.datetime) -> dt.datetime:
        naive = when.replace(tzinfo=None)
        offset = self._STD + (self._HOUR if self._is_dst_utc(naive) else dt.timedelta(0))
        return (naive + offset).replace(tzinfo=self)

    def dst(self, when):
        if when is None:
            return dt.timedelta(0)
        naive = when.replace(tzinfo=None)
        # Местное время → UTC по стандартному смещению (погрешность — час у перехода).
        return self._HOUR if self._is_dst_utc(naive - self._STD) else dt.timedelta(0)

    def utcoffset(self, when):
        return self._STD + self.dst(when)

    def tzname(self, when):
        return "PDT" if self.dst(when) else "PST"


try:
    PT = ZoneInfo("America/Los_Angeles")
except Exception:
    log.warning("[rate_limiter] нет базы часовых поясов (pip install tzdata) — "
                "тихоокеанское время считаю по встроенным правилам")
    PT = _PacificFallback()
BACKOFF_S = (4.0, 8.0, 16.0, 32.0, 32.0)    # повторы 1…5; дальше — следующая модель
MAX_429 = len(BACKOFF_S)
MINUTE_BLOCK_S = 60.0
TPM_DEFAULT_COST = 3000          # оценка цены вызова, пока нет фактических данных
TPM_HISTORY = 8                  # по скольким последним вызовам оценивать цену
SERVER_BACKOFF_S = (5.0, 10.0, 20.0)        # 500/503: повторы 1…3; дальше — следующая модель
MAX_5XX = len(SERVER_BACKOFF_S)
SERVER_BLOCK_S = 60.0                        # сколько модель выведена после 3 повторов 500
QUOTA_FILE = Path("data") / "gemma_quota.json"


def pt_day(now: float) -> str:
    return dt.datetime.fromtimestamp(now, PT).date().isoformat()


def next_reset(now: float) -> float:
    """Ближайшая полночь по тихоокеанскому времени (unix-время)."""
    local = dt.datetime.fromtimestamp(now, PT)
    midnight = dt.datetime.combine(local.date() + dt.timedelta(days=1), dt.time(0), PT)
    return midnight.timestamp()


class RateLimiter:
    _SAVE_DEBOUNCE_S = 0.5

    def __init__(self, rpm: int | None = None, rpd: int | None = None,
                 path: Path | None = QUOTA_FILE, clock=None, tpm: int | None = None,
                 mono_clock=None):
        self.rpm = max(1, int(rpm if rpm is not None else config.GEMMA_RPM))
        self.rpd = max(1, int(rpd if rpd is not None else config.GEMMA_RPD))
        # 0 — без лимита токенов; по умолчанию — config.GEMMA_TPM
        self.tpm = max(0, int(tpm if tpm is not None else getattr(config, "GEMMA_TPM", 0)))
        self._tpm_level: dict[str, float] = {}
        self._tpm_refilled: dict[str, float] = {}
        self._costs: dict[str, list] = {}
        self.path = path
        if clock is None:
            self.clock = time.time
            self.mono_clock = mono_clock or time.monotonic
        else:
            self.clock = clock
            self.mono_clock = mono_clock or clock
        self._tokens: dict[str, float] = {}
        self._refilled: dict[str, float] = {}
        self._day = pt_day(self.clock())
        self._used: dict[str, int] = {}
        self._blocked: dict[str, float] = {}        # model → monotonic ts до которого нельзя
        self._exhausted: dict[str, float] = {}      # model → wall ts до которого исчерпана
        self._strikes: dict[str, int] = {}          # 429 подряд
        self._strikes_5xx: dict[str, int] = {}      # 500/503 подряд
        self._why: dict[str, str] = {}              # причина вывода: quota | unavailable
        self._save_lock = threading.Lock()
        self._save_task: asyncio.Task | None = None
        self._dirty = False
        self._load()

    # ── RPD: персистентность ──────────────────────────────────────

    def _load(self) -> None:
        if self.path is None:
            return
        try:
            raw = json.loads(self.path.read_text(encoding="utf-8"))
        except FileNotFoundError:
            return
        except (OSError, ValueError) as e:
            log.warning(f"[quota] {self.path}: не прочитан ({type(e).__name__})")
            return
        if raw.get("day") == self._day:
            self._used = {str(k): int(v) for k, v in (raw.get("used") or {}).items()}

    def _save_sync(self, payload: dict | None = None) -> None:
        if self.path is None:
            return
        data = payload if payload is not None else {"day": self._day, "used": dict(self._used)}
        with self._save_lock:
            try:
                self.path.parent.mkdir(parents=True, exist_ok=True)
                tmp = self.path.with_suffix(".tmp")
                tmp.write_text(json.dumps(data), encoding="utf-8")
                os.replace(tmp, self.path)
            except OSError as e:
                log.warning(f"[quota] {self.path}: не сохранён ({type(e).__name__})")

    def flush_sync(self) -> None:
        """Принудительно сбрасывает несохранённое состояние квот на диск."""
        if self._dirty:
            self._dirty = False
            self._save_sync()

    def _save(self) -> None:
        if self.path is None:
            return
        try:
            loop = asyncio.get_running_loop()
        except RuntimeError:
            # Нет активного event loop (синхронные тесты / CLI) — сохраняем сразу.
            self._save_sync()
            return
        self._dirty = True
        if self._save_task is not None and not self._save_task.done():
            return

        async def _debounced_flush():
            try:
                while self._dirty:
                    self._dirty = False
                    snap = {"day": self._day, "used": dict(self._used)}
                    await asyncio.to_thread(self._save_sync, snap)
            except asyncio.CancelledError:
                if self._dirty:
                    self._dirty = False
                    self._save_sync()
            except Exception as e:
                log.debug(f"[quota] async flush: {type(e).__name__}: {e}")

        self._save_task = loop.create_task(_debounced_flush(), name="rate-limiter-save")

    def _roll_day(self, now: float) -> None:
        day = pt_day(now)
        if day != self._day:
            self._day = day
            self._used = {}
            self._exhausted = {m: t for m, t in self._exhausted.items() if t > now}
            self._save()

    # ── RPM: token bucket (monotonic) ─────────────────────────────

    def _refill(self, model: str, mono_now: float) -> float:
        rate = self.rpm / 60.0
        tokens = self._tokens.get(model, float(self.rpm))
        last = self._refilled.get(model, mono_now)
        elapsed = max(0.0, mono_now - last)
        tokens = min(float(self.rpm), tokens + elapsed * rate)
        self._tokens[model] = tokens
        self._refilled[model] = mono_now
        return tokens

    # ── TPM: бакет токенов (monotonic) ────────────────────────────

    def _tpm_refill(self, model: str, mono_now: float) -> float:
        level = self._tpm_level.get(model, float(self.tpm))
        last = self._tpm_refilled.get(model, mono_now)
        elapsed = max(0.0, mono_now - last)
        level = min(float(self.tpm), level + elapsed * self.tpm / 60.0)
        self._tpm_level[model] = level
        self._tpm_refilled[model] = mono_now
        return level

    def estimate(self, model: str) -> float:
        """Оценка цены следующего вызова модели в токенах."""
        costs = sorted(self._costs.get(model) or [])
        cost = costs[len(costs) // 2] if costs else TPM_DEFAULT_COST
        return float(min(cost, self.tpm)) if self.tpm else float(cost)

    def on_tokens(self, model: str, actual: int, reserved: float) -> None:
        """Поправить резерв по факту (0 — вызов не дошёл: резерв вернуть)."""
        if not self.tpm:
            return
        mono_now = self.mono_clock()
        self._tpm_level[model] = min(float(self.tpm),
                                     self._tpm_refill(model, mono_now) + reserved - max(0, actual))
        if actual > 0:
            hist = self._costs.setdefault(model, [])
            hist.append(int(actual))
            del hist[:-TPM_HISTORY]

    # ── API ───────────────────────────────────────────────────────

    def used(self, model: str) -> int:
        self._roll_day(self.clock())
        return self._used.get(model, 0)

    def exhausted_until(self, model: str) -> float | None:
        """До какого времени модель исчерпана (RPD или исчерпаны повторы 429/5xx), иначе None."""
        now = self.clock()
        self._roll_day(now)
        if self._used.get(model, 0) >= self.rpd:
            return next_reset(now)
        until = self._exhausted.get(model)
        return until if until and until > now else None

    def exhausted_reason(self, model: str) -> str:
        """quota (429/RPD) или unavailable (500/503)."""
        if self._used.get(model, 0) >= self.rpd:
            return "quota"
        return self._why.get(model, "quota")

    def wait(self, model: str) -> float:
        """Секунд до возможности вызова; 0 — можно сейчас. Исчерпанная модель —
        время до её восстановления."""
        now = self.clock()
        until = self.exhausted_until(model)
        if until is not None:
            return max(0.0, until - now)
        mono_now = self.mono_clock()
        wait = max(0.0, self._blocked.get(model, 0.0) - mono_now)
        tokens = self._refill(model, mono_now)
        if tokens < 1.0:
            wait = max(wait, (1.0 - tokens) * 60.0 / self.rpm)
        if self.tpm:
            need = self.estimate(model) - self._tpm_refill(model, mono_now)
            if need > 0:
                wait = max(wait, need * 60.0 / self.tpm)
        return wait

    def take(self, model: str) -> float:
        """Забрать токен RPM, единицу RPD и резерв TPM (вызов уходит в API).
        Возвращает резерв токенов — его поправит on_tokens."""
        now = self.clock()
        mono_now = self.mono_clock()
        self._roll_day(now)
        self._tokens[model] = self._refill(model, mono_now) - 1.0
        self._used[model] = self._used.get(model, 0) + 1
        self._save()
        if not self.tpm:
            return 0.0
        reserved = self.estimate(model)
        self._tpm_level[model] = self._tpm_refill(model, mono_now) - reserved
        return reserved

    def on_success(self, model: str) -> None:
        self._strikes.pop(model, None)
        self._strikes_5xx.pop(model, None)
        self._blocked.pop(model, None)

    def on_server_error(self, model: str) -> bool:
        """Учесть 500/503. True — повторить после wait(), False — модель
        выведена на SERVER_BLOCK_S (причина unavailable)."""
        now = self.clock()
        mono_now = self.mono_clock()
        strikes = self._strikes_5xx.get(model, 0) + 1
        self._strikes_5xx[model] = strikes
        if strikes > MAX_5XX:
            self._exhausted[model] = max(self._exhausted.get(model, 0.0), now + SERVER_BLOCK_S)
            self._why[model] = "unavailable"
            self._strikes_5xx.pop(model, None)
            return False
        delay = SERVER_BACKOFF_S[min(strikes - 1, MAX_5XX - 1)]
        # Не позволяем короткому 5xx-бэкофу затереть более длинный retry_delay от 429
        self._blocked[model] = max(self._blocked.get(model, 0.0), mono_now + delay)
        return True

    def on_429(self, model: str, retry_delay: float | None = None,
               per_day: bool = False) -> bool:
        """Учесть 429. True — модель можно повторить (после wait()),
        False — повторы исчерпаны, модель выведена до восстановления."""
        now = self.clock()
        mono_now = self.mono_clock()
        strikes = self._strikes.get(model, 0) + 1
        self._strikes[model] = strikes
        if per_day:
            self._exhausted[model] = max(self._exhausted.get(model, 0.0), next_reset(now))
            self._why[model] = "quota"
            self._strikes.pop(model, None)
            return False
        if strikes > MAX_429:
            self._exhausted[model] = max(
                self._exhausted.get(model, 0.0),
                now + max(retry_delay or 0.0, MINUTE_BLOCK_S),
            )
            self._why[model] = "quota"
            self._strikes.pop(model, None)
            return False
        delay = retry_delay if retry_delay and retry_delay > 0 else BACKOFF_S[min(strikes - 1, MAX_429 - 1)]
        self._blocked[model] = max(self._blocked.get(model, 0.0), mono_now + delay)
        return True


_limiter: RateLimiter | None = None


async def drain(timeout=1.0):
    """Wait for the existing writer only. Never race it with a second write."""
    task = _limiter._save_task if _limiter is not None else None
    if task and not task.done() and task.get_loop() is asyncio.get_running_loop():
        _, pending = await asyncio.wait({task}, timeout=timeout)
        if pending:
            log.warning("[quota] save still pending during shutdown")


def get() -> RateLimiter:
    global _limiter
    if _limiter is None:
        _limiter = RateLimiter()
    return _limiter
