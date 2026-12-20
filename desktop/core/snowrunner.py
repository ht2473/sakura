"""desktop.core.snowrunner — штурман и второй пилот Сакуры для SnowRunner.

Возможности без вмешательства в память процесса (безопасно для коопа):
  1. Голосовое управление грузовиком через аппаратные ScanCodes (SendInput):
     полный привод (E), дифференциал (Q), ручник (Space), двигатель (B),
     быстрая лебёдка (F), отцепить лебёдку (R), фары (L), сигнал (G),
     функции (V), карта (M), камера (1), переключение передач (Shift + стрелки).
  2. Плавный аналоговый круиз-контроль (опционально через vgamepad + ViGEmBus).
  3. Чтение и бэкап сохранений (CompleteSave.cfg / .dat): деньги, ранг,
     регион, машины в гараже и на картах, выполненные контракты.
  4. Мониторинг логов (ModMapError.txt, LegacyLog.txt) на ошибки модов/карт.
  5. Отрисовка маршрута и точек лебёдки в открытом мире и на карте
     поверх игры через Screen Ink (ink.py).
"""

from __future__ import annotations

import glob
import json
import logging
import os
import re
import shutil
import time
from datetime import datetime
from pathlib import Path
from typing import Any, Callable, Optional

log = logging.getLogger("sakura.snowrunner")

# Стандартная раскладка SnowRunner (ПК)
DEFAULT_KEYBINDS: dict[str, tuple[str, ...]] = {
    "awd": ("e",),
    "diff": ("q",),
    "handbrake": ("space",),
    "engine": ("b",),
    "winch_quick": ("f",),
    "winch_release": ("r",),
    "lights": ("l",),
    "horn": ("g",),
    "functions": ("v",),
    "map": ("m",),
    "camera": ("1",),
    "gear_shift": ("lshift",),
    "gear_auto": ("lshift", "right"),
    "gear_low": ("lshift", "left"),
    "gear_high": ("lshift", "up"),
    "gear_reverse": ("lshift", "down"),
}

ACTION_DESCRIPTIONS: dict[str, str] = {
    "awd": "Переключила полный привод.",
    "diff": "Переключила блокировку дифференциала.",
    "handbrake": "Переключила ручник.",
    "engine": "Переключила двигатель.",
    "winch_quick": "Цепляю быструю лебёдку.",
    "winch_release": "Отцепила лебёдку.",
    "lights": "Переключила фары.",
    "horn": "Бибикнула.",
    "functions": "Открыла меню функций.",
    "map": "Переключила карту.",
    "camera": "Переключила камеру.",
    "gear_shift": "Переключила передачу.",
    "gear_auto": "Ставлю коробку на автомат.",
    "gear_low": "Включаю пониженную передачу.",
    "gear_high": "Включаю повышенную передачу.",
    "gear_reverse": "Ставлю заднюю передачу.",
}

# ── Аппаратный ввод клавиш (через desktop.core.platform.windows) ─────

def send_game_keys(keys: tuple[str, ...], *, hold_s: float = 0.09) -> bool:
    """Нажать одну клавишу или аккорд (например lshift+left) через ScanCodes."""
    if not keys or os.name != "nt":
        return False
    try:
        from desktop.core.platform.windows import send_scancode_keys
        return send_scancode_keys(keys, hold_s=hold_s)
    except Exception as e:
        log.error("[snowrunner] ошибка отправки клавиш: %s", e)
        return False


# ── Плавный круиз-контроль (опционально vgamepad / ViGEmBus) ─────────

class CruiseController:
    """Аналоговый круиз-контроль через виртуальный Xbox 360 геймпад (vgamepad)."""

    def __init__(self):
        self._pad = None
        self._throttle: int = 0

    @property
    def active(self) -> bool:
        return self._throttle > 0

    @property
    def throttle_pct(self) -> int:
        return self._throttle

    def _ensure_pad(self) -> tuple[bool, str]:
        if self._pad is not None:
            return True, ""
        try:
            import vgamepad as vg  # type: ignore
            self._pad = vg.VX360Gamepad()
            return True, ""
        except Exception as e:
            return False, (
                "Не удалось включить круиз-контроль: нужны библиотека vgamepad и драйвер ViGEmBus "
                f"({type(e).__name__})."
            )

    def set_throttle(self, pct: int) -> tuple[bool, str]:
        pct = max(0, min(100, int(pct)))
        if pct == 0:
            return self.stop()
        ok, err = self._ensure_pad()
        if not ok:
            return False, err
        try:
            self._pad.right_trigger_float(value_float=pct / 100.0)
            self._pad.update()
            self._throttle = pct
            return True, f"Держу ровный газ {pct}%."
        except Exception as e:
            return False, f"Не удалось удержать газ: {e}"

    def stop(self) -> tuple[bool, str]:
        self._throttle = 0
        if self._pad is None:
            return True, "Круиз-контроль выключен."
        try:
            self._pad.right_trigger_float(value_float=0.0)
            self._pad.update()
            return True, "Сбросила круиз-контроль."
        except Exception as e:
            return False, f"Ошибка сброса круиза: {e}"


_cruise = CruiseController()


# ── Чтение и бэкап сохранений SnowRunner ─────────────────────────────

def _default_save_roots() -> list[Path]:
    roots: list[Path] = []
    docs = (
        Path(os.environ.get("USERPROFILE", str(Path.home())))
        / "Documents"
        / "My Games"
        / "SnowRunner"
        / "base"
        / "storage"
    )
    if docs.is_dir():
        roots.append(docs)
    for pf in (
        os.environ.get("ProgramFiles(x86)", r"C:\Program Files (x86)"),
        os.environ.get("ProgramFiles", r"C:\Program Files"),
    ):
        if not pf:
            continue
        ud = Path(pf) / "Steam" / "userdata"
        if ud.is_dir():
            for match in glob.glob(str(ud / "*" / "1465360" / "remote")):
                p = Path(match)
                if p.is_dir():
                    roots.append(p)
    return roots


def find_save_files(search_roots: Optional[list[Path]] = None) -> list[Path]:
    """Находит файлы сохранений SnowRunner (CompleteSave*.cfg / CompleteSave*.dat)."""
    roots = search_roots if search_roots is not None else _default_save_roots()
    found: list[Path] = []
    for root in roots:
        root_p = Path(root)
        if not root_p.exists():
            continue
        for pattern in ("CompleteSave*.cfg", "CompleteSave*.dat"):
            for p in root_p.rglob(pattern):
                if p.is_file():
                    found.append(p)
    found.sort(key=lambda p: p.stat().st_mtime, reverse=True)
    return found


def _clean_truck_name(raw_id: str) -> str:
    name = re.sub(r"^(?:us|ru)_", "", (raw_id or "").strip(), flags=re.I)
    return name.replace("_", " ").strip().title() or raw_id


def _clean_level_name(raw_level: str) -> str:
    name = (raw_level or "").strip()
    name = re.sub(r"^level_[a-z]+_\d+_?", "", name, flags=re.I)
    return name.replace("_", " ").strip().title() or raw_level


def parse_save_bytes(raw: bytes) -> dict[str, Any]:
    """Парсит содержимое CompleteSave.cfg / .dat (удаляя хвостовой null-байт)."""
    text = raw.rstrip(b"\x00\r\n ").decode("utf-8", errors="replace")
    data = json.loads(text)
    if not isinstance(data, dict):
        raise ValueError("save root is not a JSON object")

    # Ищем главный узел CompleteSave или первый SslValue-контейнер
    root_val: dict[str, Any] = {}
    for k, v in data.items():
        if k.startswith("CompleteSave") and isinstance(v, dict):
            root_val = v.get("SslValue") or v
            break
    if not root_val:
        root_val = data.get("SslValue") or data

    profile = (root_val.get("persistentProfileData") or {})
    money = int(profile.get("money") or 0)
    xp = int(profile.get("experience") or 0)
    rank = int(profile.get("rank") or max(1, xp // 1000 + 1))

    garage_trucks: list[str] = []
    for item in (profile.get("trucksInGarage") or []):
        if isinstance(item, dict) and item.get("type"):
            garage_trucks.append(_clean_truck_name(str(item["type"])))

    owned = profile.get("ownedTrucks") or {}
    owned_count = sum(int(v) for v in owned.values() if isinstance(v, (int, float))) if isinstance(owned, dict) else 0

    finished = profile.get("finishedObjs") or []
    finished_count = len(finished) if isinstance(finished, list) else 0

    # Текущий уровень/регион и машины на карте
    last_level = str(root_val.get("lastLoadedLevel") or "")
    world_trucks: list[str] = []
    saved_cargo: dict[str, Any] = root_val.get("saveGameData") or root_val
    world_desc = saved_cargo.get("world") if isinstance(saved_cargo.get("world"), dict) else {}
    for t in (world_desc.get("trucks") or []):
        if isinstance(t, dict) and t.get("type"):
            world_trucks.append(_clean_truck_name(str(t["type"])))

    return {
        "money": money,
        "experience": xp,
        "rank": rank,
        "level_raw": last_level,
        "level": _clean_level_name(last_level) if last_level else "",
        "garage_trucks": garage_trucks,
        "world_trucks": world_trucks,
        "owned_count": owned_count or (len(garage_trucks) + len(world_trucks)),
        "finished_contracts": finished_count,
    }


def read_save_summary(search_roots: Optional[list[Path]] = None) -> tuple[bool, str, Optional[dict[str, Any]]]:
    """Возвращает (ok, человекочитаемое резюме, dict или None)."""
    saves = find_save_files(search_roots)
    if not saves:
        return False, "Не нашла файлов сохранения SnowRunner.", None
    latest = saves[0]
    try:
        info = parse_save_bytes(latest.read_bytes())
    except Exception as e:
        return False, f"Не смогла прочитать сохранение {latest.name}: {e}", None

    parts = [f"Баланс {info['money']:,} кредитов".replace(",", " ")]
    parts.append(f"ранг {info['rank']} ({info['experience']} опыта)")
    if info["level"]:
        parts.append(f"карта: {info['level']}")
    trucks_total = len(info["garage_trucks"]) + len(info["world_trucks"])
    if trucks_total:
        sample = (info["world_trucks"] + info["garage_trucks"])[:4]
        parts.append(f"техники: {trucks_total} ({', '.join(sample)})")
    elif info["owned_count"]:
        parts.append(f"в парке машин: {info['owned_count']}")
    if info["finished_contracts"]:
        parts.append(f"закрыто поручений: {info['finished_contracts']}")
    return True, "По сейву SnowRunner: " + "; ".join(parts) + ".", info


def backup_save(
    search_roots: Optional[list[Path]] = None,
    backup_root: Optional[Path] = None,
) -> tuple[bool, str]:
    """Копирует папку с последним сохранением в sakura_backups/YYYYMMDD_HHMMSS."""
    saves = find_save_files(search_roots)
    if not saves:
        return False, "Не нашла сохранений SnowRunner для бэкапа."
    src_dir = saves[0].parent
    if backup_root is None:
        backup_root = (
            Path(os.environ.get("USERPROFILE", str(Path.home())))
            / "Documents" / "My Games" / "SnowRunner" / "sakura_backups"
        )
    stamp = datetime.now().strftime("%Y%m%d_%H%M%S")
    dst = Path(backup_root) / stamp
    try:
        shutil.copytree(src_dir, dst, dirs_exist_ok=True)
        return True, f"Сохранила бэкап сейва SnowRunner в {dst}."
    except Exception as e:
        return False, f"Не получилось сделать бэкап: {e}"


# ── Чтение логов SnowRunner ──────────────────────────────────────────

def read_log_issues(logs_dir: Optional[Path] = None, max_lines: int = 80) -> tuple[bool, str]:
    """Проверяет ModMapError.txt и LegacyLog.txt на ошибки модов/карт."""
    if logs_dir is None:
        logs_dir = (
            Path(os.environ.get("USERPROFILE", str(Path.home())))
            / "Documents" / "My Games" / "SnowRunner" / "base" / "logs"
        )
    if not Path(logs_dir).is_dir():
        return False, "Папка логов SnowRunner не найдена."

    errors: list[str] = []
    for fname in ("ModMapError.txt", "LegacyLog.txt"):
        fp = Path(logs_dir) / fname
        if not fp.is_file():
            continue
        try:
            lines = fp.read_text(encoding="utf-8", errors="replace").splitlines()[-max_lines:]
            for line in lines:
                low = line.lower()
                if "error" in low or "failed" in low or "exception" in low:
                    clean = line.strip()
                    if clean and clean not in errors:
                        errors.append(clean[:140])
        except Exception:
            pass

    if not errors:
        return True, "В свежих логах SnowRunner ошибок модов и карт нет."
    tail = " | ".join(errors[-3:])
    return True, f"Нашла в логах {len(errors)} ошибок, последние: {tail}"


# ── Визуальные подсказки маршрута поверх открытого мира и карты (Ink) ──

def _target_canvas_size() -> tuple[int, int]:
    try:
        from desktop.core import screens
        b = screens.target()
        if b is not None:
            return b.width, b.height
    except Exception:
        pass
    return 1920, 1080


def _to_px(pt_yx: list[Any], w: int, h: int) -> tuple[float, float]:
    y_1000 = max(0.0, min(1000.0, float(pt_yx[0])))
    x_1000 = max(0.0, min(1000.0, float(pt_yx[1])))
    return round(x_1000 * w / 1000.0, 1), round(y_1000 * h / 1000.0, 1)


def build_route_ink_shapes(plan: dict[str, Any], width: int = 1920, height: int = 1080):
    """Преобразует JSON-план маршрута (координаты 0..1000 [y, x]) в список InkShape."""
    from desktop.core.ink import InkShape

    shapes: list[InkShape] = []

    # 1. Опасные зоны (грязь/яма/крен) — янтарные рамки
    for hz in (plan.get("hazards") or [])[:4]:
        if isinstance(hz, (list, tuple)) and len(hz) >= 4:
            x1, y1 = _to_px([hz[0], hz[1]], width, height)
            x2, y2 = _to_px([hz[2], hz[3]], width, height)
            shapes.append(InkShape(kind="box", points=[x1, y1, x2, y2], color="#FF9F1C", width=3.0))
            shapes.append(InkShape(kind="text", points=[x1, max(28.0, y1 - 8)], text="Яма/грязь", color="#FF9F1C"))

    # 2. Точки для лебёдки — неоново-розовые круги
    for idx, wp in enumerate((plan.get("winch_points") or [])[:3], start=1):
        if isinstance(wp, (list, tuple)) and len(wp) >= 2:
            cx, cy = _to_px(wp, width, height)
            r = max(24.0, min(width, height) * 0.028)
            shapes.append(InkShape(kind="circle", points=[cx - r, cy - r, cx + r, cy + r], color="#FF2A85", width=3.5))
            shapes.append(InkShape(kind="text", points=[cx + r + 8, cy + 6], text=f"Лебёдка {idx}", color="#FF2A85"))

    # 3. Траектория проезда — цепочка неоново-бирюзовых стрелок
    route_pts = [
        _to_px(pt, width, height)
        for pt in (plan.get("route_points") or [])[:6]
        if isinstance(pt, (list, tuple)) and len(pt) >= 2
    ]
    for i in range(len(route_pts) - 1):
        x1, y1 = route_pts[i]
        x2, y2 = route_pts[i + 1]
        shapes.append(InkShape(kind="arrow", points=[x1, y1, x2, y2], color="#00F5D4", width=4.5))
    if route_pts:
        lx, ly = route_pts[-1]
        shapes.append(InkShape(kind="text", points=[lx + 10, max(32.0, ly - 10)], text="Проезд", color="#00F5D4"))

    return shapes


def render_route_ink(plan_or_json: dict[str, Any] | str, duration: float = 14.0) -> tuple[bool, str]:
    """Отрисовывает маршрут проезда и точки лебёдки поверх игры через InkManager."""
    if isinstance(plan_or_json, str):
        try:
            plan = json.loads(plan_or_json)
        except Exception as e:
            return False, f"Ошибка разбора маршрута: {e}"
    elif isinstance(plan_or_json, dict):
        plan = plan_or_json
    else:
        return False, "Неверный формат плана маршрута."

    w, h = _target_canvas_size()
    shapes = build_route_ink_shapes(plan, w, h)
    if not shapes:
        return False, "На кадре не удалось выделить точки маршрута."

    try:
        from desktop.core import screens
        from desktop.core.features import get_ink_manager

        screens.note_shot_size(w, h)
        ink = get_ink_manager()
        ink.current_drawing.shapes = shapes
        ink.current_drawing.duration = duration
        ink.current_drawing.created_at = time.time()
        ink._dispatch()
        return True, f"Показала маршрут на экране ({len(shapes)} элементов)."
    except Exception as e:
        log.error("[snowrunner] ошибка отрисовки маршрута: %s", e)
        return False, f"Не удалось нарисовать маршрут: {e}"


# ── Единый диспетчер команд SnowRunner ───────────────────────────────

def dispatch_action(
    subcmd: str,
    arg: str = "",
    *,
    key_sender: Optional[Callable[[tuple[str, ...]], bool]] = None,
    keybinds: Optional[dict[str, tuple[str, ...]]] = None,
) -> tuple[bool, str]:
    """Исполняет локальную команду SnowRunner: клавиши, круиз, сейвы, логи, ink_route."""
    cmd = (subcmd or "").strip().lower()
    binds = keybinds or DEFAULT_KEYBINDS
    sender = key_sender or send_game_keys

    if cmd in binds:
        ok = sender(binds[cmd])
        if ok:
            return True, ACTION_DESCRIPTIONS.get(cmd, f"Выполнила {cmd}.")
        return False, "Не удалось отправить нажатие в игру."

    if cmd == "cruise":
        m = re.search(r"\d{1,3}", arg or "")
        pct = int(m.group(0)) if m else 40
        return _cruise.set_throttle(pct)

    if cmd in ("cruise_off", "cruise_stop"):
        return _cruise.stop()

    if cmd == "save_backup":
        return backup_save()

    if cmd == "status":
        ok_save, msg_save, _ = read_save_summary()
        ok_log, msg_log = read_log_issues()
        if ok_save and ok_log:
            return True, f"{msg_save} {msg_log}"
        return ok_save or ok_log, msg_save if ok_save else msg_log

    if cmd == "logs":
        return read_log_issues()

    if cmd == "ink_route":
        return render_route_ink(arg)

    return False, f"Неизвестная команда SnowRunner: {subcmd}"


def is_snowrunner_running() -> bool:
    """True если в системе запущен процесс SnowRunner.exe."""
    try:
        import psutil
        for p in psutil.process_iter(["name"]):
            name = (p.info.get("name") or "").lower()
            if "snowrunner" in name:
                return True
    except Exception:
        pass
    return False


# ── Быстрый локальный разбор голосовых команд за рулём ────────────────

_VOICE_RULES: list[tuple[re.Pattern[str], str, str]] = [
    (re.compile(r"\bполн\w*\s+привод\b|\bawd\b|\bпередок\b", re.I), "awd", ""),
    (re.compile(r"\bдифференциал\w*|\bблокировк\w*\s+диф|\bдифф\b", re.I), "diff", ""),
    (re.compile(r"\bручник\w*|\bручной\s+тормоз\b", re.I), "handbrake", ""),
    (
        re.compile(r"\b(?:завед\w*|заглуш\w*|выключ\w*|включ\w*|запуск\w*)\s+(?:двигател\w*|мотор\w*)\b", re.I),
        "engine",
        "",
    ),
    (re.compile(r"\b(?:отцеп\w*|отпуст\w*|сброс\w*|убер\w*)\s+леб[её]дк\w*", re.I), "winch_release", ""),
    (re.compile(r"\b(?:быстр\w*\s+)?(?:цепляй|кидай|хватай|врубай|тяни)?\s*леб[её]дк\w*", re.I), "winch_quick", ""),
    (
        re.compile(r"\b(?:включ\w*|выключ\w*|переключ\w*|дальний|ближний)?\s*фар[ыа]\b|\bсвет\s+в\s+игре\b", re.I),
        "lights",
        "",
    ),
    (re.compile(r"\bбибикн\w*|\bпосигнал\w*|\bгудок\b|\bсигнал\s+в\s+игре\b", re.I), "horn", ""),
    (re.compile(r"\bменю\s+функц\w*|\bоткрой\s+функц\w*", re.I), "functions", ""),
    (re.compile(r"\b(?:открой|закрой|покажи)\s+карт[уа]\s+(?:в\s+игре|игры|дорог)\b", re.I), "map", ""),
    (re.compile(r"\b(?:смени|переключи)\s+камер\w*|\bвид\s+из\s+кабин\w*", re.I), "camera", ""),
    (re.compile(r"\bпониженн\w*(?:\s+передач\w*)?\b", re.I), "gear_low", ""),
    (re.compile(r"\bповышенн\w*(?:\s+передач\w*)?\b", re.I), "gear_high", ""),
    (re.compile(r"\bзадн\w*\s+передач\w*\b|\bвключи\s+заднюю\b", re.I), "gear_reverse", ""),
    (re.compile(r"\bкоробк\w*\s+(?:на\s+)?автомат\b|\bпередач\w*\s+автомат\b", re.I), "gear_auto", ""),
    (re.compile(r"\b(?:выключи|отключи|сбрось|стоп)\s+круиз\w*", re.I), "cruise_off", ""),
    (re.compile(r"\b(?:круиз|держи\s+газ|ровный\s+газ)\b(?:\s+(\d{1,3}))?", re.I), "cruise", "arg"),
    (
        re.compile(r"\bбэкап\s+(?:сейв\w*|сохранен\w*)\s*(?:сноураннер\w*)?|\bсохрани\s+бэкап\s+сноураннер\w*", re.I),
        "save_backup",
        "",
    ),
    (re.compile(r"\b(?:статус|сейв|деньги|контракт\w*|машин\w*)\s+сноураннер\w*", re.I), "status", ""),
    (re.compile(r"\b(?:ошибк\w*\s+мод\w*|логи)\s+сноураннер\w*", re.I), "logs", ""),
]

# Запросы маршрута/лебёдки в открытом мире НЕ перехватываются локально — они идут на серверный Vision + Ink
_NAV_BYPASS_RE = re.compile(
    r"(?:где\s+(?:лучше\s+)?проехать|покажи\s+(?:где\s+проехать|проезд|маршрут|путь|дорогу)"
    r"|(?:куда|за\s+что)\b.*\b(?:ехать|рулить|леб[её]дк\w*)|как\s+объехать)",
    re.I,
)


def match_snowrunner_voice(text: str) -> Optional[tuple[str, str]]:
    """Распознаёт локальную команду SnowRunner из фразы или возвращает None."""
    clean = (text or "").strip()
    if not clean or _NAV_BYPASS_RE.search(clean):
        return None
    for pattern, action, arg_mode in _VOICE_RULES:
        m = pattern.search(clean)
        if m:
            arg = (m.group(1) or "") if (arg_mode == "arg" and m.lastindex) else ""
            return action, arg
    return None
