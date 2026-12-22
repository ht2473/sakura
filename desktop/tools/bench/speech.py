"""Offline recognition benchmark. Each mono 16 kHz PCM16 WAV needs a sibling UTF-8 TXT reference."""
import argparse
import json
import math
import os
import re
import statistics
import time
import wave
from pathlib import Path


def words(text):
    return re.findall(r"[^\W_]+", text.casefold().replace("ё", "е"))


def errors(ref, hyp):
    row = list(range(len(hyp) + 1))
    for i, word in enumerate(ref, 1):
        prev, row = row, [i]
        for j, other in enumerate(hyp, 1):
            row.append(min(row[-1] + 1, prev[j] + 1, prev[j - 1] + (word != other)))
    return row[-1]


def measure(folder, transcribe):
    import numpy as np

    times = []
    total = mistakes = exact = 0
    seconds = 0
    for path in sorted(folder.glob("*.wav")):
        ref = words(path.with_suffix(".txt").read_text(encoding="utf-8-sig"))
        with wave.open(str(path), "rb") as f:
            if (f.getnchannels(), f.getframerate(), f.getsampwidth()) != (1, 16000, 2):
                raise ValueError(f"{path.name}: нужен mono PCM16 16 кГц")
            if not ref or not 1 <= f.getnframes() <= 16000 * 30:
                raise ValueError(f"{path.name}: нужна фраза до 30 с и непустой текст")
            audio = np.frombuffer(f.readframes(f.getnframes()), dtype="<i2").astype(np.float32) / 32768
        if not times:
            transcribe(audio)  # warm up before timing
        start = time.perf_counter()
        text = transcribe(audio)
        times.append(time.perf_counter() - start)
        seconds += len(audio) / 16000
        distance = errors(ref, words(text))
        mistakes += distance
        exact += distance == 0
        total += len(ref)
    if not times:
        raise ValueError("Нет WAV-файлов")
    return {"clips": len(times), "exact": exact, "wer_percent": round(100 * mistakes / total, 2),
            "median_ms": round(statistics.median(times) * 1000),
            "p95_ms": round(sorted(times)[math.ceil(.95 * len(times)) - 1] * 1000),
            "rtf": round(sum(times) / seconds, 3)}


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("folder", type=Path)
    parser.add_argument("--model", choices=["v4_ctc", "v4_rnnt"], default="v4_ctc")
    args = parser.parse_args()
    if not any(args.folder.glob("*.wav")):
        parser.error("Нужна папка с парами WAV и TXT")
    os.environ["HF_HUB_OFFLINE"] = "1"
    os.environ["SAKURA_NO_DOTENV"] = "1"
    from desktop.core.hearing import SpeechRecognizer, _giga_v4_load_model

    model = _giga_v4_load_model(args.model)
    result = measure(args.folder, lambda audio: SpeechRecognizer._run_gigaam_v4(model, audio, args.model))
    print(json.dumps({"model": args.model, **result}))


if __name__ == "__main__":
    main()
