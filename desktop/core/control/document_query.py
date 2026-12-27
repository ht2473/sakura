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
_SUFFIX = re.compile(r"(?<=[а-я]{4})(?:ами|ями|ыми|ими|ого|его|ых|их|ую|ая|ый|ое|ой|ом|ей|ем|ия|ию|ии|"
                     r"ов|ах|ях|[аеиоуыья])$")
_SYNONYMS = (
    ("машин", "автомобил", "авто"), ("расход", "трат", "затрат"), ("доход", "выручк"),
    ("договор", "контракт"), ("диплом", "вкр"), ("график", "диаграмм"),
    ("скриншот", "screenshot"), ("пейзаж", "ландшафт"),
    ("синий", "синюю", "синяя", "синее", "синей"),
)
_WORDS = re.compile(r"[^а-яa-z0-9]+")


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
        if any(word.startswith(term) for term in group):
            return group
    return (word,)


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
        value = " ".join(value.strip().lower().replace("ё", "е").split())
        if not value or len(value) > 400:
            raise ValueError
        self.phrases = [_norm(s) for s in re.findall(r'[«"]([^»"]+)[»"]', value)]
        value = re.sub(r'[«"][^»"]+[»"]', " ", value)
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
        self.formats = set()
        self.words = set()
        self.recent = bool(re.search(r"\b(?:последн|свеж)", value))
        self.ordered = []
        self.table_inside = bool(re.search(r"(?:\bтам\b|\bвнутри\b|\bв котор\w*|\bс )[^,]{0,40}\bтаблиц", value))
        value = re.sub(r"\bв (?:начале|конце) семестра\b", " ", value)
        for word in _norm(_DATE.sub(" ", value)).split():
            kind = "фото" if _IMAGE.fullmatch(word) else re.sub(r"^(таблиц|презентаци)[а-я]{1,3}$", r"\1", word)
            if self.table_inside and kind == "таблиц":
                continue
            if kind in _FORMATS:
                self.formats.update(_FORMATS[kind])
            elif word not in _SKIP and (len(word) >= 3 or word.isdecimal()):
                self.words.add(_SUFFIX.sub("", word))
                self.ordered.append(word)
        self.phrases = [s for s in self.phrases if s]
        if self.table_inside and not self.words:
            self.words.add("таблиц")
        if len(self.words) > 16 or len(self.phrases) > 3 or not (self.words or self.formats
                                                               or self.dates or self.phrases or self.recent):
            raise ValueError
        self.terms = [_terms(w) for w in self.words]

    def accepts(self, ext, mtime):
        if self.formats and ext not in self.formats:
            return False
        return not self.dates or self.dates[0] <= date.fromtimestamp(mtime) < self.dates[1]

    def priority(self, name):
        title = _norm(name)
        return sum(any(w in title for w in group) for group in self.terms) + sum(p in title for p in self.phrases)

    def match(self, name, body, metadata="", ocr="", taken=None, folder=""):
        if not self.terms and not self.phrases:
            if self.dates and taken is not None:
                return 1, "дата съёмки"
            if self.dates:
                return 1, "тип и дата" if self.formats else "дата"
            return 1, "тип" if self.formats else "дата"
        fields = [_norm(text) for text in (name, body, metadata, ocr, folder)]
        if any(not any(phrase in field for field in fields) for phrase in self.phrases):
            return 0, ""
        matches = [{idx for idx, group in enumerate(self.terms) if any(term in field for term in group)}
                   for field in fields]
        scores = [len(indices) + sum(f in field for f in self.phrases)
                  for indices, field in zip(matches, fields, strict=True)]
        hits = len(set().union(*matches))
        if not self.phrases and hits * 2 < len(self.terms):
            if len(self.terms) == 1 and any(_one_typo(w, _SUFFIX.sub("", t))
                                            for w in self.words for t in fields[0].split()):
                return 50, "похожее название"
            return 0, ""
        sources = ("название", "содержимое", "метаданные", "текст на снимке", "папка")
        source = sources[scores.index(max(scores))]
        sequence = " ".join(self.ordered)
        bonus = 40 if len(self.ordered) > 1 and any(sequence in field for field in fields) else 0
        if self.table_inside and "таблиц" in fields[1]:
            bonus += 30
        return 100 * (hits + len(self.phrases)) + 5 * scores[0] + max(scores) + bonus, source
