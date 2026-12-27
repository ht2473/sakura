"""Опциональные локальные кодировщики E5 и CLIP. Модели задаёт только владелец ПК."""
from __future__ import annotations

import hashlib
import io
import os
import stat
import time
from collections import OrderedDict
from pathlib import Path

from desktop.core.control.document_query import IMAGES, _stem
from desktop.core.platform.storage import is_local_drive

DEFAULT_E5 = Path(__file__).resolve().parents[3] / "data" / "dialog-model"
_E5 = ("tokenizer.json", "model_quantized.onnx")
_CLIP = ("tokenizer.json", "onnx/text_model_quantized.onnx", "onnx/vision_model_quantized.onnx")
_MAX_VECTORS = 512
_TTL = 600
MAX_SECONDS = 40

# Простой англоязычный CLIP слабее понимает кириллицу. Переводим только
# знакомые подписи. Основной запрос к многоязычному E5 остаётся на русском.
_VISUAL_WORDS = {
    "пес": "dog", "собак": "dog", "щенок": "puppy", "кошк": "cat", "кот": "cat",
    "котенок": "kitten", "птиц": "bird", "лошад": "horse", "дет": "children",
    "ребенок": "child", "семь": "family", "человек": "person", "люд": "people",
    "девушк": "woman", "мужчин": "man", "друзь": "friends", "свадьб": "wedding",
    "машин": "car", "автомобил": "car", "велосипед": "bicycle", "самолет": "airplane",
    "поезд": "train", "лодк": "boat", "корабл": "ship", "улиц": "street", "город": "city",
    "здан": "building", "дом": "house", "мост": "bridge", "парк": "park", "дорог": "road",
    "закат": "sunset", "рассвет": "sunrise", "небо": "sky", "облак": "clouds",
    "мор": "sea", "море": "sea", "пляж": "beach", "озер": "lake", "рек": "river",
    "гор": "mountains", "лес": "forest", "дерев": "tree", "цвет": "flowers",
    "снег": "snow", "дожд": "rain", "ноч": "night", "еда": "food", "стол": "table",
    "ноутбук": "laptop", "телефон": "phone", "экран": "screen", "чек": "receipt",
    "красн": "red", "зелен": "green", "син": "blue", "черн": "black", "бел": "white",
    "желт": "yellow", "голуб": "light blue", "сер": "grey", "розов": "pink",
}


def _clip_prompt(topic):
    words = []
    for word in topic.split():
        if word.isascii():
            words.append(word)
            continue
        translated = _VISUAL_WORDS.get(_stem(word))
        if not translated and word[3:] in {"а", "я", "и", "ы", "е", "у", "ей", "ой", "ом", "ий", "яя", "ям", "ах"}:
            translated = _VISUAL_WORDS.get(word[:3])
        if translated:
            words.append(translated)
    return " ".join(words) if len(words) * 2 >= len(topic.split()) else topic


class Unavailable(Exception):
    """Модель отсутствует, несовместима или не справилась с запросом."""


def _local(directory, files):
    """Только явный локальный каталог. Не переходить по ссылкам или сетевым путям."""
    root = Path(directory)
    try:
        if ".." in root.parts or not is_local_drive(root):
            return None
        paths = tuple(root / name for name in files)
        for parent in (*reversed(root.parents), root, *(p.parent for p in paths)):
            if parent.is_symlink() or getattr(parent.lstat(), "st_file_attributes", 0) & (
                    stat.FILE_ATTRIBUTE_REPARSE_POINT | stat.FILE_ATTRIBUTE_OFFLINE):
                return None
        signature = []
        for p in paths:
            info = p.lstat()
            if (not stat.S_ISREG(info.st_mode) or not 0 < info.st_size <= 160 * 1024**2
                    or getattr(info, "st_file_attributes", 0) & (
                        stat.FILE_ATTRIBUTE_REPARSE_POINT | stat.FILE_ATTRIBUTE_OFFLINE)):
                return None
            signature.append((p, info.st_size, info.st_mtime_ns))
        return tuple(signature)
    except (OSError, ValueError):
        return None


def _configured():
    if os.getenv("SAKURA_DOCUMENT_SEMANTIC") != "1":
        return None, None
    return (_local(os.getenv("SAKURA_DOCUMENT_E5_DIR", str(DEFAULT_E5)), _E5),
            _local(os.getenv("SAKURA_DOCUMENT_CLIP_DIR", ""), _CLIP))


def semantic_configured():
    return any(_configured())


def configured_models():
    text, visual = _configured()
    return bool(text), bool(visual)


def _session(path):
    import onnxruntime as ort

    options = ort.SessionOptions()
    options.intra_op_num_threads = 2
    options.inter_op_num_threads = 1
    options.log_severity_level = 4
    options.enable_cpu_mem_arena = False
    # Модель должна быть самодостаточной. Не даём среде пути для внешних тензоров.
    return ort.InferenceSession(path.read_bytes(), options, providers=["CPUExecutionProvider"])


def _unit(values):
    import numpy as np

    vector = np.asarray(values, dtype=np.float32)
    length = np.linalg.norm(vector)
    if vector.ndim != 1 or not 2 <= vector.size <= 2048 or not np.isfinite(length) or length < 1e-8:
        raise ValueError
    return vector / length


class _Encoder:
    def __init__(self, signature):
        from tokenizers import Tokenizer

        tokenizer, model, *vision = [p for p, _, _ in signature]
        self.tokenizer = Tokenizer.from_file(str(tokenizer))
        self.tokenizer.no_padding()
        self.tokenizer.enable_truncation(max_length=77 if vision else 256)
        self.model = _session(model)
        self.vision = _session(vision[0]) if vision else None
        self.inputs = {item.name for item in self.model.get_inputs()}

    def text(self, value):
        import numpy as np

        row = self.tokenizer.encode(value)
        mask = np.array([row.attention_mask], dtype=np.int64)
        feed = {"input_ids": np.array([row.ids], dtype=np.int64),
                "attention_mask": mask, "token_type_ids": np.zeros_like(mask)}
        output = "text_embeds" if self.vision else "last_hidden_state"
        result, = self.model.run([output], {name: feed[name] for name in self.inputs})
        if self.vision:
            return _unit(result[0])
        return _unit((result[0] * mask[0, :, None]).sum(axis=0))

    def image(self, raw):
        import numpy as np
        from PIL import Image, ImageOps

        # Повторно декодируем только проверенные в document_media.photo изображения.
        with Image.open(io.BytesIO(raw), formats=["PNG", "JPEG", "WEBP"]) as image:
            image.draft("RGB", (1920, 1920))
            crop = ImageOps.fit(ImageOps.exif_transpose(image).convert("RGB"), (224, 224),
                                method=Image.Resampling.BICUBIC)
            pixels = np.asarray(crop, dtype=np.float32) / 255
        pixels -= np.array([0.48145466, 0.4578275, 0.40821073], dtype=np.float32)
        pixels /= np.array([0.26862954, 0.26130258, 0.27577711], dtype=np.float32)
        result, = self.vision.run(["image_embeds"], {"pixel_values": pixels.transpose(2, 0, 1)[None]})
        return _unit(result[0])


def _sections(title, body):
    """Начало, середина и конец длинного текста. Заголовок не вытесняет содержимое."""
    if title.strip():
        yield title[:480]
    if body.strip():
        length = len(body)
        count = min(4, (length + 479) // 480)
        for i in range(count):
            start = i * (length - 480) // max(count - 1, 1)
            yield body[start:start+480]


class Models:
    """Пара моделей и ограниченный кэш векторов на срок жизни защищённого сеанса."""
    def __init__(self):
        self.signature = (None, None)
        self.e5 = self.clip = None
        self.vectors = OrderedDict()

    def prepare(self, query):
        signature = _configured()
        if self.signature != signature:
            self.vectors.clear()
            self.e5 = self.clip = None
            self.signature = signature
        return Ranking(self, query)

    def vector(self, key, encoder, value):
        now = time.monotonic()
        entry = self.vectors.pop(key, None)
        if entry is None or entry[0] <= now:
            entry = now + _TTL, encoder(value)
        self.vectors[key] = entry
        if len(self.vectors) > _MAX_VECTORS:
            self.vectors.popitem(last=False)
        return entry[1]


class Ranking:
    def __init__(self, models, query):
        self.models = models
        topic = " ".join(query.ordered + query.phrases) or query.literal.rsplit(".", 1)[0]
        self.incomplete = False
        self.text = self.visual = None
        e5, clip = models.signature
        # Неподходящий CLIP не должен отключить поиск в документах, и наоборот.
        if e5:
            try:
                models.e5 = models.e5 or _Encoder(e5)
                self.text = models.e5.text("query: " + topic)
            except Exception:
                self.incomplete = True
        if clip and (not query.formats or query.formats & IMAGES):
            try:
                models.clip = models.clip or _Encoder(clip)
                self.visual = models.clip.text(_clip_prompt(topic))
            except Exception:
                self.incomplete = True
        if self.text is None and self.visual is None:
            raise Unavailable

    def rank(self, path, digest, raw, value, folder, label, lexical):
        try:
            score = 0
            match = "по смыслу"
            if self.text is not None:
                title = " ".join((label, path.stem, folder, value.metadata))
                body = value.body or value.ocr
                if len(body) > 1920 or len(title) > 480:
                    self.incomplete = True
                for section in _sections(title, body):
                    key = ("text", hashlib.sha256(section.encode()).digest())
                    vector = self.models.vector(key, self.models.e5.text, "passage: " + section)
                    similarity = float(self.text @ vector)
                    if similarity >= (0.81 if lexical else 0.84):
                        score = max(score, (similarity - 0.80) / 0.20)
            if self.visual is not None and path.suffix[1:].lower() in IMAGES:
                image = self.models.vector(("image", digest), self.models.clip.image, raw)
                visual = (float(self.visual @ image) - 0.22) / 0.18
                if visual > score:
                    score, match = visual, "по изображению"
            # Шкалы косинусных сходств различны. Ни одна не определяет право отправки.
            if score <= 0:
                return 0, "", False
            return 1 + round(score * 10000) + min(lexical, 1000), match, False
        except Exception as exc:
            raise Unavailable from exc
