"""Install the optional local dialogue scorer. No API key or user data needed."""
import hashlib
import shutil
import tempfile
import urllib.request
from pathlib import Path

DEST = Path(__file__).resolve().parents[1] / "data" / "dialog-model"
MODEL = "Xenova/multilingual-e5-small"
REVISION = "761b726dd34fb83930e26aab4e9ac3899aa1fa78"
FILES = {
    "tokenizer.json": "0b44a9d7b51c3c62626640cda0e2c2f70fdacdc25bbbd68038369d14ebdf4c39",
    "onnx/model_quantized.onnx": "f80102d3f2a1229f387d3c81909990d8945513e347b0eab049f7de3c6f98c193",
}


def valid(path, digest):
    if not path.is_file():
        return False
    with path.open("rb") as stream:
        return hashlib.file_digest(stream, "sha256").hexdigest() == digest


def install():
    DEST.mkdir(parents=True, exist_ok=True)
    with tempfile.TemporaryDirectory(dir=DEST) as tmp:
        for name, digest in FILES.items():
            path = DEST / Path(name).name
            if not valid(path, digest):
                url = f"https://huggingface.co/{MODEL}/resolve/{REVISION}/{name}"
                partial = Path(tmp) / path.name
                with urllib.request.urlopen(url, timeout=180) as response, partial.open("wb") as stream:
                    shutil.copyfileobj(response, stream)
                if not valid(partial, digest):
                    raise ValueError(f"SHA256 mismatch for {name}")
                partial.replace(path)
            print(f"Verified {path.name}")


if __name__ == "__main__":
    install()
