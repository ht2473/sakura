"""Offline measurement of the incremental dispatcher and local report path."""

import os
import statistics
import sys
import tempfile
import time
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
from sakura_core.work_requests import parse
from tools.eval_dialog_topics import FIELD, SUITE


def bench(label, fn, cases, repeats=1):
    timings = []
    for _ in range(repeats):
        for arg in cases:
            start = time.perf_counter_ns()
            fn(arg)
            timings.append((time.perf_counter_ns() - start) / 1e6)
    print(
        f"{label} n={len(timings)} p50={statistics.median(timings):.4f} ms "
        f"p95={statistics.quantiles(timings, n=20)[18]:.4f} ms"
    )


def main():
    probes = list(
        dict.fromkeys(q for group in SUITE + FIELD for pairs in group for q, _ in pairs)
    )
    print("Non-work utterances intercepted:", [q for q in probes if parse(q)])
    bench("gate only", parse, probes, 100)
    with tempfile.TemporaryDirectory() as temp:
        os.environ.update(
            MEMORY_DB_PATH=str(Path(temp) / "bench.db"),
            CHAT_DB_PATH=str(Path(temp) / "chat.db"),
            PYTHON_DOTENV_DISABLED="1",
            MASTER_ID="123456789",
            WS_SECRET="test-secret-minimum-16-chars",
            TELEGRAM_TOKEN="123456789:offline",
            GEMINI_KEY_1="offline",
        )
        from memory import worklog
        from sakura_core import documents, study, work_reports

        rows = [
            study.card(
                f"https://e.muiv.ru/mod/quiz/view.php?id={i + 1}",
                "Курс",
                f"Тест {i + 1}",
                {"best_pct": i, "attempts_done": 1, "attempts_max": 3},
            )
            for i in range(50)
        ]
        worklog.observe("u", "123", rows)
        bench(
            "read + preview 50",
            lambda s: work_reports.preview(*work_reports.muiv("u", s)),
            ["муив"],
            100,
        )
        title, table = work_reports.muiv("u", "муив")
        for ext in ("xlsx", "pdf"):

            def build(extension):
                return documents.render(extension, title, rows=table)

            start = time.perf_counter()
            build(ext)
            print(f"first {ext}: {(time.perf_counter() - start) * 1000:.2f} ms")
            bench(f"warm {ext}", build, [ext], 25)


if __name__ == "__main__":
    main()
