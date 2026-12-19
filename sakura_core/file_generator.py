"""Универсальный модульный движок генерации файлов (паттерн Registry/Strategy).

Поддерживаемые форматы:
- текстовые и код: txt, md, csv (UTF-8 with BOM по умолчанию), json, yaml, html, py, js, ts, sql, xml, ini, log, sh, bat, css, toml
- офисные: docx (python-docx), xlsx (openpyxl), pptx (python-pptx)
- документы: pdf (reportlab с обязательной поддержкой кириллицы Regular + Bold)
- архивы: zip (zipfile, в т.ч. упаковка существующих артефактов)

После генерации каждый файл проходит валидацию: непустой размер, лимит
ARTIFACTS_MAX_BYTES и проверка читаемости формата.
"""

from __future__ import annotations

import csv
import datetime as dt
import io
import json
import logging
import mimetypes
import os
import re
import zipfile
from dataclasses import dataclass
from pathlib import Path
from typing import Any, Callable

import config

log = logging.getLogger("sakura.file_generator")

TEXT_CODE_FORMATS = frozenset({
    "txt", "md", "json", "yaml", "yml", "html", "htm",
    "py", "js", "ts", "tsx", "jsx", "sql", "xml", "ini", "cfg",
    "log", "sh", "bat", "ps1", "css", "toml", "env", "csv",
})
STRUCTURED_FORMATS = frozenset({"docx", "xlsx", "pdf", "pptx", "zip"})
SUPPORTED_FORMATS = TEXT_CODE_FORMATS | STRUCTURED_FORMATS

MIME_MAP: dict[str, str] = {
    "txt": "text/plain; charset=utf-8",
    "md": "text/markdown; charset=utf-8",
    "csv": "text/csv; charset=utf-8",
    "json": "application/json; charset=utf-8",
    "yaml": "application/x-yaml; charset=utf-8",
    "yml": "application/x-yaml; charset=utf-8",
    "html": "text/html; charset=utf-8",
    "htm": "text/html; charset=utf-8",
    "py": "text/x-python; charset=utf-8",
    "js": "application/javascript; charset=utf-8",
    "ts": "application/typescript; charset=utf-8",
    "sql": "application/sql; charset=utf-8",
    "xml": "application/xml; charset=utf-8",
    "css": "text/css; charset=utf-8",
    "docx": "application/vnd.openxmlformats-officedocument.wordprocessingml.document",
    "xlsx": "application/vnd.openxmlformats-officedocument.spreadsheetml.sheet",
    "pdf": "application/pdf",
    "pptx": "application/vnd.openxmlformats-officedocument.presentationml.presentation",
    "zip": "application/zip",
}

_FORMAT_ALIASES = {
    "markdown": "md",
    "text": "txt",
    "word": "docx",
    "doc": "docx",
    "excel": "xlsx",
    "xls": "xlsx",
    "powerpoint": "pptx",
    "ppt": "pptx",
    "python": "py",
    "yml": "yaml",
    "htm": "html",
    "archive": "zip",
}

_BUNDLED_FONTS_DIR = Path(__file__).resolve().parent / "assets" / "fonts"


@dataclass(frozen=True)
class GeneratedFile:
    filename: str
    fmt: str
    mime_type: str
    data: bytes


GeneratorFn = Callable[[Any, dict[str, Any]], bytes]
ValidatorFn = Callable[[bytes, str], None]

_GENERATORS: dict[str, GeneratorFn] = {}
_VALIDATORS: dict[str, ValidatorFn] = {}


def register_generator(*formats: str) -> Callable[[GeneratorFn], GeneratorFn]:
    def decorator(fn: GeneratorFn) -> GeneratorFn:
        for fmt in formats:
            _GENERATORS[fmt.lower()] = fn
        return fn
    return decorator


def register_validator(*formats: str) -> Callable[[ValidatorFn], ValidatorFn]:
    def decorator(fn: ValidatorFn) -> ValidatorFn:
        for fmt in formats:
            _VALIDATORS[fmt.lower()] = fn
        return fn
    return decorator


def normalize_format(fmt: str | None, filename: str = "") -> str:
    raw = (fmt or "").strip().lower().lstrip(".")
    if not raw and "." in filename:
        raw = filename.rsplit(".", 1)[-1].strip().lower()
    return _FORMAT_ALIASES.get(raw, raw)


def mime_for_format(fmt: str, filename: str = "") -> str:
    key = normalize_format(fmt, filename)
    if key in MIME_MAP:
        return MIME_MAP[key]
    guessed, _ = mimetypes.guess_type(filename or f"file.{key}")
    return guessed or "application/octet-stream"


def ensure_filename_extension(filename: str, fmt: str) -> str:
    base = (filename or "").strip() or f"document.{fmt}"
    base = re.split(r"[/\\]", base)[-1].strip()
    if not base:
        base = f"document.{fmt}"
    # Удаляем управляющие символы и запрещённые символы Windows для имени артефакта
    base = re.sub(r'[\x00-\x1f<>:"/\\|?*]', "_", base).strip(" .")
    if not base:
        base = f"document.{fmt}"
    ext = normalize_format("", base)
    if not ext or ext != fmt:
        if "." in base and ext in SUPPORTED_FORMATS:
            base = base.rsplit(".", 1)[0]
        base = f"{base}.{fmt}"
    return base


def _as_dict(content: Any) -> dict[str, Any]:
    if isinstance(content, dict):
        return content
    if isinstance(content, str):
        stripped = content.strip()
        if stripped.startswith(("{", "[")):
            try:
                parsed = json.loads(stripped)
                if isinstance(parsed, dict):
                    return parsed
                return {"items": parsed}
            except json.JSONDecodeError:
                pass
        return {"text": content}
    if isinstance(content, list):
        return {"items": content}
    return {"text": "" if content is None else str(content)}


def _as_text(content: Any) -> str:
    if isinstance(content, str):
        return content
    if isinstance(content, (dict, list)):
        if isinstance(content, dict) and set(content.keys()) <= {"text", "body", "content"}:
            val = content.get("text") or content.get("body") or content.get("content")
            if isinstance(val, str):
                return val
        return json.dumps(content, ensure_ascii=False, indent=2)
    return "" if content is None else str(content)


def _csv_escape_cell(value: Any, *, sanitize: bool = True) -> Any:
    if value is None:
        return ""
    if sanitize and isinstance(value, str) and value.lstrip().startswith(("=", "+", "-", "@")):
        return "'" + value
    return value


def _safe_parse_date(value: Any) -> dt.date | dt.datetime | Any:
    if isinstance(value, (dt.date, dt.datetime)):
        return value
    if isinstance(value, str):
        s = value.strip()
        if re.fullmatch(r"\d{4}-\d{2}-\d{2}", s):
            try:
                return dt.date.fromisoformat(s)
            except ValueError:
                return value
        if re.fullmatch(r"\d{4}-\d{2}-\d{2}[T ]\d{2}:\d{2}(:\d{2})?", s):
            try:
                return dt.datetime.fromisoformat(s)
            except ValueError:
                return value
    return value


def _is_excel_formula(value: Any) -> bool:
    return isinstance(value, str) and value.startswith("=") and len(value) > 1


# ── Поиск шрифтов (Regular + Bold + Italic + BoldItalic) для PDF ─────

_FONT_FAMILY_REGISTERED = False
_FONT_FAMILY_NAME = "SakuraDoc"


def _candidate_font_pairs() -> list[tuple[str, str | None, str | None, str | None]]:
    """Цепочка поиска: SAKURA_REPORT_FONT -> bundled -> системные DejaVu / Liberation / Noto / Arial."""
    env_reg = (getattr(config, "SAKURA_REPORT_FONT", "") or os.getenv("SAKURA_REPORT_FONT", "")).strip()
    env_bold = (getattr(config, "SAKURA_REPORT_FONT_BOLD", "") or os.getenv("SAKURA_REPORT_FONT_BOLD", "")).strip()
    candidates: list[tuple[str, str | None, str | None, str | None]] = []
    if env_reg:
        bold_guess = env_bold or None
        if not bold_guess:
            p = Path(env_reg)
            for suf in ("-Bold", "bd", "b"):
                cand = p.with_name(f"{p.stem}{suf}{p.suffix}")
                if cand.is_file():
                    bold_guess = str(cand)
                    break
        candidates.append((env_reg, bold_guess, None, None))

    # Bundled шрифты в репозитории (sakura_core/assets/fonts)
    candidates.extend([
        (
            str(_BUNDLED_FONTS_DIR / "DejaVuSans.ttf"),
            str(_BUNDLED_FONTS_DIR / "DejaVuSans-Bold.ttf"),
            str(_BUNDLED_FONTS_DIR / "DejaVuSans-Oblique.ttf"),
            str(_BUNDLED_FONTS_DIR / "DejaVuSans-BoldOblique.ttf"),
        ),
        (
            str(_BUNDLED_FONTS_DIR / "Roboto-Regular.ttf"),
            str(_BUNDLED_FONTS_DIR / "Roboto-Bold.ttf"),
            str(_BUNDLED_FONTS_DIR / "Roboto-Italic.ttf"),
            str(_BUNDLED_FONTS_DIR / "Roboto-BoldItalic.ttf"),
        ),
        # Linux VPS (Debian/Ubuntu/Arch/Alpine)
        (
            "/usr/share/fonts/truetype/dejavu/DejaVuSans.ttf",
            "/usr/share/fonts/truetype/dejavu/DejaVuSans-Bold.ttf",
            "/usr/share/fonts/truetype/dejavu/DejaVuSans-Oblique.ttf",
            "/usr/share/fonts/truetype/dejavu/DejaVuSans-BoldOblique.ttf",
        ),
        (
            "/usr/share/fonts/dejavu/DejaVuSans.ttf",
            "/usr/share/fonts/dejavu/DejaVuSans-Bold.ttf",
            "/usr/share/fonts/dejavu/DejaVuSans-Oblique.ttf",
            "/usr/share/fonts/dejavu/DejaVuSans-BoldOblique.ttf",
        ),
        (
            "/usr/share/fonts/truetype/noto/NotoSans-Regular.ttf",
            "/usr/share/fonts/truetype/noto/NotoSans-Bold.ttf",
            "/usr/share/fonts/truetype/noto/NotoSans-Italic.ttf",
            "/usr/share/fonts/truetype/noto/NotoSans-BoldItalic.ttf",
        ),
        (
            "/usr/share/fonts/truetype/liberation/LiberationSans-Regular.ttf",
            "/usr/share/fonts/truetype/liberation/LiberationSans-Bold.ttf",
            "/usr/share/fonts/truetype/liberation/LiberationSans-Italic.ttf",
            "/usr/share/fonts/truetype/liberation/LiberationSans-BoldItalic.ttf",
        ),
        # Windows
        (
            "C:/Windows/Fonts/arial.ttf",
            "C:/Windows/Fonts/arialbd.ttf",
            "C:/Windows/Fonts/ariali.ttf",
            "C:/Windows/Fonts/arialbi.ttf",
        ),
        (
            "C:/Windows/Fonts/calibri.ttf",
            "C:/Windows/Fonts/calibrib.ttf",
            "C:/Windows/Fonts/calibrii.ttf",
            "C:/Windows/Fonts/calibriz.ttf",
        ),
        # macOS
        (
            "/System/Library/Fonts/Supplemental/Arial.ttf",
            "/System/Library/Fonts/Supplemental/Arial Bold.ttf",
            "/System/Library/Fonts/Supplemental/Arial Italic.ttf",
            "/System/Library/Fonts/Supplemental/Arial Bold Italic.ttf",
        ),
    ])
    return candidates


def resolve_pdf_fonts() -> tuple[str, str, str, str]:
    """Возвращает пути (regular, bold, italic, bold_italic) с поддержкой кириллицы."""
    for reg, bold, italic, bold_italic in _candidate_font_pairs():
        if reg and Path(reg).is_file():
            r_path = str(Path(reg))
            b_path = str(Path(bold)) if bold and Path(bold).is_file() else r_path
            i_path = str(Path(italic)) if italic and Path(italic).is_file() else r_path
            bi_path = str(Path(bold_italic)) if bold_italic and Path(bold_italic).is_file() else b_path
            return r_path, b_path, i_path, bi_path
    raise ValueError(
        "Не найден Unicode TTF-шрифт с кириллицей (DejaVuSans/NotoSans/Arial). "
        "Укажи путь в SAKURA_REPORT_FONT."
    )


def _register_pdf_font_family() -> str:
    global _FONT_FAMILY_REGISTERED
    from reportlab.pdfbase import pdfmetrics
    from reportlab.pdfbase.ttfonts import TTFont

    if _FONT_FAMILY_REGISTERED and _FONT_FAMILY_NAME in pdfmetrics.getRegisteredFontNames():
        return _FONT_FAMILY_NAME

    reg_p, bold_p, ital_p, bi_p = resolve_pdf_fonts()
    pdfmetrics.registerFont(TTFont(_FONT_FAMILY_NAME, reg_p))
    pdfmetrics.registerFont(TTFont(f"{_FONT_FAMILY_NAME}-Bold", bold_p))
    pdfmetrics.registerFont(TTFont(f"{_FONT_FAMILY_NAME}-Italic", ital_p))
    pdfmetrics.registerFont(TTFont(f"{_FONT_FAMILY_NAME}-BoldItalic", bi_p))
    pdfmetrics.registerFontFamily(
        _FONT_FAMILY_NAME,
        normal=_FONT_FAMILY_NAME,
        bold=f"{_FONT_FAMILY_NAME}-Bold",
        italic=f"{_FONT_FAMILY_NAME}-Italic",
        boldItalic=f"{_FONT_FAMILY_NAME}-BoldItalic",
    )
    _FONT_FAMILY_REGISTERED = True
    log.info("[file_generator] PDF-шрифты подключены: regular=%s bold=%s", reg_p, bold_p)
    return _FONT_FAMILY_NAME


# ── Генераторы: текст, код, CSV, JSON, YAML, HTML ────────────────────

@register_generator("txt", "md", "html", "htm", "py", "js", "ts", "tsx", "jsx",
                    "sql", "xml", "ini", "cfg", "log", "sh", "bat", "ps1", "css", "toml", "env")
def _gen_text(content: Any, opts: dict[str, Any]) -> bytes:
    if isinstance(content, dict) and opts.get("fmt") == "md" and ("title" in content or "sections" in content):
        lines: list[str] = []
        if content.get("title"):
            lines.append(f"# {content['title']}\n")
        for sec in content.get("sections") or []:
            lvl = max(1, min(6, int(sec.get("level", 2))))
            if sec.get("heading"):
                lines.append(f"{'#' * lvl} {sec['heading']}\n")
            if sec.get("text"):
                lines.append(f"{sec['text']}\n")
            for item in sec.get("bullets") or []:
                lines.append(f"- {item}")
            if sec.get("bullets"):
                lines.append("")
        text = "\n".join(lines).strip() + "\n"
    else:
        text = _as_text(content)
    if not text:
        raise ValueError("Пустое текстовое содержимое.")
    return text.encode("utf-8")


@register_generator("json")
def _gen_json(content: Any, opts: dict[str, Any]) -> bytes:
    if isinstance(content, str):
        try:
            obj = json.loads(content)
        except json.JSONDecodeError as exc:
            raise ValueError(f"Невалидный JSON: {exc}") from exc
    else:
        obj = content
    return json.dumps(obj, ensure_ascii=False, indent=2, allow_nan=False).encode("utf-8")


@register_generator("yaml", "yml")
def _gen_yaml(content: Any, opts: dict[str, Any]) -> bytes:
    import yaml

    if isinstance(content, str):
        try:
            obj = yaml.safe_load(content)
        except yaml.YAMLError as exc:
            raise ValueError(f"Невалидный YAML: {exc}") from exc
        if obj is None and content.strip():
            raise ValueError("YAML пуст после разбора.")
    else:
        obj = content
    dumped = yaml.safe_dump(obj, allow_unicode=True, sort_keys=False)
    return dumped.encode("utf-8")


@register_generator("csv")
def _gen_csv(content: Any, opts: dict[str, Any]) -> bytes:
    bom = bool(opts.get("utf8_bom", True))
    delimiter = str(opts.get("delimiter", ";"))
    sanitize = bool(opts.get("sanitize_formulas", True))

    rows: list[list[Any]] = []
    if isinstance(content, str):
        stripped = content.strip()
        if stripped.startswith(("{", "[")):
            try:
                content = json.loads(stripped)
            except json.JSONDecodeError:
                pass
    if isinstance(content, str):
        return content.encode("utf-8-sig" if bom else "utf-8")

    if isinstance(content, dict):
        if "headers" in content and "rows" in content:
            rows.append(list(content["headers"]))
            rows.extend(list(r) for r in content["rows"])
        elif "rows" in content:
            rows.extend(list(r) for r in content["rows"])
        else:
            rows = [[k, v] for k, v in content.items()]
    elif isinstance(content, list):
        if content and isinstance(content[0], dict):
            headers = list(content[0].keys())
            for item in content[1:]:
                for k in item.keys():
                    if k not in headers:
                        headers.append(k)
            rows.append(headers)
            for item in content:
                rows.append([item.get(h, "") for h in headers])
        else:
            rows = [list(r) if isinstance(r, (list, tuple)) else [r] for r in content]
    else:
        raise ValueError("Для CSV нужен список строк/объектов или текст.")

    if not rows:
        raise ValueError("Нет данных для CSV.")

    buf = io.StringIO(newline="")
    writer = csv.writer(buf, delimiter=delimiter)
    for row in rows:
        writer.writerow([_csv_escape_cell(c, sanitize=sanitize) for c in row])
    return buf.getvalue().encode("utf-8-sig" if bom else "utf-8")


# ── Генератор: Word (.docx) ──────────────────────────────────────────

def _add_inline_runs(paragraph, text: str) -> None:
    """Поддержка базовой Markdown-разметки **жирный**, *курсив*, `код` в абзацах."""
    pattern = re.compile(r"(\*\*(.+?)\*\*|\*(.+?)\*|`([^`]+?)`)")
    pos = 0
    for m in pattern.finditer(text or ""):
        if m.start() > pos:
            paragraph.add_run(text[pos:m.start()])
        if m.group(2) is not None:
            r = paragraph.add_run(m.group(2))
            r.bold = True
        elif m.group(3) is not None:
            r = paragraph.add_run(m.group(3))
            r.italic = True
        elif m.group(4) is not None:
            r = paragraph.add_run(m.group(4))
            r.font.name = "Consolas"
        pos = m.end()
    if pos < len(text or ""):
        paragraph.add_run(text[pos:])


def _style_docx_table(doc, table_data: dict[str, Any] | list[list[Any]]) -> None:
    from docx.oxml import OxmlElement, parse_xml
    from docx.oxml.ns import nsdecls, qn
    from docx.shared import Pt, RGBColor

    if isinstance(table_data, dict):
        headers = list(table_data.get("headers") or [])
        rows = [list(r) for r in (table_data.get("rows") or [])]
    else:
        raw = [list(r) for r in table_data]
        headers = raw[0] if raw else []
        rows = raw[1:] if len(raw) > 1 else []

    all_rows = ([headers] if headers else []) + rows
    if not all_rows:
        return
    cols = max(len(r) for r in all_rows)
    if cols == 0:
        return

    table = doc.add_table(rows=0, cols=cols)
    table.style = "Table Grid"

    # Базовые отступы в ячейках
    tbl_pr = table._tbl.tblPr
    cell_mar = OxmlElement("w:tblCellMar")
    for side, val in (("top", "80"), ("bottom", "80"), ("left", "120"), ("right", "120")):
        node = OxmlElement(f"w:{side}")
        node.set(qn("w:w"), val)
        node.set(qn("w:type"), "dxa")
        cell_mar.append(node)
    tbl_pr.append(cell_mar)

    if headers:
        hdr_cells = table.add_row().cells
        for j in range(cols):
            val = "" if j >= len(headers) or headers[j] is None else str(headers[j])
            cell = hdr_cells[j]
            tc_pr = cell._tc.get_or_add_tcPr()
            tc_pr.append(parse_xml(f'<w:shd {nsdecls("w")} w:fill="24405C"/>'))
            p = cell.paragraphs[0]
            r = p.add_run(val)
            r.bold = True
            r.font.size = Pt(10)
            r.font.color.rgb = RGBColor(0xFF, 0xFF, 0xFF)

    for idx, row in enumerate(rows):
        cells = table.add_row().cells
        bg = "F3F6FA" if idx % 2 == 1 else None
        for j in range(cols):
            val = "" if j >= len(row) or row[j] is None else str(row[j])
            cell = cells[j]
            if bg:
                cell._tc.get_or_add_tcPr().append(parse_xml(f'<w:shd {nsdecls("w")} w:fill="{bg}"/>'))
            p = cell.paragraphs[0]
            _add_inline_runs(p, val)
            for run in p.runs:
                if run.font.size is None:
                    run.font.size = Pt(10)


def _render_docx_blocks(doc, blocks: list[dict[str, Any]]) -> None:
    from docx.shared import Pt

    for block in blocks:
        if not isinstance(block, dict):
            p = doc.add_paragraph()
            _add_inline_runs(p, str(block))
            continue
        btype = str(block.get("type") or "paragraph").lower()
        if btype == "heading":
            lvl = max(1, min(4, int(block.get("level", 2))))
            doc.add_heading(str(block.get("text") or ""), level=lvl)
        elif btype == "paragraph":
            p = doc.add_paragraph()
            p.paragraph_format.space_after = Pt(6)
            _add_inline_runs(p, str(block.get("text") or ""))
        elif btype in ("bullet_list", "bullets", "list"):
            for item in block.get("items") or []:
                p = doc.add_paragraph(style="List Bullet")
                p.paragraph_format.space_after = Pt(2)
                _add_inline_runs(p, str(item))
        elif btype in ("numbered_list", "ordered_list"):
            for item in block.get("items") or []:
                p = doc.add_paragraph(style="List Number")
                p.paragraph_format.space_after = Pt(2)
                _add_inline_runs(p, str(item))
        elif btype == "table":
            _style_docx_table(doc, block)
            doc.add_paragraph().paragraph_format.space_after = Pt(4)
        else:
            p = doc.add_paragraph()
            _add_inline_runs(p, str(block.get("text") or ""))


def _render_markdown_into_docx(doc, text: str) -> None:
    from docx.shared import Pt

    for raw in text.splitlines():
        line = raw.rstrip()
        if not line:
            continue
        if line.startswith("### "):
            doc.add_heading(line[4:].strip(), level=3)
        elif line.startswith("## "):
            doc.add_heading(line[3:].strip(), level=2)
        elif line.startswith("# "):
            doc.add_heading(line[2:].strip(), level=1)
        elif re.match(r"^[-*•]\s+", line):
            p = doc.add_paragraph(style="List Bullet")
            p.paragraph_format.space_after = Pt(2)
            _add_inline_runs(p, re.sub(r"^[-*•]\s+", "", line))
        elif re.match(r"^\d+[.)]\s+", line):
            p = doc.add_paragraph(style="List Number")
            p.paragraph_format.space_after = Pt(2)
            _add_inline_runs(p, re.sub(r"^\d+[.)]\s+", "", line))
        else:
            p = doc.add_paragraph()
            p.paragraph_format.space_after = Pt(6)
            _add_inline_runs(p, line)


@register_generator("docx")
def _gen_docx(content: Any, opts: dict[str, Any]) -> bytes:
    from docx import Document
    from docx.shared import Cm, Pt

    data = _as_dict(content)
    doc = Document()
    for sec in doc.sections:
        sec.top_margin = Cm(2.0)
        sec.bottom_margin = Cm(2.0)
        sec.left_margin = Cm(2.2)
        sec.right_margin = Cm(2.0)

    normal = doc.styles["Normal"]
    normal.font.name = "Calibri"
    normal.font.size = Pt(11)

    if data.get("title"):
        doc.add_heading(str(data["title"]), level=0)
    if data.get("subtitle"):
        sub = doc.add_paragraph()
        r = sub.add_run(str(data["subtitle"]))
        r.italic = True
        sub.paragraph_format.space_after = Pt(10)

    if isinstance(data.get("blocks"), list):
        _render_docx_blocks(doc, data["blocks"])
    elif isinstance(data.get("sections"), list):
        for sec in data["sections"]:
            lvl = max(1, min(4, int(sec.get("level", 2))))
            if sec.get("heading"):
                doc.add_heading(str(sec["heading"]), level=lvl)
            if sec.get("text"):
                _render_markdown_into_docx(doc, str(sec["text"]))
            if sec.get("bullets"):
                for item in sec["bullets"]:
                    p = doc.add_paragraph(style="List Bullet")
                    _add_inline_runs(p, str(item))
            if sec.get("numbered"):
                for item in sec["numbered"]:
                    p = doc.add_paragraph(style="List Number")
                    _add_inline_runs(p, str(item))
            if sec.get("table"):
                _style_docx_table(doc, sec["table"])
    elif data.get("text"):
        _render_markdown_into_docx(doc, str(data["text"]))
    elif data.get("table"):
        _style_docx_table(doc, data["table"])
    elif data.get("rows"):
        _style_docx_table(doc, {"headers": data.get("headers") or [], "rows": data["rows"]})
    else:
        raise ValueError("Пустое содержимое для DOCX.")

    if data.get("table") and (data.get("text") or data.get("blocks") or data.get("sections")):
        _style_docx_table(doc, data["table"])

    buf = io.BytesIO()
    doc.save(buf)
    return buf.getvalue()


# ── Генератор: Excel (.xlsx) ─────────────────────────────────────────

def _populate_xlsx_sheet(ws, spec: dict[str, Any]) -> None:
    from openpyxl.styles import Alignment, Border, Font, PatternFill, Side
    from openpyxl.utils import get_column_letter

    headers = list(spec.get("headers") or [])
    rows = [list(r) for r in (spec.get("rows") or [])]
    number_formats: dict[str | int, str] = spec.get("number_formats") or {}
    allow_formulas = bool(spec.get("allow_formulas", True))

    thin = Side(style="thin", color="D0D7E2")
    border = Border(left=thin, right=thin, top=thin, bottom=thin)
    hdr_fill = PatternFill("solid", fgColor="24405C")
    hdr_font = Font(color="FFFFFF", bold=True, size=11)
    zebra_fill = PatternFill("solid", fgColor="F4F7FB")

    start_row = 1
    if headers:
        for col_idx, value in enumerate(headers, 1):
            cell = ws.cell(start_row, col_idx, "" if value is None else str(value))
            cell.font = hdr_font
            cell.fill = hdr_fill
            cell.alignment = Alignment(horizontal="center", vertical="center", wrap_text=True)
            cell.border = border
        ws.row_dimensions[start_row].height = 24
        start_row += 1

    for r_offset, row in enumerate(rows):
        excel_row = start_row + r_offset
        for col_idx, raw_val in enumerate(row, 1):
            val = _safe_parse_date(raw_val)
            cell = ws.cell(excel_row, col_idx, val)
            if isinstance(val, str):
                if allow_formulas and _is_excel_formula(val):
                    cell.data_type = "f"
                elif val.startswith(("=", "+", "-", "@")):
                    cell.data_type = "s"
            fmt = number_formats.get(col_idx) or number_formats.get(str(col_idx))
            if not fmt and headers and col_idx - 1 < len(headers):
                fmt = number_formats.get(str(headers[col_idx - 1]))
            if fmt:
                cell.number_format = fmt
            elif isinstance(val, dt.datetime):
                cell.number_format = "dd.mm.yyyy hh:mm"
            elif isinstance(val, dt.date):
                cell.number_format = "dd.mm.yyyy"
            elif isinstance(val, float):
                cell.number_format = "#,##0.00"
            elif isinstance(val, int) and not isinstance(val, bool):
                cell.number_format = "#,##0"
            cell.alignment = Alignment(vertical="center", wrap_text=True)
            cell.border = border
            if r_offset % 2 == 1:
                cell.fill = zebra_fill

    if headers:
        ws.freeze_panes = "A2"
        if ws.max_row >= 1 and ws.max_column >= 1:
            ws.auto_filter.ref = ws.dimensions

    # Автоподбор ширины колонок
    for col_idx in range(1, ws.max_column + 1):
        letter = get_column_letter(col_idx)
        max_len = 0
        for row_idx in range(1, ws.max_row + 1):
            v = ws.cell(row_idx, col_idx).value
            s = "" if v is None else str(v)
            if s.startswith("="):
                s = "00000000.00"
            max_len = max(max_len, max((len(part) for part in s.splitlines()), default=0))
        ws.column_dimensions[letter].width = min(56, max(12, max_len + 4))


@register_generator("xlsx")
def _gen_xlsx(content: Any, opts: dict[str, Any]) -> bytes:
    import openpyxl

    data = _as_dict(content)
    book = openpyxl.Workbook()

    sheets = data.get("sheets")
    if isinstance(sheets, list) and sheets:
        # Удаляем пустой дефолтный лист после создания первого
        first = True
        for idx, sh in enumerate(sheets, 1):
            raw_name = str(sh.get("name") or f"Лист{idx}")
            safe_name = re.sub(r"[:\\/?*\[\]]", "_", raw_name).strip()[:31] or f"Лист{idx}"
            ws = book.active if first else book.create_sheet(title=safe_name)
            ws.title = safe_name
            first = False
            _populate_xlsx_sheet(ws, sh)
    elif "headers" in data or "rows" in data:
        ws = book.active
        raw_name = str(data.get("sheet_name") or data.get("title") or "Данные")
        ws.title = re.sub(r"[:\\/?*\[\]]", "_", raw_name).strip()[:31] or "Данные"
        _populate_xlsx_sheet(ws, data)
    elif isinstance(data.get("items"), list) and data["items"] and isinstance(data["items"][0], dict):
        items = data["items"]
        headers = list(items[0].keys())
        rows = [[it.get(h, "") for h in headers] for it in items]
        ws = book.active
        ws.title = "Данные"
        _populate_xlsx_sheet(ws, {"headers": headers, "rows": rows})
    elif data.get("text"):
        ws = book.active
        ws.title = "Текст"
        _populate_xlsx_sheet(ws, {"headers": ["Содержание"], "rows": [[line] for line in str(data["text"]).splitlines()]})
    else:
        raise ValueError("Пустое содержимое для XLSX.")

    buf = io.BytesIO()
    book.save(buf)
    return buf.getvalue()


# ── Генератор: PDF (.pdf, ReportLab + Regular/Bold Cyrillic TTF) ─────

def _xml_escape_rl(text: str) -> str:
    return (
        (text or "")
        .replace("&", "&amp;")
        .replace("<", "&lt;")
        .replace(">", "&gt;")
    )


def _md_to_rl_markup(text: str) -> str:
    """Конвертирует **жирный** и *курсив* в ReportLab Paragraph markup."""
    escaped = _xml_escape_rl(text)
    escaped = re.sub(r"\*\*(.+?)\*\*", r"<b>\1</b>", escaped)
    escaped = re.sub(r"\*(.+?)\*", r"<i>\1</i>", escaped)
    escaped = re.sub(r"`([^`]+?)`", r"<b>\1</b>", escaped)
    return escaped


def _pdf_table(table_data: dict[str, Any] | list[list[Any]], font_name: str, styles: dict[str, Any]):
    from reportlab.lib import colors
    from reportlab.platypus import Paragraph, Table, TableStyle

    if isinstance(table_data, dict):
        headers = list(table_data.get("headers") or [])
        rows = [list(r) for r in (table_data.get("rows") or [])]
    else:
        raw = [list(r) for r in table_data]
        headers = raw[0] if raw else []
        rows = raw[1:] if len(raw) > 1 else []

    all_rows = ([headers] if headers else []) + rows
    if not all_rows:
        return None
    cols = max(len(r) for r in all_rows)
    if cols == 0:
        return None

    matrix: list[list[Any]] = []
    if headers:
        matrix.append([
            Paragraph(f"<b>{_xml_escape_rl('' if j >= len(headers) or headers[j] is None else str(headers[j]))}</b>", styles["table_hdr"])
            for j in range(cols)
        ])
    for r in rows:
        matrix.append([
            Paragraph(_md_to_rl_markup("" if j >= len(r) or r[j] is None else str(r[j])), styles["table_cell"])
            for j in range(cols)
        ])

    tbl = Table(matrix, repeatRows=1 if headers else 0)
    cmds = [
        ("GRID", (0, 0), (-1, -1), 0.5, colors.HexColor("#CBD5E1")),
        ("VALIGN", (0, 0), (-1, -1), "TOP"),
        ("LEFTPADDING", (0, 0), (-1, -1), 6),
        ("RIGHTPADDING", (0, 0), (-1, -1), 6),
        ("TOPPADDING", (0, 0), (-1, -1), 5),
        ("BOTTOMPADDING", (0, 0), (-1, -1), 5),
        ("FONTNAME", (0, 0), (-1, -1), font_name),
    ]
    if headers:
        cmds.extend([
            ("BACKGROUND", (0, 0), (-1, 0), colors.HexColor("#24405C")),
            ("TEXTCOLOR", (0, 0), (-1, 0), colors.white),
            ("FONTNAME", (0, 0), (-1, 0), f"{font_name}-Bold"),
        ])
    start = 1 if headers else 0
    for i in range(start, len(matrix)):
        if (i - start) % 2 == 1:
            cmds.append(("BACKGROUND", (0, i), (-1, i), colors.HexColor("#F4F7FB")))
    tbl.setStyle(TableStyle(cmds))
    return tbl


@register_generator("pdf")
def _gen_pdf(content: Any, opts: dict[str, Any]) -> bytes:
    from reportlab.lib import colors
    from reportlab.lib.pagesizes import A4
    from reportlab.lib.styles import ParagraphStyle
    from reportlab.lib.units import cm
    from reportlab.platypus import ListFlowable, ListItem, Paragraph, SimpleDocTemplate, Spacer

    font_name = _register_pdf_font_family()
    data = _as_dict(content)

    styles = {
        "title": ParagraphStyle(
            "SakuraTitle", fontName=f"{font_name}-Bold", fontSize=18, leading=23,
            textColor=colors.HexColor("#1E3A5F"), spaceAfter=10,
        ),
        "subtitle": ParagraphStyle(
            "SakuraSubtitle", fontName=f"{font_name}-Italic", fontSize=11, leading=15,
            textColor=colors.HexColor("#475569"), spaceAfter=12,
        ),
        "h1": ParagraphStyle(
            "SakuraH1", fontName=f"{font_name}-Bold", fontSize=15, leading=20,
            textColor=colors.HexColor("#1E3A5F"), spaceBefore=10, spaceAfter=6,
        ),
        "h2": ParagraphStyle(
            "SakuraH2", fontName=f"{font_name}-Bold", fontSize=13, leading=17,
            textColor=colors.HexColor("#24405C"), spaceBefore=8, spaceAfter=5,
        ),
        "h3": ParagraphStyle(
            "SakuraH3", fontName=f"{font_name}-Bold", fontSize=11, leading=15,
            textColor=colors.HexColor("#334155"), spaceBefore=6, spaceAfter=4,
        ),
        "body": ParagraphStyle(
            "SakuraBody", fontName=font_name, fontSize=10.5, leading=14.5,
            textColor=colors.HexColor("#1E293B"), spaceAfter=6,
        ),
        "table_hdr": ParagraphStyle(
            "SakuraTableHdr", fontName=f"{font_name}-Bold", fontSize=9.5, leading=12,
            textColor=colors.white,
        ),
        "table_cell": ParagraphStyle(
            "SakuraTableCell", fontName=font_name, fontSize=9.5, leading=12.5,
            textColor=colors.HexColor("#1E293B"),
        ),
    }

    story: list[Any] = []
    if data.get("title"):
        story.append(Paragraph(_xml_escape_rl(str(data["title"])), styles["title"]))
    if data.get("subtitle"):
        story.append(Paragraph(_xml_escape_rl(str(data["subtitle"])), styles["subtitle"]))

    def _add_md_text(text: str) -> None:
        bullets: list[str] = []

        def _flush_bullets() -> None:
            if not bullets:
                return
            items = [ListItem(Paragraph(_md_to_rl_markup(b), styles["body"]), leftIndent=14) for b in bullets]
            story.append(ListFlowable(items, bulletType="bullet", leftIndent=14))
            story.append(Spacer(1, 4))
            bullets.clear()

        for raw in text.splitlines():
            line = raw.strip()
            if not line:
                _flush_bullets()
                story.append(Spacer(1, 4))
                continue
            if line.startswith("### "):
                _flush_bullets()
                story.append(Paragraph(_xml_escape_rl(line[4:].strip()), styles["h3"]))
            elif line.startswith("## "):
                _flush_bullets()
                story.append(Paragraph(_xml_escape_rl(line[3:].strip()), styles["h2"]))
            elif line.startswith("# "):
                _flush_bullets()
                story.append(Paragraph(_xml_escape_rl(line[2:].strip()), styles["h1"]))
            elif re.match(r"^[-*•]\s+", line):
                bullets.append(re.sub(r"^[-*•]\s+", "", line))
            else:
                _flush_bullets()
                story.append(Paragraph(_md_to_rl_markup(line), styles["body"]))
        _flush_bullets()

    if isinstance(data.get("blocks"), list):
        for block in data["blocks"]:
            if not isinstance(block, dict):
                story.append(Paragraph(_md_to_rl_markup(str(block)), styles["body"]))
                continue
            btype = str(block.get("type") or "paragraph").lower()
            if btype == "heading":
                lvl = max(1, min(3, int(block.get("level", 2))))
                story.append(Paragraph(_xml_escape_rl(str(block.get("text") or "")), styles[f"h{lvl}"]))
            elif btype == "paragraph":
                story.append(Paragraph(_md_to_rl_markup(str(block.get("text") or "")), styles["body"]))
            elif btype in ("bullet_list", "bullets", "list"):
                items = [ListItem(Paragraph(_md_to_rl_markup(str(it)), styles["body"]), leftIndent=14)
                         for it in (block.get("items") or [])]
                if items:
                    story.append(ListFlowable(items, bulletType="bullet", leftIndent=14))
                    story.append(Spacer(1, 4))
            elif btype in ("numbered_list", "ordered_list"):
                items = [ListItem(Paragraph(_md_to_rl_markup(str(it)), styles["body"]), leftIndent=14)
                         for it in (block.get("items") or [])]
                if items:
                    story.append(ListFlowable(items, bulletType="1", leftIndent=14))
                    story.append(Spacer(1, 4))
            elif btype == "table":
                tbl = _pdf_table(block, font_name, styles)
                if tbl is not None:
                    story.append(tbl)
                    story.append(Spacer(1, 8))
    elif isinstance(data.get("sections"), list):
        for sec in data["sections"]:
            lvl = max(1, min(3, int(sec.get("level", 2))))
            if sec.get("heading"):
                story.append(Paragraph(_xml_escape_rl(str(sec["heading"])), styles[f"h{lvl}"]))
            if sec.get("text"):
                _add_md_text(str(sec["text"]))
            if sec.get("bullets"):
                items = [ListItem(Paragraph(_md_to_rl_markup(str(it)), styles["body"]), leftIndent=14)
                         for it in sec["bullets"]]
                story.append(ListFlowable(items, bulletType="bullet", leftIndent=14))
                story.append(Spacer(1, 4))
            if sec.get("table"):
                tbl = _pdf_table(sec["table"], font_name, styles)
                if tbl is not None:
                    story.append(tbl)
                    story.append(Spacer(1, 8))
    elif data.get("text"):
        _add_md_text(str(data["text"]))

    if data.get("table"):
        tbl = _pdf_table(data["table"], font_name, styles)
        if tbl is not None:
            story.append(tbl)
    elif data.get("rows") and not data.get("blocks") and not data.get("sections"):
        tbl = _pdf_table({"headers": data.get("headers") or [], "rows": data["rows"]}, font_name, styles)
        if tbl is not None:
            story.append(tbl)

    if not story:
        raise ValueError("Пустое содержимое для PDF.")

    buf = io.BytesIO()
    doc = SimpleDocTemplate(
        buf, pagesize=A4,
        leftMargin=2 * cm, rightMargin=2 * cm, topMargin=1.8 * cm, bottomMargin=1.8 * cm,
        title=str(data.get("title") or opts.get("filename") or "Sakura Document"),
    )
    doc.build(story)
    return buf.getvalue()


# ── Генератор: PowerPoint (.pptx) ────────────────────────────────────

@register_generator("pptx")
def _gen_pptx(content: Any, opts: dict[str, Any]) -> bytes:
    from pptx import Presentation
    from pptx.dml.color import RGBColor
    from pptx.util import Inches, Pt

    data = _as_dict(content)
    deck = Presentation()
    deck.slide_width = Inches(13.333)
    deck.slide_height = Inches(7.5)

    slides = data.get("slides")
    if not isinstance(slides, list) or not slides:
        if data.get("text"):
            chunks = [p.strip() for p in re.split(r"\n{2,}", str(data["text"])) if p.strip()]
            slides = [{"title": data.get("title") or f"Слайд {i}", "bullets": c.splitlines()}
                      for i, c in enumerate(chunks or [str(data["text"])], 1)]
        else:
            raise ValueError("Пустое содержимое для PPTX.")

    if data.get("title") and data.get("subtitle") is not None:
        title_slide = deck.slides.add_slide(deck.slide_layouts[0])
        title_slide.shapes.title.text = str(data["title"])
        title_slide.placeholders[1].text = str(data.get("subtitle") or "")

    for idx, sl in enumerate(slides, 1):
        sl_title = str(sl.get("title") or f"Слайд {idx}")
        bullets = list(sl.get("bullets") or sl.get("items") or [])
        table_spec = sl.get("table")
        layout_idx = 5 if (table_spec and not bullets) else 1
        slide = deck.slides.add_slide(deck.slide_layouts[layout_idx])
        slide.shapes.title.text = sl_title

        if bullets and len(slide.placeholders) > 1:
            tf = slide.placeholders[1].text_frame
            tf.clear()
            for bi, item in enumerate(bullets):
                p = tf.paragraphs[0] if bi == 0 else tf.add_paragraph()
                p.text = str(item)
                p.font.size = Pt(20)
                p.space_after = Pt(8)

        if table_spec:
            if isinstance(table_spec, dict):
                headers = list(table_spec.get("headers") or [])
                rows = [list(r) for r in (table_spec.get("rows") or [])]
            else:
                raw = [list(r) for r in table_spec]
                headers = raw[0] if raw else []
                rows = raw[1:] if len(raw) > 1 else []
            all_rows = ([headers] if headers else []) + rows
            if all_rows:
                ncols = max(len(r) for r in all_rows)
                nrows = len(all_rows)
                top = Inches(4.2 if bullets else 1.8)
                height = Inches(min(4.8, 0.55 * nrows))
                shape = slide.shapes.add_table(nrows, ncols, Inches(0.8), top, Inches(11.7), height)
                tbl = shape.table
                for ri, row in enumerate(all_rows):
                    for ci in range(ncols):
                        cell = tbl.cell(ri, ci)
                        cell.text = "" if ci >= len(row) or row[ci] is None else str(row[ci])
                        for p in cell.text_frame.paragraphs:
                            p.font.size = Pt(14 if ri > 0 else 15)
                            if ri == 0 and headers:
                                p.font.bold = True
                                p.font.color.rgb = RGBColor(0xFF, 0xFF, 0xFF)
                        if ri == 0 and headers:
                            cell.fill.solid()
                            cell.fill.fore_color.rgb = RGBColor(0x24, 0x40, 0x5C)

    buf = io.BytesIO()
    deck.save(buf)
    return buf.getvalue()


# ── Генератор: ZIP-архив (.zip) ──────────────────────────────────────

@register_generator("zip")
def _gen_zip(content: Any, opts: dict[str, Any]) -> bytes:
    data = _as_dict(content)
    files = data.get("files") or data.get("items") or []
    if not isinstance(files, list) or not files:
        raise ValueError("Для ZIP нужен непустой список files.")

    buf = io.BytesIO()
    with zipfile.ZipFile(buf, "w", compression=zipfile.ZIP_DEFLATED) as zf:
        used_names: set[str] = set()
        for entry in files:
            if not isinstance(entry, dict):
                raise ValueError("Каждый элемент files для ZIP должен быть объектом {filename, content/format}.")
            arcname = str(entry.get("filename") or "file.txt")
            arcname = re.split(r"[/\\]", arcname)[-1].strip()
            arcname = re.sub(r'[\x00-\x1f<>:"/\\|?*]', "_", arcname).strip(" .") or "file.txt"
            if arcname in used_names:
                stem, dot, ext = arcname.rpartition(".")
                n = 1
                while True:
                    cand = f"{stem} ({n}).{ext}" if dot else f"{arcname} ({n})"
                    if cand not in used_names:
                        arcname = cand
                        break
                    n += 1
            used_names.add(arcname)

            if entry.get("file_id") and opts.get("artifact_resolver"):
                raw_bytes, resolved_name = opts["artifact_resolver"](str(entry["file_id"]))
                if not entry.get("filename") and resolved_name:
                    arcname = re.split(r"[/\\]", resolved_name)[-1]
                zf.writestr(arcname, raw_bytes)
            elif entry.get("format") and normalize_format(entry["format"], arcname) != "zip":
                nested = generate_file(
                    arcname,
                    entry["format"],
                    entry.get("content", ""),
                    max_bytes=opts.get("max_bytes"),
                )
                zf.writestr(nested.filename, nested.data)
            else:
                raw = entry.get("content", "")
                if isinstance(raw, bytes):
                    zf.writestr(arcname, raw)
                else:
                    zf.writestr(arcname, _as_text(raw).encode("utf-8"))
    return buf.getvalue()


# ── Валидаторы ───────────────────────────────────────────────────────

@register_validator("json")
def _val_json(data: bytes, fmt: str) -> None:
    json.loads(data.decode("utf-8"))


@register_validator("yaml", "yml")
def _val_yaml(data: bytes, fmt: str) -> None:
    import yaml

    yaml.safe_load(data.decode("utf-8"))


@register_validator("docx")
def _val_docx(data: bytes, fmt: str) -> None:
    from docx import Document

    Document(io.BytesIO(data))


@register_validator("xlsx")
def _val_xlsx(data: bytes, fmt: str) -> None:
    import openpyxl

    wb = openpyxl.load_workbook(io.BytesIO(data), read_only=True)
    wb.close()


@register_validator("pptx")
def _val_pptx(data: bytes, fmt: str) -> None:
    from pptx import Presentation

    Presentation(io.BytesIO(data))


@register_validator("pdf")
def _val_pdf(data: bytes, fmt: str) -> None:
    from pypdf import PdfReader

    if not data.startswith(b"%PDF"):
        raise ValueError("Сгенерированный PDF не имеет корректного заголовка.")
    reader = PdfReader(io.BytesIO(data))
    if len(reader.pages) < 1:
        raise ValueError("PDF не содержит страниц.")


@register_validator("zip")
def _val_zip(data: bytes, fmt: str) -> None:
    with zipfile.ZipFile(io.BytesIO(data), "r") as zf:
        bad = zf.testzip()
        if bad is not None:
            raise ValueError(f"Повреждённый файл внутри ZIP: {bad}")
        if not zf.namelist():
            raise ValueError("ZIP-архив пуст.")


def validate_generated(data: bytes, fmt: str, *, max_bytes: int | None = None) -> None:
    limit = int(max_bytes if max_bytes is not None else getattr(config, "ARTIFACTS_MAX_BYTES", 25 * 1024 * 1024))
    if not data:
        raise ValueError("Сгенерирован пустой файл.")
    if len(data) > limit:
        raise ValueError(f"Файл превышает допустимый лимит ({len(data)} > {limit} байт).")
    validator = _VALIDATORS.get(fmt)
    if validator is not None:
        validator(data, fmt)
    elif fmt in TEXT_CODE_FORMATS:
        data.decode("utf-8-sig" if fmt == "csv" else "utf-8")


# ── Публичный API ────────────────────────────────────────────────────

def generate_file(
    filename: str,
    fmt: str,
    content: Any,
    *,
    max_bytes: int | None = None,
    utf8_bom: bool = True,
    delimiter: str = ";",
    artifact_resolver: Callable[[str], tuple[bytes, str]] | None = None,
) -> GeneratedFile:
    norm_fmt = normalize_format(fmt, filename)
    generator = _GENERATORS.get(norm_fmt)
    if generator is None:
        raise ValueError(
            f"Неподдерживаемый формат '{fmt}'. "
            f"Доступны: {', '.join(sorted(SUPPORTED_FORMATS))}."
        )
    safe_name = ensure_filename_extension(filename, norm_fmt)
    opts = {
        "fmt": norm_fmt,
        "filename": safe_name,
        "utf8_bom": utf8_bom,
        "delimiter": delimiter,
        "max_bytes": max_bytes,
        "artifact_resolver": artifact_resolver,
    }
    data = generator(content, opts)
    validate_generated(data, norm_fmt, max_bytes=max_bytes)
    return GeneratedFile(
        filename=safe_name,
        fmt=norm_fmt,
        mime_type=mime_for_format(norm_fmt, safe_name),
        data=data,
    )
