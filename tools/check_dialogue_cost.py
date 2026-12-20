"""Offline check of the small scheduling solver and dialogue preprocessing cost."""
from __future__ import annotations

import random
from itertools import product
from statistics import median
from time import perf_counter_ns

from sakura_core import conversation_style, dialogue_sources, reply_checks, verified_dialogue


def brute_force(jobs):
    """Enumerate integer starts for a small DAG indexed in dependency order."""
    best = sum(t[1] for t in jobs) + max(t[3] for t in jobs)
    ranges = [range(t[3], best - t[1] + 1) for t in jobs]
    for starts in product(*ranges):
        ends = [s + t[1] for s, t in zip(starts, jobs)]
        if max(ends) >= best:
            continue
        if any(ends[int(p)] > starts[j] for j, t in enumerate(jobs) for p in t[4]):
            continue
        if any(jobs[k][2] == t[2] and ends[k] > starts[j] and ends[j] > starts[k]
               for j, t in enumerate(jobs) for k in range(j)):
            continue
        best = max(ends)
    return best


def check():
    rng = random.Random(995)
    for _ in range(140):
        jobs = [[str(j), rng.randint(1, 3), rng.choice("ab"), rng.randint(0, 2),
                 [str(k) for k in range(j) if rng.random() < .25]]
                for j in range(rng.randint(2, 4))]
        expected = brute_force(jobs)
        rng.shuffle(jobs)
        reply = verified_dialogue.schedule({"tasks": jobs, "deadline": 12})
        if f"нужно {expected} мин." not in reply:
            raise AssertionError((jobs, expected, reply))
    print("140 independent schedule checks passed")


def measure(name, fn, n=1000):
    samples = []
    for _ in range(n):
        start = perf_counter_ns()
        fn()
        samples.append((perf_counter_ns() - start) / 1e6)
    print(f"{name}  n={n}, median={median(samples):.3f} ms, p95={sorted(samples)[int(n*.95)-1]:.3f} ms")


def main():
    check()
    prior = ["Виктор взял камеру, ел пирог и ушёл домой"] + ["Говорим о чём-то другом"] * 19
    rows = [dict(role=role, text=x) for x in prior for role in ("user", "model")]

    def hints(query):
        window = dialogue_sources.guest_window(rows, query, 20)
        history = [dialogue_sources.annotate(m["text"]) for m in window if m["role"] == "user"]
        return (verified_dialogue.select_mode(query, history),
                conversation_style.guidance(query, history, guest=True), reply_checks.guidance(query))

    def solve(n):
        jobs = [[str(i), 10, "я", 0, []] for i in range(n)]
        return verified_dialogue.schedule({"tasks": jobs, "deadline": 120})

    measure("simple", lambda: hints("Привет"))
    measure("return", lambda: hints("Что у Виктора?"))
    measure("plan3", lambda: solve(3))
    measure("plan7", lambda: solve(7), 50)


if __name__ == "__main__":
    main()
