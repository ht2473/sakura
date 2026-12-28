"""Поручение связано с текущим защищённым подключением владельца до отправки ответа."""
from __future__ import annotations

import asyncio
import re

from desktop.core import results as R
from desktop.core.control import documents, health, safety
from desktop.core.platform.window_pair import Pair

_JOB = re.compile(r"job_(?:[a-f0-9]{32}|[a-f0-9]{8}(?:-[a-f0-9]{4}){3}-[a-f0-9]{12})")
_EXECUTABLE = re.compile(r"[a-z0-9][a-z0-9._-]{0,80}\.exe", re.ASCII | re.IGNORECASE)


class Session:
    def __init__(self, peer):
        self.peer = peer
        self.documents = documents.Offers()
        self.windows = Pair()
        self.busy = set()
        self.limiter = safety.RateLimiter()
        self.parts = safety.RateLimiter(limit=40)


def process_check(arg):
    import psutil

    if not _EXECUTABLE.fullmatch(arg):
        return R.failed("нужно имя процесса с расширением .exe")
    seen = incomplete = False
    try:
        for process in psutil.process_iter():
            seen = True
            try:
                name = process.name()
            except psutil.NoSuchProcess:
                continue
            except psutil.AccessDenied:
                incomplete = True
                continue
            # У системных процессов Windows встречается пустое имя, к .exe оно
            # не относится. Недоступные записи исключают уверенный ответ.
            if name is None:
                incomplete = True
            elif name.casefold() == arg.casefold():
                return R.done("процесс запущен", running=True)
    except (psutil.Error, OSError):
        incomplete = True
    if incomplete or not seen:
        return R.failed("не удалось проверить все процессы")
    return R.done("процесс не запущен", running=False)


async def run(agent, peer, action, cmd_id, arg, confirmed):
    def authorized():
        state = getattr(getattr(agent, "transport", None), "state", {})
        link = getattr(agent, "server_link", None)
        return (peer is not None and peer is agent._ws and link and link.online and link.master is True
                and state.get("secure") is True and state.get("transport") == "noise" and not safety.PAUSED["on"])

    if not authorized() or not isinstance(cmd_id, str) or not _JOB.fullmatch(cmd_id):
        return R.unsupported("нужно защищённое поручение владельца")
    if action in ("documents.fetch", "documents.fetch_part") and confirmed is not True:
        return R.unsupported("нужно подтверждение выбранного документа")
    session = getattr(agent, "_job_session", None)
    if not session or session.peer is not peer:
        session = agent._job_session = Session(peer)
    group = action.split(".", 1)[0]
    limiter = session.parts if action == "documents.fetch_part" else session.limiter
    if group in session.busy or not limiter.allow():
        return R.failed("подожди завершения предыдущего запроса")

    def active():
        return agent._job_session is session and authorized()

    def perform():
        if action == "pc.check":
            if arg or confirmed:
                return R.failed("для проверки настроек не нужны аргументы или подтверждение")
            settings = getattr(getattr(agent, "vision", None), "settings", {})
            text, visual = documents.semantic_search.configured_models()
            roots = documents.allowed_roots()
            return R.done("проверила настройки ПК", diagnostics={
                "folder": bool(roots), "text": text, "visual": visual,
                "windows": settings.get("computer_control_allowed") is True,
                **documents.document_sources.diagnostics(roots),
            })
        if action == "pc.pair":
            return session.windows.run(arg, active)
        if action == "pc.health":
            return health.diagnose() if not arg else R.failed("для диагностики не нужны аргументы")
        if action == "process.check":
            return process_check(arg)
        roots = documents.allowed_roots()
        if not roots:
            return R.unsupported("на ПК не выбраны папки для поиска документов")
        if action == "documents.search":
            return session.documents.search(arg, roots, active)
        if action == "documents.source":
            return session.documents.source(arg, roots, active)
        if action == "documents.recent":
            parts = re.fullmatch(r"([0-9]{1,12}) (.{1,180})", arg)
            if not parts or not parts[2].isprintable() or not parts[2].strip():
                return R.failed("нужны время начала плана и описание файла")
            return session.documents.search(parts[2], roots, active, after=int(parts[1]))
        if action == "documents.semantic":
            return session.documents.semantic(arg, roots, active)
        if action == "documents.fetch":
            return session.documents.fetch(arg, roots)
        if action == "documents.fetch_part":
            return session.documents.fetch_part(arg, roots)
        return R.unsupported("неизвестное действие")

    session.busy.add(group)
    try:
        result = await asyncio.to_thread(perform)
        if not active():
            return R.failed("выполнение поручения остановлено")
        safety.journal(action, result["status"])
        return result
    except Exception:
        # Сохранить action и не отправлять пути из исключений в сообщении об ошибке.
        return R.failed("не удалось выполнить поручение на ПК")
    finally:
        session.busy.discard(group)
