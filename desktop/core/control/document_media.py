"""Локальные признаки изображений и текстовый слой PDF. Исходный файл остаётся на ПК."""
from __future__ import annotations

import colorsys
import io
import os
import subprocess
import sys
from dataclasses import dataclass
from datetime import datetime
from pathlib import Path


@dataclass(frozen=True)
class Description:
    body: str = ""
    metadata: str = ""
    ocr: str = ""
    taken: int | None = None
    incomplete: bool = False

    @property
    def cost(self):
        return 4 * (len(self.body) + len(self.metadata) + len(self.ocr))


def pdf_text(raw):
    if getattr(sys, "frozen", False):
        raise ValueError
    worker = Path(__file__).with_name("document_pdf.py")
    env = {k: os.environ[k] for k in ("SystemRoot", "WINDIR", "TMP", "TEMP", "LANG") if k in os.environ}
    try:
        job = subprocess.run(
            [sys.executable, "-I", "-B", str(worker)], input=raw,
            stdout=subprocess.PIPE, stderr=subprocess.DEVNULL, env=env, timeout=4, check=False,
            creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0))
    except subprocess.TimeoutExpired as exc:
        raise ValueError from exc
    if job.returncode or not job.stdout:
        raise ValueError
    return job.stdout.decode("utf-8")


def _photo_date(exif, metadata):
    nested = exif.get_ifd(34665) if 34665 in exif else {}
    for value in (nested.get(36867), exif.get(36867), exif.get(306), metadata.get("Creation Time")):
        if not isinstance(value, str):
            continue
        try:
            when = datetime.strptime(value[:19], "%Y:%m:%d %H:%M:%S")
            if 1970 <= when.year <= 2100:
                return int(when.timestamp())
        except (ValueError, OSError, OverflowError):
            continue
    return None


def _color(image):
    from PIL import ImageStat

    rgb = ImageStat.Stat(image).median
    hue, saturation, light = colorsys.rgb_to_hsv(*(v / 255 for v in rgb))
    if light < 0.19:
        return "черный темный"
    if saturation < 0.14:
        return "белый светлый" if light > 0.87 else "серый"
    names = ("красный", "оранжевый", "желтый", "зеленый", "бирюзовый", "голубой", "синий", "фиолетовый", "розовый")
    return names[round(hue * len(names)) % len(names)]


def _palette(image):
    """Медианы зон устойчивее одиночных точек. Ни один признак не доказывает наличие объекта."""
    sample = image.convert("RGB").resize((32, 32))
    top = _color(sample.crop((0, 0, 32, 12)))
    lower = _color(sample.crop((0, 20, 32, 32)))
    words = [_color(sample)]
    if top != lower:
        words.append(f"сверху {top} снизу {lower}")
    pixels = sample.get_flattened_data() if hasattr(sample, "get_flattened_data") else sample.getdata()
    if all(max(pixel) - min(pixel) < 14 for pixel in pixels):
        words.append("черно белая монохромная")
    return " ".join(words)


def photo(raw, ext, *, use_ocr=False):
    from PIL import Image, ImageOps

    expected = {"jpg": "JPEG", "jpeg": "JPEG", "png": "PNG", "webp": "WEBP"}[ext]
    with Image.open(io.BytesIO(raw), formats=[expected]) as image:
        if image.width * image.height > 24_000_000 or getattr(image, "is_animated", False):
            raise ValueError
        image.verify()
    with Image.open(io.BytesIO(raw), formats=[expected]) as image:
        image.draft("RGB", (1920, 1920))
        image.load()
        exif = image.getexif()
        taken = _photo_date(exif, image.info)
        # Только описательные поля EXIF и PNG, без геопозиции и серийного номера.
        tags = [image.info.get(key) for key in ("Title", "Description", "Keywords", "Comment", "comment")]
        tags.extend(exif.get(key) for key in (270, 271, 272, 40091, 40092, 40094, 40095))
        metadata = []
        for tag in tags:
            if isinstance(tag, bytes):
                tag = tag.decode("utf-16-le" if b"\0" in tag else "utf-8", errors="replace")
            if isinstance(tag, str):
                if len(tag) > 4096:
                    raise ValueError
                metadata.append(tag)
        image.thumbnail((1920, 1920))
        oriented = ImageOps.exif_transpose(image)
        metadata.append(_palette(oriented))
        if oriented.width == oriented.height:
            metadata.append("квадратный")
        elif oriented.width > oriented.height:
            metadata.append("горизонтальный")
        else:
            metadata.append("вертикальный")
        text = ""
        if use_ocr:
            from desktop.core import ocr
            text = ocr.recognize(oriented)
        if text and len(text) > 100_000:
            raise ValueError
        return Description(metadata=" ".join(metadata), ocr=(text or "").strip(),
                           taken=taken, incomplete=text is None)
