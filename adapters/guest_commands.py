"""adapters/guest_commands.py — удобная панель настройки общения Сакуры с другими.

Только Мастер (регистрируется через _master_only). Логика карточек и
callback-действий отделена от aiogram — проверяется юнит-тестами без Telegram.

Команды:
  /гости                         — открыть интерактивную панель настроек
  /гости список                  — краткая сводка переписок
  /гости <id>                    — открыть карточку конкретного человека
  /гости тест [роль] <сообщение> — проверить ответ Сакуры с текущими настройками
  /гости сброс                   — сбросить глобальные настройки к заводским
"""

from __future__ import annotations

import asyncio
import time
from dataclasses import dataclass
from typing import Any

from modules import guest_config as gc
from modules import guest_relations as gr
from modules import users

ROLE_TITLES = {
    "guest": "Гость",
    "trusted": "Доверенный",
    "vip": "VIP",
    "himari": "Химари",
    "blocked": "Заблокирован",
}
ROLE_ICONS = {
    "guest": "👤",
    "trusted": "🤝",
    "vip": "⭐",
    "himari": "🤖",
    "blocked": "🚫",
}

PEOPLE_PER_PAGE = 6
PENDING_TTL = 600


@dataclass
class ActionReply:
    text: str
    screen: str | None = None
    file_name: str | None = None
    file_bytes: bytes | None = None


_pending: dict[str, Any] | None = None


def pending_active() -> bool:
    return bool(_pending) and (time.monotonic() - _pending["ts"] < PENDING_TTL)


def _clear_pending() -> None:
    global _pending
    _pending = None


def _ask(op: str, *, text: str, **meta: Any) -> str:
    global _pending
    _pending = {"op": op, "ts": time.monotonic(), **meta}
    return text + "\n\n«-» — очистить, «отмена» — отменить."


def _short(v: str, n: int = 80) -> str:
    v = " ".join((v or "").split())
    return v if len(v) <= n else v[: n - 1] + "…"


def _cycle(options: list | tuple, current: Any) -> Any:
    try:
        idx = options.index(current)
    except ValueError:
        return options[0]
    return options[(idx + 1) % len(options)]


def _bool_mark(v: bool) -> str:
    return "вкл" if v else "выкл"


# ── Экраны (чистые функции: текст + inline-кнопки) ────────────────────

def main_card() -> tuple[str, list[list[tuple[str, str]]]]:
    cfg = gc.load()
    ks = gc.get_key_status()
    warmth = cfg["default_warmth"]
    rules_info = f"{len(cfg['custom_rules'])} симв." if cfg["custom_rules"] else "не заданы"
    topics_n = len(cfg["forbidden_topics"])

    lines = [
        "👥 Общение Сакуры с другими",
        "",
        f"• Ответы: {'вкл' if cfg['enabled'] else 'ПАУЗА'} "
        f"| Группа: {_bool_mark(cfg['group_enabled'])} "
        f"| ЛС гостям: {_bool_mark(cfg['private_enabled'])}",
        f"• API-ключ: {ks['label']}",
        f"• Характер: {gc.CHARACTER_MODES[cfg['character_mode']]}",
        f"• Теплота по умолчанию: {warmth:+d} ({gc.WARMTH_LABELS[warmth]})",
        f"• Обращение: {gc.FORMALITY_MODES[cfg['default_formality']]} | Юмор: {gc.HUMOR_MODES[cfg['humor']]}",
        f"• Длина: {gc.LENGTH_MODES[cfg['reply_length']]} | Эмодзи: {'да' if cfg['emoji_allowed'] else 'нет'}",
        f"• Флирт: {gc.FLIRT_POLICIES[cfg['flirt_policy']]}",
        f"• Про Мастера: {gc.MENTION_MASTER_MODES[cfg['mention_master']]}",
        f"• Уведомления: {gc.NOTIFY_MODES[cfg['notify_master']]}",
        f"• Отправка по просьбе: {gc.SEND_MODES[cfg['default_send_mode']]} | подтв.: {_bool_mark(cfg['send_confirm'])}",
        f"• Правила: {rules_info} | Запретных тем: {topics_n}",
        "",
        "Нажми кнопку, чтобы переключить сразу, или открой раздел:",
    ]

    rows = [
        [
            (f"Ответы: {_bool_mark(cfg['enabled'])}", "gcfg:t:enabled"),
            (f"Группа: {_bool_mark(cfg['group_enabled'])}", "gcfg:t:group"),
            (f"ЛС: {_bool_mark(cfg['private_enabled'])}", "gcfg:t:private"),
        ],
        [
            (f"Характер: {cfg['character_mode']}", "gcfg:t:char"),
            (f"Теплота: {warmth:+d}", "gcfg:t:warmth"),
        ],
        [
            (f"Обращение: {gc.FORMALITY_MODES[cfg['default_formality']]}", "gcfg:t:form"),
            (f"Юмор: {gc.HUMOR_MODES[cfg['humor']]}", "gcfg:t:humor"),
        ],
        [
            (f"Длина: {cfg['reply_length']}", "gcfg:t:len"),
            (f"Эмодзи: {'да' if cfg['emoji_allowed'] else 'нет'}", "gcfg:t:emoji"),
        ],
        [
            (f"Флирт: {gc.FLIRT_POLICIES[cfg['flirt_policy']]}", "gcfg:t:flirt"),
        ],
        [
            (f"Мастер: {gc.MENTION_MASTER_MODES[cfg['mention_master']]}", "gcfg:t:master"),
            (f"Увед.: {gc.NOTIFY_MODES[cfg['notify_master']]}", "gcfg:t:notify"),
        ],
        [
            (f"Отправка: {gc.SEND_MODES[cfg['default_send_mode']]}", "gcfg:t:sendmode"),
            (f"Подтв.: {_bool_mark(cfg['send_confirm'])}", "gcfg:t:sendconfirm"),
        ],
        [
            ("🎭 Роли", "gcfg:roles"),
            ("👤 Люди", "gcfg:ppl:0"),
            ("📜 Правила", "gcfg:rules"),
        ],
        [
            ("🔑 API-ключ", "gcfg:api"),
            ("🧪 Тест", "gcfg:test"),
            ("📎 Образ .md", "gcfg:persona"),
        ],
    ]
    return "\n".join(lines)[:3900], rows


def api_card() -> tuple[str, list[list[tuple[str, str]]]]:
    cfg = gc.load()
    ks = gc.get_key_status()
    mode_label = "Ключ голоса" if cfg["api_key_mode"] == "tts" else "Общий пул"
    fb_label = "вкл (откат на основной)" if ks["fallback"] else "выкл (строгая изоляция)"

    lines = [
        "🔑 API-ключ для разговоров с другими",
        "",
        f"• Режим: {mode_label}",
        f"• Источник: {ks['label']}",
        f"• Ключ голоса/гостей задан в .env: {'да (' + ks['source'] + ')' if ks['dedicated_configured'] else 'нет'}",
        f"• Откат на основной пул при сбое/429: {fb_label}",
        f"• Память диалога с каждым: {cfg['history_limit']} сообщений",
        "",
        "Ключ берётся из GUEST_API_KEY, а если он пуст — из TTS_API_KEY (голос).",
        "Сам ключ никогда не показывается и не пишется в логи.",
    ]
    rows = [
        [(f"Источник: {mode_label}", "gcfg:at:mode")],
        [(f"Откат на основной: {_bool_mark(ks['fallback'])}", "gcfg:at:fb")],
        [(f"История на человека: {cfg['history_limit']}", "gcfg:at:hist")],
        [("⬅ Назад", "gcfg:main")],
    ]
    return "\n".join(lines)[:3900], rows


def roles_card() -> tuple[str, list[list[tuple[str, str]]]]:
    cfg = gc.load()
    lines = ["🎭 Пресеты ролей", "", "Выбери роль, чтобы тонко настроить поведение:"]
    for r in gc.ROLES:
        rp = cfg["role_presets"][r]
        w = "как общ." if rp["warmth"] is None else f"{rp['warmth']:+d}"
        lines.append(
            f"• {ROLE_ICONS[r]} {ROLE_TITLES[r]}: теплота={w}, "
            f"обращ.={rp['formality']}, юмор={rp['humor']}, длина={rp['length']}"
        )
    rows = [
        [("👤 Гость", "gcfg:r:guest"), ("🤝 Доверенный", "gcfg:r:trusted")],
        [("⭐ VIP", "gcfg:r:vip"), ("🤖 Химари", "gcfg:r:himari")],
        [("⬅ Назад", "gcfg:main")],
    ]
    return "\n".join(lines)[:3900], rows


def role_card(role: str) -> tuple[str, list[list[tuple[str, str]]]]:
    if role not in gc.ROLES:
        return roles_card()
    cfg = gc.load()
    rp = cfg["role_presets"][role]
    w_txt = "как в общих" if rp["warmth"] is None else f"{rp['warmth']:+d} ({gc.WARMTH_LABELS[rp['warmth']]})"
    f_txt = "как в общих" if rp["formality"] == "default" else gc.FORMALITY_MODES[rp["formality"]]
    h_txt = "как в общих" if rp["humor"] == "default" else gc.HUMOR_MODES[rp["humor"]]
    l_txt = "как в общих" if rp["length"] == "default" else gc.LENGTH_MODES[rp["length"]]
    m_txt = gc.MASTER_INFO_MODES[rp["can_share_master_info"]]
    instr = _short(rp["instructions"], 200) if rp["instructions"] else "не заданы"

    lines = [
        f"{ROLE_ICONS[role]} Роль: {ROLE_TITLES[role]}",
        "",
        f"• Тон: {rp['tone'] or '—'}",
        f"• Теплота: {w_txt}",
        f"• Обращение: {f_txt}",
        f"• Юмор: {h_txt}",
        f"• Длина: {l_txt}",
        f"• Детали о Мастере: {m_txt}",
        f"• Доп. инструкции: {instr}",
    ]
    w_btn = "общ." if rp["warmth"] is None else f"{rp['warmth']:+d}"
    rows = [
        [
            (f"Теплота: {w_btn}", f"gcfg:rt:{role}:warmth"),
            (f"Обращ.: {rp['formality']}", f"gcfg:rt:{role}:form"),
        ],
        [
            (f"Юмор: {rp['humor']}", f"gcfg:rt:{role}:humor"),
            (f"Длина: {rp['length']}", f"gcfg:rt:{role}:len"),
        ],
        [(f"О Мастере: {m_txt}", f"gcfg:rt:{role}:minfo")],
        [("✏ Тон", f"gcfg:rt:{role}:tone"), ("📝 Инструкции", f"gcfg:rt:{role}:instr")],
        [("♻ Сброс роли", f"gcfg:rt:{role}:reset"), ("⬅ К ролям", "gcfg:roles")],
    ]
    return "\n".join(lines)[:3900], rows


def people_card(page: int = 0) -> tuple[str, list[list[tuple[str, str]]]]:
    people = users.list_all_known_users()
    if not people:
        return (
            "👤 Люди\n\nПока никого нет. Добавь человека по Telegram ID или дождись первого сообщения.",
            [[("➕ Добавить по ID", "gcfg:padd")], [("⬅ Назад", "gcfg:main")]],
        )
    max_page = max(0, (len(people) - 1) // PEOPLE_PER_PAGE)
    page = max(0, min(page, max_page))
    chunk = people[page * PEOPLE_PER_PAGE : (page + 1) * PEOPLE_PER_PAGE]

    lines = [f"👤 Люди ({len(people)}), стр. {page + 1}/{max_page + 1}", ""]
    rows: list[list[tuple[str, str]]] = []
    for p in chunk:
        uid = p["user_id"]
        rel = gr.get_relation(uid)
        lvl = rel["level"]
        icon = ROLE_ICONS.get(p["role"], "👤")
        lvl_s = f" [{lvl:+d}]" if lvl != 0 else ""
        note_s = f" — {_short(p['note'], 32)}" if p["note"] else ""
        lines.append(f"{icon} {_short(p['name'], 26)} (id={uid}){lvl_s}, сообщ.: {p['msg_count']}{note_s}")
        btn_label = _short(f"{icon} {p['name']}{lvl_s}", 34)
        rows.append([(btn_label, f"gcfg:p:{uid}")])

    nav = []
    if page > 0:
        nav.append(("◀", f"gcfg:ppl:{page - 1}"))
    nav.append(("➕ По ID", "gcfg:padd"))
    if page < max_page:
        nav.append(("▶", f"gcfg:ppl:{page + 1}"))
    rows.append(nav)
    rows.append([("⬅ Назад", "gcfg:main")])
    return "\n".join(lines)[:3900], rows


def person_card(uid: int) -> tuple[str, list[list[tuple[str, str]]]]:
    role = users.get_role(uid)
    data = users.get_user_data(uid)
    rel = gr.get_relation(uid)
    name = users.get_guest_display_name(uid)
    hist = users.get_guest_history(uid)
    eff = gc.get_effective_profile(role, uid)

    note = data.get("note", "") or "—"
    pers = _short(data.get("personality", ""), 200) if data.get("personality") else "—"
    f_ov = data.get("formality") or "по роли"
    h_ov = data.get("humor") or "по роли"
    l_ov = data.get("length") or "по роли"

    lines = [
        f"{ROLE_ICONS.get(role, '👤')} {name} (id={uid})",
        "",
        f"• Роль: {ROLE_TITLES.get(role, role)}",
        f"• Отношение: {rel['level']:+d} ({rel['label']})",
        f"• Заметка: {_short(note, 160)}",
        f"• Своя инструкция: {pers}",
        f"• Личные правки: обращ.={f_ov}, юмор={h_ov}, длина={l_ov}",
        f"• Итого сейчас: теплота={eff['warmth']:+d}, {gc.FORMALITY_MODES[eff['formality']]}, "
        f"юмор={gc.HUMOR_MODES[eff['humor']]}, длина={eff['length']}",
        f"• Сообщений в памяти: {len(hist)}",
    ]
    if rel.get("notes"):
        lines.append(f"• Последнее о нём: {_short(rel['notes'][-1]['text'], 120)}")

    rows = []
    if role != "himari":
        role_row = []
        for r, short_lbl in (("guest", "Гость"), ("trusted", "Довер."), ("vip", "VIP"), ("blocked", "Бан")):
            mark = "• " if role == r else ""
            role_row.append((f"{mark}{short_lbl}", f"gcfg:pr:{uid}:{r}"))
        rows.append(role_row)

    rows.append([
        (f"{'• ' if rel['level'] == lvl else ''}{lvl:+d}", f"gcfg:pw:{uid}:{lvl}")
        for lvl in (-2, -1, 0, 1, 2)
    ])
    rows.append([
        ("✏ Имя", f"gcfg:pt:{uid}:name"),
        ("📝 Заметка", f"gcfg:pt:{uid}:note"),
        ("🎭 Инструкция", f"gcfg:pt:{uid}:pers"),
    ])
    rows.append([
        (f"Обращ.: {f_ov}", f"gcfg:pt:{uid}:form"),
        (f"Юмор: {h_ov}", f"gcfg:pt:{uid}:humor"),
        (f"Длина: {l_ov}", f"gcfg:pt:{uid}:len"),
    ])
    rows.append([
        ("💬 История", f"gcfg:pt:{uid}:hist"),
        ("🧹 Очистить", f"gcfg:pt:{uid}:clear"),
        ("♻ Сброс", f"gcfg:pt:{uid}:reset"),
    ])
    rows.append([("⬅ К списку", "gcfg:ppl:0")])
    return "\n".join(lines)[:3900], rows


def rules_card() -> tuple[str, list[list[tuple[str, str]]]]:
    cfg = gc.load()
    rules = cfg["custom_rules"] or "не заданы"
    topics = cfg["forbidden_topics"]

    lines = [
        "📜 Общие правила и запретные темы",
        "",
        "Общие правила (действуют для всех не-Мастеров):",
        rules,
        "",
        f"Запретные темы ({len(topics)}):",
    ]
    if topics:
        for i, t in enumerate(topics, 1):
            lines.append(f"{i}. {t}")
    else:
        lines.append("— пока пусто")

    rows: list[list[tuple[str, str]]] = [
        [("✏ Изменить правила", "gcfg:rset"), ("🧹 Очистить", "gcfg:rclr")],
        [("➕ Запретная тема", "gcfg:tadd")],
    ]
    if topics:
        for j in range(0, min(len(topics), 20), 5):
            rows.append([(f"✖ {i + 1}", f"gcfg:tdel:{i}") for i in range(j, min(j + 5, len(topics)))])
    rows.append([("♻ Сброс всех настроек", "gcfg:reset"), ("⬅ Назад", "gcfg:main")])
    return "\n".join(lines)[:3900], rows


def test_card() -> tuple[str, list[list[tuple[str, str]]]]:
    ks = gc.get_key_status()
    lines = [
        "🧪 Проверка ответа Сакуры",
        "",
        "Выбери роль, от лица которой отправить пробное сообщение.",
        "Сакура ответит с текущими настройками и НЕ запишет сообщение в историю.",
        f"API-ключ сейчас: {ks['label']}",
    ]
    rows = [
        [("👤 Как Гость", "gcfg:tr:guest"), ("🤝 Как Доверенный", "gcfg:tr:trusted")],
        [("⭐ Как VIP", "gcfg:tr:vip"), ("🤖 Как Химари", "gcfg:tr:himari")],
        [("⬅ Назад", "gcfg:main")],
    ]
    return "\n".join(lines)[:3900], rows


def render_screen(screen: str) -> tuple[str, list[list[tuple[str, str]]]]:
    if screen == "api":
        return api_card()
    if screen == "roles":
        return roles_card()
    if screen.startswith("role:"):
        return role_card(screen.split(":", 1)[1])
    if screen.startswith("ppl:"):
        p = screen.split(":", 1)[1]
        return people_card(int(p) if p.isdigit() else 0)
    if screen.startswith("person:"):
        p = screen.split(":", 1)[1]
        return person_card(int(p)) if p.isdigit() else people_card(0)
    if screen == "rules":
        return rules_card()
    if screen == "test":
        return test_card()
    return main_card()


# ── Обработка callback-кнопок (без aiogram) ───────────────────────────

def handle_callback(data: str) -> ActionReply:
    parts = (data or "").split(":")
    if len(parts) < 2 or parts[0] != "gcfg":
        return ActionReply("", screen="main")
    op = parts[1]

    if op == "main":
        return ActionReply("", screen="main")
    if op == "api":
        return ActionReply("", screen="api")
    if op == "roles":
        return ActionReply("", screen="roles")
    if op == "rules":
        return ActionReply("", screen="rules")
    if op == "test":
        return ActionReply("", screen="test")
    if op == "reset":
        gc.reset_all()
        return ActionReply("Глобальные настройки общения сброшены к заводским.", screen="main")
    if op == "persona":
        from sakura_core import persona
        text = persona.get("guest")
        return ActionReply(
            f"Образ «гость» ({len(text)} симв.). Чтобы изменить — пришли обратно файлом с подписью «/образ гость».",
            file_name="sakura_guest.md",
            file_bytes=(text + "\n").encode("utf-8"),
        )

    # Переключатели главного экрана
    if op == "t" and len(parts) >= 3:
        cfg = gc.load()
        f = parts[2]
        if f == "enabled":
            gc.update(enabled=not cfg["enabled"])
        elif f == "group":
            gc.update(group_enabled=not cfg["group_enabled"])
        elif f == "private":
            gc.update(private_enabled=not cfg["private_enabled"])
        elif f == "emoji":
            gc.update(emoji_allowed=not cfg["emoji_allowed"])
        elif f == "char":
            gc.update(character_mode=_cycle(list(gc.CHARACTER_MODES), cfg["character_mode"]))
        elif f == "form":
            gc.update(default_formality=_cycle(list(gc.FORMALITY_MODES), cfg["default_formality"]))
        elif f == "humor":
            gc.update(humor=_cycle(list(gc.HUMOR_MODES), cfg["humor"]))
        elif f == "len":
            gc.update(reply_length=_cycle(list(gc.LENGTH_MODES), cfg["reply_length"]))
        elif f == "flirt":
            gc.update(flirt_policy=_cycle(list(gc.FLIRT_POLICIES), cfg["flirt_policy"]))
        elif f == "master":
            gc.update(mention_master=_cycle(list(gc.MENTION_MASTER_MODES), cfg["mention_master"]))
        elif f == "notify":
            gc.update(notify_master=_cycle(list(gc.NOTIFY_MODES), cfg["notify_master"]))
        elif f == "sendmode":
            gc.update(default_send_mode="literal" if cfg["default_send_mode"] == "sakura" else "sakura")
        elif f == "sendconfirm":
            gc.update(send_confirm=not cfg["send_confirm"])
        elif f == "warmth":
            gc.update(default_warmth=_cycle([-2, -1, 0, 1, 2], cfg["default_warmth"]))
        return ActionReply("", screen="main")

    # Переключатели API-ключа
    if op == "at" and len(parts) >= 3:
        cfg = gc.load()
        f = parts[2]
        if f == "mode":
            gc.update(api_key_mode="pool" if cfg["api_key_mode"] == "tts" else "tts")
        elif f == "fb":
            gc.update(fallback_to_main_key=not gc.allow_main_key_fallback(cfg))
        elif f == "hist":
            gc.update(history_limit=_cycle(list(gc.HISTORY_LIMIT_CHOICES), cfg["history_limit"]))
        return ActionReply("", screen="api")

    # Роли
    if op == "r" and len(parts) >= 3:
        return ActionReply("", screen=f"role:{parts[2]}")
    if op == "rt" and len(parts) >= 4:
        role, f = parts[2], parts[3]
        if role not in gc.ROLES:
            return ActionReply("Неизвестная роль.", screen="roles")
        rp = gc.load()["role_presets"][role]
        if f == "warmth":
            gc.update_role_preset(role, warmth=_cycle([None, -2, -1, 0, 1, 2], rp["warmth"]))
        elif f == "form":
            gc.update_role_preset(role, formality=_cycle(["default", *gc.FORMALITY_MODES], rp["formality"]))
        elif f == "humor":
            gc.update_role_preset(role, humor=_cycle(["default", *gc.HUMOR_MODES], rp["humor"]))
        elif f == "len":
            gc.update_role_preset(role, length=_cycle(["default", *gc.LENGTH_MODES], rp["length"]))
        elif f == "minfo":
            gc.update_role_preset(role, can_share_master_info="basic" if rp["can_share_master_info"] == "none" else "none")
        elif f == "reset":
            gc.reset_role_preset(role)
            return ActionReply(f"Пресет «{ROLE_TITLES[role]}» сброшен.", screen=f"role:{role}")
        elif f == "tone":
            return ActionReply(
                _ask("role_tone", role=role, text=f"Напиши описание тона для роли «{ROLE_TITLES[role]}» (сейчас: {rp['tone'] or '—'}).")
            )
        elif f == "instr":
            return ActionReply(
                _ask("role_instr", role=role, text=f"Напиши доп. инструкции для роли «{ROLE_TITLES[role]}» (до {gc.MAX_ROLE_INSTR_CHARS} симв.).")
            )
        return ActionReply("", screen=f"role:{role}")

    # Люди
    if op == "ppl":
        page = int(parts[2]) if len(parts) >= 3 and parts[2].isdigit() else 0
        return ActionReply("", screen=f"ppl:{page}")
    if op == "padd":
        return ActionReply(
            _ask("person_add", text="Пришли Telegram ID человека (можно сразу с именем и заметкой: «123456 Саша | одногруппник»).")
        )
    if op == "p" and len(parts) >= 3 and parts[2].isdigit():
        return ActionReply("", screen=f"person:{parts[2]}")
    if op == "pr" and len(parts) >= 4 and parts[2].isdigit():
        uid, new_role = int(parts[2]), parts[3]
        if new_role in ("guest", "trusted", "vip", "blocked"):
            users.set_user_role(uid, new_role)
        return ActionReply("", screen=f"person:{uid}")
    if op == "pw" and len(parts) >= 4 and parts[2].isdigit():
        uid = int(parts[2])
        try:
            lvl = max(-2, min(2, int(parts[3])))
            gr.set_relation(uid, lvl)
        except ValueError:
            pass
        return ActionReply("", screen=f"person:{uid}")
    if op == "pt" and len(parts) >= 4 and parts[2].isdigit():
        uid, f = int(parts[2]), parts[3]
        data = users.get_user_data(uid)
        if f == "name":
            return ActionReply(_ask("person_field", uid=uid, field="name", text="Напиши имя, как называть/подписывать этого человека."))
        if f == "note":
            return ActionReply(_ask("person_field", uid=uid, field="note", text="Напиши заметку о человеке (кто это, контекст для Сакуры)."))
        if f == "pers":
            return ActionReply(_ask("person_field", uid=uid, field="personality", text="Напиши индивидуальную инструкцию общения с этим человеком."))
        if f == "form":
            nxt = _cycle([None, *gc.FORMALITY_MODES], data.get("formality"))
            users.set_user_field(uid, "formality", nxt)
            return ActionReply("", screen=f"person:{uid}")
        if f == "humor":
            nxt = _cycle([None, *gc.HUMOR_MODES], data.get("humor"))
            users.set_user_field(uid, "humor", nxt)
            return ActionReply("", screen=f"person:{uid}")
        if f == "len":
            nxt = _cycle([None, *gc.LENGTH_MODES], data.get("length"))
            users.set_user_field(uid, "length", nxt)
            return ActionReply("", screen=f"person:{uid}")
        if f == "hist":
            msgs = users.get_guest_preview(uid, limit=8)
            if not msgs:
                return ActionReply("История с этим человеком пуста.", screen=f"person:{uid}")
            lines = [f"Последние сообщения (id={uid}):", ""]
            for m in msgs:
                who = "Он" if m.get("role") == "user" else "Сакура"
                lines.append(f"{who}: {_short(m.get('text', ''), 180)}")
            return ActionReply("\n".join(lines)[:3900], screen=f"person:{uid}")
        if f == "clear":
            users.clear_guest_history(uid)
            return ActionReply("История с этим человеком очищена.", screen=f"person:{uid}")
        if f == "reset":
            users.reset_user_overrides(uid)
            gr.clear_relation(uid)
            return ActionReply("Личные настройки и отношение сброшены к пресету роли.", screen=f"person:{uid}")

    # Правила и запретные темы
    if op == "rset":
        return ActionReply(_ask("custom_rules", text=f"Напиши общие правила общения с другими (до {gc.MAX_RULES_CHARS} симв.)."))
    if op == "rclr":
        gc.update(custom_rules="")
        return ActionReply("Общие правила очищены.", screen="rules")
    if op == "tadd":
        return ActionReply(_ask("forbidden_add", text="Напиши запретную тему (до 80 симв.)."))
    if op == "tdel" and len(parts) >= 3 and parts[2].isdigit():
        err = gc.remove_forbidden_topic(int(parts[2]))
        return ActionReply(f"Не вышло: {err}." if err else "", screen="rules")

    # Тест
    if op == "tr" and len(parts) >= 3 and parts[2] in gc.ROLES:
        role = parts[2]
        return ActionReply(_ask("test", role=role, text=f"Напиши фразу, которую якобы написал «{ROLE_TITLES[role]}». Отвечу с текущими настройками без записи в историю."))

    return ActionReply("", screen="main")


# ── Ожидаемый текстовый ввод после кнопки ───────────────────────────

def handle_pending_input(text: str) -> tuple[ActionReply | None, dict | None]:
    """Синхронный обработчик. Для теста возвращает (None, {'role', 'text'})."""
    global _pending
    if not pending_active():
        _pending = None
        return None, None
    p, _pending = _pending, None
    t = (text or "").strip()
    if t.lower() in ("отмена", "/отмена", "cancel", "/cancel"):
        return ActionReply("Отменила.", screen="main"), None
    clear = t in ("-", "—", "пусто", "очистить")

    op = p["op"]
    if op == "custom_rules":
        gc.update(custom_rules="" if clear else t[:gc.MAX_RULES_CHARS])
        return ActionReply("Общие правила обновлены.", screen="rules"), None
    if op == "forbidden_add":
        if clear:
            return ActionReply("Отменила.", screen="rules"), None
        err = gc.add_forbidden_topic(t)
        return ActionReply(f"Не приняла: {err}." if err else "Запретная тема добавлена.", screen="rules"), None
    if op == "role_tone":
        gc.update_role_preset(p["role"], tone="" if clear else t[:200])
        return ActionReply("Тон роли обновлён.", screen=f"role:{p['role']}"), None
    if op == "role_instr":
        gc.update_role_preset(p["role"], instructions="" if clear else t[:gc.MAX_ROLE_INSTR_CHARS])
        return ActionReply("Инструкции роли обновлены.", screen=f"role:{p['role']}"), None
    if op == "person_field":
        users.set_user_field(p["uid"], p["field"], None if clear else t[:600])
        return ActionReply("Сохранила.", screen=f"person:{p['uid']}"), None
    if op == "person_add":
        parts = t.split(maxsplit=1)
        if not parts or not parts[0].isdigit():
            return ActionReply("Нужен числовой Telegram ID (например: «123456 Саша | друг»).", screen="ppl:0"), None
        uid = int(parts[0])
        if len(parts) > 1:
            rest = parts[1].strip()
            if "|" in rest:
                name, note = (x.strip() for x in rest.split("|", 1))
                users.set_user_field(uid, "name", name)
                if note:
                    users.set_user_field(uid, "note", note)
            else:
                users.set_user_field(uid, "name", rest)
        return ActionReply(f"Открываю карточку id={uid}.", screen=f"person:{uid}"), None
    if op == "test":
        return None, {"role": p["role"], "text": t}
    return None, None


# ── Тестовый прогон ответа (без записи в историю) ────────────────────

async def run_test_reply(role: str, sample_text: str) -> str:
    from sakura_core.llm import ask_gemini_as_guest
    meta: dict[str, Any] = {}
    reply = await ask_gemini_as_guest(
        0,
        sample_text,
        f"Тестовый {ROLE_TITLES.get(role, role)}",
        role,
        save_history=False,
        _meta_out=meta,
    )
    src = meta.get("key_source") or "?"
    model = meta.get("model") or "?"
    return f"🧪 [{ROLE_TITLES.get(role, role)} | ключ={src} | модель={model}]\n\n{reply}"


# ── aiogram-обёртки ──────────────────────────────────────────────────

def _kb(rows: list[list[tuple[str, str]]]):
    from aiogram.types import InlineKeyboardButton, InlineKeyboardMarkup
    return InlineKeyboardMarkup(inline_keyboard=[
        [InlineKeyboardButton(text=label, callback_data=cb) for label, cb in row]
        for row in rows
    ])


async def send_screen(target, screen: str = "main", *, edit: bool = False) -> None:
    text, rows = await asyncio.to_thread(render_screen, screen)
    if edit:
        try:
            await target.edit_text(text, reply_markup=_kb(rows))
            return
        except Exception:
            pass
    await target.answer(text, reply_markup=_kb(rows))


async def _send_reply(target, reply: ActionReply, *, edit_screen: bool = False) -> None:
    if reply.file_bytes is not None:
        from aiogram.types import BufferedInputFile
        await target.answer_document(
            BufferedInputFile(reply.file_bytes, filename=reply.file_name or "sakura_guest.md"),
            caption=reply.text,
        )
        return
    if reply.text:
        await target.answer(reply.text)
    if reply.screen:
        await send_screen(target, reply.screen, edit=edit_screen and not reply.text)


async def cmd_guests_panel_impl(message) -> None:
    raw = (message.text or "").strip()
    parts = raw.split(maxsplit=1)
    args = parts[1].strip() if len(parts) > 1 else ""
    low = args.lower()

    if not args:
        await send_screen(message, "main")
        return
    if low in ("список", "list", "переписки"):
        await message.answer(await asyncio.to_thread(users.get_guest_summaries))
        return
    if low in ("сброс", "reset"):
        await asyncio.to_thread(gc.reset_all)
        await message.answer("Глобальные настройки общения сброшены к заводским.")
        await send_screen(message, "main")
        return
    if args.isdigit():
        await send_screen(message, f"person:{args}")
        return
    if low.startswith(("тест ", "test ")):
        rest = args.split(maxsplit=1)[1].strip()
        role = "guest"
        rparts = rest.split(maxsplit=1)
        if rparts and rparts[0].lower() in gc.ROLES and len(rparts) > 1:
            role = rparts[0].lower()
            rest = rparts[1].strip()
        out = await run_test_reply(role, rest)
        await message.answer(out)
        return

    await send_screen(message, "main")


async def callback_impl(callback) -> None:
    reply = await asyncio.to_thread(handle_callback, callback.data or "")
    try:
        await callback.answer()
    except Exception:
        pass
    await _send_reply(callback.message, reply, edit_screen=True)


async def pending_input_impl(message) -> bool:
    if not pending_active():
        return False
    reply, test_req = await asyncio.to_thread(handle_pending_input, message.text or "")
    if test_req is not None:
        out = await run_test_reply(test_req["role"], test_req["text"])
        await message.answer(out)
        await send_screen(message, "test")
        return True
    if reply is None:
        return False
    await _send_reply(message, reply, edit_screen=False)
    return True
