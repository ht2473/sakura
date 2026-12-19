"""Лёгкий HTTP-сервер выдачи артефактов по одноразовым токенам (aiohttp за Caddy).

GET /artifacts/download/{token}
- Токен атомарно погашается в ArtifactStore (TTL + одноразовость).
- Файл отдаётся стримингом чанками по 64 КиБ с проверкой containment внутри ARTIFACTS_DIR.
"""

from __future__ import annotations

import asyncio
import logging
from urllib.parse import quote

from aiohttp import web

import config
from sakura_core.artifact_store import ArtifactStore, get_store

log = logging.getLogger("sakura.artifacts_http")

CHUNK_SIZE = 64 * 1024


def make_app(*, store: ArtifactStore | None = None) -> web.Application:
    def _store() -> ArtifactStore:
        return store if store is not None else get_store()

    async def download(request: web.Request) -> web.StreamResponse:
        token = (request.match_info.get("token") or "").strip()
        if not token or len(token) > 256:
            return web.json_response({"error": "invalid_token"}, status=400)
        st = _store()
        artifact = await asyncio.to_thread(st.consume_download_token, token)
        if artifact is None:
            return web.json_response({"error": "not_found_or_expired"}, status=404)
        try:
            path = st.resolve_safe_path(artifact.storage_path)
        except ValueError:
            return web.json_response({"error": "forbidden"}, status=403)
        if not path.is_file():
            return web.json_response({"error": "missing_file"}, status=404)

        resp = web.StreamResponse(status=200)
        resp.content_type = artifact.mime_type.split(";", 1)[0].strip() or "application/octet-stream"
        resp.content_length = artifact.size_bytes
        encoded_name = quote(artifact.filename, safe="")
        resp.headers["Content-Disposition"] = f"attachment; filename*=UTF-8''{encoded_name}"
        resp.headers["X-Content-Type-Options"] = "nosniff"
        resp.headers["X-Sakura-SHA256"] = artifact.sha256
        await resp.prepare(request)

        with open(path, "rb") as fh:
            while True:
                chunk = await asyncio.to_thread(fh.read, CHUNK_SIZE)
                if not chunk:
                    break
                await resp.write(chunk)
        await resp.write_eof()
        return resp

    app = web.Application()
    app.router.add_get("/artifacts/download/{token}", download)
    return app


async def serve() -> None:
    """Фоновая задача main.py: слушает ARTIFACTS_HTTP_HOST:ARTIFACTS_HTTP_PORT и чистит TTL."""
    runner = web.AppRunner(make_app(), access_log=None)
    await runner.setup()
    site = web.TCPSite(runner, config.ARTIFACTS_HTTP_HOST, config.ARTIFACTS_HTTP_PORT)
    await site.start()
    log.info(
        "[artifacts_http] запущен на http://%s:%d",
        config.ARTIFACTS_HTTP_HOST, config.ARTIFACTS_HTTP_PORT,
    )

    async def _ttl_loop() -> None:
        while True:
            try:
                await asyncio.to_thread(get_store().cleanup_expired)
            except Exception as exc:
                log.debug("[artifacts_http] TTL cleanup: %s", exc)
            await asyncio.sleep(6 * 3600)

    cleanup_task = asyncio.create_task(_ttl_loop(), name="artifacts-ttl-cleanup")
    try:
        await asyncio.Event().wait()
    finally:
        cleanup_task.cancel()
        await asyncio.gather(cleanup_task, return_exceptions=True)
        await runner.cleanup()
