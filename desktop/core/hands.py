"""core/hands.py — руки: приложения, громкость, медиа, диктовка, скриншот, ссылки.

Скан приложений из пяти источников:
  - меню «Пуск» (.lnk)
  - Get-StartApps (Microsoft Store / UWP + установленные) → shell:AppsFolder
  - Steam (по манифестам) → steam://rungameid/<appid>
  - Epic Games (по манифестам) → com.epicgames.launcher://apps/… (напрямую .exe такие игры не стартуют)
  - папки с играми-пиратками (.exe) из config.GAME_DIRS
Ручные «запомни» (apps.json) имеют наивысший приоритет.

Открытие — единая цепочка resolve_and_open: что бы ни пришло (готовый таргет от
VPS или сырое разговорное имя), агент доводит сам: приложение (точно/подстрока/
фаззи по полному скану) → файл из индекса по всему диску → отдать ОС как есть.

v2.0: Integrates with command registry for declarative command definitions.
"""

import base64
import io
import json
import logging
import os
import re
import subprocess
import time
import webbrowser
from difflib import get_close_matches
from urllib.parse import quote

from desktop.core import config
from desktop.core.commands import CommandRegistry, load_builtin_commands
from desktop.core.file_index import FileIndex
from desktop.core.platform import get_platform

try:    import win32gui; import win32con
except ImportError: win32gui = win32con = None
try:    import pyperclip
except ImportError: pyperclip = None
try:    import pyautogui; pyautogui.FAILSAFE = False
except ImportError: pyautogui = None
try:    from PIL import Image, ImageGrab
except ImportError: Image = ImageGrab = None
try:    import sounddevice as sd
except ImportError: sd = None

log = logging.getLogger("sakura.hands")

# Command registry for declarative command matching
_command_registry: CommandRegistry | None = None


def get_command_registry() -> CommandRegistry:
    """Get or initialize the command registry."""
    global _command_registry
    if _command_registry is None:
        _command_registry = CommandRegistry()
        # Load built-in commands
        load_builtin_commands(_command_registry)
        # Load custom commands from commands directory
        commands_dir = os.path.join(config.BASE_DIR, "command_packs")
        if os.path.isdir(commands_dir):
            _command_registry.load_from_dir(commands_dir)
        log.info(f"Command registry initialized: {_command_registry.hash[:8]}")
    return _command_registry

# Служебные .exe и папки, которые не являются играми
_SKIP_EXE = ("unins", "setup", "redist", "vcredist", "dxsetup", "directx",
             "crashpad", "crashreport", "crashcapture", "launcher_helper",
             "dotnet", "support", "config", "editor", "benchmark", "cleanup",
             "activation", "report", "quicksfv", "bssndrpt", "epicwebhelper",
             "dedicatedserver", "contentcompiler", "worldbuilder",
             "digitalartwork_minisoundtrack")
_SKIP_GAME_DIRS = frozenset({
    "win64", "win32", "x64", "x86", "binaries", "release", "debug",
    "engine", "_redist", "redist", "commonredist", "support", "tools",
    "scripts", "data", "content", "mods", "plugins",
})
_SKIP_SHORTCUT_PREFIXES = ("удалить ", "uninstall ", "remove ")

# Полный результат последнего скана — для фаззи-резолва приложений на месте.
_app_cache: dict = {}

# Путь к кэшу приложений на диск (с TTL ~6 часов)
_APPS_CACHE_FILE = os.path.join(os.path.dirname(config.APPS_FILE) or ".", "apps_cache.json")
_APPS_CACHE_TTL = 6 * 3600  # 6 часов в секундах
EPIC_URI = "com.epicgames.launcher:"
_URI_SCHEMES = ("shell:", "steam:", "uplay:", "battlenet:", "origin2:", "goggalaxy:", "xbox:", "http://", "https://", EPIC_URI)

# Индекс файлов по всему диску. Запуск — init_index() из агента при старте.
file_index = FileIndex(
    cache_path=os.path.join(os.path.dirname(config.APPS_FILE) or ".", "file_index.json")
)


# ── Транслитерация и нормализация ────────────────────────────────────
# ЕДИНАЯ реализация живёт в modules/translit.py (тот же репозиторий;
# агент импортирует её напрямую — одна реализация, не две копии).
try:
    from modules.translit import (
        _SEP_RE,
        normalize_name as _normalize_name_shared,
    )
    from modules.translit import (
        normalize_tokens as _normalize_tokens_shared,
    )
    from modules.translit import (
        phonetic_normalize as _phonetic_normalize,
    )
    from modules.translit import (
        transliterate as _transliterate,
    )
    _NORMALIZATION_SOURCE = "modules.translit"
except ImportError:
    # Автономная сборка агента (PyInstaller, без modules/): ЭТО КОПИЯ
    # modules/translit.py. НЕ править здесь независимо — править общий
    # модуль и переносить. Паритет проверяет
    # tests/test_translit.py::TestHandsNormalizationParity.
    _NORMALIZATION_SOURCE = "local-copy"

    _TRANSLITERATION_MAP = {
        # Сочетания (проверяются ДО одиночных букв)
        'дж': 'j', 'дз': 'dz', 'кс': 'x',
        # Гласные
        'а': 'a', 'е': 'e', 'ё': 'yo', 'и': 'i', 'о': 'o', 'у': 'u',
        'ы': 'y', 'э': 'e', 'я': 'ya', 'ю': 'yu',
        # Согласные
        'б': 'b', 'в': 'v', 'г': 'g', 'д': 'd', 'ж': 'zh', 'з': 'z',
        'й': 'y', 'к': 'k', 'л': 'l', 'м': 'm', 'н': 'n', 'п': 'p',
        'р': 'r', 'с': 's', 'т': 't', 'ф': 'f', 'х': 'kh', 'ц': 'ts',
        'ч': 'ch', 'ш': 'sh', 'щ': 'sch', 'ъ': '', 'ь': '',
    }

    def _transliterate(text: str) -> str:
        """Кириллица → латиница, включая частые сочетания (дж/кс/...)."""
        text = (text or "").lower()
        result = []
        i = 0
        while i < len(text):
            pair = text[i:i + 2]
            if pair in _TRANSLITERATION_MAP:
                result.append(_TRANSLITERATION_MAP[pair])
                i += 2
                continue
            result.append(_TRANSLITERATION_MAP.get(text[i], text[i]))
            i += 1
        return "".join(result)

    def _phonetic_normalize(text: str) -> str:
        """Фонетическая нормализация: ph→f, ck→k, oo→u, ee→i, w↔v, o↔a,
        схлопывание удвоенных согласных."""
        text = (text or "").lower()
        text = re.sub(r'ph', 'f', text)
        text = re.sub(r'ck', 'k', text)
        text = re.sub(r'oo', 'u', text)
        text = re.sub(r'ee', 'i', text)
        text = re.sub(r'ea', 'i', text)
        text = text.replace('w', 'v')
        text = re.sub(r'(.)\1+', r'\1', text)
        text = re.sub(r'[oa]', 'a', text)
        return text

    _SEP_RE = r'[\s\-_:;,.()\[\]\'"!+&/]'

    def _normalize_name_shared(name: str) -> str:
        name = _transliterate(name)
        name = _phonetic_normalize(name)
        name = re.sub(_SEP_RE, '', name)
        return name.strip()

    def _normalize_tokens_shared(name: str) -> list:
        name = _transliterate(name)
        name = _phonetic_normalize(name)
        name = re.sub(_SEP_RE, ' ', name)
        return [t for t in name.split() if t]


def _normalize_app_name(name: str) -> str:
    """Нормализовать имя приложения: транслит, фонетика, удалить спец. символы."""
    return _normalize_name_shared(name)


def _normalize_app_name_tokens(name: str) -> list[str]:
    """Разбить имя приложения на нормализованные токены для поиска по словам."""
    return _normalize_tokens_shared(name)


def _load_apps_cache() -> dict | None:
    """Загрузить кэш приложений с диска, если он свежий (TTL ~6 часов)."""
    try:
        if not os.path.exists(_APPS_CACHE_FILE):
            return None
        # Проверить возраст файла
        age = time.time() - os.path.getmtime(_APPS_CACHE_FILE)
        if age > _APPS_CACHE_TTL:
            return None  # Кэш устарел
        with open(_APPS_CACHE_FILE, "r", encoding="utf-8") as f:
            return json.load(f)
    except Exception as e:
        log.debug(f"load apps cache: {e}")
        return None


def _save_apps_cache(apps: dict):
    """Сохранить кэш приложений на диск."""
    try:
        with open(_APPS_CACHE_FILE, "w", encoding="utf-8") as f:
            json.dump(apps, f, ensure_ascii=False, indent=2)
    except Exception as e:
        log.debug(f"save apps cache: {e}")


def _ensure_app_cache():
    global _app_cache
    if _app_cache:
        return
    cached = _load_apps_cache()
    if cached is not None:
        _app_cache = cached
        log.info(f"Загружен apps_cache.json: {len(_app_cache)} приложений")


# Попробовать подгрузить свежий кэш сразу при импорте.
_ensure_app_cache()


def init_index():
    """Запустить фоновую сборку/обновление файлового индекса. Звать раз при старте."""
    file_index.start()


# ── реестр приложений ───────────────────────────────────────────────
def _load_apps() -> dict:
    try:
        if os.path.exists(config.APPS_FILE):
            with open(config.APPS_FILE, "r", encoding="utf-8") as f:
                return json.load(f)
    except Exception:
        pass
    return {}


def _save_apps(apps: dict):
    try:
        with open(config.APPS_FILE, "w", encoding="utf-8") as f:
            json.dump(apps, f, ensure_ascii=False, indent=2)
    except Exception as e:
        log.error(f"save apps: {e}")


def _scan_start_menu() -> dict:
    apps = {}
    roots = [
        os.path.join(os.environ.get("ProgramData", ""), r"Microsoft\Windows\Start Menu\Programs"),
        os.path.join(os.environ.get("APPDATA", ""),     r"Microsoft\Windows\Start Menu\Programs"),
    ]
    for root in roots:
        if not root or not os.path.isdir(root):
            continue
        for dirpath, _, files in os.walk(root):
            for fn in files:
                if fn.lower().endswith(".lnk"):
                    key = os.path.splitext(fn)[0].lower()
                    if key.startswith(_SKIP_SHORTCUT_PREFIXES):
                        continue
                    apps[key] = os.path.join(dirpath, fn)
    return apps


def _scan_start_apps() -> dict:
    """Get-StartApps: Store/UWP + установленные. Запуск через shell:AppsFolder\\<AppID>."""
    apps = {}
    ps = ("[Console]::OutputEncoding=[Text.Encoding]::UTF8; "
          "Get-StartApps | ConvertTo-Json -Compress")
    try:
        # читаем БАЙТАМИ и декодируем сами — иначе поток subprocess падает
        # на кириллице (PowerShell отдаёт не UTF-8 по умолчанию)
        out  = subprocess.run(
            ["powershell", "-NoProfile", "-Command", ps],
            capture_output=True, timeout=30,
        )
        text = out.stdout.decode("utf-8", "replace").strip()
        if not text:
            return apps
        data = json.loads(text)
        if isinstance(data, dict):
            data = [data]
        for entry in data:
            name  = (entry.get("Name") or "").strip()
            appid = (entry.get("AppID") or "").strip()
            if name and appid:
                apps[name.lower()] = f"shell:AppsFolder\\{appid}"
    except Exception as e:
        log.error(f"Get-StartApps: {e}")
    return apps


def _steam_path() -> str | None:
    return get_platform().steam_path()


def _scan_steam() -> dict:
    """Игры Steam по манифестам всех библиотек. Запуск через steam://rungameid/<appid>."""
    apps = {}
    base = _steam_path()
    if not base:
        return apps
    libs = [os.path.join(base, "steamapps")]
    for extra_drive in ("D:", "E:", "F:", "G:"):
        extra_lib = os.path.join(f"{extra_drive}\\", "SteamLibrary", "steamapps")
        if os.path.isdir(extra_lib) and extra_lib not in libs:
            libs.append(extra_lib)
    vdf  = os.path.join(base, "steamapps", "libraryfolders.vdf")
    try:
        if os.path.exists(vdf):
            txt = open(vdf, encoding="utf-8", errors="ignore").read()
            for m in re.finditer(r'"path"\s*"([^"]+)"', txt):
                libs.append(os.path.join(m.group(1).replace("\\\\", "\\"), "steamapps"))
    except Exception:
        pass
    seen = set()
    for lib in libs:
        if not os.path.isdir(lib):
            continue
        for fn in os.listdir(lib):
            if not (fn.startswith("appmanifest_") and fn.endswith(".acf")):
                continue
            try:
                txt   = open(os.path.join(lib, fn), encoding="utf-8", errors="ignore").read()
                appid = re.search(r'"appid"\s*"(\d+)"', txt)
                name  = re.search(r'"name"\s*"([^"]+)"', txt)
                if appid and name and appid.group(1) not in seen:
                    seen.add(appid.group(1))
                    apps[name.group(1).strip().lower()] = f"steam://rungameid/{appid.group(1)}"
            except Exception:
                pass
    return apps


def _epic_manifest_dir() -> str:
    """Папка манифестов Epic: путь через платформенный слой, иначе стандартный."""
    try:
        from desktop.core.platform import get_platform
        path = get_platform().epic_manifest_dir()
        if path:
            return path
    except (NotImplementedError, Exception):
        pass
    return os.path.join(os.environ.get("ProgramData", r"C:\ProgramData"),
                        "Epic", "EpicGamesLauncher", "Data", "Manifests")


def _scan_epic() -> dict:
    """Установленные игры Epic Games. Запуск только через лаунчер: он выдаёт игре вход в аккаунт."""
    apps = {}
    folder = _epic_manifest_dir()
    if not os.path.isdir(folder):
        return apps
    for fn in os.listdir(folder):
        if not fn.lower().endswith(".item"):
            continue
        try:
            with open(os.path.join(folder, fn), encoding="utf-8-sig") as f:
                item = json.load(f)
            name, app = (item.get("DisplayName") or "").strip(), item.get("AppName") or ""
            namespace, catalog = item.get("CatalogNamespace"), item.get("CatalogItemId")
            if (not (name and app and namespace and catalog) or item.get("bIsIncompleteInstall")
                    or not item.get("bIsApplication", True)
                    or item.get("MainGameAppName", app) != app):     # дополнения отдельно не запускаются
                continue
            apps[re.sub(r"[™®©]", "", name).strip().lower()] = (
                f"{EPIC_URI}//apps/{quote(namespace, safe='')}%3A{quote(catalog, safe='')}%3A{quote(app, safe='')}"
                "?action=launch&silent=true")
        except (OSError, ValueError, AttributeError) as e:
            log.debug(f"epic manifest {fn}: {type(e).__name__}")
    return apps


def _scan_game_dirs() -> dict:
    """Пиратки: .exe в config.GAME_DIRS. Имя папки → самый крупный .exe (обычно сама игра)."""
    apps = {}
    for root in config.GAME_DIRS:
        if not os.path.isdir(root):
            continue
        for dirpath, _, files in os.walk(root):
            exes = [f for f in files if f.lower().endswith(".exe")
                    and not any(s in f.lower() for s in _SKIP_EXE)]
            if not exes:
                continue
            try:
                best = max(exes, key=lambda f: os.path.getsize(os.path.join(dirpath, f)))
            except OSError:
                best = exes[0]
            dir_key = os.path.basename(dirpath).lower()
            if dir_key and dir_key not in _SKIP_GAME_DIRS:
                apps.setdefault(dir_key, os.path.join(dirpath, best))
            for e in exes:
                apps.setdefault(os.path.splitext(e)[0].lower(), os.path.join(dirpath, e))
    return apps


def _scan_desktop() -> dict:
    """Ярлыки на рабочем столе (.url и .lnk)."""
    apps = {}
    desktop_dirs = []
    user_desktop = os.path.join(os.path.expanduser("~"), "Desktop")
    if os.path.isdir(user_desktop):
        desktop_dirs.append(user_desktop)
    pub = os.environ.get("PUBLIC", r"C:\Users\Public")
    pub_desktop = os.path.join(pub, "Desktop")
    if os.path.isdir(pub_desktop):
        desktop_dirs.append(pub_desktop)

    for d in desktop_dirs:
        try:
            for fn in os.listdir(d):
                p_file = os.path.join(d, fn)
                low = fn.lower()
                clean_name = re.sub(r"\s*-\s*ярлык$", "", os.path.splitext(fn)[0], flags=re.IGNORECASE).strip().lower()
                if low.endswith(".url"):
                    try:
                        ct = open(p_file, encoding="utf-8", errors="ignore").read()
                        m = re.search(r"^URL=(.+)$", ct, re.MULTILINE)
                        if m:
                            apps[clean_name] = m.group(1).strip()
                    except Exception:
                        pass
                elif low.endswith(".lnk"):
                    apps[clean_name] = p_file
        except Exception:
            pass
    return apps


from threading import Lock
_scan_lock = Lock()


def scan_apps(force: bool = False) -> dict:
    with _scan_lock:
        return _scan_apps_locked(force)


def _scan_apps_locked(force: bool) -> dict:
    """Собирает все источники. Более «играбельные» переопределяют общие, ручные — поверх всех.
    При force=False сначала пытается загрузить свежий кэш с диска (TTL ~6 часов).
    """
    global _app_cache
    if not force:
        cached = _load_apps_cache()
        if cached is not None:
            cached.update(_scan_epic())        # игру могли поставить, пока кэш ещё свежий
            _app_cache = cached
            log.info(f"Загружен apps_cache.json: {len(cached)} приложений")
            return cached

    apps = {}
    for source in (_scan_start_menu, _scan_start_apps, _scan_steam, _scan_game_dirs, _scan_desktop, _scan_epic):
        try:
            apps.update(source())
        except Exception as e:
            log.error(f"scan {source.__name__}: {e}")
    apps.update(_load_apps())
    _app_cache = apps                      # запомнить для фаззи-резолва на месте
    _save_apps_cache(apps)                 # сохранить кэш на диск (TTL ~6ч)
    log.info(f"Найдено приложений и игр: {len(apps)}")
    return apps


# ── открытие: единая цепочка ────────────────────────────────────────
def _is_target(s: str) -> bool:
    """Уже готовая для запуска строка (таргет от VPS), а не разговорное имя."""
    low = s.lower()
    return (low.startswith(_URI_SCHEMES)
            or os.path.exists(s)
            or (len(s) > 2 and s[1] == ":"))           # путь вида C:\...


def _launch(target: str) -> bool:
    try:
        if target.startswith("shell:"):
            subprocess.Popen(["explorer.exe", target])
        else:
            os.startfile(target)                       # путь, .lnk, steam://, http
        return True
    except Exception:
        try:
            subprocess.Popen(["cmd", "/c", "start", "", target], shell=False)
            return True
        except Exception:
            return False


_epic_merged = False


def _merge_epic():
    """Кэш с диска мог быть собран до установки игры или до появления скана Epic."""
    global _epic_merged
    if not _epic_merged:
        _epic_merged = True
        _app_cache.update(_scan_epic())


def _launched_text(name: str, target: str, opened: str) -> str:
    """Epic только принимает запрос: игра откроется после лаунчера, «открыла» было бы неправдой."""
    return f"запускаю {name} через Epic Games" if target.startswith(EPIC_URI) else f"{opened} {name}"


def _resolve_target_with_name(name: str) -> tuple[str, str] | None:
    """Разговорное имя → (реальное_имя, таргет).

    Ручные → полный скан: точно, по словам, фаззи.
    Трансфитерирует кириллицу и нормализует и запрос, и ключи кэша.
    Матч: точное совпадение → вхождение по словам → fuzzy.
    Возвращает кортеж (ключ_из_кэша, таргет) или None.
    """
    _ensure_app_cache()
    _merge_epic()
    norm_name = _normalize_app_name(name)
    query_tokens = _normalize_app_name_tokens(name)

    # 1. Проверить ручные приложения (с нормализацией)
    manual = _load_apps()
    for manual_key, manual_value in manual.items():
        if _normalize_app_name(manual_key) == norm_name:
            return (manual_key, manual_value)

    # 2. Точное совпадение по нормализованному кэшу
    for cache_key, cache_value in _app_cache.items():
        if _normalize_app_name(cache_key) == norm_name:
            return (cache_key, cache_value)

    # 3. Вхождение по словам
    # (для короткого однословного запроса проверяем близость без схлопывания o↔a,
    #  чтобы «дота» не матчилась с системным «odbc data sources»)
    raw_q_clean = re.sub(_SEP_RE, '', _transliterate(name)) if (query_tokens and len(query_tokens) == 1 and len(norm_name) <= 4) else ""
    for cache_key, cache_value in _app_cache.items():
        cache_tokens = _normalize_app_name_tokens(cache_key)
        matched = bool(query_tokens) and (
            set(query_tokens).issubset(set(cache_tokens))
            or any(token == norm_name for token in cache_tokens)
        )
        if not matched:
            continue
        if raw_q_clean:
            from difflib import SequenceMatcher
            raw_c_tokens = [
                re.sub(_SEP_RE, '', _transliterate(tok))
                for tok in re.split(_SEP_RE, cache_key) if tok
            ]
            if not any(SequenceMatcher(None, raw_q_clean, ct).ratio() >= 0.80 for ct in raw_c_tokens if ct):
                continue
        return (cache_key, cache_value)

    # 4. Строгий фаззи-матч по нормализованным ключам:
    #    короткие запросы (<4 символов, напр. «гта», «кс») не фаззим, чтобы не
    #    запускать случайные утилиты вроде «git bash»; для длинных требуем
    #    близость >= 0.74 и сопоставимую длину >= 0.65.
    if len(norm_name) >= 4:
        from difflib import SequenceMatcher
        best_match: tuple[str, str] | None = None
        best_ratio = 0.0
        for cache_key, cache_value in _app_cache.items():
            nk = _normalize_app_name(cache_key)
            if not nk:
                continue
            len_ratio = min(len(norm_name), len(nk)) / max(len(norm_name), len(nk))
            if len_ratio < 0.65:
                continue
            ratio = SequenceMatcher(None, norm_name, nk).ratio()
            if ratio >= 0.74 and ratio > best_ratio:
                best_ratio = ratio
                best_match = (cache_key, cache_value)
        if best_match is not None:
            return best_match

    return None


def _resolve_target(name: str) -> str | None:
    """Разговорное имя → таргет. Тонкая обёртка над _resolve_target_with_name."""
    result = _resolve_target_with_name(name)
    return result[1] if result else None


def _pretty_app_name(name: str) -> str:
    """Имя приложения в читаемом виде: с заглавной буквы каждого слова."""
    return ' '.join(word.capitalize() for word in name.split())


def open_app(name: str) -> str:
    """Открывает приложение ИЛИ файл по имени. Что бы ни пришло — доводит до конца.

    Защита: если кэш пуст, сначала пробует загрузить диск‑кэш, затем scan_apps().
    Честный отказ вместо fallback'a в ОС для неизвестных имён приложений.
    """
    name = name.strip()
    if not name:
        return "не указано приложение"
    from desktop.core.app_launch import AppLauncher, app_key
    if app_key(name) == "yandex_music":
        from desktop.core import yamusic_app as ym
        launcher = AppLauncher()
        if not launcher.state("yandex_music").get("running"):
            result = launcher.launch("yandex_music")
            if not result.get("ok"):
                return "не удалось открыть Яндекс.Музыку"
            return result["detail"]
        hwnd = ym._find_yamusic_hwnd()
        return "открыла Яндекс.Музыку" if hwnd and _activate_hwnd(hwnd) else "не удалось показать окно Яндекс.Музыки"

    if _is_target(name):
        return f"открыл {name}" if _launch(name) else f"app_not_found:{name}"

    _ensure_app_cache()
    global _app_cache
    if not _app_cache:
        log.info("app_cache пуст, выполняю ленивую инициализацию...")
        scan_apps()

    resolved = _resolve_target_with_name(name)
    if resolved and _launch(resolved[1]):
        real_name = _pretty_app_name(resolved[0])
        return _launched_text(real_name, resolved[1], "открыл")

    opened = file_index.open(name)
    if opened:
        return f"открыл файл {os.path.basename(opened)}"

    return f"не нашла приложение '{name}'"


def open_file(name: str) -> str:
    """Явное открытие файла по имени из индекса по всему диску."""
    opened = file_index.open(name.strip())
    return f"открыл файл {os.path.basename(opened)}" if opened else f"file_not_found:{name}"


def find_file(name: str, limit: int = 5) -> list[str]:
    """Список путей-кандидатов (например, чтобы переспросить «какой именно»)."""
    return file_index.search(name.strip(), limit=limit)


def close_browser() -> str:
    try:
        title = get_platform().close_browser_window()
    except NotImplementedError:
        return "закрытие окна браузера недоступно на этой системе"
    return f"закрыла окно браузера: {title}" if title else "окно браузера не найдено"


def close_window(query: str) -> str:
    """Закрыть окно приложения по имени (транслитерация, нормализация).
    Закрывает только ОДНО окно (самое верхнее из совпадений).
    Для коротких запросов (<4 символов) — только точное совпадение слова.
    При слабом совпадении (fuzzy) — просит уточнение, а не закрывает вслепую."""
    if not win32gui:
        return "нет доступа к окнам"

    query = query.strip()
    if not query:
        return "не указано имя окна"

    query_lower = query.lower()
    query_norm = _normalize_name_shared(query_lower)
    query_tokens = set(_normalize_tokens_shared(query_lower))
    is_short_query = len(query) < 4

    # Собираем все видимые окна с метаданных: hwnd, title
    candidates = []  # (hwnd, title, match_quality, norm_title, title_tokens)

    def _collect(hwnd, _):
        if win32gui.IsWindowVisible(hwnd):
            title = win32gui.GetWindowText(hwnd)
            if title:
                title_lower = title.lower()
                title_norm = _normalize_name_shared(title_lower)
                title_tokens = set(_normalize_tokens_shared(title_lower))

                # 1. Точное совпадение запроса как подстрока (только для не-коротких)
                if not is_short_query and query_lower in title_lower:
                    candidates.append((hwnd, title, 1, title_norm, title_tokens))
                    return

                # 2. Точное совпадение по нормализованному имени
                if query_norm and title_norm == query_norm:
                    candidates.append((hwnd, title, 2, title_norm, title_tokens))
                    return

                # 3. Вхождение по словам (query_tokens ⊆ title_tokens)
                if query_tokens and query_tokens.issubset(title_tokens):
                    candidates.append((hwnd, title, 3, title_norm, title_tokens))
                    return

                # 4. Фаззи-матч (только для не-коротких)
                if not is_short_query and query_norm and title_norm:
                    from difflib import SequenceMatcher
                    ratio = SequenceMatcher(None, query_norm, title_norm).ratio()
                    if ratio >= 0.6:
                        candidates.append((hwnd, title, 4, title_norm, title_tokens))
                        return

    try:
        win32gui.EnumWindows(_collect, None)
    except Exception as e:
        return f"ошибка: {e}"

    if not candidates:
        return f"окно «{query}» не найдено"

    # Сортируем по качеству совпадения (1=лучше всего)
    candidates.sort(key=lambda x: x[2])
    best_quality = candidates[0][2]

    # Берём только кандидатов с лучшим качеством
    best_matches = [c for c in candidates if c[2] == best_quality]

    # Если fuzzy-совпадение и несколько кандидатов — просим уточнить
    if best_quality == 4 and len(best_matches) > 1:
        titles = [c[1] for c in best_matches[:5]]
        return f"не уточняю: несколько окон подходит ({', '.join(titles)}). Скажи точнее."

    # Если fuzzy-совпадение с одним кандидатом — тоже уточняем
    if best_quality == 4:
        return f"нашла «{best_matches[0][1]}» — закрыть? Подтверди."

    # Берём первое окно (EnumWindows обходит в порядке Z-order, первое = верхнее)
    target_hwnd, target_title = best_matches[0][0], best_matches[0][1]
    total_found = len(candidates)

    try:
        win32gui.PostMessage(target_hwnd, win32con.WM_CLOSE, 0, 0)
    except Exception as e:
        return f"ошибка закрытия: {e}"

    if total_found > 1:
        return f"Нашла {total_found} окон «{target_title}», закрыла активное"
    return f"Закрыла {target_title}"


def remember_app(pair: str) -> str:
    if "=" not in pair:
        return "формат remember_app:имя=путь"
    name, path = pair.split("=", 1)
    apps = _load_apps()
    apps[name.strip().lower()] = path.strip()
    _save_apps(apps)
    return f"запомнил {name.strip()}"


# ── громкость ───────────────────────────────────────────────────────
def _volume_iface():
    import comtypes
    try:
        comtypes.CoInitialize()
    except Exception:
        pass
    from ctypes import POINTER, cast

    from comtypes import CLSCTX_ALL
    from pycaw.pycaw import AudioUtilities, IAudioEndpointVolume
    speakers = AudioUtilities.GetSpeakers()
    dev      = getattr(speakers, "_dev", speakers)   # новые pycaw оборачивают IMMDevice
    iface    = dev.Activate(IAudioEndpointVolume._iid_, CLSCTX_ALL, None)
    return cast(iface, POINTER(IAudioEndpointVolume))


def set_volume(percent: int) -> str:
    try:
        _volume_iface().SetMasterVolumeLevelScalar(max(0, min(100, percent)) / 100.0, None)
        return f"громкость {percent}%"
    except Exception as e:
        return f"громкость недоступна: {e}"


def nudge_volume(delta: int) -> str:
    try:
        vol = _volume_iface()
        new = max(0, min(100, int(vol.GetMasterVolumeLevelScalar() * 100) + delta))
        vol.SetMasterVolumeLevelScalar(new / 100.0, None)
        return f"громкость {new}%"
    except Exception as e:
        return f"громкость недоступна: {e}"


# ── медиа ───────────────────────────────────────────────────────────
def media_key(kind: str) -> str:
    if kind not in ("play_pause", "next", "prev"):
        return "неизвестная медиа-команда"
    try:
        get_platform().media_key(kind)
        return f"медиа: {kind}"
    except Exception as e:
        return f"медиа недоступно: {e}"


# ── диктовка / скриншот / youtube ───────────────────────────────────
def dictate(text: str) -> str:
    if not (pyperclip and pyautogui):
        return "диктовка недоступна"
    try:
        pyperclip.copy(text)
        time.sleep(0.05)
        pyautogui.hotkey("ctrl", "v")
        return "вставила текст"
    except Exception as e:
        return f"диктовка недоступна: {e}"


def _fit_for_vision(img):
    """Ужимает скриншот по длинной стороне до config.SCREENSHOT_MAX_SIDE.

    Кадр читает Gemini Vision, а не человек: промпты просят общее описание
    (что на экране, игра или нет, чем занят человек), а название активного
    окна передаётся текстом рядом с картинкой. Поэтому мелкий текст не нужен,
    а вес кадра нужен: 2К в полном разрешении — до ~2.6 МБ base64 в одном
    WS-кадре, и пока он не дописан, голосовые команды ждут в очереди.

    Увеличивать не умеем: экран меньше лимита возвращаем как есть.
    """
    long_side = max(img.width, img.height)
    if long_side <= config.SCREENSHOT_MAX_SIDE:
        return img
    scale = config.SCREENSHOT_MAX_SIDE / long_side
    size  = (max(1, round(img.width * scale)), max(1, round(img.height * scale)))
    # Image.LANCZOS — не Image.Resampling.LANCZOS: pillow в requirements.txt
    # без версии, а Image.Resampling появился только в 9.1.
    return img.resize(size, Image.LANCZOS)


def take_screenshot() -> str | None:
    if not ImageGrab:
        return None
    try:
        from desktop.core import screens
        img = screens.grab(ImageGrab.grab).convert("RGB")
        view = _fit_for_vision(img)
        screens.note_shot_size(view.width, view.height)
        buf = io.BytesIO()
        view.save(buf, format="JPEG", quality=config.SCREENSHOT_QUALITY)
        raw = buf.getvalue()
        log.info(
            f"screenshot: {img.width}x{img.height} -> {view.width}x{view.height}, "
            f"JPEG {len(raw) / 1024:.0f} КиБ, base64 {len(raw) * 4 / 3 / 1024:.0f} КиБ"
        )
        return base64.b64encode(raw).decode()
    except Exception as e:
        now = time.time()
        if now - getattr(take_screenshot, "_last_err", 0) > 30.0:
            take_screenshot._last_err = now
            # Сбой захвата — ошибка (ERROR), но не чаще раза в 30 с: без
            # ограничения цикл снимков заливал лог.
            log.error(f"screenshot unavailable: {e}")
        return None


def open_youtube(query: str) -> str:
    from desktop.core.browser import open_youtube_active
    url = f"https://www.youtube.com/results?search_query={quote(query)}"
    return open_youtube_active(url)


# ── маршрутизация команд ────────────────────────────────────────────
def execute_command(action: str) -> dict:
    verb, _, arg = action.partition(":")
    verb = verb.strip()
    if verb == "open_app":      return {"result": open_app(arg)}
    if verb == "switch_to_app":
        r = switch_to_app(arg)
        return {**r, "result": r.get("detail", "")}
    if verb == "rescan_apps":
        scan_apps(force=True)
        return {"result": "пересканировала приложения"}
    if verb == "open_file":     return {"result": open_file(arg)}
    if verb == "close_window":
        # «Закрой браузер»: окно ищется по процессу и классу (chrome, msedge, opera, brave…),
        # а не по слову «браузер» в заголовке — его там нет.
        if arg.strip().lower() in ("браузер", "browser"):
            return {"result": close_browser()}
        return {"result": close_window(arg)}
    if verb == "remember_app":  return {"result": remember_app(arg)}
    if verb == "open_url":
        webbrowser.open(arg); return {"result": f"открыл {arg}"}
    if verb == "open_youtube_url":
        from desktop.core.browser import open_youtube_active
        return {"result": open_youtube_active(arg)}
    if verb in ("open_youtube", "youtube", "youtube_playlist"):
        return {"result": open_youtube(arg)}
    if verb == "volume":        return {"result": set_volume(int(arg or 50))}
    if verb == "volume_up":     return {"result": nudge_volume(int(arg or 20))}
    if verb == "volume_down":   return {"result": nudge_volume(-int(arg or 20))}
    # YouTube хоткеи плеера
    if verb and verb.startswith("youtube_") and verb not in ("youtube_search", "youtube_channel", "youtube_playlist"):
        from desktop.core.browser import youtube_player_cmd
        return {"result": youtube_player_cmd(verb)}

    if verb in ("sm", "scrap_mechanic"):
        from desktop.core.game_hud.telemetry.registry import get_telemetry_provider
        prov = get_telemetry_provider("scrapmechanic.exe")
        if not prov:
            return {"result": "Scrap Mechanic не найден или не запущен"}
        subcmd = arg.strip().lower()
        if subcmd in ("tp_bag", "tp_to_bag"):
            prov.tp_to_bag()
            return {"result": "телепортирую к вещам"}
        if subcmd in ("tp_elevator", "tp_to_elevator"):
            prov.tp_to_elevator()
            return {"result": "телепортирую к лифту"}
        if subcmd == "heal":
            prov.heal()
            return {"result": "показатели восстановлены"}
        if subcmd in ("godmode_on", "god_on"):
            prov.godmode(True)
            return {"result": "бессмертие включено"}
        if subcmd in ("godmode_off", "god_off"):
            prov.godmode(False)
            return {"result": "бессмертие выключено"}
        if subcmd in ("kill_bots", "kill_nearby_bots"):
            prov.kill_nearby_bots()
            return {"result": "зачищаю роботов рядом"}
        if subcmd in ("nav_bag", "where_bag"):
            st = prov.get_state()
            nav = st.metrics.get("bag_nav", "") if st else ""
            return {"result": f"Рюкзак: {nav}" if nav else "нет информации о вещах"}
        if subcmd in ("nav_elevator", "where_elevator"):
            st = prov.get_state()
            nav = st.metrics.get("elevator_nav", "") if st else ""
            return {"result": f"Лифт: {nav}" if nav else "нет информации о лифте"}
        if subcmd.startswith("chat:"):
            chat_arg = arg.strip()[5:].strip()
            ok = prov.send_chat_command(chat_arg)
            return {"result": f"отправлена команда в чат: {chat_arg}" if ok else "ошибка отправки в чат"}
        return {"result": f"неизвестная команда Scrap Mechanic: {arg}"}

    if verb == "snowrunner":
        from desktop.core.snowrunner import dispatch_action
        subcmd, _, subarg = arg.partition(":")
        ok, detail = dispatch_action(subcmd, subarg)
        return {"ok": ok, "result": detail}

    if verb == "music":
        from desktop.core.browser import (
            music_album,
            music_artist,
            music_liked,
            music_mute,
            music_next,
            music_open,
            music_open_and_find,
            music_play_pause,
            music_playlist,
            music_podcasts,
            music_prev,
            music_track,
            music_volume_down,
            music_volume_up,
            music_wave,
        )
        if arg in ("pause", "play"):
            from desktop.core import yamusic_app
            ok = yamusic_app.pause() if arg == "pause" else yamusic_app.play()
            return {"ok": ok, "result": arg if ok else "нет активного плеера"}
        if arg == "play_pause":    return {"result": music_play_pause()}
        if arg == "next":          return {"result": music_next()}
        if arg == "prev":          return {"result": music_prev()}
        if arg == "open":          return {"result": music_open()}
        if arg == "wave":          return {"result": music_wave()}
        if arg == "like":
            from desktop.core.music import like_current
            return {"result": like_current()}
        if arg == "dislike":
            from desktop.core.music import dislike_current
            return {"result": dislike_current()}
        if arg == "volume_up":     return {"result": music_volume_up()}
        if arg == "volume_down":   return {"result": music_volume_down()}
        if arg == "mute":          return {"result": music_mute()}
        if arg == "liked":         return {"result": music_liked()}
        if arg == "podcasts":      return {"result": music_podcasts()}
        if arg.startswith("track:"):    return {"result": music_open_and_find(arg[6:])}
        if arg.startswith("artist:"):   return {"result": music_artist(arg[7:])}
        if arg.startswith("album:"):    return {"result": music_album(arg[6:])}
        if arg.startswith("playlist:"): return {"result": music_playlist(arg[9:])}
        return {"result": f"неизвестная музыкальная команда: {arg}"}

    if verb == "browser":
        # Приоритет — расширение браузера (точнее и надёжнее хоткеев)
        import logging as _log2
        import sys as _sys
        _ext = _sys.modules.get("desktop.core.extension_server")
        _log2.getLogger("sakura.hands").info(f"[browser] ext={_ext is not None} connected={_ext.is_connected() if _ext else False} arg={arg!r}")
        if _ext and _ext.is_connected():
            import asyncio as _aio
            # Маппинг browser:arg → ext action
            _ext_map = {
                "tab_new":    ("tab_new",    ""),
                "tab_close":  ("tab_close",  ""),
                "tab_dup":    ("tab_dup",    ""),
                "tab_next":   ("tab_next",   ""),
                "tab_prev":   ("tab_prev",   ""),
                "back":       ("go_back",    ""),
                "forward":    ("go_forward", ""),
                "reload":     ("tab_reload", ""),
                "tab_reload": ("tab_reload", ""),
                "scroll_down":("page_scroll","down"),
                "scroll_up":  ("page_scroll","up"),
            }
            if arg in _ext_map:
                ext_action, ext_arg = _ext_map[arg]
            elif arg.startswith("url:"):
                ext_action, ext_arg = "navigate", arg[4:]
            elif arg.startswith("search:"):
                ext_action, ext_arg = "search_google", arg[7:]
            elif arg.startswith("switch:"):
                ext_action, ext_arg = "tab_switch", arg[7:]
            elif arg.startswith("zoom:"):
                z = arg[5:]
                ext_action = "zoom_in" if z == "in" else ("zoom_out" if z == "out" else "zoom_reset")
                ext_arg = ""
            elif arg.startswith("click:"):
                ext_action, ext_arg = "page_click", arg[6:]
            else:
                ext_action, ext_arg = None, None

            if ext_action:
                try:
                    agent_loop = getattr(_ext, '_agent_loop', None)
                    _log2.getLogger("sakura.hands").info(f"[browser] agent_loop={agent_loop}")
                    if agent_loop is None:
                        raise RuntimeError("agent loop не установлен")
                    fut    = _aio.run_coroutine_threadsafe(_ext.send_command(ext_action, ext_arg), agent_loop)
                    result = fut.result(timeout=5.0)
                    _log2.getLogger("sakura.hands").info(f"[browser] ext result: {result}")
                    # Ошибка расширения — не «ok»: текст ошибки уходит дальше и даёт status=failed.
                    if result.get("ok") is False or result.get("error"):
                        return {"result": f"расширение не выполнило {ext_action}: {result.get('error') or 'ошибка'}"}
                    return {"result": result.get("result") or f"выполнено: {ext_action}"}
                except Exception as _e:
                    _log2.getLogger("sakura.hands").error(f"[browser] ext error: {_e}")

        # Fallback — хоткеи через браузер
        from desktop.core.browser import (
            browser_back,
            browser_forward,
            browser_open_url,
            browser_reload,
            browser_scroll_down,
            browser_scroll_up,
            browser_search,
            browser_tab_close,
            browser_tab_dup,
            browser_tab_new,
            browser_tab_next,
            browser_tab_prev,
        )
        if arg == "tab_new":     return {"result": browser_tab_new()}
        if arg == "tab_close":   return {"result": browser_tab_close()}
        if arg == "tab_dup":     return {"result": browser_tab_dup()}
        if arg == "tab_next":    return {"result": browser_tab_next()}
        if arg == "tab_prev":    return {"result": browser_tab_prev()}
        if arg == "back":        return {"result": browser_back()}
        if arg == "forward":     return {"result": browser_forward()}
        # tab_reload — каноническое имя (browser.tab_reload); без расширения тоже работает.
        if arg in ("reload", "tab_reload"): return {"result": browser_reload()}
        if arg == "scroll_down": return {"result": browser_scroll_down()}
        if arg == "scroll_up":   return {"result": browser_scroll_up()}
        if arg.startswith("url:"):    return {"result": browser_open_url(arg[4:])}
        if arg.startswith("search:"): return {"result": browser_search(arg[7:])}
        return {"result": f"неизвестная команда браузера: {arg}"}

    if verb == "screenshot":    return {"screenshot": take_screenshot()}
    if verb == "dictate":       return {"result": dictate(arg)}

    # Системные команды
    if verb == "system":
        # Подтверждение выключения уже получено на сервере (_pending_system в
        # modules/ws_handlers.py) — платформа выполняет сразу.
        delay = config.SHUTDOWN_DELAY_S
        done = {"lock": "заблокировано", "shutdown": f"выключение через {delay} с" if delay else "выключаю",
                "restart": f"перезагрузка через {delay} с" if delay else "перезагружаю", "shutdown_cancel": "выключение отменено",
                "sleep": "уходим в сон"}
        if arg not in done:
            return {"result": f"неизвестная системная команда: {arg}"}
        get_platform().power(arg)
        return {"result": done[arg]}

    # Клипирование (Capri Clips)
    if verb in ("clip", "clip_that"):
        from desktop.core.features import get_clip_buffer
        dur = int(arg) if arg and arg.isdigit() else 30
        path = get_clip_buffer().save_clip(dur)
        return {"result": f"клип сохранён: {path}" if path else "не удалось сохранить клип"}

    # Экранные чернила (Capri Ink)
    if verb in ("ink", "draw_ink"):
        from desktop.core.features import get_ink_manager
        get_ink_manager().draw(arg)
        return {"result": "нарисовала на экране"}
    if verb == "clear_ink":
        from desktop.core.features import get_ink_manager
        get_ink_manager().clear()
        return {"result": "стёрла рисунок"}

    # Дозор экрана (Capri Lookout)
    if verb in ("lookout", "watch_for"):
        from desktop.core.features import get_lookout_engine
        wid = get_lookout_engine().add_watch(arg)
        return {"result": f"слежу за экраном #{wid}: {arg}"}
    if verb == "stop_watch":
        from desktop.core.features import get_lookout_engine
        get_lookout_engine().remove_watch(arg)
        return {"result": "перестала следить за экраном"}

    # Режим звонков (Capri Call Mode)
    if verb == "call_mode":
        from desktop.core.features import get_call_mode_manager
        if arg in ("on", "start"):
            get_call_mode_manager().enable()
            return {"result": "режим звонков включен"}
        elif arg in ("off", "stop"):
            get_call_mode_manager().disable()
            return {"result": "режим звонков выключен"}

    # Совместный просмотр (Capri Watch Along)
    if verb == "watch_along":
        from desktop.core.features import get_watch_along_manager
        if arg in ("off", "stop"):
            get_watch_along_manager().stop()
            return {"result": "совместный просмотр остановлен"}
        get_watch_along_manager().start(arg)
        return {"result": f"смотрю с тобой {arg}" if arg else "смотрю с тобой экран"}

    # Статус кодинг-агента (Capri Husk / Antigravity)
    if verb in ("husk", "husk_status", "agent_status"):
        from desktop.core.features import get_husk_manager
        return {"result": get_husk_manager().stats.format_progress()}

    return {"result": f"неизвестная команда: {action}"}


# ── Новые примитивы (этап 4) ──────────────────────────────────────────

_ALLOWED_KEYS = frozenset({
    "ctrl", "alt", "shift", "win", "windows", "enter", "esc", "escape",
    "tab", "space", "backspace", "delete", "insert", "home", "end",
    "pageup", "pagedown", "up", "down", "left", "right",
    *(f"f{i}" for i in range(1, 25)),
    *"abcdefghijklmnopqrstuvwxyz0123456789",
})

def hotkey(combo: str) -> dict:
    """Нажать комбинацию клавиш (ctrl+shift+esc и т.д.)."""
    if not pyautogui:
        return {"ok": False, "detail": "pyautogui недоступен"}
    keys = [k.strip().lower() for k in combo.split("+")]
    if not keys:
        return {"ok": False, "detail": "пустая комбинация"}
    for k in keys:
        if k not in _ALLOWED_KEYS:
            return {"ok": False, "detail": f"неизвестная клавиша: {k}"}
    try:
        pyautogui.hotkey(*keys)
        return {"ok": True, "detail": f"нажала {combo}"}
    except Exception as e:
        return {"ok": False, "detail": f"ошибка хоткея: {e}"}


_TYPE_TEXT_MAX = 2000


def type_text(text: str) -> dict:
    """Напечатать текст в активное окно через буфер обмена + Ctrl+V."""
    if not (pyperclip and pyautogui):
        return {"ok": False, "detail": "pyperclip/pyautogui недоступны"}
    if len(text) > _TYPE_TEXT_MAX:
        return {"ok": False, "detail": f"текст слишком длинный ({len(text)} > {_TYPE_TEXT_MAX})"}
    try:
        pyperclip.copy(text)
        time.sleep(0.05)
        pyautogui.hotkey("ctrl", "v")
        return {"ok": True, "detail": f"напечатала {len(text)} символов"}
    except Exception as e:
        return {"ok": False, "detail": f"ошибка вставки: {e}"}


def _activate_hwnd(hwnd) -> bool:
    """Вывести окно вперёд с обходом блокировки переднего плана Windows."""
    return get_platform().activate_window_handle(hwnd)


def _hwnds_for_pids(pids: set[int]) -> list[tuple[int, str]]:
    """Видимые главные окна для заданных PID (не всплывающие)."""
    if not win32gui or not pids:
        return []
    import win32process
    found: list[tuple[int, str]] = []

    def _cb(hwnd, _):
        try:
            if not win32gui.IsWindowVisible(hwnd):
                return
            try:
                _, pid = win32process.GetWindowThreadProcessId(hwnd)
            except Exception:
                return
            if pid not in pids:
                return
            title = win32gui.GetWindowText(hwnd)
            if not title:
                return
            try:
                import win32con as _wc
                style = win32gui.GetWindowLong(hwnd, _wc.GWL_STYLE)
                if (style & _wc.WS_POPUP) and not (style & _wc.WS_CAPTION):
                    return
                if win32gui.GetParent(hwnd):
                    return
            except Exception:
                pass
            found.append((hwnd, title))
        except Exception:
            pass

    try:
        win32gui.EnumWindows(_cb, None)
    except Exception:
        pass
    return found


def _resolve_exe_names(name: str) -> tuple[str, str, set[str]]:
    """Разговорное имя → (real_key, target, кандидаты .exe).

    Использует тот же _resolve_target_with_name, что и open_app:
    русские имена («дискорд») резолвятся в латинские записи кэша
    («discord»), заголовки окон с меняющимся текстом (браузер)
    вообще не участвуют в поиске.
    """
    resolved = _resolve_target_with_name(name)
    if resolved is None:
        return ("", "", set())
    real_key, target = resolved
    names: set[str] = set()
    base = (real_key or "").strip().lower()
    if base:
        names.add(base)
        names.add(base + ".exe")
    low = (target or "").lower()
    if not low.startswith(_URI_SCHEMES):
        try:
            stem = os.path.splitext(os.path.basename(target.strip().strip('"')))[0].lower()
            if stem:
                names.add(stem)
                names.add(stem + ".exe")
        except Exception:
            pass
    return (real_key, target, {n for n in names if n})


def _pids_by_exe_names(exe_names: set[str]) -> set[int]:
    """PID процессов, чьи исполняемые файлы совпадают с exe_names (tasklist)."""
    pids: set[int] = set()
    if not exe_names:
        return pids
    wanted = {n.lower() for n in exe_names}
    try:
        import csv as _csv
        import io as _io
        out = subprocess.run(
            ["tasklist", "/FO", "CSV", "/NH"],
            capture_output=True, timeout=10, check=False,
        )
        text = (out.stdout or b"").decode("utf-8", "replace")
        for row in _csv.reader(_io.StringIO(text)):
            if len(row) < 2:
                continue
            img, pid_s = row[0].strip().lower(), row[1].strip()
            if img in wanted:
                try:
                    pids.add(int(pid_s))
                except ValueError:
                    pass
    except Exception as e:
        log.debug(f"tasklist: {e}")
    return pids


def switch_to_app(name: str) -> dict:
    """Открыть или переключиться: запущен -> окно вперёд, нет -> запуск."""
    query = name.strip()
    if not query:
        return {"ok": False, "detail": "пустое имя приложения"}
    _ensure_app_cache()
    if not _app_cache:
        log.info("app_cache пуст, выполняю ленивую инициализацию...")
        scan_apps()
    real_key, target, exe_names = _resolve_exe_names(query)
    if not real_key:
        return {"ok": False, "detail": f"не нашла приложение '{query}'"}
    pretty = _pretty_app_name(real_key)
    pids = _pids_by_exe_names(exe_names)
    if pids and win32gui:
        wins = _hwnds_for_pids(pids)
        if wins:
            hwnd, title = wins[0]
            if _activate_hwnd(hwnd):
                return {"ok": True, "detail": f"переключилась: {title}"}
            return {"ok": False,
                    "detail": f"окно найдено ({title}), не удалось вывести вперёд"}
    if _launch(target):
        return {"ok": True, "detail": _launched_text(pretty, target, "открыла")}
    return {"ok": False, "detail": f"не удалось запустить {pretty}"}


def focus_window(name: str) -> dict:
    """Для обратной совместимости: открыть или переключиться (см. switch_to_app)."""
    return switch_to_app(name)


_POWERSHELL_BLOCKLIST = (
    "remove-item -recurse", "remove-item -r",
    "format-", "rd /s", "rd /s /q",
    "del /f /s /q", "del /s /q",
    "stop-computer", "restart-computer",
    "set-executionpolicy", "invoke-webrequest", "iwr ",
    "curl ", "invoke-expression", "iex ",
    "new-service", "schtasks", "reg add", "reg delete",
)


_POWERSHELL_WHITELIST = frozenset({
    "get-date",
    "hostname",
    "whoami",
    "$psversiontable.psversion",
})
_PS_META_RE = re.compile(r"[;|&><`\r\n]|\$\(")


def powershell(cmd: str) -> dict:
    """Выполнить команду в PowerShell (произвольные команды отключены по умолчанию)."""
    raw = (cmd or "").strip()
    if not raw:
        return {"ok": False, "detail": "пустая команда PowerShell"}
    cmd_stripped = raw.lower()
    for blocked in _POWERSHELL_BLOCKLIST:
        if blocked in cmd_stripped:
            return {"ok": False, "detail": f"заблокировано стоп-листом: содержит «{blocked.strip()}»"}
    if os.getenv("SAKURA_ALLOW_RAW_POWERSHELL", "") != "1":
        normalized = " ".join(cmd_stripped.split())
        if _PS_META_RE.search(raw) or normalized not in _POWERSHELL_WHITELIST:
            return {
                "ok": False,
                "detail": "произвольный PowerShell отключён по умолчанию (только безопасный whitelist)",
            }
    try:
        r = subprocess.run(
            ["powershell", "-NoProfile", "-Command", cmd],
            capture_output=True, timeout=15,
        )
        output = (r.stdout or b"").decode("utf-8", "replace") + (r.stderr or b"").decode("utf-8", "replace")
        detail = output[-300:] if len(output) > 300 else output
        ok = r.returncode == 0
        return {"ok": ok, "detail": detail.strip() or ("выполнено" if ok else "ошибка")}
    except subprocess.TimeoutExpired:
        return {"ok": False, "detail": "таймаут 15 секунд"}
    except Exception as e:
        return {"ok": False, "detail": f"ошибка: {e}"}


# ── Command Registry Integration ──────────────────────────────────────

def match_voice_command(text: str, lang: str = "ru") -> dict | None:
    """Match a voice command against the command registry.

    Returns {"action": str, "args": str, "confidence": float} or None.
    This can be used by the VPS to pre-process commands before sending.
    """
    registry = get_command_registry()
    result = registry.match(text, lang)
    if result:
        return {
            "action": result.action,
            "args": result.args,
            "confidence": result.confidence,
            "command_id": result.command.id,
            "slots": result.slots,
        }
    return None


def get_capabilities() -> list[str]:
    """Return list of capabilities this agent supports."""
    caps = []
    if sd:
        caps.append("voice")
    if sd:
        caps.append("tts")
    if ImageGrab:
        caps.append("screenshot")
    if win32gui:
        caps.extend(["apps", "browser", "music", "system"])
    if pyperclip and pyautogui:
        caps.append("dictate")
    return caps
