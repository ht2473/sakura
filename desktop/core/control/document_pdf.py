"""Чтение PDF из stdin в отдельном Python без ключей и пользовательского каталога в sys.path."""
from __future__ import annotations

import io
import re
import sys

_ACTIVE = re.compile(rb"/(?:Launch|JavaScript|JS|OpenAction|AA|EmbeddedFiles?|RichMedia|XFA|SubmitForm)\b")
MAX_TEXT = 400_000


def text(raw):
    if (not raw.startswith(b"%PDF-") or len(raw) > 8 * 1024**2
            or b"%%EOF" not in raw[-1024:] or _ACTIVE.search(raw)):
        raise ValueError
    from pypdf import PdfReader, overwrite_configuration

    # Ограничения действуют только в дочернем процессе.
    overwrite_configuration(
        zlib_maximum_output_length=16 * 1024**2, stream_decoding_work_maximum_length=32 * 1024**2,
        maximum_declared_stream_length=8 * 1024**2, stream_filters_maximum_length=4,
        page_tree_maximum_entries=500, page_tree_maximum_page_entries=120,
        xform_maximum_invocations_per_extraction=100, jbig2dec_binary=None,
    )
    reader = PdfReader(io.BytesIO(raw), strict=True, xref_stream_maximum_entries=50_000)
    if reader.is_encrypted or not 1 <= len(reader.pages) <= 120:
        raise ValueError
    root = reader.root_object
    if any(key in root for key in ("/OpenAction", "/AA", "/AcroForm")):
        raise ValueError
    names = root.get("/Names")
    if names and any(key in names.get_object() for key in ("/EmbeddedFiles", "/JavaScript")):
        raise ValueError
    content = []
    remaining = MAX_TEXT
    for page in reader.pages:
        if "/AA" in page:
            raise ValueError
        body = page.extract_text() or ""
        remaining -= len(body)
        if remaining < 0:
            raise ValueError
        content.append(body)
    body = "\n".join(content).strip()
    if not body:
        raise ValueError
    return body


if __name__ == "__main__":
    if sys.platform != "win32":
        import resource

        resource.setrlimit(resource.RLIMIT_AS, (384 * 1024**2, 384 * 1024**2))
    sys.stdout.buffer.write(text(sys.stdin.buffer.read(8 * 1024**2 + 1)).encode("utf-8"))
