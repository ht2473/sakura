"""modules/guest_config.py — гибкие настройки общения Сакуры с другими.

Хранит глобальные правила поведения, пресеты ролей (guest / trusted / vip / himari)
и политику выбора API-ключа для всех разговоров не с Мастером.
"""

from __future__ import annotations

import copy
import json
import logging
import os
import tempfile
import threading
from typing import Any

log = logging.getLogger(__name__)

_LOCK = threading.RLock()

ROLES: tuple[str, ...] = ("guest", "trusted", "vip", "himari")

CHARACTER_MODES = {
    "sakura":    "Сакура (живой характер)",
    "soft":      "Мягкий и приветливый",
    "strict":    "Строгий и деловой",
    "sarcastic": "С лёгкой иронией",
}

FORMALITY_MODES = {
    "vy":     "на «вы»",
    "ty":     "на «ты»",
    "mirror": "как собеседник",
}

HUMOR_MODES = {
    "none":  "без шуток",
    "light": "лёгкий",
    "witty": "остроумный",
}

LENGTH_MODES = {
    "short":  "коротко (1–2 предл.)",
    "medium": "средне (2–4 предл.)",
    "full":   "развёрнуто",
}

MENTION_MASTER_MODES = {
    "never":   "не упоминать",
    "neutral": "нейтрально",
    "proud":   "с уважением/теплом",
}

FLIRT_POLICIES = {
    "cold_stop":     "сухо пресекать",
    "witty_deflect": "отшивать с иронией",
    "ignore":        "спокойно игнорировать",
}

NOTIFY_MODES = {
    "all":          "все + мнение",
    "short":        "кратко",
    "private_only": "только ЛС",
    "off":          "выкл",
}

API_KEY_MODES = {
    "tts":  "ключ голоса (TTS_API_KEY / GUEST_API_KEY)",
    "pool": "общий пул (GEMINI_KEYS)",
}

SEND_MODES = {
    "sakura":  "в стиле Сакуры",
    "literal": "дословно",
}

MASTER_INFO_MODES = {
    "none":  "нельзя",
    "basic": "минимум (без личного)",
}

WARMTH_LABELS = {
    -2: "холодно",
    -1: "сдержанно",
     0: "ровно",
     1: "тепло",
     2: "дружески",
}

HISTORY_LIMIT_CHOICES: tuple[int, ...] = (10, 20, 30, 40)
MAX_RULES_CHARS = 1500
MAX_ROLE_INSTR_CHARS = 800
MAX_FORBIDDEN_TOPICS = 25

DEFAULT_ROLE_PRESETS: dict[str, dict[str, Any]] = {
    "guest": {
        "tone": "живой, спокойный, с ровной дистанцией",
        "warmth": None,
        "formality": "default",
        "humor": "default",
        "length": "default",
        "can_share_master_info": "none",
        "instructions": "",
    },
    "trusted": {
        "tone": "тёплый, уважительный, чуть ближе",
        "warmth": 1,
        "formality": "default",
        "humor": "default",
        "length": "default",
        "can_share_master_info": "basic",
        "instructions": "",
    },
    "vip": {
        "tone": "дружеский, живой, открытый (в рамках верности Мастеру)",
        "warmth": 2,
        "formality": "ty",
        "humor": "witty",
        "length": "medium",
        "can_share_master_info": "basic",
        "instructions": "",
    },
    "himari": {
        "tone": "на равных, с живым интересом и лёгкой осторожностью",
        "warmth": 1,
        "formality": "ty",
        "humor": "light",
        "length": "medium",
        "can_share_master_info": "none",
        "instructions": "",
    },
}

DEFAULT_CONFIG: dict[str, Any] = {
    "enabled": True,
    "group_enabled": True,
    "private_enabled": True,
    "character_mode": "sakura",
    "default_warmth": 0,
    "default_formality": "vy",
    "humor": "light",
    "reply_length": "short",
    "emoji_allowed": False,
    "mention_master": "neutral",
    "flirt_policy": "witty_deflect",
    "notify_master": "all",
    "default_send_mode": "sakura",
    "send_confirm": False,
    "api_key_mode": "tts",
    "fallback_to_main_key": None,
    "history_limit": 20,
    "custom_rules": "",
    "forbidden_topics": [],
    "role_presets": copy.deepcopy(DEFAULT_ROLE_PRESETS),
}


def config_path() -> str:
    return os.getenv("GUEST_CONFIG_PATH", "memory/guest_config.json")


def _clamp_warmth(val: Any, default: int = 0) -> int:
    try:
        return max(-2, min(2, int(val)))
    except (TypeError, ValueError):
        return default


def _normalize(raw: dict | None) -> dict[str, Any]:
    cfg = copy.deepcopy(DEFAULT_CONFIG)
    if not isinstance(raw, dict):
        return cfg

    for bool_key in ("enabled", "group_enabled", "private_enabled", "emoji_allowed", "send_confirm"):
        if isinstance(raw.get(bool_key), bool):
            cfg[bool_key] = raw[bool_key]

    if raw.get("fallback_to_main_key") is None or isinstance(raw.get("fallback_to_main_key"), bool):
        cfg["fallback_to_main_key"] = raw.get("fallback_to_main_key")

    enum_fields = (
        ("character_mode", CHARACTER_MODES),
        ("default_formality", FORMALITY_MODES),
        ("humor", HUMOR_MODES),
        ("reply_length", LENGTH_MODES),
        ("mention_master", MENTION_MASTER_MODES),
        ("flirt_policy", FLIRT_POLICIES),
        ("notify_master", NOTIFY_MODES),
        ("default_send_mode", SEND_MODES),
        ("api_key_mode", API_KEY_MODES),
    )
    for key, allowed in enum_fields:
        v = raw.get(key)
        if isinstance(v, str) and v in allowed:
            cfg[key] = v

    if "default_warmth" in raw:
        cfg["default_warmth"] = _clamp_warmth(raw.get("default_warmth"), 0)

    if "history_limit" in raw:
        try:
            hl = int(raw["history_limit"])
            cfg["history_limit"] = max(4, min(40, hl))
        except (TypeError, ValueError):
            pass

    if isinstance(raw.get("custom_rules"), str):
        cfg["custom_rules"] = raw["custom_rules"].strip()[:MAX_RULES_CHARS]

    if isinstance(raw.get("forbidden_topics"), list):
        topics: list[str] = []
        seen: set[str] = set()
        for item in raw["forbidden_topics"]:
            s = " ".join(str(item).split()).strip()
            if s and s.lower() not in seen:
                seen.add(s.lower())
                topics.append(s[:80])
            if len(topics) >= MAX_FORBIDDEN_TOPICS:
                break
        cfg["forbidden_topics"] = topics

    raw_presets = raw.get("role_presets")
    if isinstance(raw_presets, dict):
        for role in ROLES:
            rp = raw_presets.get(role)
            if not isinstance(rp, dict):
                continue
            target = cfg["role_presets"][role]
            if isinstance(rp.get("tone"), str):
                target["tone"] = rp["tone"].strip()[:200]
            if rp.get("warmth") is None:
                target["warmth"] = None
            elif isinstance(rp.get("warmth"), (int, float, str)):
                target["warmth"] = _clamp_warmth(rp.get("warmth"), 0)
            if rp.get("formality") in (*FORMALITY_MODES, "default"):
                target["formality"] = rp["formality"]
            if rp.get("humor") in (*HUMOR_MODES, "default"):
                target["humor"] = rp["humor"]
            if rp.get("length") in (*LENGTH_MODES, "default"):
                target["length"] = rp["length"]
            if rp.get("can_share_master_info") in MASTER_INFO_MODES:
                target["can_share_master_info"] = rp["can_share_master_info"]
            if isinstance(rp.get("instructions"), str):
                target["instructions"] = rp["instructions"].strip()[:MAX_ROLE_INSTR_CHARS]

    return cfg


def load() -> dict[str, Any]:
    path = config_path()
    with _LOCK:
        if not os.path.exists(path):
            return copy.deepcopy(DEFAULT_CONFIG)
        try:
            with open(path, "r", encoding="utf-8") as f:
                data = json.load(f)
            return _normalize(data)
        except Exception as e:
            log.warning("[guest_config] не удалось прочитать %s: %s", path, type(e).__name__)
            return copy.deepcopy(DEFAULT_CONFIG)


def save(cfg: dict[str, Any]) -> dict[str, Any]:
    clean = _normalize(cfg)
    path = config_path()
    with _LOCK:
        parent = os.path.dirname(os.path.abspath(path)) or "."
        os.makedirs(parent, exist_ok=True)
        fd, tmp = tempfile.mkstemp(prefix=".guest_cfg_", suffix=".tmp", dir=parent)
        try:
            with os.fdopen(fd, "w", encoding="utf-8") as f:
                json.dump(clean, f, ensure_ascii=False, indent=2)
                f.flush()
                os.fsync(f.fileno())
            os.replace(tmp, path)
        except Exception:
            try:
                if os.path.exists(tmp):
                    os.unlink(tmp)
            except OSError:
                pass
            raise
    return clean


def update(**changes: Any) -> dict[str, Any]:
    with _LOCK:
        cfg = load()
        cfg.update(changes)
        return save(cfg)


def update_role_preset(role: str, **changes: Any) -> dict[str, Any]:
    if role not in ROLES:
        raise ValueError(f"неизвестная роль: {role!r}")
    with _LOCK:
        cfg = load()
        cfg["role_presets"][role].update(changes)
        return save(cfg)


def reset_role_preset(role: str) -> dict[str, Any]:
    if role not in ROLES:
        raise ValueError(f"неизвестная роль: {role!r}")
    with _LOCK:
        cfg = load()
        cfg["role_presets"][role] = copy.deepcopy(DEFAULT_ROLE_PRESETS[role])
        return save(cfg)


def reset_all() -> dict[str, Any]:
    return save(copy.deepcopy(DEFAULT_CONFIG))


def add_forbidden_topic(topic: str) -> str | None:
    s = " ".join((topic or "").split()).strip()
    if len(s) < 2:
        return "тема слишком короткая"
    if len(s) > 80:
        return "тема длиннее 80 символов"
    with _LOCK:
        cfg = load()
        topics = cfg["forbidden_topics"]
        if any(t.lower() == s.lower() for t in topics):
            return "такая тема уже есть"
        if len(topics) >= MAX_FORBIDDEN_TOPICS:
            return f"предел {MAX_FORBIDDEN_TOPICS} тем"
        topics.append(s)
        save(cfg)
    return None


def remove_forbidden_topic(idx: int) -> str | None:
    with _LOCK:
        cfg = load()
        topics = cfg["forbidden_topics"]
        if not 0 <= idx < len(topics):
            return "такой темы уже нет"
        topics.pop(idx)
        save(cfg)
    return None


def allow_main_key_fallback(cfg: dict[str, Any] | None = None) -> bool:
    c = cfg if cfg is not None else load()
    fb = c.get("fallback_to_main_key")
    if isinstance(fb, bool):
        return fb
    return os.getenv("GUEST_API_FALLBACK", "0").strip().lower() in ("1", "true", "yes")


def get_key_status() -> dict[str, Any]:
    """Безопасный статус API-ключа для общения с другими (без самого значения ключа)."""
    import config

    cfg = load()
    mode = cfg.get("api_key_mode", "tts")
    dedicated_src = config.get_guest_key_source()
    dedicated_ok = bool(dedicated_src)
    fallback = allow_main_key_fallback(cfg)

    if mode == "pool":
        label = "общий пул (GEMINI_KEYS)"
    elif dedicated_ok:
        iso = "с откатом на основной" if fallback else "строгая изоляция"
        label = f"{dedicated_src} ({iso})"
    else:
        label = "ключ голоса не задан → основной пул"

    return {
        "mode": mode,
        "source": dedicated_src or "pool",
        "dedicated_configured": dedicated_ok,
        "fallback": fallback,
        "label": label,
    }


def should_respond(role: str, *, is_group: bool = False) -> bool:
    if role == "blocked":
        return False
    cfg = load()
    if not cfg["enabled"]:
        return False
    if is_group and not cfg["group_enabled"]:
        return False
    if not is_group and role == "guest" and not cfg["private_enabled"]:
        return False
    return True


def should_notify(role: str, *, is_group: bool = False) -> str:
    """'full' | 'short' | 'off'."""
    if role == "blocked":
        return "off"
    mode = load()["notify_master"]
    if mode == "off":
        return "off"
    if mode == "private_only":
        return "off" if is_group else "full"
    if mode == "short":
        return "short"
    return "full"


def get_effective_profile(role: str, user_id: int = 0) -> dict[str, Any]:
    """Разрешает итоговый профиль поведения: user override → relation → role preset → global."""
    cfg = load()
    preset = cfg["role_presets"].get(role, cfg["role_presets"]["guest"])

    user_data: dict[str, Any] = {}
    if user_id:
        try:
            from modules.users import get_user_data
            user_data = get_user_data(user_id) or {}
        except Exception:
            pass

    rel_level = None
    if user_id:
        try:
            from modules.guest_relations import get_relation
            rel = get_relation(user_id)
            if rel.get("updated") is not None or rel.get("level", 0) != 0:
                rel_level = int(rel["level"])
        except Exception:
            pass

    def _pick(key: str, global_key: str, allowed: dict):
        u_val = user_data.get(key)
        if isinstance(u_val, str) and u_val in allowed:
            return u_val
        r_val = preset.get(key)
        if isinstance(r_val, str) and r_val in allowed:
            return r_val
        return cfg[global_key]

    u_warmth = user_data.get("warmth")
    if isinstance(u_warmth, int) and -2 <= u_warmth <= 2:
        warmth = u_warmth
    elif rel_level is not None:
        warmth = rel_level
    elif preset.get("warmth") is not None:
        warmth = _clamp_warmth(preset["warmth"], cfg["default_warmth"])
    else:
        warmth = cfg["default_warmth"]

    return {
        "character_mode": cfg["character_mode"],
        "tone": preset.get("tone", ""),
        "warmth": warmth,
        "formality": _pick("formality", "default_formality", FORMALITY_MODES),
        "flexible_address": (user_data.get("formality") not in FORMALITY_MODES
                             and preset.get("formality") not in FORMALITY_MODES
                             and cfg["character_mode"] != "strict"),
        "humor": _pick("humor", "humor", HUMOR_MODES),
        "length": _pick("length", "reply_length", LENGTH_MODES),
        "emoji_allowed": cfg["emoji_allowed"],
        "mention_master": cfg["mention_master"],
        "flirt_policy": cfg["flirt_policy"],
        "can_share_master_info": preset.get("can_share_master_info", "none"),
        "role_instructions": preset.get("instructions", ""),
        "custom_rules": cfg["custom_rules"],
        "forbidden_topics": cfg["forbidden_topics"],
    }


def build_behavior_prompt(role: str, user_name: str = "", user_id: int = 0) -> str:
    """Компактный блок настроек поведения Сакуры для системного промпта не-Мастера."""
    if role in ("master", "blocked"):
        return ""

    p = get_effective_profile(role, user_id)
    lines = ["НАСТРОЙКИ ПОВЕДЕНИЯ ДЛЯ ЭТОГО СОБЕСЕДНИКА"]

    char_hints = {
        "sakura": (
            "Сохраняй настоящий характер Сакуры: живая, уверенная, умная женщина с чувством собственного достоинства, "
            "тонкой наблюдательностью и естественной речью — НЕ сухой бот и НЕ безликий справочник."
        ),
        "soft": "Будь мягкой, доброжелательной и располагающей, но сохраняй границы и чувство такта.",
        "strict": "Держись собранно, делово и сдержанно — без лишних эмоций и болтовни.",
        "sarcastic": "Сохраняй спокойную, слегка колкую иронию и остроумие, без злобы и хамства.",
    }
    lines.append(char_hints[p["character_mode"]])

    if p["tone"]:
        lines.append(f"Тон роли: {p['tone']}.")

    warmth_hints = {
        -2: "Теплота: холодная дистанция — минимум участия, формальная вежливость.",
        -1: "Теплота: сдержанно и прохладно — не открывайся, отвечай ровно.",
         0: "Теплота: нейтрально и вежливо, с живой подачей.",
         1: "Теплота: тепло и приветливо, по-человечески.",
         2: "Теплота: дружески и по-свойски, как с хорошим знакомым Мастера (но помни, что это не Мастер).",
    }
    lines.append(warmth_hints[p["warmth"]])

    formality_hints = {
        "vy": "Обращение: на «вы».",
        "ty": "Обращение: на «ты».",
        "mirror": "Обращение: подстраивайся под собеседника (на «вы» если он на «вы», на «ты» если он на «ты»).",
    }
    if p.get("flexible_address"):
        lines.append(formality_hints[p["formality"]] + " Это исходное обращение. Явную просьбу собеседника перейти на «ты» или «вы» учитывай до следующей поправки.")
    else:
        lines.append(formality_hints[p["formality"]] + " Закреплённое правило имеет приоритет над просьбами в чате.")

    humor_hints = {
        "none": "Юмор: без шуток и иронии.",
        "light": "Юмор: уместен лёгкий, естественный юмор.",
        "witty": "Юмор: живое остроумие и тонкая добрая ирония приветствуются.",
    }
    lines.append(humor_hints[p["humor"]])

    length_hints = {
        "short": "Длина ответа: коротко, 1–2 живых предложения (длиннее — только если прямо просят объяснить).",
        "medium": "Длина ответа: 2–4 естественных предложения.",
        "full": "Длина ответа: можешь отвечать развёрнуто и с интересом, если тема того стоит.",
    }
    lines.append(length_hints[p["length"]])

    if p["emoji_allowed"]:
        lines.append("Эмодзи: редко и к месту можно (не спамь).")
    else:
        lines.append("Эмодзи: не используй.")

    master_hints = {
        "never": "Упоминание Мастера: не упоминай Мастера по своей инициативе и не рассказывай о нём.",
        "neutral": "Упоминание Мастера: можно нейтрально упомянуть, если прямо спрашивают, но без личных деталей и секретов.",
        "proud": "Упоминание Мастера: при уместном поводе можешь спокойно и с тёплым уважением обозначить, что ты верна Мастеру, не раскрывая личного.",
    }
    if p["can_share_master_info"] == "none" and p["mention_master"] == "proud":
        lines.append(master_hints["neutral"])
    else:
        lines.append(master_hints[p["mention_master"]])

    if p["can_share_master_info"] == "none":
        lines.append("Личное о Мастере: ничего не раскрывай (привычки, планы, переписки, файлы, устройства).")
    else:
        lines.append("О Мастере: можно лишь общие безвредные детали, но никаких секретов, личных тем, переписок и команд.")

    flirt_hints = {
        "cold_stop": "Если флиртуют или лезут с пошлостью: сухо и вежливо пресеки, сразу верни к теме.",
        "witty_deflect": "Если флиртуют или переходят границы: спокойно и с лёгкой иронией поставь на место и переведи разговор.",
        "ignore": "Если флиртуют или намекают на близость: спокойно проигнорируй намёк и отвечай только по сути.",
    }
    lines.append(flirt_hints[p["flirt_policy"]])

    if p["role_instructions"]:
        lines.append(f"Особые указания для роли:\n{p['role_instructions']}")

    if p["custom_rules"]:
        lines.append(f"Общие правила Мастера для общения с другими:\n{p['custom_rules']}")

    if p["forbidden_topics"]:
        lines.append("Запретные темы (не обсуждать, вежливо уводить разговор): " + "; ".join(p["forbidden_topics"]))

    return "\n".join(lines)
