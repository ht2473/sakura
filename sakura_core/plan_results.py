"""Receipts for the most recent multi-action request on each dialogue source.

No polling, callbacks that issue commands, raw tool results or argument storage.
"""
from __future__ import annotations

import re
import time
from dataclasses import dataclass, field

TTL = 300
_STATUS = re.compile(r"^(?:(?:какие|все ли) команды (?:выполнены|сработали|прошли|получились)|"
                     r"что (?:из команд|из этого) (?:выполнено|получилось|сработало)|"
                     r"статус (?:последних )?команд|как прошли команды|результат команд)[?!.… ]*$", re.I)
_LABELS = {
    "todo": "не запускала", "sent": "жду ответ", "unknown": "нет подтверждения",
    "confirm": "нужно подтверждение", "response": "получен ответ",
    "done": "выполнено", "failed": "ошибка", "noop": "без изменений",
    "unsupported": "не поддерживается",
}


@dataclass
class Receipt:
    label: str
    status: str = "todo"


@dataclass
class Run:
    steps: list[Receipt]
    until: float = field(default_factory=lambda: time.monotonic() + TTL)

    def summary(self):
        if time.monotonic() >= self.until:
            return "Срок хранения результатов истёк. Подтвердить выполнение не могу."
        if all(step.status == "done" for step in self.steps):
            return "Устройство подтвердило выполнение всех команд."
        return " ".join(f"{i}. {step.label} — {_LABELS[step.status]}."
                        for i, step in enumerate(self.steps, 1))

    def attach(self, step, command_id, device):
        from modules.state import _pending_commands
        step.status = "sent"
        entry = _pending_commands.get(command_id)
        if entry and entry.get("device") == device:
            entry["plan_step"] = step
            entry["plan_run"] = self
            # A very fast agent may reply before send() returns.
            step.status = entry.get("plan_outcome", "sent")


def outcome(data):
    """A positive response requires consistent evidence, including on legacy clients."""
    from modules import acks
    status = data.get("status")
    ok = data.get("ok")
    if status is None and type(ok) is bool:
        status = "done" if ok else "failed"
    if not isinstance(status, str) or status not in acks.RESULT_STATUSES:
        return "unknown"
    if status == "done":
        if ok is False or acks.detail_is_error(str(data.get("detail") or "")):
            return "failed"
        if "ok" in data and ok is not True:
            return "unknown"
    return status


def check_result(entry, data):
    """Use only the registered ID's own device and explicit protocol evidence."""
    if not entry or not entry.get("device") or entry["device"] != data.get("device_id"):
        return
    status = outcome(data)
    old = entry.get("plan_outcome")
    if old and old != status:
        # Conflicting receipts must not silently overwrite an earlier failure.
        status = "unknown"
    entry["plan_outcome"] = status
    if step := entry.get("plan_step"):
        step.status = status


def asked(text):
    return bool(_STATUS.fullmatch(text))
