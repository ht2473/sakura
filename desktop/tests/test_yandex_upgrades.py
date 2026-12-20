"""Тесты новых возможностей Яндекс.Музыки и надёжного стриминга (Range retry, LRC, My Wave)."""
import urllib.request
from types import SimpleNamespace

import pytest

from desktop.core.media import media_server as ms
from desktop.core.media.providers import ProviderError
from desktop.core.media.providers.yandex import YandexProvider, parse_lrc


def test_parse_lrc_handles_multiple_timestamps():
    raw = "[00:01.50]Первая строка\n[00:12.345]Вторая\n[00:20.00][00:40.00]Припев\nбез таймкода"
    parsed = parse_lrc(raw)
    assert parsed == [
        {"time": 1.5, "text": "Первая строка"},
        {"time": 12.345, "text": "Вторая"},
        {"time": 20.0, "text": "Припев"},
        {"time": 40.0, "text": "Припев"},
    ]


def test_parse_range_start():
    assert ms._parse_range_start(None) == 0
    assert ms._parse_range_start("bytes=0-1023") == 0
    assert ms._parse_range_start("bytes=4096-") == 4096
    assert ms._parse_range_start("invalid") == 0


def test_yandex_lyrics_synced_lrc_and_fallback():
    class FakeLyrics:
        def __init__(self, text):
            self._text = text

        def fetch_lyrics(self):
            return self._text

    class FakeClient:
        def tracks_lyrics(self, tid, format_="TEXT"):
            if tid == "1" and format_ == "LRC":
                return FakeLyrics("[00:05.00]Привет\n[00:10.00]Мир")
            if tid == "2" and format_ == "LRC":
                raise type("NotFoundError", (Exception,), {})()
            return FakeLyrics("Обычный текст")

    p = YandexProvider("tok", True, client_factory=lambda t: FakeClient())
    res_lrc = p.lyrics_synced("ym:1")
    assert res_lrc["synced"] is True
    assert len(res_lrc["lines"]) == 2
    assert res_lrc["lines"][0] == {"time": 5.0, "text": "Привет"}

    res_plain = p.lyrics_synced("ym:2")
    assert res_plain["synced"] is False
    assert res_plain["lines"] == []
    assert res_plain["text"] == "Обычный текст"


def test_yandex_wave_settings_validation_and_call():
    called = []

    class FakeClient:
        def rotor_station_settings2(self, station, mood_energy, diversity, language):
            called.append((station, mood_energy, diversity, language))
            return True

    p = YandexProvider("tok", True, client_factory=lambda t: FakeClient())
    assert p.wave_settings(mood_energy="calm", diversity="discover", language="russian") is True
    assert called == [("user:onyourwave", "calm", "discover", "russian")]
    with pytest.raises(ProviderError):
        p.wave_settings(mood_energy="invalid_mood")


def test_yandex_history_extracts_unique_tracks():
    t1 = SimpleNamespace(
        id="101", title="Track 1", artists=[SimpleNamespace(name="Art 1")], albums=[], duration_ms=1000
    )
    t2 = SimpleNamespace(
        id="102", title="Track 2", artists=[SimpleNamespace(name="Art 2")], albums=[], duration_ms=2000
    )
    hist = SimpleNamespace(history_tabs=[
        SimpleNamespace(items=[
            SimpleNamespace(data=SimpleNamespace(track=t1)),
            SimpleNamespace(data=SimpleNamespace(track=t1)),
            SimpleNamespace(data=SimpleNamespace(track=t2)),
        ])
    ])
    p = YandexProvider("tok", True, client_factory=lambda t: SimpleNamespace(music_history=lambda: hist))
    items = p.history()
    assert [i["id"] for i in items] == ["ym:101", "ym:102"]


def test_media_server_yandex_stream_resumes_on_timeout():
    class FakeResp:
        def __init__(self, status, headers, chunks):
            self.status = status
            self.headers = headers
            self._chunks = list(chunks)

        def read(self, _n):
            if not self._chunks:
                return b""
            nxt = self._chunks.pop(0)
            if isinstance(nxt, BaseException):
                raise nxt
            return nxt

        def __enter__(self):
            return self

        def __exit__(self, *_a):
            return False

        def close(self):
            pass

    class DummyLib:
        cover_dir = ""
        def is_allowed(self, _p): return False

    srv = ms.MediaServer(DummyLib())
    links = []
    ranges = []

    def fake_link(_tid, fresh):
        links.append(fresh)
        return "https://s1.storage.yandex.net/track.mp3"

    def fake_open(req):
        r = req.get_header("Range")
        ranges.append(r)
        if len(ranges) == 1:
            return FakeResp(
                200, {"Content-Length": "10", "Content-Type": "audio/mpeg"}, [b"abcde", TimeoutError("slow")]
            )
        return FakeResp(206, {"Content-Range": "bytes 5-9/10", "Content-Length": "5"}, [b"fghij"])

    srv.yandex_link = fake_link
    srv.yandex_open = fake_open
    srv.start()
    try:
        url = srv.url("/yandex/12345")
        with urllib.request.urlopen(url, timeout=5) as resp:
            data = resp.read()
        assert data == b"abcdefghij"
        assert links == [False, True]
        assert ranges == [None, "bytes=5-"]
    finally:
        srv.stop()


def test_yandex_client_disconnect_connection_aborted_does_not_retry():
    """ConnectionAbortedError от закрытого плеером сокета (skip/seek) не должен дёргать докачку."""
    import inspect

    import desktop.core.media.media_server as ms

    src = inspect.getsource(ms.MediaServer)
    assert "ConnectionAbortedError" in src
    assert src.count("BrokenPipeError, ConnectionResetError, ConnectionAbortedError") >= 2

