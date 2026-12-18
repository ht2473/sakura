"""Shared setup for smoke tests: env stubs, temp DB path, pytest markers."""
import os
import sys
import tempfile

import pytest

# Must run before any project imports
os.environ.setdefault("MASTER_ID", "123456789")
os.environ.setdefault("TELEGRAM_TOKEN", "123456789:AAHdqTcvCH1vGWJxfSeofSAs0K5PALDsaw")
os.environ.setdefault("GEMINI_KEY_1", "AIzaFakeKeyForTests1234567890")
os.environ.setdefault("WS_SECRET", "test-secret-minimum-16-chars")
os.environ.setdefault("MASTER_DEVICES", "laptop,pc")

# Put project root on sys.path
_root = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
if _root not in sys.path:
    sys.path.insert(0, _root)

# Point memory DB to a temp directory so we never touch the production DB
_tmpdir = tempfile.mkdtemp(prefix="sakura_test_")
os.environ["MEMORY_DB_PATH"] = os.path.join(_tmpdir, "test.db")
os.environ["CHAT_DB_PATH"] = os.path.join(_tmpdir, "chat.db")
# Рабочий образ Сакуры — во временном каталоге, не memory/persona/
os.environ["PERSONA_DIR"] = os.path.join(_tmpdir, "persona")


@pytest.fixture(autouse=True)
def isolated_secure_channel(monkeypatch):
    """Режим защищённого канала не берём из серверного .env (там SECURE_CHANNEL=required).

    config.py читает .env при импорте, поэтому на сервере все WS-тесты получали отказ 4412.
    По умолчанию — "off"; тесты режимов optional/required ставят своё значение сами."""
    import config

    monkeypatch.setattr(config, "SECURE_CHANNEL", "off")


@pytest.fixture(autouse=True)
def only_test_gemini_key(monkeypatch):
    """Ключи Gemini в тестах — только тестовый.

    config.py читает серверный .env, а там есть настоящие GEMINI_KEY_2…N: setdefault
    выше заменяет лишь первый ключ. Непропатченный вызов модели (например,
    стилизация ответа в stylize.humanize_command_reply) после отказа фейкового ключа
    переходил на настоящий и шёл в Gemini — исход теста зависел от сети и от того,
    успел ли прогреться клиент за таймаут (test_vps_text_reply_unchanged падал
    только в полном прогоне). Тесты со своими наборами ключей ставят их сами."""
    import config

    monkeypatch.setattr(config, "GEMINI_KEYS", [os.environ["GEMINI_KEY_1"]])


@pytest.fixture(autouse=True)
def isolated_chat_log(monkeypatch, tmp_path):
    """Журнал чата — своя пустая база на каждый тест, не memory/chat.db."""
    import config
    from modules import chat_log

    monkeypatch.setattr(config, "CHAT_DB_PATH", str(tmp_path / "chat.db"))
    # Расписание вуза — своё пустое хранилище, не memory/muiv_schedule.json
    monkeypatch.setattr(config, "SCHEDULE_PATH", str(tmp_path / "muiv_schedule.json"), raising=False)
    monkeypatch.setattr(config, "CHAT_LOG_PAUSED", False)
    monkeypatch.setattr(config, "CHAT_LOG_ACKS", False)
    monkeypatch.setattr(config, "CHAT_LOG_RETENTION_DAYS", 0)
    monkeypatch.setattr(config, "PROFILE_PATH", str(tmp_path / "profile_v2.json"), raising=False)
    monkeypatch.setattr(config, "SCENARIOS_PATH", str(tmp_path / "scenarios.json"), raising=False)
    import modules.tts_server as _tts
    monkeypatch.setattr(_tts, "TTS_TONE", _tts.TTS_TONE)
    monkeypatch.setattr(_tts, "TTS_VOICE", _tts.TTS_VOICE)
    yield
    chat_log.close()


@pytest.fixture(scope="session", autouse=True)
def load_capability_tables():
    from sakura_core.bridge import _load_capabilities
    from sakura_core.registry import RegistryError
    import logging

    try:
        _load_capabilities()
    except RegistryError as e:
        logging.getLogger("conftest").warning("[conftest] capabilities: %s", e)


@pytest.fixture(autouse=True)
def deterministic_model_configuration(monkeypatch):
    import config

    main_model = "gemini-3.5-flash-lite"
    fallback_model = "gemini-3.1-flash-lite"
    chain = (main_model, fallback_model)

    monkeypatch.setattr(config, "MAIN_MODEL", main_model)
    monkeypatch.setattr(config, "FALLBACK_MODEL", fallback_model)
    for setting in (
        "MODEL_CHAIN",
        "VOICE_MODEL_CHAIN",
        "BACKGROUND_MODEL_CHAIN",
        "VISION_MODEL_CHAIN",
    ):
        monkeypatch.setattr(config, setting, chain)

    monkeypatch.setattr(config, "VOICE_HISTORY_LIMIT", 10)
    monkeypatch.setattr(config, "CHAT_HISTORY_LIMIT", 30)
    monkeypatch.setattr(config, "VOICE_MAX_TOKENS", 120)
    monkeypatch.setattr(config, "VOICE_MAX_TOKENS_OVERRIDE", False)

@pytest.fixture(autouse=True)
def no_tts_preconnect_network(monkeypatch):
    """Тесты не ходят в сеть: предконнект Live-сессии TTS выключен.

    По умолчанию preconnect() открыл бы РЕАЛЬНЫЙ websocket, если в .env
    есть ключ, — тесты этого не должны делать. Проверки самого предконнекта
    (tests/test_tts_preconnect.py) подменяют tts_server._get_client фейковым
    клиентом и вызывают настоящий preconnect().
    """
    from unittest.mock import AsyncMock

    import adapters.ws as wh
    import modules.tts_server as tts

    # Состояние предбанника не переносится между тестами.
    monkeypatch.setattr(tts, "_preconnect_task", None)
    monkeypatch.setattr(tts, "_preconnect_ready", None)
    monkeypatch.setattr(tts, "_preconnect_release", None)
    # ws дёргает предконнект по имени — гасим и его.
    monkeypatch.setattr(wh, "tts_preconnect", AsyncMock(return_value=False))
    monkeypatch.setattr(wh, "tts_release_preconnect", AsyncMock())



@pytest.fixture(autouse=True)
def isolated_secure_dir(monkeypatch, tmp_path):
    """Защищённый канал: ключи и реестр — во временном каталоге теста."""
    import config
    monkeypatch.setattr(config, "SECURE_DIR", str(tmp_path / "secure"), raising=False)
    try:
        from sakura_core import secure_policy
        secure_policy.reset_context()
        yield
        secure_policy.reset_context()
    except ImportError:
        yield


@pytest.fixture(autouse=True)
def isolate_device_connections():
    """Keep imported aliases intact, but never leak a socket to the next test."""
    from modules.state import connected_devices
    before = connected_devices.copy()
    try:
        yield
    finally:
        connected_devices.clear()
        connected_devices.update(before)


@pytest.fixture(autouse=True)
def clean_pending_power():
    """Висящий вопрос о выключении ПК не переживает тест."""
    import modules.state as st
    st._pending_power = {}
    yield
    st._pending_power = {}


@pytest.fixture(autouse=True)
def _intimacy_off():
    """Режим 18+ глушит запись памяти и проактив — между тестами он выключен."""
    import modules.intimacy_mode as im
    im._reset_state()
    yield
    im._reset_state()
