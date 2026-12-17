# /// script
# requires-python = ">=3.12"
# dependencies = [
#     "numpy==2.4.4",
#     "navec==0.10.0",
#     "pymorphy3==2.0.6",
#     "pymorphy3-dicts-ru==2.4.417150.4580142",
# ]
# ///
"""Build optional local dialogue indexes. No user text or model calls."""
import argparse
import hashlib
import sys
from pathlib import Path
import tempfile
import urllib.request
import shutil

DEST = Path(__file__).resolve().parents[1] / "data" / "dialog-model"
URL = "https://storage.yandexcloud.net/natasha-navec/packs/navec_hudlit_v1_12B_500K_300d_100q.tar"
SHA256 = "0a89ec8198d0ae9ee3bbb31bbf2c0115bf033e56a337b74d6ca1fe5623165446"


CONCEPT_URL = "https://vectors.nlpl.eu/repository/20/185.zip"
CONCEPT_SHA256 = "d10b5cafeba781586cdca9ae9e7075b2e2213e829f1a2239a2475d4bbe5e815a"


def build_concepts(archive, output, morph, vocabulary):
    """Quantize the most frequent content lemmas and map inflections offline."""
    from zipfile import ZipFile
    import numpy as np

    with archive.open("rb") as stream:
        if hashlib.file_digest(stream, "sha256").hexdigest() != CONCEPT_SHA256:
            raise ValueError("Unexpected RusVectores archive SHA256")
    with ZipFile(archive) as source:
        buf = source.read("model.bin")
    count, width = map(int, buf[:buf.index(b"\n")].split())
    if width != 300:
        raise ValueError("Unexpected dimension")
    offset = buf.index(b"\n") + 1
    lookup = {}
    vectors, tags, aliases = [], [], {}
    for rank in range(min(count, 150000)):
        boundary = buf.index(b" ", offset)
        token = buf[offset:boundary].decode().replace("ё", "е")
        offset = boundary + 1 + width * 4
        word, _, pos = token.rpartition("_")
        if pos not in ("NOUN", "VERB", "ADJ") or not word.isalpha() or len(word) < 3:
            continue
        if token in lookup:
            continue
        vec = np.frombuffer(buf, dtype="<f4", count=width, offset=boundary + 1)
        scale = np.abs(vec).max()
        if scale <= 0 or not np.isfinite(scale):
            continue
        index = len(vectors)
        lookup[token] = index
        tags.append((pos == "NOUN") + 2 * (rank >= 1000))
        vectors.append(np.rint(vec * (127 / scale)).astype("int8"))
        aliases.setdefault(word, index)
    del vec, buf
    pos_map = {"NOUN": "NOUN", "INFN": "VERB", "VERB": "VERB", "ADJF": "ADJ"}
    for form in vocabulary:
        if len(form) < 3 or not ("а" <= form[0] <= "я"):
            continue
        parsed = morph.parse(form)[0]
        pos = pos_map.get(parsed.tag.POS)
        if pos:
            key = parsed.normal_form.replace("ё", "е") + "_" + pos
            if key in lookup:
                aliases[form] = lookup[key]

    keys, ids = zip(*sorted((w.encode(), i) for w, i in aliases.items()))
    np.savez(output, keys=np.asarray(keys), ids=np.asarray(ids, dtype="int32"),
             tags=np.asarray(tags, dtype="uint8"), vectors=np.stack(vectors))


def build(archive, output, concepts=None):
    try:
        import numpy as np
        import pymorphy3
        import navec
    except ImportError as exc:
        raise SystemExit("Install build dependencies with: uv run --python 3.12 "
                         "tools/install_dialog_associations.py --full") from exc

    with archive.open("rb") as stream:
        if hashlib.file_digest(stream, "sha256").hexdigest() != SHA256:
            raise ValueError("Unexpected Navec archive SHA256")
    model = navec.Navec.load(str(archive))
    morph = pymorphy3.MorphAnalyzer()
    if concepts:
        print("Building Taiga concept index…", flush=True)
        build_concepts(*concepts, morph, model.vocab.words)
    print("Building Navec noun index…", flush=True)
    # Keep both inflected and normal forms. No morphological parser on the
    # server, no user vocabulary and no pickle in the generated index.
    rows = []
    for i, word in enumerate(model.vocab.words):
        if len(word) < 3 or not ("а" <= word[0] <= "я"):
            continue
        parsed = morph.parse(word)[0]
        if parsed.tag.POS == "NOUN":
            lemma = parsed.normal_form.replace("ё", "е")
            rows.append((word.encode(), i, model.vocab.get(lemma, i)))
    rows.sort()
    keys, forms, lemmas = zip(*rows)
    ids, offsets = np.unique(np.array([forms, lemmas]), return_inverse=True)
    np.savez(output, keys=np.asarray(keys), ids=offsets.reshape(2, -1).T.astype("int32"),
             codes=model.pq.codes, vectors=model.pq.indexes[ids])


def download(url, target):
    print("Downloading", target.name, flush=True)
    with urllib.request.urlopen(url, timeout=180) as source, target.open("wb") as stream:
        shutil.copyfileobj(source, stream)
    return target


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--archive", type=Path, help="Local copy of the pinned Navec archive")
    parser.add_argument("--concept-archive", type=Path, help="Local copy of the pinned Taiga zip")
    parser.add_argument("--full", action="store_true", help="Also install E5 and Taiga")
    args = parser.parse_args()
    if args.concept_archive and not args.full:
        parser.error("--concept-archive requires --full")
    if args.full:
        if not __package__:
            sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
        from tools import install_dialog_model
        install_dialog_model.install()
    DEST.mkdir(parents=True, exist_ok=True)
    with tempfile.TemporaryDirectory(dir=DEST) as tmp:
        tmp = Path(tmp)
        archive = args.archive or download(URL, tmp / "navec.tar")
        nouns = tmp / "nouns-v1.npz"
        concepts = tmp / "concepts-v1.npz"
        extra = None
        if args.full:
            extra = (args.concept_archive or download(CONCEPT_URL, tmp / "taiga.zip"), concepts)
        build(archive, nouns, extra)
        for result in ([nouns, concepts] if extra else [nouns]):
            result.replace(DEST / result.name)
            print("Installed", DEST / result.name)


if __name__ == "__main__":
    main()
