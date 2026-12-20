"""sakura_core/message_requests.py — единая система просьб об отправке сообщений.

Возможности:
  • Понимает естественные русские формулировки и разные порядки слов:
      «Напиши Жендоусу привет»
      «Напиши Жендоусу: привет, как дела?»
      «Сакура, можешь написать в тг Жене, что я скоро буду»
      «Передай привет Жендоусу»
      «Отправь Жендоусу дословно: тест»
      «Напиши от себя Жендоусу, что я занят»
      «Напиши Жендоусу» → спросит текст и примет следующим сообщением
  • Ищет получателя среди всех известных контактов (vip → trusted → himari → guest),
    учитывает русские падежи и убирает именно найденную словоформу из текста
    («Жендоусу» никогда не попадает внутрь сообщения).
  • При неоднозначном совпадении предлагает выбрать получателя.
  • Всегда показывает ТОЧНЫЙ текст перед отправкой (никаких скрытых переписываний
    после подтверждения).
  • В Telegram рисует интерактивную карточку с кнопками:
      ✅ Отправить | ❌ Отмена | ✨ От Сакуры / ↩ Дословно | ✏️ Изменить
  • После отправки сохраняет сообщение в историю собеседника (add_guest_message),
    чтобы при ответе Сакура помнила, что сама написала.
"""

from __future__ import annotations

import asyncio
import logging
import re
import secrets
import threading
import time
from dataclasses import dataclass, field
from typing import Any, Callable, Optional

log = logging.getLogger("sakura.msg_req")

_LOCK = threading.RLock()

TG_DRAFT_TTL_S = 180.0
VOICE_DRAFT_TTL_S = 90.0

_tg_sender: Optional[Callable[[int, str], Any]] = None


def set_tg_sender(fn: Optional[Callable[[int, str], Any]]) -> None:
    global _tg_sender
    _tg_sender = fn


def get_tg_sender() -> Optional[Callable[[int, str], Any]]:
    return _tg_sender

_ROLE_LABELS = {
    "vip": "VIP",
    "trusted": "доверенный",
    "himari": "Химари",
    "guest": "гость",
    "blocked": "заблокирован",
}

_SEND_VERBS = (
    # отправка / сообщение
    "напиши", "напишите", "написать",
    "отправь", "отправьте", "отправить",
    "передай", "передайте", "передать",
    "скинь", "скиньте", "кинь", "киньте",
    "сообщи", "сообщите",
    "скажи", "скажите",
    "черкани", "черкни", "черкните", "черкнуть",
    "чиркани", "чиркни", "чиркните",
    "отпиши", "отпишите", "отпишись", "отписаться",
    "маякни", "маякните", "маякнуть",
    "стукни", "стукните",
    "предупреди", "предупредите",
    "оповести", "оповестите", "уведоми", "уведомите",
    "свяжись", "свяжитесь",
    "ответь", "ответьте",
    "напомни", "напомните",
    # вопросы
    "спроси", "спросите", "спросить",
    "переспроси", "переспросите",
    "узнай", "узнайте", "узнать",
    "уточни", "уточните", "уточнить",
    "поинтересуйся", "поинтересуйтесь",
    "выясни", "выясните",
    # социальные действия
    "поздравь", "поздравьте",
    "поблагодари", "поблагодарите",
    "поздоровайся", "поздоровайтесь",
    "попрощайся", "попрощайтесь",
    "пожелай", "пожелайте",
    "подбодри", "подбодрите",
    "позови", "позовите",
    "пригласи", "пригласите",
    "попроси", "попросите",
    "извинись", "извинитесь",
    "дай знать",
)

# Глаголы, которые осмысленны даже без отдельного текста («поздоровайся с Жендоусом»)
_STANDALONE_ACTION_VERBS = {
    "поздоровайся": "поздоровайся тепло от имени Мастера",
    "поздоровайтесь": "поздоровайся тепло от имени Мастера",
    "попрощайся": "попрощайся от имени Мастера",
    "попрощайтесь": "попрощайся от имени Мастера",
    "поблагодари": "поблагодари от имени Мастера",
    "поблагодарите": "поблагодари от имени Мастера",
    "извинись": "извинись от имени Мастера",
    "извинитесь": "извинись от имени Мастера",
}

_SEND_VERB_RX = re.compile(
    r"(?<!\w)(?:" + "|".join(re.escape(v) for v in _SEND_VERBS) + r")(?!\w)",
    re.IGNORECASE,
)

# Вежливые/вводные слова перед глаголом
_LEADING_FILLER_RX = re.compile(
    r"^\s*(?:(?:сакура|эй|слушай|пожалуйста|пож|плиз|можешь|могла\s+бы|сможешь|"
    r"будь\s+добра|ну|а|и|давай|короче)[,.:;!\s]+)+",
    re.IGNORECASE,
)

# Слова про канал отправки (вырезаются вокруг имени, не попадают в тело сообщения)
_CHANNEL_PHRASE_RX = re.compile(
    r"(?<!\w)(?:в|на|через)\s+(?:т+е+л+е+г+\w*|телеграм\w*|тг|tg|личк\w*|лс|чат|сообщен\w*)(?!\w)"
    r"|(?<!\w)(?:сообщение|сообщением|смс|смску|текст|письмо)(?!\w)",
    re.IGNORECASE,
)

_LITERAL_MODE_RX = re.compile(
    r"(?<!\w)(?:дословно|ровно\s+так|точно\s+так|прямо\s+так|без\s+изменений|"
    r"слово\s+в\s+слово|так\s+и\s+напиши|так\s+и\s+передай)(?!\w)",
    re.IGNORECASE,
)

_SAKURA_MODE_RX = re.compile(
    r"(?<!\w)(?:от\s+себя|от\s+своего\s+лица|своими\s+словами|в\s+сво[её]м\s+стиле|"
    r"красиво\s+сформулируй|перефразируй)(?!\w)",
    re.IGNORECASE,
)

_FORCE_CONFIRM_RX = re.compile(
    r"(?<!\w)(?:с\s+подтверждением|с\s+черновиком|покажи\s+сначала|проверь\s+сначала|"
    r"перед\s+отправкой\s+покажи|не\s+отправляй\s+сразу)(?!\w)",
    re.IGNORECASE,
)

_FORCE_INSTANT_RX = re.compile(
    r"(?<!\w)(?:без\s+подтверждения|сразу\s+отправь|отправь\s+сразу|без\s+вопросов)(?!\w)",
    re.IGNORECASE,
)

_EXTRA_CONFIRM_WORDS = frozenset({
    "отправляй", "отправь", "отправляем", "отправить", "шли", "посылай", "передай",
})

_REWRITE_CMD_WORDS = (
    "от себя", "своими словами", "перефразируй", "в своём стиле", "в своем стиле",
    "красиво", "от своего лица",
)

_INLINE_EDIT_RX = re.compile(
    r"^\s*(?:измени|поправь|перепиши|замени|не\s+так|лучше|нет,?\s+напиши|"
    r"напиши\s+вместо\s+этого|напиши\s+лучше|отправь\s+лучше)[:,\s]+(.+)$",
    re.IGNORECASE | re.DOTALL,
)

_RUSSIAN_ENDINGS = (
    "ою", "ею", "ой", "ей", "ом", "ем", "ым", "им",
    "у", "ю", "а", "я", "е", "и", "ы", "о",
)


@dataclass
class MessageDraft:
    id: str
    recipient_id: int
    recipient_name: str
    recipient_role: str
    raw_text: str
    draft_text: str
    mode: str = "literal"          # literal | sakura
    state: str = "confirm"         # confirm | awaiting_text | awaiting_edit | choose_recipient
    auto_send: bool = False
    action_verb: str = "напиши"
    candidates: list[dict] = field(default_factory=list)
    source: str = "telegram"       # telegram | voice
    until: float = 0.0


_pending: Optional[MessageDraft] = None


def clear_pending() -> None:
    global _pending
    with _LOCK:
        _pending = None


def get_pending(draft_id: Optional[str] = None) -> Optional[MessageDraft]:
    global _pending
    with _LOCK:
        if _pending is None:
            return None
        if time.monotonic() > _pending.until:
            _pending = None
            return None
        if draft_id is not None and _pending.id != draft_id:
            return None
        return _pending


def _set_pending(draft: MessageDraft) -> MessageDraft:
    global _pending
    with _LOCK:
        _pending = draft
    return draft


def _new_draft_id() -> str:
    return secrets.token_hex(3)


def _ttl_for(source: str) -> float:
    return TG_DRAFT_TTL_S if source in ("tg", "telegram") else VOICE_DRAFT_TTL_S


# ── Поиск контактов и русские падежи ──────────────────────────────────

def _norm(s: str) -> str:
    return re.sub(r"[^а-яёa-z0-9]", "", (s or "").lower().replace("ё", "е"))


def _ru_stem(word: str) -> str:
    w = _norm(word)
    if len(w) <= 3:
        return w
    for end in _RUSSIAN_ENDINGS:
        if w.endswith(end) and len(w) - len(end) >= 3:
            return w[: -len(end)]
    return w


def _edit_distance(a: str, b: str) -> int:
    """Расстояние Левенштейна с ранней отсечкой для STT-опечаток."""
    if a == b:
        return 0
    if not a or not b:
        return max(len(a), len(b))
    prev = list(range(len(b) + 1))
    for i, ca in enumerate(a, 1):
        curr = [i]
        for j, cb in enumerate(b, 1):
            cost = 0 if ca == cb else 1
            curr.append(min(curr[j - 1] + 1, prev[j] + 1, prev[j - 1] + cost))
        prev = curr
    return prev[-1]


_VOWELS_RX = re.compile(r"[аеёиоуыэюяaeiouy]+")


def _consonant_skeleton(word: str) -> str:
    """Согласный скелет слова для устойчивости к безударным гласным в STT («жандос» == «жендоус» → «жндс»)."""
    w = _VOWELS_RX.sub("", _ru_stem(word))
    return re.sub(r"(.)\1+", r"\1", w)


def name_match_score(token: str, target_name: str) -> int:
    """0 — нет совпадения, 1 — основа, 2 — падежная форма / STT-опечатка, 3 — точное."""
    t = _norm(token)
    n = _norm(target_name)
    if not t or not n or len(t) < 2 or len(n) < 2:
        return 0
    if t == n:
        return 3
    if len(n) < 3 or len(t) < 3:
        return 0
    st = _ru_stem(t)
    sn = _ru_stem(n)
    # Падежные формы: «Жендоусу» ↔ «Жендоус», «Диме» ↔ «Дима», «Евгению» ↔ «Евгений»
    if st == sn and len(sn) >= 3 and abs(len(t) - len(n)) <= 2:
        return 2
    if len(n) >= 4 and len(t) >= 4 and abs(len(t) - len(n)) <= 2:
        stem_len = max(3, len(n) - 1)
        if n[:stem_len] == t[:stem_len]:
            return 2
    # Согласный скелет для ошибок гласных STT: «жандоса» / «жиндос» ↔ «Жендоус»
    sk_t = _consonant_skeleton(t)
    sk_n = _consonant_skeleton(n)
    if len(sk_n) >= 4 and sk_t == sk_n and t[0] == n[0] and abs(len(st) - len(sn)) <= 2:
        return 2
    # Нечёткое совпадение для ошибок распознавания голоса: «жендоса» ↔ «Жендоус»
    min_stem = min(len(st), len(sn))
    if min_stem >= 5:
        dist = _edit_distance(st, sn)
        if dist == 1 or (min_stem >= 8 and dist <= 2):
            return 2
    if len(n) >= 5 and len(t) >= 5 and abs(len(t) - len(n)) <= 2:
        if n[: max(3, len(n) - 2)] == t[: max(3, len(n) - 2)]:
            return 1
    return 0


def _load_contacts() -> list[dict]:
    """Все известные контакты из modules.users с приоритетом ролей."""
    try:
        from modules import users
        items = users.list_all_known_users()
        out = []
        for it in items:
            uid = int(it["user_id"])
            role = it["role"]
            name = (it.get("name") or "").strip()
            if not name or name.startswith("id="):
                # Если имени нет, оставляем только для поиска по ID
                name = str(uid)
            out.append({
                "user_id": uid,
                "name": name,
                "role": role,
                "note": (it.get("note") or "").strip(),
            })
        return out
    except Exception as e:
        log.debug("[msg_req] не удалось загрузить контакты: %s", type(e).__name__)
        return []


def _contact_priority(role: str) -> int:
    return {"vip": 0, "trusted": 1, "himari": 2, "guest": 3, "blocked": 9}.get(role, 5)


def _tokenize_with_spans(text: str) -> list[tuple[str, int, int]]:
    return [(m.group(0), m.start(), m.end()) for m in re.finditer(r"[А-Яа-яЁёA-Za-z0-9_@]+", text or "")]


def _match_contact_in_text(text: str, contacts: Optional[list[dict]] = None) -> tuple[list[dict], tuple[int, int] | None]:
    """Ищет контакт в тексте. Возвращает (отсортированные кандидаты, (start, end) совпадения)."""
    if contacts is None:
        contacts = _load_contacts()
    if not contacts:
        return [], None

    tokens = _tokenize_with_spans(text)
    if not tokens:
        return [], None

    best_matches: list[tuple[int, int, int, int, dict, tuple[int, int]]] = []
    # (score, word_count, -role_prio, -start, contact, span)

    for contact in contacts:
        if contact["role"] == "blocked":
            continue
        uid_str = str(contact["user_id"])
        cname = contact["name"]
        c_words = [w for w in re.split(r"\s+", cname) if _norm(w)]

        # 1. Прямое совпадение по Telegram ID
        for tok, start, end in tokens:
            cleaned_tok = tok.lstrip("@")
            if cleaned_tok == uid_str and len(uid_str) >= 4:
                best_matches.append((4, 1, -_contact_priority(contact["role"]), -start, contact, (start, end)))
                break

        # 2. Многословное имя (например, «Саша Иванов» ↔ «Саше Иванову»)
        if len(c_words) >= 2:
            w_n = len(c_words)
            for i in range(len(tokens) - w_n + 1):
                scores = [name_match_score(tokens[i + j][0], c_words[j]) for j in range(w_n)]
                if all(s >= 2 for s in scores):
                    avg_score = min(scores) + 1  # бонус за полное имя
                    span = (tokens[i][1], tokens[i + w_n - 1][2])
                    best_matches.append((avg_score, w_n, -_contact_priority(contact["role"]), -span[0], contact, span))
                    break

        # 3. Однословное имя (или первое/главное слово имени)
        primary_word = c_words[0] if c_words else cname
        for idx, (tok, start, end) in enumerate(tokens):
            sc = name_match_score(tok, primary_word)
            if sc >= 2:
                # Чуть выше приоритет, если имя стоит ближе к началу (сразу после глагола)
                pos_bonus = 1 if idx <= 2 else 0
                best_matches.append((sc, pos_bonus, -_contact_priority(contact["role"]), -start, contact, (start, end)))
                break

        # 4. Заметка/алиас (только точное или падежное совпадение >= 4 букв)
        if contact.get("note"):
            note_words = [w for w in re.findall(r"[А-Яа-яЁёA-Za-z0-9]{4,}", contact["note"])]
            for nw in note_words[:4]:
                for tok, start, end in tokens:
                    if name_match_score(tok, nw) >= 2:
                        # Не путаем с обычными словами («друг», «брат», «коллега»)
                        if _norm(nw) in ("друг", "подруга", "брат", "сестра", "мама", "папа", "коллега", "одногруппник", "знакомый", "знакомая", "приятель", "парень", "девушка", "сосед", "босс"):
                            continue
                        best_matches.append((1, 0, -_contact_priority(contact["role"]), -start, contact, (start, end)))
                        break

    if not best_matches:
        return [], None

    # Оставляем лучшую запись на каждого user_id
    by_uid: dict[int, tuple] = {}
    for m in best_matches:
        uid = m[4]["user_id"]
        if uid not in by_uid or m[:4] > by_uid[uid][:4]:
            by_uid[uid] = m

    ranked = sorted(by_uid.values(), key=lambda x: x[:4], reverse=True)
    top = ranked[0]
    top_score = top[0]
    top_prio = top[2]

    # Если несколько контактов с одинаковым лучшим счётом и одинаковым приоритетом роли — уточняем
    ties = [r for r in ranked if r[0] == top_score and r[2] == top_prio]
    if len(ties) > 1:
        return [r[4] for r in ties[:5]], ties[0][5]
    return [top[4]], top[5]


# ── Разбор текста просьбы ────────────────────────────────────────────

def _clean_message_body(body: str) -> str:
    s = (body or "").strip()
    # Убираем служебные хвосты/начала: «в телеграм», «дословно», «от себя», «что», «чтобы»
    s = _CHANNEL_PHRASE_RX.sub(" ", s)
    s = _LITERAL_MODE_RX.sub(" ", s)
    s = _SAKURA_MODE_RX.sub(" ", s)
    s = _FORCE_CONFIRM_RX.sub(" ", s)
    s = _FORCE_INSTANT_RX.sub(" ", s)
    s = re.sub(r"\s+", " ", s).strip()
    s = re.sub(r"^(?:пожалуйста|пож|пару\s+слов|пару\s+строк|ему|ей|им)[,.\s]+", "", s, flags=re.IGNORECASE).strip()
    s = re.sub(r"^[,.:;!\-—\s]+", "", s)
    s = re.sub(r"^(?:чтобы|что|будто|про\s+то\s+что)\s+", "", s, flags=re.IGNORECASE)
    s = s.strip(" ,.")
    # Если весь текст обёрнут в кавычки — снимаем внешние кавычки
    if len(s) >= 2 and ((s[0] == "«" and s[-1] == "»") or (s[0] == '"' and s[-1] == '"')):
        s = s[1:-1].strip()
    # Убираем одиночные висячие кавычки на краях
    s = s.strip("«»\"").strip()
    # Убираем висячие предлоги на краях («спроси у Жендоуса ...» / «поздоровайся с ...»)
    s = re.sub(r"^(?:у|с|со|к|ко|перед|для|от|про)\s+", "", s, flags=re.IGNORECASE).strip(" ,.")
    s = re.sub(r"\s+(?:в|на|для|ему|ей|у|с|со|перед)$", "", s, flags=re.IGNORECASE).strip(" ,.")
    if re.fullmatch(r"(?:у|с|со|к|ко|перед|для|от|в|на|про|ему|ей|им)", s, flags=re.IGNORECASE):
        return ""
    return s


def _capitalize_first(s: str) -> str:
    if not s:
        return s
    return s[0].upper() + s[1:]


def _default_send_confirm() -> bool:
    try:
        from modules import guest_config
        return bool(guest_config.load().get("send_confirm", False))
    except Exception:
        return False


def parse_send_request(text: str, contacts: Optional[list[dict]] = None) -> Optional[dict]:
    """Разбирает просьбу отправить сообщение человеку.

    Возвращает dict:
      {
        "candidates": [contact, ...],   # 1 или несколько (если неоднозначно)
        "text": str,                    # очищенный текст сообщения (может быть "")
        "mode": "literal" | "sakura",
      }
    или None, если это не просьба об отправке сообщения известному контакту.
    """
    raw = (text or "").strip()
    if not raw:
        return None

    stripped = _LEADING_FILLER_RX.sub("", raw).strip()
    vm = _SEND_VERB_RX.match(stripped)
    if not vm:
        # Допускаем «в телеграм напиши ...» / «Жендоусу напиши ...»
        vm = _SEND_VERB_RX.search(stripped)
        if not vm or vm.start() > 24:
            return None
        # Не перехватываем вопросы в прошедшем времени («ты написала Жене?», «что я спросил»)
        if stripped.endswith("?"):
            prefix = stripped[: vm.start()].strip()
            if not re.match(r"^(?:(?:в|на)\s+\w+|можешь\s+|сможешь\s+)?$", prefix, re.IGNORECASE):
                return None

    verb_low = vm.group(0).lower().strip()
    if _SAKURA_MODE_RX.search(stripped):
        mode = "sakura"
    elif _LITERAL_MODE_RX.search(stripped):
        mode = "literal"
    else:
        try:
            from modules import guest_config
            mode = guest_config.load().get("default_send_mode", "sakura")
            if mode not in ("sakura", "literal"):
                mode = "sakura"
        except Exception:
            mode = "sakura"

    # Не перехватываем запросы «скинь в телегу рецепт» (самому Мастеру в TG)
    # без имени контакта — просто убираем глагол и ищем контакт в остатке.
    after_verb = stripped[vm.end():]
    before_verb = stripped[: vm.start()]

    # Если есть «что» / «чтобы» / двоеточие / кавычки — сначала ищем адресата ДО разделителя
    delim_m = re.search(r"[:«\"]|(?<!\w)(?:что|чтобы)(?!\w)", after_verb, re.IGNORECASE)
    search_zone = (before_verb + " " + after_verb[: delim_m.start()]) if delim_m else (before_verb + " " + after_verb)
    candidates, span = _match_contact_in_text(search_zone, contacts)

    if not candidates and delim_m:
        # Редкий порядок: «передай, что я опоздаю, Жене»
        candidates, span = _match_contact_in_text(after_verb, contacts)
        if not candidates:
            return None
        body_raw = after_verb[: span[0]] + " " + after_verb[span[1]:]
    elif not candidates:
        return None
    else:
        # Вырезаем найденный span адресата из правильной строки (не по номинативу!)
        if span is not None:
            s_start, s_end = span
            # Если совпадение попало в `before_verb`
            if s_end <= len(before_verb):
                body_raw = after_verb
            else:
                offset = len(before_verb) + 1  # пробел при склейке
                rel_start = max(0, s_start - offset)
                rel_end = max(0, s_end - offset)
                body_raw = after_verb[:rel_start] + " " + after_verb[rel_end:]
        else:
            body_raw = after_verb

    # Если после глагола осталось двоеточие или «что/чтобы», берём текст справа от него
    m_colon = re.match(r"^\s*[,.:;!\-—]*\s*(.+)$", body_raw, re.DOTALL)
    body = _clean_message_body(m_colon.group(1) if m_colon else body_raw)

    # Убираем повторный служебный оборот/вежливость в начале
    body = re.sub(r"^(?:пожалуйста|пож|пару\s+слов|пару\s+строк|ему|ей|им)[,.\s]+", "", body, flags=re.IGNORECASE).strip()

    # Для «поздоровайся с Жендоусом» / «поблагодари Диму» без отдельного текста — смысл уже в глаголе
    if not body and verb_low in _STANDALONE_ACTION_VERBS:
        body = _STANDALONE_ACTION_VERBS[verb_low]
        mode = "sakura"

    if _FORCE_CONFIRM_RX.search(stripped):
        auto_send = False
    elif _FORCE_INSTANT_RX.search(stripped):
        auto_send = True
    else:
        auto_send = not _default_send_confirm()

    if body and mode == "literal":
        body = _capitalize_first(body)

    return {
        "candidates": candidates,
        "text": body,
        "mode": mode,
        "auto_send": auto_send,
        "action_verb": verb_low,
    }


# ── Проверка подтверждений (с расширением для отправки) ──────────────

def check_send_confirmation(text: str) -> str | None:
    from sakura_core.session import check_confirmation
    verdict = check_confirmation(text)
    if verdict is not None:
        return verdict
    tokens = [t.lower() for t in re.findall(r"[А-Яа-яЁёA-Za-z]+", text or "")]
    if tokens and len(tokens) <= 3 and tokens[0] in _EXTRA_CONFIRM_WORDS:
        if not any(w in tokens for w in ("не", "нет", "стоп", "отмена")):
            return "confirm"
    return None


def _is_rewrite_request(text: str) -> bool:
    tl = (text or "").lower().strip().rstrip(".!?,")
    return any(tl == w or tl.startswith(w + " ") for w in _REWRITE_CMD_WORDS)


# ── Переписывание от лица Сакуры (через гостевой API-ключ!) ──────────

async def rewrite_draft_as_sakura(draft: MessageDraft, *, variation: bool = False) -> str:
    """Формулирует черновик от лица Сакуры без утечки памяти Мастера и через гостевой ключ."""
    import config
    from sakura_core import llm
    from sakura_core.prompt import _build_guest_system

    role = draft.recipient_role if draft.recipient_role in ("vip", "trusted", "himari", "guest") else "guest"
    system = await asyncio.to_thread(_build_guest_system, role, draft.recipient_name, draft.recipient_id)
    prev_hint = (
        f"\nПредыдущий вариант был: «{draft.draft_text}». Сформулируй иначе — свежее и естественнее."
        if variation and draft.draft_text and draft.draft_text != draft.raw_text
        else ""
    )
    verb_ctx = (draft.action_verb or "напиши").strip()
    prompt = (
        f"Мастер попросил тебя выполнить просьбу ({verb_ctx}) для собеседника «{draft.recipient_name}» "
        f"в своём стиле.\n"
        f"Суть просьбы Мастера: {draft.raw_text}{prev_hint}\n\n"
        f"Строгие правила:\n"
        f"— Пиши от СВОЕГО лица (женский род: «пишу», «спрашиваю», «передаю»). НЕ называй себя словом «Сакура».\n"
        f"— Слова Мастера от первого лица («я», «мой», «мне», «калибрую», «проверяю») ОБЯЗАТЕЛЬНО переводи "
        f"в третье лицо о Мастере («Мастер сейчас проверяет…», «он калибрует…»). Не приписывай действия Мастера себе!\n"
        f"— Если просьба — вопрос («спроси», «узнай», «уточни»), задай прямой живой вопрос.\n"
        f"— Выдай ТОЛЬКО готовое короткое сообщение напрямую собеседнику — без кавычек, без пояснений и без секретов Мастера."
    )

    api_key, key_source = config.get_guest_key()
    is_pinned = key_source in ("TTS_API_KEY", "GUEST_API_KEY")
    kw: dict[str, Any] = {
        "system": system,
        "chain": config.MODEL_CHAIN,
        "audience": "guest",
        "max_tokens": 220,
    }
    if api_key and is_pinned:
        kw["api_key"] = api_key
        kw["pin_key"] = True
        kw["_route"] = "guest"

    result = await llm.generate(prompt, **kw)
    if not result and is_pinned:
        from modules import guest_config
        if guest_config.allow_main_key_fallback():
            fb_key = config.get_active_key()
            if fb_key and fb_key != api_key:
                result = await llm.generate(
                    prompt, system=system, chain=config.MODEL_CHAIN,
                    audience="guest", max_tokens=220, api_key=fb_key, _route="guest",
                )
    cleaned = llm.clean_reply(result).strip().strip("«»\"")
    return cleaned or draft.raw_text


# ── Отправка и запись в историю собеседника ──────────────────────────

async def deliver_draft(draft: MessageDraft, send_fn: Callable[[int, str], Any]) -> str:
    text = (draft.draft_text or "").strip()
    if not text:
        raise ValueError("пустой текст сообщения")
    await send_fn(int(draft.recipient_id), text)
    try:
        from modules.users import add_guest_message
        await asyncio.to_thread(
            add_guest_message, int(draft.recipient_id), "model", text, name=draft.recipient_name
        )
    except Exception as e:
        log.debug("[msg_req] не записала исходящее в историю: %s", type(e).__name__)
    log.info("[msg_req] отправлено recipient=%s role=%s mode=%s len=%d",
             draft.recipient_id, draft.recipient_role, draft.mode, len(text))
    return text


# ── Рендер карточек для Telegram и голоса ────────────────────────────

def render_draft_card(draft: MessageDraft) -> tuple[str, list[list[tuple[str, str]]]]:
    role_lbl = _ROLE_LABELS.get(draft.recipient_role, draft.recipient_role)

    if draft.state == "choose_recipient":
        lines = ["Кому именно отправить?"]
        if draft.raw_text:
            lines.append(f"Текст: «{draft.raw_text}»")
        rows: list[list[tuple[str, str]]] = []
        for c in draft.candidates:
            r_lbl = _ROLE_LABELS.get(c["role"], c["role"])
            btn = f"{c['name']} ({r_lbl})"[:40]
            rows.append([(btn, f"msend:pick:{draft.id}:{c['user_id']}")])
        rows.append([("❌ Отмена", f"msend:no:{draft.id}")])
        return "\n".join(lines), rows

    if draft.state == "awaiting_text":
        return (
            f"Что передать {draft.recipient_name} ({role_lbl})?\nНапиши текст следующим сообщением.",
            [[("❌ Отмена", f"msend:no:{draft.id}")]],
        )

    if draft.state == "awaiting_edit":
        return (
            f"Сейчас для {draft.recipient_name}:\n«{draft.draft_text}»\n\nНапиши новый текст сообщения.",
            [[("↩ Оставить прежний", f"msend:back:{draft.id}"), ("❌ Отмена", f"msend:no:{draft.id}")]],
        )

    mode_lbl = "в стиле Сакуры" if draft.mode == "sakura" else "дословно"
    text = (
        f"✉️ Отправить {draft.recipient_name} ({role_lbl}) в Telegram?\n"
        f"Режим: {mode_lbl}\n\n"
        f"«{draft.draft_text}»"
    )
    if draft.mode == "sakura":
        rows = [
            [("✅ Отправить", f"msend:ok:{draft.id}"), ("❌ Отмена", f"msend:no:{draft.id}")],
            [("🔄 Другой", f"msend:rw2:{draft.id}"), ("↩ Дословно", f"msend:lit:{draft.id}"), ("✏️ Изменить", f"msend:ed:{draft.id}")],
        ]
    else:
        rows = [
            [("✅ Отправить", f"msend:ok:{draft.id}"), ("❌ Отмена", f"msend:no:{draft.id}")],
            [("✨ В стиле Сакуры", f"msend:rw:{draft.id}"), ("✏️ Изменить", f"msend:ed:{draft.id}")],
        ]
    return text, rows


def voice_preview_text(draft: MessageDraft) -> str:
    if draft.state == "choose_recipient":
        names = ", ".join(f"{i + 1} — {c['name']}" for i, c in enumerate(draft.candidates))
        return f"Нашлось несколько контактов: {names}. Кому отправить?"
    if draft.state == "awaiting_text":
        return f"Что передать {draft.recipient_name}?"
    return f"Отправить {draft.recipient_name} в Telegram: «{draft.draft_text}»? Скажи «да» или «нет»."


# ── Главная точка входа из conversation/vip_message.py ───────────────

def try_handle_message_request(text: str, *, surface: Optional[str] = None):
    """Синхронный обработчик для слоя conversation. Возвращает Reply | None."""
    from conversation import Reply

    src = "telegram" if surface in ("tg", "telegram") else "voice"
    pending = get_pending()

    if pending is not None:
        raw_t = (text or "").strip()

        if pending.state == "choose_recipient":
            verdict = check_send_confirmation(raw_t)
            if verdict == "deny":
                clear_pending()
                return Reply(text="Хорошо, отменила.")
            picked = None
            m_num = re.fullmatch(r"\s*(\d+)\s*\.?\s*", raw_t)
            if m_num:
                idx = int(m_num.group(1)) - 1
                if 0 <= idx < len(pending.candidates):
                    picked = pending.candidates[idx]
            else:
                matches, _ = _match_contact_in_text(raw_t, pending.candidates)
                if len(matches) == 1:
                    picked = matches[0]
            if picked is not None:
                pending.recipient_id = picked["user_id"]
                pending.recipient_name = picked["name"]
                pending.recipient_role = picked["role"]
                pending.candidates = []
                pending.until = time.monotonic() + _ttl_for(pending.source)
                if pending.raw_text:
                    pending.state = "confirm"
                    if pending.auto_send:
                        return Reply(actions=(("msg_auto_send", pending.id),))
                    if pending.mode == "sakura":
                        return Reply(actions=(("msg_rewrite_draft", pending.id),))
                    return Reply(text=voice_preview_text(pending), send_draft_id=pending.id)
                pending.state = "awaiting_text"
                return Reply(text=voice_preview_text(pending), send_draft_id=pending.id)
            clear_pending()

        elif pending.state in ("awaiting_text", "awaiting_edit"):
            verdict = check_send_confirmation(raw_t)
            if verdict == "deny":
                clear_pending()
                return Reply(text="Хорошо, отменила.")
            if raw_t:
                cleaned = _capitalize_first(_clean_message_body(raw_t)) or raw_t
                pending.raw_text = cleaned
                pending.draft_text = cleaned
                was_awaiting_text = pending.state == "awaiting_text"
                pending.state = "confirm"
                pending.until = time.monotonic() + _ttl_for(pending.source)
                if was_awaiting_text and pending.auto_send:
                    return Reply(actions=(("msg_auto_send", pending.id),))
                if was_awaiting_text and pending.mode == "sakura":
                    return Reply(actions=(("msg_rewrite_draft", pending.id),))
                pending.mode = "literal"
                return Reply(text=voice_preview_text(pending), send_draft_id=pending.id)

        elif pending.state == "confirm":
            verdict = check_send_confirmation(raw_t)
            if verdict == "confirm":
                draft = pending
                clear_pending()
                return Reply(
                    text=f"Передала {draft.recipient_name}: «{draft.draft_text}»",
                    send_tg=(draft.recipient_id, draft.draft_text, draft.recipient_name),
                )
            if verdict == "deny":
                clear_pending()
                return Reply(text="Хорошо, не отправляю.")
            if _is_rewrite_request(raw_t):
                pending.mode = "sakura"
                pending.until = time.monotonic() + _ttl_for(pending.source)
                return Reply(actions=(("msg_rewrite_draft", pending.id),))
            m_edit = _INLINE_EDIT_RX.match(raw_t)
            if m_edit:
                new_body = _capitalize_first(_clean_message_body(m_edit.group(1)))
                if new_body:
                    pending.raw_text = new_body
                    pending.draft_text = new_body
                    pending.mode = "literal"
                    pending.until = time.monotonic() + _ttl_for(pending.source)
                    return Reply(text=voice_preview_text(pending), send_draft_id=pending.id)
            # Любая другая фраза сбрасывает ожидание и идёт дальше
            clear_pending()

    parsed = parse_send_request(text)
    if parsed is None:
        return None

    candidates = parsed["candidates"]
    body = parsed["text"]
    mode = parsed["mode"]
    auto_send = bool(parsed.get("auto_send", False))
    action_verb = parsed.get("action_verb", "напиши")

    if len(candidates) > 1:
        draft = _set_pending(MessageDraft(
            id=_new_draft_id(),
            recipient_id=0,
            recipient_name="",
            recipient_role="",
            raw_text=body,
            draft_text=body,
            mode=mode,
            state="choose_recipient",
            auto_send=auto_send,
            action_verb=action_verb,
            candidates=candidates,
            source=src,
            until=time.monotonic() + _ttl_for(src),
        ))
        return Reply(text=voice_preview_text(draft), send_draft_id=draft.id)

    c = candidates[0]
    state = "confirm" if body else "awaiting_text"
    draft = _set_pending(MessageDraft(
        id=_new_draft_id(),
        recipient_id=c["user_id"],
        recipient_name=c["name"],
        recipient_role=c["role"],
        raw_text=body,
        draft_text=body,
        mode=mode,
        state=state,
        auto_send=auto_send,
        action_verb=action_verb,
        source=src,
        until=time.monotonic() + _ttl_for(src),
    ))
    if state == "confirm" and auto_send:
        return Reply(actions=(("msg_auto_send", draft.id),))
    if state == "confirm" and mode == "sakura":
        return Reply(actions=(("msg_rewrite_draft", draft.id),))
    return Reply(text=voice_preview_text(draft), send_draft_id=draft.id)


async def send_contact_message_tool(
    recipient: str,
    text: str,
    intent: str = "напиши",
    mode: Optional[str] = None,
) -> str:
    """Безопасный вызов отправки сообщения контакту из LLM Function Calling."""
    contacts = await asyncio.to_thread(_load_contacts)
    cands, _ = _match_contact_in_text(recipient or "", contacts)
    if not cands:
        names = ", ".join(c["name"] for c in contacts if c["role"] != "blocked")[:200]
        return f"Контакт «{recipient}» не найден. Доступные контакты: {names or 'список пуст'}."
    if len(cands) > 1:
        opts = ", ".join(f"{c['name']} ({_ROLE_LABELS.get(c['role'], c['role'])})" for c in cands)
        return f"Найдено несколько подходящих контактов: {opts}. Уточни у Мастера, кому именно отправить."

    c = cands[0]
    body = _clean_message_body(text or "")
    if not body:
        return f"Не указан текст сообщения для {c['name']}. Спроси у Мастера, что передать."

    from modules import guest_config
    cfg = await asyncio.to_thread(guest_config.load)
    eff_mode = mode if mode in ("sakura", "literal") else cfg.get("default_send_mode", "sakura")
    confirm_needed = bool(cfg.get("send_confirm", False))

    draft = MessageDraft(
        id=_new_draft_id(),
        recipient_id=c["user_id"],
        recipient_name=c["name"],
        recipient_role=c["role"],
        raw_text=body,
        draft_text=_capitalize_first(body) if eff_mode == "literal" else body,
        mode=eff_mode,
        state="confirm",
        auto_send=not confirm_needed,
        action_verb=(intent or "напиши").strip(),
        source="telegram",
        until=time.monotonic() + TG_DRAFT_TTL_S,
    )

    if eff_mode == "sakura":
        draft.draft_text = await rewrite_draft_as_sakura(draft)

    if confirm_needed:
        _set_pending(draft)
        return (
            f"Черновик для {draft.recipient_name} готов, но включено подтверждение. "
            f"Спроси у Мастера подтверждение на отправку точного текста: «{draft.draft_text}»."
        )

    sender = get_tg_sender()
    if sender is None:
        return "Telegram-отправитель сейчас недоступен."

    await deliver_draft(draft, sender)
    return f"Сообщение успешно отправлено контакту {draft.recipient_name} в Telegram. Ответь Мастеру кратко: «Отправила.»"


# ── aiogram-обёртки для Telegram ─────────────────────────────────────

def _kb(rows: list[list[tuple[str, str]]]):
    from aiogram.types import InlineKeyboardButton, InlineKeyboardMarkup
    return InlineKeyboardMarkup(inline_keyboard=[
        [InlineKeyboardButton(text=lbl, callback_data=cb) for lbl, cb in row]
        for row in rows
    ])


async def send_tg_draft_card(target, draft_id: str, *, edit: bool = False) -> bool:
    draft = get_pending(draft_id)
    if draft is None:
        return False
    text, rows = render_draft_card(draft)
    markup = _kb(rows)
    if edit:
        try:
            await target.edit_text(text, reply_markup=markup)
            return True
        except Exception:
            pass
    await target.answer(text, reply_markup=markup)
    return True


async def tg_callback_impl(callback, bot) -> None:
    data = (callback.data or "").split(":")
    if len(data) < 3 or data[0] != "msend":
        try:
            await callback.answer()
        except Exception:
            pass
        return

    op, draft_id = data[1], data[2]
    draft = get_pending(draft_id)
    if draft is None:
        try:
            await callback.answer("Эта просьба уже устарела или отменена.", show_alert=True)
        except Exception:
            pass
        try:
            await callback.message.edit_reply_markup(reply_markup=None)
        except Exception:
            pass
        return

    if op == "no":
        clear_pending()
        try:
            await callback.answer("Отменено")
        except Exception:
            pass
        try:
            await callback.message.edit_text("Хорошо, не отправляю.", reply_markup=None)
        except Exception:
            await callback.message.answer("Хорошо, не отправляю.")
        return

    if op == "ok":
        if draft.state != "confirm" or not draft.draft_text:
            try:
                await callback.answer("Сначала укажи текст сообщения.", show_alert=True)
            except Exception:
                pass
            return
        clear_pending()
        try:
            await callback.answer("Отправляю...")
        except Exception:
            pass
        try:
            sent = await deliver_draft(draft, lambda uid, txt: bot.send_message(uid, txt))
            done_txt = f"✅ Отправлено {draft.recipient_name}:\n«{sent}»"
            try:
                await callback.message.edit_text(done_txt, reply_markup=None)
            except Exception:
                await callback.message.answer(done_txt)
        except Exception as e:
            log.error("[msg_req] ошибка отправки: %s", e)
            await callback.message.answer(f"Не получилось отправить {draft.recipient_name}.")
        return

    if op in ("rw", "rw2"):
        try:
            await callback.answer("Формулирую в стиле Сакуры...")
        except Exception:
            pass
        draft.mode = "sakura"
        draft.draft_text = await rewrite_draft_as_sakura(draft, variation=(op == "rw2"))
        draft.state = "confirm"
        draft.until = time.monotonic() + TG_DRAFT_TTL_S
        await send_tg_draft_card(callback.message, draft.id, edit=True)
        return

    if op == "lit":
        draft.mode = "literal"
        draft.draft_text = draft.raw_text
        draft.state = "confirm"
        draft.until = time.monotonic() + TG_DRAFT_TTL_S
        try:
            await callback.answer("Дословный текст")
        except Exception:
            pass
        await send_tg_draft_card(callback.message, draft.id, edit=True)
        return

    if op == "ed":
        draft.state = "awaiting_edit"
        draft.until = time.monotonic() + TG_DRAFT_TTL_S
        try:
            await callback.answer()
        except Exception:
            pass
        await send_tg_draft_card(callback.message, draft.id, edit=True)
        return

    if op == "back":
        draft.state = "confirm"
        draft.until = time.monotonic() + TG_DRAFT_TTL_S
        try:
            await callback.answer()
        except Exception:
            pass
        await send_tg_draft_card(callback.message, draft.id, edit=True)
        return

    if op == "pick" and len(data) >= 4 and data[3].isdigit():
        uid = int(data[3])
        picked = next((c for c in draft.candidates if c["user_id"] == uid), None)
        if picked is None:
            try:
                await callback.answer("Контакт не найден.", show_alert=True)
            except Exception:
                pass
            return
        draft.recipient_id = picked["user_id"]
        draft.recipient_name = picked["name"]
        draft.recipient_role = picked["role"]
        draft.candidates = []
        draft.state = "confirm" if draft.raw_text else "awaiting_text"
        draft.until = time.monotonic() + TG_DRAFT_TTL_S
        if draft.state == "confirm" and draft.auto_send:
            clear_pending()
            try:
                await callback.answer("Отправляю...")
            except Exception:
                pass
            try:
                if draft.mode == "sakura":
                    draft.draft_text = await rewrite_draft_as_sakura(draft)
                sent = await deliver_draft(draft, lambda uid, txt: bot.send_message(uid, txt))
                done_txt = f"✅ Отправлено {draft.recipient_name}:\n«{sent}»"
                try:
                    await callback.message.edit_text(done_txt, reply_markup=None)
                except Exception:
                    await callback.message.answer(done_txt)
            except Exception as e:
                log.error("[msg_req] ошибка отправки: %s", e)
                await callback.message.answer(f"Не получилось отправить {draft.recipient_name}.")
            return
        if draft.state == "confirm" and draft.mode == "sakura":
            try:
                await callback.answer("Формулирую в стиле Сакуры...")
            except Exception:
                pass
            draft.draft_text = await rewrite_draft_as_sakura(draft)
        else:
            try:
                await callback.answer()
            except Exception:
                pass
        await send_tg_draft_card(callback.message, draft.id, edit=True)
        return


async def tg_pending_input_impl(message, bot) -> bool:
    """Перехватывает ответ Мастера на активный черновик отправки в Telegram."""
    draft = get_pending()
    if draft is None or draft.source != "telegram":
        return False
    text = (message.text or "").strip()
    if not text:
        return False

    if draft.state in ("awaiting_text", "awaiting_edit"):
        if check_send_confirmation(text) == "deny":
            clear_pending()
            await message.answer("Хорошо, отменила.")
            return True
        cleaned = _capitalize_first(_clean_message_body(text)) or text
        was_awaiting_text = draft.state == "awaiting_text"
        draft.raw_text = cleaned
        draft.draft_text = cleaned
        draft.state = "confirm"
        draft.until = time.monotonic() + TG_DRAFT_TTL_S
        if was_awaiting_text and draft.auto_send:
            clear_pending()
            try:
                if draft.mode == "sakura":
                    draft.draft_text = await rewrite_draft_as_sakura(draft)
                sent = await deliver_draft(draft, lambda uid, txt: bot.send_message(uid, txt))
                await message.answer(f"✅ Отправлено {draft.recipient_name}:\n«{sent}»")
            except Exception as e:
                log.error("[msg_req] ошибка отправки: %s", e)
                await message.answer(f"Не получилось отправить {draft.recipient_name}.")
            return True
        if was_awaiting_text and draft.mode == "sakura":
            draft.draft_text = await rewrite_draft_as_sakura(draft)
        else:
            draft.mode = "literal"
        await send_tg_draft_card(message, draft.id, edit=False)
        return True

    if draft.state == "confirm":
        verdict = check_send_confirmation(text)
        if verdict == "confirm":
            clear_pending()
            try:
                sent = await deliver_draft(draft, lambda uid, txt: bot.send_message(uid, txt))
                await message.answer(f"✅ Отправлено {draft.recipient_name}:\n«{sent}»")
            except Exception as e:
                log.error("[msg_req] ошибка отправки: %s", e)
                await message.answer(f"Не получилось отправить {draft.recipient_name}.")
            return True
        if verdict == "deny":
            clear_pending()
            await message.answer("Хорошо, не отправляю.")
            return True
        if _is_rewrite_request(text):
            draft.mode = "sakura"
            draft.draft_text = await rewrite_draft_as_sakura(draft)
            draft.until = time.monotonic() + TG_DRAFT_TTL_S
            await send_tg_draft_card(message, draft.id, edit=False)
            return True
        m_edit = _INLINE_EDIT_RX.match(text)
        if m_edit:
            new_body = _capitalize_first(_clean_message_body(m_edit.group(1)))
            if new_body:
                draft.raw_text = new_body
                draft.draft_text = new_body
                draft.mode = "literal"
                draft.until = time.monotonic() + TG_DRAFT_TTL_S
                await send_tg_draft_card(message, draft.id, edit=False)
                return True
        # Обычная новая фраза — сбрасываем черновик и пропускаем дальше
        clear_pending()
        return False

    if draft.state == "choose_recipient":
        if check_send_confirmation(text) == "deny":
            clear_pending()
            await message.answer("Хорошо, отменила.")
            return True
        picked = None
        m_num = re.fullmatch(r"\s*(\d+)\s*\.?\s*", text)
        if m_num:
            idx = int(m_num.group(1)) - 1
            if 0 <= idx < len(draft.candidates):
                picked = draft.candidates[idx]
        else:
            matches, _ = _match_contact_in_text(text, draft.candidates)
            if len(matches) == 1:
                picked = matches[0]
        if picked is None:
            clear_pending()
            return False
        draft.recipient_id = picked["user_id"]
        draft.recipient_name = picked["name"]
        draft.recipient_role = picked["role"]
        draft.candidates = []
        draft.state = "confirm" if draft.raw_text else "awaiting_text"
        draft.until = time.monotonic() + TG_DRAFT_TTL_S
        if draft.state == "confirm" and draft.auto_send:
            clear_pending()
            try:
                if draft.mode == "sakura":
                    draft.draft_text = await rewrite_draft_as_sakura(draft)
                sent = await deliver_draft(draft, lambda uid, txt: bot.send_message(uid, txt))
                await message.answer(f"✅ Отправлено {draft.recipient_name}:\n«{sent}»")
            except Exception as e:
                log.error("[msg_req] ошибка отправки: %s", e)
                await message.answer(f"Не получилось отправить {draft.recipient_name}.")
            return True
        if draft.state == "confirm" and draft.mode == "sakura":
            draft.draft_text = await rewrite_draft_as_sakura(draft)
        await send_tg_draft_card(message, draft.id, edit=False)
        return True

    return False
