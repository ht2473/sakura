"""
core/music.py — полная интеграция с Яндекс Музыкой + SMTC (агент).

Два источника данных:
  - SMTC (winsdk)       — что играет прямо сейчас, статус, прогресс, управление
  - yandex-music-api    — история, лайк/дизлайк, плейлисты, рекомендации, поиск

Команды (action в WS от VPS):
  music_info            — текущий трек (название, исполнитель, статус, прогресс)
  music_play_pause      — play/pause через SMTC
  music_next            — следующий трек через SMTC
  music_prev            — предыдущий трек через SMTC
  music_like            — лайк текущего трека через API
  music_dislike         — дизлайк текущего трека через API
  music_history         — последние 10 треков
  music_playlists       — список плейлистов
  music_liked_tracks    — любимые треки (топ-20)
  music_recommendations — рекомендации («моя волна»)
  music_search:<query>  — поиск треков

Зависимости (на агенте):
  pip install winsdk yandex-music
"""

import asyncio
import os
import logging
from typing import Optional

log = logging.getLogger("sakura.music")

YM_TOKEN = ""


def _ym_token() -> str:
    """Read the API token from agent config/environment, never from source."""
    import os
    try:
        from desktop.core.config import YANDEX_MUSIC_TOKEN
    except (ImportError, AttributeError):
        YANDEX_MUSIC_TOKEN = ""
    return (YANDEX_MUSIC_TOKEN or os.getenv("YANDEX_MUSIC_TOKEN", "") or YM_TOKEN).strip()

# ── SMTC — системный медиа-интерфейс Windows ─────────────────────────

def _pick_yamusic_session(sessions_mgr):
    """Сессия Яндекс Музыки из менеджера SMTC (или None).

    AUMID на машине Мастера — 'Яндекс Музыка.exe' кириллицей, поэтому
    get_current_session() может отдать сессию Opera (ютуб), если она
    была позже. Явно предпочитаем Яндекс Музыку (см. yamusic_app).
    """
    try:
        from desktop.core.yamusic_app import is_yandex_music_aumid
    except ImportError:
        return None
    try:
        for s in sessions_mgr.get_sessions():
            try:
                aumid = s.source_app_user_model_id or ""
            except Exception:
                continue
            if is_yandex_music_aumid(aumid):
                return s
    except Exception as e:
        log.debug(f"[music] yamusic session pick: {e}")
    return None


async def _smtc_get_info() -> Optional[dict]:
    """Возвращает текущий трек и статус через Windows SMTC."""
    try:
        from winsdk.windows.media.control import (
            GlobalSystemMediaTransportControlsSessionManager as MediaManager,
        )
        from winsdk.windows.media.control import (
            GlobalSystemMediaTransportControlsSessionPlaybackStatus as PlaybackStatus,
        )

        sessions = await asyncio.wait_for(MediaManager.request_async(), timeout=3.0)
        session = _pick_yamusic_session(sessions)
        if not session:
            session = sessions.get_current_session()
        if not session:
            return None

        props    = await asyncio.wait_for(
            session.try_get_media_properties_async(), timeout=3.0)
        timeline = session.get_timeline_properties()
        playback = session.get_playback_info()

        status_map = {
            PlaybackStatus.PLAYING:  "играет",
            PlaybackStatus.PAUSED:   "пауза",
            PlaybackStatus.STOPPED:  "остановлен",
            PlaybackStatus.CHANGING: "переключение",
            PlaybackStatus.CLOSED:   "закрыт",
        }
        status = status_map.get(playback.playback_status, "неизвестно")

        # Прогресс в секундах
        try:
            pos_s  = timeline.position.total_seconds()
            end_s  = timeline.end_time.total_seconds()
            pct    = int(pos_s / end_s * 100) if end_s > 0 else 0
            dur    = f"{int(end_s // 60)}:{int(end_s % 60):02d}"
            cur    = f"{int(pos_s // 60)}:{int(pos_s % 60):02d}"
        except Exception:
            pos_s = end_s = pct = 0
            dur = cur = "?:??"

        return {
            "title":    props.title or "",
            "artist":   props.artist or "",
            "album":    props.album_title or "",
            "status":   status,
            "position": cur,
            "duration": dur,
            "progress": pct,
            "position_s": float(pos_s),
            "duration_s": float(end_s),
            "playing": playback.playback_status == PlaybackStatus.PLAYING,
            "updated_age_s": _age_seconds(timeline),
        }
    except Exception as e:
        log.debug(f"[music] SMTC: {e}")
        return None


_track_cache: dict = {"ts": 0.0, "info": None}
_TRACK_TTL = 2.0  # сек: heartbeat дергает раз в 2с — SMTC не нужно чаще


def get_current_track(timeout: float = 2.5) -> dict:
    """Синхронная обёртка для получения текущего трека (из контекста агента).

    ВАЖНО: НЕ вызывать из loop-потока агента (heartbeat/_payload) — вызов
    блокирует вызывающий поток до timeout. Раньше здесь был
    run_coroutine_threadsafe(...).result(timeout) ИЗ работающего loop'а —
    взаимоблокировка: coroutine не мог выполниться, пока loop-поток спал
    в .result(). Heartbeat звал это каждые 2с → loop замерзал по секунде,
    очередь задач росла, и command_result для music:now_playing уходил
    на сервер с задержкой в десятки секунд («Яндекс Музыка не отвечает»).
    Теперь SMTC-вызов выполняется в выделенном smtc-worker-потоке
    (core.yamusic_app._run_smtc): main-loop работает, вызывающий поток
    (например, обработчик команды в to_thread) ждёт максимум timeout.
    Агент использует await _smtc_get_info() в heartbeat + кэш.
    """
    import time as _t
    now = _t.monotonic()
    cached = _track_cache["info"]
    if cached is not None and now - _track_cache["ts"] < _TRACK_TTL:
        return cached
    info: dict = {}
    try:
        from desktop.core.yamusic_app import _run_smtc
        info = _run_smtc(_smtc_get_info(), timeout=timeout) or {}
    except Exception as e:
        log.debug(f"[music] get_current_track: {type(e).__name__}: {e}")
        info = {}
    _track_cache["info"] = info
    _track_cache["ts"] = now
    return info


def _age_seconds(timeline) -> float | None:
    """Сколько секунд назад SMTC обновил позицию (для экстраполяции), None — неизвестно."""
    try:
        from datetime import datetime, timezone
        last = timeline.last_updated_time
        if last.tzinfo is None:
            last = last.replace(tzinfo=timezone.utc)
        return max(0.0, (datetime.now(timezone.utc) - last).total_seconds())
    except Exception:
        return None


def extrapolate_position(info: dict | None) -> float | None:
    """Текущая позиция: последняя из SMTC + время с её обновления, если играет."""
    if not info or "position_s" not in info:
        return None
    pos = float(info["position_s"])
    if info.get("playing") and info.get("updated_age_s") is not None:
        pos += float(info["updated_age_s"])
    dur = float(info.get("duration_s") or 0)
    return min(pos, dur) if dur > 0 else pos


async def smtc_position() -> float | None:
    return extrapolate_position(await _smtc_get_info())


async def _smtc_set_position(seconds: float) -> bool:
    """TryChangePlaybackPositionAsync (тики по 100 нс); False — приложение не поддерживает."""
    try:
        from winsdk.windows.media.control import (
            GlobalSystemMediaTransportControlsSessionManager as MediaManager,
        )
        sessions = await MediaManager.request_async()
        session = _pick_yamusic_session(sessions) or sessions.get_current_session()
        if not session:
            return False
        return bool(await session.try_change_playback_position_async(int(seconds * 10_000_000)))
    except Exception as e:
        log.debug(f"[music] SMTC position: {e}")
        return False


# ── Пульт приложения через SMTC: перемешивание, повтор, обложка ─────────────

REPEAT_MODES = ("none", "track", "list")  # MediaPlaybackAutoRepeatMode: 0, 1, 2


async def _session():
    from winsdk.windows.media.control import (
        GlobalSystemMediaTransportControlsSessionManager as MediaManager,
    )
    sessions = await asyncio.wait_for(MediaManager.request_async(), timeout=3.0)
    return _pick_yamusic_session(sessions) or sessions.get_current_session()


async def smtc_modes() -> dict:
    """{'shuffle': bool|None, 'repeat': 'none'|'track'|'list'|None} — None, если приложение не сообщает."""
    try:
        session = await _session()
        if not session:
            return {"shuffle": None, "repeat": None}
        pb = session.get_playback_info()
        shuffle = pb.is_shuffle_active
        mode = pb.auto_repeat_mode
        return {"shuffle": None if shuffle is None else bool(shuffle),
                "repeat": None if mode is None else REPEAT_MODES[int(mode)]}
    except Exception as e:
        log.debug(f"[music] SMTC modes: {e}")
        return {"shuffle": None, "repeat": None}


async def smtc_set_shuffle(on: bool) -> bool:
    try:
        session = await _session()
        # Яндекс.Музыка отвечает True, хотя is_shuffle_enabled=False и ничего не меняет (живая проверка
        # 15.10) — без поддержки не пробуем, иначе ложный успех; пульт перейдёт к кнопке окна.
        if not session or not session.get_playback_info().controls.is_shuffle_enabled:
            return False
        return bool(await session.try_change_shuffle_active_async(bool(on)))
    except Exception as e:
        log.debug(f"[music] SMTC shuffle: {e}")
        return False


async def smtc_set_repeat(mode: str) -> bool:
    try:
        from winsdk.windows.media import MediaPlaybackAutoRepeatMode
        session = await _session()
        value = MediaPlaybackAutoRepeatMode(REPEAT_MODES.index(mode))
        if not session or not session.get_playback_info().controls.is_repeat_enabled:
            return False  # см. smtc_set_shuffle: ложный True без поддержки
        return bool(await session.try_change_auto_repeat_mode_async(value))
    except Exception as e:
        log.debug(f"[music] SMTC repeat: {e}")
        return False


async def smtc_set_position(seconds: float) -> bool:
    return await _smtc_set_position(seconds)


_cover_cache: dict = {"key": None, "data": None}


async def smtc_cover() -> bytes | None:
    """Обложка текущего трека из SMTC (миниатюра приложения), с кэшем по треку."""
    try:
        from winsdk.windows.storage.streams import Buffer, DataReader, InputStreamOptions
        session = await _session()
        if not session:
            return None
        props = await asyncio.wait_for(session.try_get_media_properties_async(), timeout=3.0)
        key = (props.title, props.artist)
        if _cover_cache["key"] == key:
            return _cover_cache["data"]
        data = None
        if props.thumbnail:
            stream = await props.thumbnail.open_read_async()
            size = int(stream.size)
            if 0 < size <= 4 * 1024 * 1024:
                buf = Buffer(size)
                await stream.read_async(buf, size, InputStreamOptions.READ_AHEAD)
                reader = DataReader.from_buffer(buf)
                out = bytearray(buf.length)
                reader.read_bytes(out)
                data = bytes(out)
        _cover_cache.update(key=key, data=data)
        return data
    except Exception as e:
        log.debug(f"[music] SMTC cover: {e}")
        return None


async def smart_prev(get_position=None, press_prev=None, sleep=asyncio.sleep,
                     threshold_s: float | None = None, gap_ms: int | None = None) -> dict:
    """«Предыдущий трек» в приложении: одно нажатие «назад» при позиции ≤ PREV_RESTART_THRESHOLD_S,
    иначе два (первое приложение тратит на перемотку в начало); позиция неизвестна — два."""
    from desktop.core import config
    from desktop.core import results as R
    get_position = get_position or smtc_position
    press_prev = press_prev or (lambda: _smtc_control("prev"))
    threshold_s = config.PREV_RESTART_THRESHOLD_S if threshold_s is None else threshold_s
    gap_ms = config.PREV_DOUBLE_GAP_MS if gap_ms is None else gap_ms
    pos = await get_position()
    presses = 1 if pos is not None and pos <= threshold_s else 2
    for i in range(presses):
        if i:
            await sleep(gap_ms / 1000)
        if not await press_prev():
            return R.noop("Нет активного плеера") if i == 0 else R.done("предыдущий трек")
    return R.done("предыдущий трек", presses=presses)


async def restart_track(set_position=None, press_prev=None) -> dict:
    """«Трек сначала»: позиция 0 через SMTC; если приложение не умеет — ровно одно нажатие «назад»."""
    from desktop.core import results as R
    set_position = set_position or _smtc_set_position
    press_prev = press_prev or (lambda: _smtc_control("prev"))
    if await set_position(0):
        return R.done("трек сначала")
    if await press_prev():
        return R.done("трек сначала")
    return R.noop("Нет активного плеера")


async def _smtc_control(action: str) -> bool:
    """Управление воспроизведением через SMTC."""
    try:
        from winsdk.windows.media.control import (
            GlobalSystemMediaTransportControlsSessionManager as MediaManager,
        )
        sessions = await MediaManager.request_async()
        session = _pick_yamusic_session(sessions)
        if not session:
            session = sessions.get_current_session()
        if not session:
            return False

        if action == "play_pause":
            return bool(await session.try_toggle_play_pause_async())
        elif action == "next":
            return bool(await session.try_skip_next_async())
        elif action == "prev":
            return bool(await session.try_skip_previous_async())
        return False
    except Exception as e:
        log.debug(f"[music] SMTC control {action}: {e}")
        return False


# ── Яндекс Музыка API ─────────────────────────────────────────────────

_ym_client = None


def apply_ym_token(token: str) -> None:
    """Новый YANDEX_MUSIC_TOKEN из «Настроек → Секреты» — сразу в работу, без перезапуска.

    Обновляет config и окружение и сбрасывает закэшированный клиент API: следующий вызов
    создаст его с новым токеном. Значение токена не логируется.
    """
    global _ym_client
    token = (token or "").strip()
    try:
        from desktop.core import config
        config.YANDEX_MUSIC_TOKEN = token
    except Exception:  # noqa: BLE001
        pass
    os.environ["YANDEX_MUSIC_TOKEN"] = token
    _ym_client = None


def _get_ym_client():
    global _ym_client
    if _ym_client is None:
        token = _ym_token()
        if not token:
            raise RuntimeError("не задан YANDEX_MUSIC_TOKEN")
        from yandex_music import Client
        _ym_client = Client(token).init()
    return _ym_client


def _ym_like_current(title: str, artist: str) -> dict:
    """Лайкает трек по названию и исполнителю через прямой API-вызов."""
    try:
        client  = _get_ym_client()
        results = client.search(f"{artist} {title}", type_="track")
        if not results or not results.tracks or not results.tracks.results:
            return {"ok": False, "result": "Трек не найден в Яндекс Музыке"}
        track = results.tracks.results[0]
        uid   = client.me.account.uid
        if not client.users_likes_tracks_add(str(track.id), user_id=uid):
            return {"ok": False, "result": "Яндекс Музыка не приняла лайк"}
        artist_name = track.artists[0].name if track.artists else artist
        return {"ok": True, "result": f"Лайк: {artist_name} — {track.title}"}
    except (ImportError, ModuleNotFoundError, RuntimeError) as e:
        log.error(f"[music] like: {e}")
        return {"ok": False, "result": f"API Яндекс Музыки недоступен: {e}"}
    except Exception as e:
        log.error(f"[music] like: {e}")
        return {"ok": False, "result": str(e)}


def _ym_dislike_current(title: str, artist: str) -> dict:
    """Дизлайкает трек через прямой API-вызов."""
    try:
        client  = _get_ym_client()
        results = client.search(f"{artist} {title}", type_="track")
        if not results or not results.tracks or not results.tracks.results:
            return {"ok": False, "result": "Трек не найден"}
        track = results.tracks.results[0]
        uid   = client.me.account.uid
        if not client.users_dislikes_tracks_add(str(track.id), user_id=uid):
            return {"ok": False, "result": "Яндекс Музыка не приняла дизлайк"}
        artist_name = track.artists[0].name if track.artists else artist
        return {"ok": True, "result": f"Дизлайк: {artist_name} — {track.title}"}
    except (ImportError, ModuleNotFoundError, RuntimeError) as e:
        log.error(f"[music] dislike: {e}")
        return {"ok": False, "result": f"API Яндекс Музыки недоступен: {e}"}
    except Exception as e:
        log.error(f"[music] dislike: {e}")
        return {"ok": False, "result": str(e)}



def like_current() -> str:
    """Synchronous API-only entry point for legacy agent commands."""
    info = get_current_track()
    if not info or not info.get("title"):
        return "Неизвестно что играет"
    return _ym_like_current(info["title"], info.get("artist", "")).get("result", "")


def dislike_current() -> str:
    """Synchronous API-only entry point for legacy agent commands."""
    info = get_current_track()
    if not info or not info.get("title"):
        return "Неизвестно что играет"
    return _ym_dislike_current(info["title"], info.get("artist", "")).get("result", "")


def _ym_history() -> dict:
    """История прослушивания — последние лайкнутые треки по timestamp."""
    try:
        client = _get_ym_client()
        liked  = client.users_likes_tracks()
        recent = sorted(
            liked.tracks or [],
            key=lambda t: getattr(t, "timestamp", ""),
            reverse=True
        )[:10]
        tracks = []
        for lt in recent:
            try:
                ft     = lt.fetch_track()
                artist = ft.artists[0].name if ft.artists else "?"
                ts     = getattr(lt, "timestamp", "")[:10]  # только дата
                tracks.append(f"{artist} — {ft.title} ({ts})")
            except Exception:
                pass
        return {"ok": True, "tracks": tracks}
    except Exception as e:
        log.error(f"[music] history: {e}")
        return {"ok": False, "tracks": [], "result": str(e)}


def _ym_playlists() -> dict:
    """Список плейлистов пользователя."""
    try:
        client    = _get_ym_client()
        playlists = client.users_playlists_list()
        result    = []
        for p in (playlists or [])[:15]:
            result.append({
                "title":    p.title or "Без названия",
                "kind":     p.kind,
                "count":    p.track_count or 0,
            })
        return {"ok": True, "playlists": result}
    except Exception as e:
        log.error(f"[music] playlists: {e}")
        return {"ok": False, "playlists": [], "result": str(e)}


def _ym_liked_tracks() -> dict:
    """Любимые треки."""
    try:
        client = _get_ym_client()
        liked  = client.users_likes_tracks()
        tracks = []
        for lt in (liked.tracks or [])[:20]:
            t = lt.fetch_track() if hasattr(lt, 'fetch_track') else lt
            if hasattr(t, 'title') and t.title:
                artist = t.artists[0].name if t.artists else "?"
                tracks.append(f"{artist} — {t.title}")
        return {"ok": True, "tracks": tracks}
    except Exception as e:
        log.error(f"[music] liked: {e}")
        return {"ok": False, "tracks": [], "result": str(e)}


def _ym_recommendations() -> dict:
    """Рекомендации — треки из Моей волны."""
    try:
        client = _get_ym_client()
        # Моя волна через радио
        station_result = client.rotor_station_tracks("user:onyourwave")
        tracks = []
        for seq in (getattr(station_result, 'sequence', None) or [])[:10]:
            t = seq.track
            if hasattr(t, 'title') and t.title:
                artist = t.artists[0].name if t.artists else "?"
                tracks.append(f"{artist} — {t.title}")
        return {"ok": True, "tracks": tracks}
    except Exception as e:
        log.error(f"[music] recommendations: {e}")
        return {"ok": False, "tracks": [], "result": str(e)}


def _ym_search(query: str) -> dict:
    """Поиск треков."""
    try:
        client  = _get_ym_client()
        results = client.search(query, type_="track")
        tracks  = []
        if results and results.tracks:
            for t in results.tracks.results[:8]:
                artist = t.artists[0].name if t.artists else "?"
                tracks.append({
                    "title":  t.title,
                    "artist": artist,
                    "album":  t.albums[0].title if t.albums else "",
                    "id":     t.id,
                })
        return {"ok": True, "tracks": tracks}
    except Exception as e:
        log.error(f"[music] search: {e}")
        return {"ok": False, "tracks": [], "result": str(e)}


def _enrich_with_ym(title: str, artist: str) -> dict:
    """Ищет трек в YM и возвращает обогащённые метаданные."""
    try:
        client  = _get_ym_client()
        results = client.search(f"{artist} {title}", type_="track")
        if results and results.tracks and results.tracks.results:
            track = results.tracks.results[0]
            cover_url = ""
            try:
                cover_url = track.get_cover_url(size="400x400") or ""
            except Exception:
                pass
            if not cover_url and track.cover_uri:
                cover_url = "https://" + track.cover_uri.replace("%%", "400x400")
            album_title = track.albums[0].title if track.albums else ""
            album_year = getattr(track.albums[0], "year", None) if track.albums else None
            genre = getattr(track.albums[0], "genre", "") or "" if track.albums else ""
            return {
                "cover_url":  cover_url,
                "genre":      genre,
                "album":      album_title,
                "album_year": album_year,
                "track_id":   str(track.id) if track.id else "",
                "artists":    [a.name for a in (track.artists or [])],
            }
    except Exception as e:
        log.debug(f"[music] enrich: {e}")
    return {}


def _ym_play_track(query: str) -> dict:
    """Ищет трек в Яндекс Музыке и запускает его в десктопном приложении."""
    query = (query or "").strip()
    if not query:
        return {"ok": False, "result": "Укажите название трека или исполнителя"}
    try:
        client  = _get_ym_client()
        results = client.search(query, type_="track")
        if not results or not results.tracks or not results.tracks.results:
            return {"ok": False, "result": f"Трек «{query}» не найден"}
        track = results.tracks.results[0]
        album_id = track.albums[0].id if track.albums else None
        artist = track.artists[0].name if track.artists else ""
        title = track.title or query

        # 1. Открываем трек в приложении Яндекс Музыки
        try:
            from desktop.core import yamusic_app
        except ImportError:
            try:
                import yamusic_app
            except ImportError:
                yamusic_app = None

        launched = False
        if yamusic_app:
            if album_id and track.id:
                launched = yamusic_app.open_track(album_id, track.id)
            if not launched:
                launched = yamusic_app.open_search(f"{artist} {title}".strip())

        # 2. Отправляем feedback в YM API
        try:
            client.play_audio(track.id, "search", album_id or 0)
        except Exception:
            pass

        return {
            "ok": True,
            "result": f"Играет: {artist} — {title}" if artist else f"Играет: {title}",
            "track": {
                "id": str(track.id),
                "title": title,
                "artist": artist,
                "album_id": str(album_id) if album_id else None,
            }
        }
    except Exception as e:
        log.error(f"[music] play_track: {e}")
        return {"ok": False, "result": str(e)}


def _ym_play_playlist(kind: str) -> dict:
    """Запускает плейлист по kind или названию в приложении."""
    try:
        client = _get_ym_client()
        uid    = client.me.account.uid
        if str(kind).isdigit():
            playlist = client.users_playlists(int(kind), uid)
        else:
            playlists = client.users_playlists_list()
            playlist  = None
            for p in (playlists or []):
                if str(kind).lower() in (p.title or "").lower():
                    playlist = p
                    break
            if not playlist:
                return {"ok": False, "result": f"Плейлист «{kind}» не найден"}
            playlist = client.users_playlists(playlist.kind, uid)

        try:
            from desktop.core import yamusic_app
        except ImportError:
            try:
                import yamusic_app
            except ImportError:
                yamusic_app = None

        if yamusic_app:
            yamusic_app.open_playlist(playlist.kind)

        return {"ok": True, "result": f"Плейлист «{playlist.title}» открыт в приложении"}
    except Exception as e:
        log.error(f"[music] play_playlist: {e}")
        return {"ok": False, "result": str(e)}


def _ym_play_wave() -> dict:
    """Запускает «Мою волну» в приложении."""
    try:
        try:
            from desktop.core import yamusic_app
        except ImportError:
            try:
                import yamusic_app
            except ImportError:
                yamusic_app = None

        if yamusic_app:
            yamusic_app.open_wave()

        return {"ok": True, "result": "«Моя волна» запущена"}
    except Exception as e:
        log.error(f"[music] play_wave: {e}")
        return {"ok": False, "result": str(e)}


# ── Точка входа ───────────────────────────────────────────────────────

async def music_command(action: str) -> dict:
    """
    Вызывается из agent._run_command для всех music_* команд.
    Возвращает dict который агент отправляет на VPS как command_result.
    """

    # ── SMTC команды ─────────────────────────────────────────────────
    if action == "music_info":
        info = await _smtc_get_info()
        if not info or not info.get("title"):
            return {"ok": False, "result": "Ничего не играет"}
        # Обогащаем через YM API (обложка, жанр, год) — с жёстким лимитом 2с.
        # Для голосового «что играет» нужны только исполнитель и название:
        # если Яндекс тормозит — отдаём базовые данные из SMTC сразу
        # (цель: ответ агента за 2-3 секунды).
        try:
            ym = await asyncio.wait_for(
                asyncio.to_thread(_enrich_with_ym, info["artist"], info["title"]),
                timeout=2.0,
            )
            if ym:
                info["cover_url"]  = ym.get("cover_url", "")
                info["genre"]      = ym.get("genre", "")
                info["album_year"] = ym.get("album_year")
                info["track_id"]   = ym.get("track_id", "")
                info["artists"]    = ym.get("artists", [info["artist"]])
                if ym.get("album") and not info.get("album"):
                    info["album"] = ym["album"]
        except Exception:
            pass
        result = f"{info['artist']} — {info['title']}"
        if info['status'] != "играет":
            result += f" ({info['status']})"
        if info.get('duration') and info['duration'] != "?:??":
            result += f" [{info.get('position', '?:??')} / {info['duration']}]"
        return {"ok": True, "result": result, "info": info}

    if action == "music_prev":
        return await smart_prev()

    if action == "music_restart":
        return await restart_track()

    if action in ("music_play_pause", "music_next"):
        ctrl = action.replace("music_", "")
        ok   = await _smtc_control(ctrl)
        labels = {"play_pause": "play/pause", "next": "следующий", "prev": "предыдущий"}
        return {"ok": ok, "result": labels.get(ctrl, ctrl) if ok else "Нет активного плеера"}

    # ── API команды (в потоке — синхронные) ──────────────────────────
    if action == "music_like":
        info = await _smtc_get_info()
        if not info or not info.get("title"):
            return {"ok": False, "result": "Неизвестно что играет"}
        return await asyncio.to_thread(_ym_like_current, info["title"], info["artist"])

    if action == "music_dislike":
        info = await _smtc_get_info()
        if not info or not info.get("title"):
            return {"ok": False, "result": "Неизвестно что играет"}
        return await asyncio.to_thread(_ym_dislike_current, info["title"], info["artist"])

    if action == "music_history":
        return await asyncio.to_thread(_ym_history)

    if action == "music_playlists":
        return await asyncio.to_thread(_ym_playlists)

    if action == "music_liked_tracks":
        return await asyncio.to_thread(_ym_liked_tracks)

    if action == "music_recommendations":
        return await asyncio.to_thread(_ym_recommendations)

    if action.startswith("music_search:"):
        query = action[len("music_search:"):]
        return await asyncio.to_thread(_ym_search, query)

    # ── YM API: воспроизведение ──────────────────────────────────────
    if action.startswith("music_play_track:"):
        query = action[len("music_play_track:"):]
        return await asyncio.to_thread(_ym_play_track, query)

    if action == "music_play_track":
        return await asyncio.to_thread(_ym_play_track, "")

    if action.startswith("music_play_playlist:"):
        kind = action[len("music_play_playlist:"):]
        return await asyncio.to_thread(_ym_play_playlist, kind)

    if action == "music_play_wave":
        return await asyncio.to_thread(_ym_play_wave)

    return {"ok": False, "result": f"Неизвестная музыкальная команда: {action}"}
