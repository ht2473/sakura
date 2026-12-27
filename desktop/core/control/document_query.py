"""Разбор слов, фраз и календарных периодов без сетевых запросов и словарей на диске."""
from __future__ import annotations

import re
from datetime import date, datetime, timedelta

IMAGES = frozenset({"png", "jpg", "jpeg", "webp"})
_FORMATS = {
    "txt": {"txt"}, "md": {"md"}, "csv": {"csv"}, "pdf": {"pdf"}, "пдф": {"pdf"},
    "docx": {"docx"}, "word": {"docx"}, "ворд": {"docx"},
    "xlsx": {"xlsx"}, "excel": {"xlsx"}, "эксель": {"xlsx"},
    "pptx": {"pptx"}, "powerpoint": {"pptx"},
    "текстовый": {"txt", "md"}, "таблиц": {"csv", "xlsx"}, "презентаци": {"pptx"},
    "jpg": {"jpg", "jpeg"}, "jpeg": {"jpg", "jpeg"}, "png": {"png"}, "webp": {"webp"},
    "фото": IMAGES,
}
ALLOWED = frozenset().union(*_FORMATS.values())
_SKIP = set("""
    найди поищи найти поиск файл файлы документа документ документы мне мой моя мою мои нужен нужна нужный
    скинь отправь пожалуйста где про какой какая которая котором который которой была было были папке папки
    есть названием содержимым еще там тот эта эти чтобы помню назывался называлась называется название
    открывал открывала скачивал скачал скачала делал делала работал работала писал писала редактировал сохранил
    сохранила текстом фразой тему словами помнишь кажется что это она вроде может или дата
    снимал снял снято сделано сделал сделала год года году местами около рядом возле стою лет назад прошлой
    последний последнюю последние свежий самая самый свежую свежие версию для текст виден написано
    изображен времени примерно течение без так как тип типа экран экрана пришли покажи
    недавний недавнюю последняя потерял потеряла могу вспомнить начиналось лежит находился находится
    тогда этот такую ту шла речь насчет поводу нужно требуется открывали присылали
    словом упоминание упоминается связано связанный связанная связанные
    вспомни никак более был самое
""".split())
_MONTHS = ("январ", "феврал", "март", "апрел", "ма", "июн", "июл", "август", "сентябр", "октябр", "ноябр", "декабр")
_MONTH = r"(?:январ[ьяе]|феврал[ьяе]|март[ае]?|апрел[ьяе]|ма[йяе]|ию[нл][ьяе]|август[ае]?|" \
         r"сентябр[ьяе]|октябр[ьяе]|ноябр[ьяе]|декабр[ьяе])"
_DATE = re.compile(
    r"\b(?:сегодня|вчера|позавчера|(?:прошлую|эту|прошлой|этой) недел[юе]|(?:прошлый|этот) месяц|"
    r"\d{2}\.\d{2}\.\d{4}|\d{4}-\d{2}-\d{2}|(?:последни[ех] )?\d{1,3} (?:день|дня|дней)(?: назад)?|"
    r"(?:(?:в начале|в конце|\d{1,2}) )?" + _MONTH + r"(?: (?:\d{4}|прошлого года|этого года))?|"
    r"(?:(?:прошл|эт)(?:ой|ей|ую|ю|ое|о|им|ым) )?(?:лето|летом|весной|весну|осень|осенью|зимой|зиму)"
    r"(?: \d{4})?|(?:этот|прошлый|\d{4}) год[ау]?)\b")
_IMAGE = re.compile(r"фото(?:графи[а-я]+|чк[а-я]+)?|снимо?к[а-я]*|картинк[а-я]*|"
                    r"изображени[а-я]+|скрин(?:шот)?[а-я]*")
_SUFFIX = re.compile(r"(?<=[а-я]{4})(?:иями|ами|ями|ыми|ими|ого|его|ому|ему|иях|ям|ам|"
                     r"ые|ие|ий|ым|им|ых|их|ую|ая|ый|ое|ой|ом|ей|ем|ия|ию|ии|"
                     r"ов|ев|ах|ях|[аеиоуыья])$")
_SYNONYMS = (
    ("машин", "автомобил", "авто", "car"), ("расход", "трат", "затрат", "expenses"),
    ("доход", "выручк", "revenue"), ("договор", "контракт", "contract"),
    ("диплом", "вкр"), ("график", "диаграмм", "chart"), ("университет", "вуз", "универ"),
    ("смет", "бюджет", "budget"), ("поставщик", "контрагент"),
    ("квитанц", "чек", "receipt"), ("счет", "инвойс", "invoice"),
    ("доставк", "перевозк", "логистик"), ("резюм", "resume", "cv"),
    ("возврат", "возмещен", "refund"), ("практик", "стажировк"),
    ("заказ", "order"), ("скидк", "дисконт", "discount"),
    ("перелет", "авиабилет", "flight"), ("поездк", "путешеств", "trip"),
    ("квартир", "жиль", "аренд"), ("занят", "урок", "лекц"),
    ("платеж", "оплат", "платежк", "payment"), ("цен", "стоимост", "price"),
    ("расчет", "калькуляц"), ("проект", "project"), ("отчет", "report"),
    ("скриншот", "screenshot"), ("пейзаж", "ландшафт"),
    ("синий", "синюю", "синяя", "синее", "синей"),
)
_WORDS = re.compile(r"[^а-яa-z0-9]+")
_QUOTED = re.compile(
    r'(?:(?<!\S)(?P<skip>-|(?:без|кроме) )(?P<omit>«[^»]+»|"[^"]+"|[а-яa-z0-9]+)(?=\s|$))|'
    r'(?P<keep>«[^»]+»|"[^"]+")')
_CONTROL = re.compile(r"\b(?:последн\w*|свеж\w*|недавн\w*|сегодня|вчера|завтра|или|кроме|без|найди|пришли|покажи)\b")
_COMMON = _SKIP | set("новый новая новые важный важная просто копия версия старый старое старые".split())
_ENDINGS = frozenset("""
    а о е у ы и я ю ь ом ам ем ям ями ами ах ях ов ев ей ые ый ий ие ая яя ой
    ею ое ому ему ого его ым им ых их ыми ими ую юю ия ии ию иям иях иями ость ный ная ные
""".split())
_NEGATION = re.compile(r"\b(?:не|нет|без|кроме|исключи|любой|либо|или)\b")
_CONNECTORS = frozenset("и с а у в из о на по за про для об со файл документы документ мне".split())
_STRICT_WORDS = re.compile(r"[^а-яёa-z0-9]+")


def _literal(value):
    """Сравниваем только имя целиком, до замены ё, знаков пунктуации и окончаний."""
    raw = value.strip().lower()
    name = re.sub(r"^(?:файл|документ) +", "", raw)
    if name.startswith(("«", '"')):
        if not name.endswith("»" if name[0] == "«" else '"'):
            return ""
        name = name[1:-1]
    elif _CONTROL.search(name) or _DATE.search(name) or _NEGATION.search(name) or " -" in name:
        return ""
    stem, dot, ext = name.rpartition(".")
    if (not dot or not stem or stem.startswith((".", "~", "-")) or ext not in ALLOWED
            or not name.isprintable() or name.strip() != name or len(name) > 160
            or re.search(r'[\/\\:*?"<>|«»]', name)):
        return ""
    return name


def _period(value, today):
    if value in ("сегодня", "вчера", "позавчера"):
        start = today - timedelta(days=("сегодня", "вчера", "позавчера").index(value))
    elif value.endswith(("неделю", "неделе")):
        start = today - timedelta(days=today.weekday() + (7 if value.startswith("прош") else 0))
        return start, start + timedelta(days=7)
    elif value.endswith("месяц"):
        start = today.replace(day=1)
        if value.startswith("прош"):
            start = (start - timedelta(days=1)).replace(day=1)
        return start, (start + timedelta(days=31)).replace(day=1)
    elif days := re.search(r"(\d+) (?:день|дня|дней)", value):
        n = int(days[1])
        if n == 0:
            raise ValueError
        if not value.endswith("назад"):
            return today - timedelta(days=n - 1), today + timedelta(days=1)
        start = today - timedelta(days=n)
    elif "." in value or "-" in value:
        start = datetime.strptime(value, "%d.%m.%Y" if "." in value else "%Y-%m-%d").date()
    else:
        year = re.search(r"\d{4}", value)
        y = int(year[0]) if year else today.year - int("прошл" in value)
        if month := re.search(_MONTH, value):
            m = next(i for i, stem in enumerate(_MONTHS, 1) if month[0].startswith(stem))
            if not year and "года" not in value and m > today.month:
                y -= 1
            start = date(y, m, 1)
            end = (start + timedelta(days=31)).replace(day=1)
            if value.startswith("в начале"):
                return start, start.replace(day=11)
            if value.startswith("в конце"):
                return start.replace(day=21), end
            if value[0].isdigit():
                start = start.replace(day=int(value.split()[0]))
            else:
                return start, end
        elif season := re.search(r"лет|весн|осен|зим", value):
            m = {"лет": 6, "весн": 3, "осен": 9, "зим": 12}[season[0]]
            if not year and not value.startswith(("прошл", "эт")) and today.month < m:
                y -= 1
            return date(y, m, 1), date(y + int(m == 12), m % 12 + 3, 1)
        else:
            return date(y, 1, 1), date(y + 1, 1, 1)
    return start, start + timedelta(days=1)


def _norm(text):
    return _WORDS.sub(" ", text.lower().replace("ё", "е")).strip()


def _terms(word):
    for group in _SYNONYMS:
        if word in group:
            return group
    return (word,)


def _stem(word):
    # Короткие основы, у которых общий алгоритм не отличает окончание от корня.
    special = re.fullmatch(r"(бел|сер|ярк|ал|цен|дом|мам|пап|дат|лес|чек)(?:ого|ому|ое|ая|ую|ой|ый|"
                           r"ым|ые|ом|ами|ам|ов|ей|ах|у|е|а|ы|и)", word)
    return special[1] if special else _SUFFIX.sub("", word)


def _contains(field, terms):
    """Поиск от начала слова. Не приравнивать «автомат» к «авто» и «счётчик» к «счёт»."""
    for term in terms:
        marker = " " + term
        if marker + " " in field:
            return True
        start = field.find(marker)
        for _ in range(128):
            if start < 0:
                break
            end = start + len(marker)
            boundary = field.find(" ", end, end+6)
            if end == boundary or (boundary > end and not term.isdecimal() and field[end:boundary] in _ENDINGS):
                return True
            start = field.find(marker, end)
    return False


def _near(field, groups):
    """Бонус за близкие слова в любом порядке. Не строим индекс для всего документа."""
    if not 2 <= len(groups) <= 8:
        return False
    positions = {}
    roots = {term: i for i, group in enumerate(groups) for term in group}
    for pos, word in enumerate(field[:24000].split()):
        index = roots.get(_stem(word))
        if index is None:
            continue
        positions[index] = pos
        if len(positions) == len(groups) and pos - min(positions.values()) < len(groups) + 5:
            return True
    return False


def _one_typo(a, b):
    """Одна замена, вставка, удаление или перестановка соседних букв."""
    if min(len(a), len(b)) < 5 or abs(len(a) - len(b)) > 1:
        return False
    if len(a) < len(b):
        a, b = b, a
    i = next((i for i in range(len(b)) if a[i] != b[i]), len(b))
    if len(a) > len(b):
        return a[i+1:] == b[i:]
    return a[i+1:] == b[i+1:] or (a[i:i+2] == b[i:i+2][::-1] and a[i+2:] == b[i+2:])


class Query:
    def __init__(self, value, today=None):
        if not isinstance(value, str) or not value.strip() or len(value) > 400:
            raise ValueError
        self.literal = _literal(value)
        self.recent = False
        self.dates = None
        self.formats = set()
        self.words = set()
        self.ordered = []
        self.phrases = []
        self.excluded = []
        self.terms = []
        self.table_inside = False
        self.required = ()
        if self.literal:
            self.formats = {self.literal.rsplit(".", 1)[1]}
            return
        raw = " ".join(value.lower().split())
        value = raw.replace("ё", "е")

        def fragment(m):
            if m["skip"]:
                self.excluded.append(_norm(m["omit"]))
            else:
                self.phrases.append(_norm(m["keep"]))
            return " "

        value = _QUOTED.sub(fragment, value)
        if re.search(r'[«»"]', value) or len(self.excluded) > 8 or "" in self.excluded:
            raise ValueError
        dates = list(_DATE.finditer(value))
        today = today or date.today()
        self.dates = _period(dates[0][0], today) if dates else None
        if len(dates) == 2:
            separator = value[dates[0].end():dates[1].start()].strip()
            end = _period(dates[1][0], today)[1]
            if separator not in ("по", "-", "–", "—") or self.dates[0] >= end:
                raise ValueError
            self.dates = self.dates[0], end
        elif len(dates) > 2:
            raise ValueError
        self.recent = bool(re.search(r"\b(?:последн|свеж)", value))
        self.table_inside = bool(re.search(r"(?:\bтам\b|\bвнутри\b|\bв котор\w*|\bс )[^,]{0,40}\bтаблиц", value))
        value = re.sub(r"\bв (?:начале|конце) семестра\b", " ", value)
        for word in _norm(_DATE.sub(" ", value)).split():
            kind = "фото" if _IMAGE.fullmatch(word) else re.sub(r"^(таблиц|презентаци)[а-я]{1,3}$", r"\1", word)
            if self.table_inside and kind == "таблиц":
                continue
            if kind in _FORMATS:
                self.formats.update(_FORMATS[kind])
            elif word not in _SKIP and (len(word) >= 3 or word.isdecimal()):
                self.words.add(_stem(word))
                self.ordered.append(word)
        self.phrases = [s for s in self.phrases if s]
        if self.table_inside and not self.words:
            self.words.add("таблиц")
        if len(self.words) > 16 or len(self.phrases) > 3 or not (self.words or self.formats
                                                               or self.dates or self.phrases or self.recent):
            raise ValueError
        self.terms = [_terms(w) for w in self.words]
        # Оценка для уточнения в чате. Метки, близкие формы и отдельные совпадения
        # в разных источниках не являются дословным совпадением.
        significant = {_stem(w) for w in self.ordered + " ".join(self.phrases).split()
                       if len(w) >= 4 and w.isalpha() and w not in _COMMON and w not in _FORMATS}
        if (len(significant) >= 2 and not self.recent and not self.dates and not self.excluded
                and not self.table_inside and not _NEGATION.search(raw) and not _CONTROL.search(raw)
                and re.fullmatch(r'[а-яёa-z0-9 «»"_,-]+', raw)):
            # В отличие от обычного поиска, для строгого совпадения сохраняем ё,
            # короткие аббревиатуры и нетипичные уточнения, отброшенные как шум.
            required = []
            for m in _QUOTED.finditer(raw):
                required.append(_STRICT_WORDS.sub(" ", m["keep"]).strip())
            for word in _STRICT_WORDS.sub(" ", _QUOTED.sub(" ", raw)).split():
                if word not in _CONNECTORS and word not in _FORMATS and not _IMAGE.fullmatch(word):
                    required.append(word)
            self.required = tuple(" " + word + " " for word in required)

    def _strong(self, title, body, ocr):
        if self.required:
            for text in (title, body, ocr):
                field = " " + _STRICT_WORDS.sub(" ", text.lower()) + " "
                if all(word in field for word in self.required):
                    return True
        return False

    def accepts(self, ext, mtime):
        if self.formats and ext not in self.formats:
            return False
        return not self.dates or self.dates[0] <= date.fromtimestamp(mtime) < self.dates[1]

    def priority(self, name):
        title = _norm(name)
        return sum(any(w in title for w in group) for group in self.terms) + sum(p in title for p in self.phrases)

    def permits(self, name, body, metadata, ocr, folder, label):
        """При нечётком сравнении исключения и обязательные фразы остаются жёсткими."""
        if not (self.phrases or self.excluded):
            return True
        fields = [" " + _norm(t) + " " for t in (name.rsplit(".", 1)[0], body, metadata, ocr, folder, label)]
        return self._permits_fields(fields)

    def _permits_fields(self, fields):
        return (not any(_contains(field, (_stem(skip),)) for skip in self.excluded for field in fields)
                and all(any(" " + phrase + " " in field for field in fields) for phrase in self.phrases))

    def rank(self, name, body, metadata="", ocr="", taken=None, folder="", label=""):
        if self.literal:
            if name.lower() == self.literal:
                return 10000, "название", False
            return 0, "", False
        title = name.rsplit(".", 1)[0]
        if self.terms or self.phrases or self.excluded:
            fields = [" " + _norm(t) + " " for t in (title, body, metadata, ocr, folder, label)]
            if not self._permits_fields(fields):
                return 0, "", False
        if not self.terms and not self.phrases:
            if self.dates and taken is not None:
                return 1, "дата съёмки", False
            if self.dates:
                return 1, "тип и дата" if self.formats else "дата", False
            return 1, "тип" if self.formats else "дата", False

        phrases = [" " + phrase + " " for phrase in self.phrases]
        matches = [{idx for idx, group in enumerate(self.terms) if _contains(field, group)} for field in fields]
        scores = [len(indices) + sum(f in field for f in phrases)
                  for indices, field in zip(matches, fields, strict=True)]
        hits = len(set().union(*matches))
        if not self.phrases and hits * 2 < len(self.terms):
            if len(self.terms) == 1 and any(_one_typo(w, _stem(t))
                                            for w in self.words for t in fields[0].split()):
                return 50, "похожее название", False
            return 0, "", False
        sources = ("название", "содержимое", "метаданные", "текст на снимке", "папка", "описание")
        strongest = scores.index(max(scores))
        source = sources[strongest]
        sequence = " " + " ".join(self.ordered) + " "
        bonus = 0
        if len(self.ordered) > 1 and any(sequence in field for field in fields):
            bonus += 45
        elif _near(fields[strongest], self.terms):
            bonus += 24
            if source == "содержимое":
                source = "похожая фраза"
        if self.table_inside and "таблиц" in fields[1]:
            bonus += 30
        literal_words = [" " + w + " " for w in self.ordered]
        strong = self._strong(title, body, ocr)
        # При равном охвате предпочтительнее точные формы, затем название и подпись владельца.
        bonus += 3 * sum(any(w in f for f in fields) for w in literal_words)
        bonus += 5 * scores[0] + 3 * scores[5]
        return 250 * (hits + len(phrases)) + max(scores) + bonus, source, strong
