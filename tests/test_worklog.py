import asyncio
from concurrent.futures import ThreadPoolExecutor

import pytest

from memory import db, worklog
from sakura_core import browser_task as bt
from sakura_core import study

C = "https://e.muiv.ru/course/view.php?id=42"
Q = "https://e.muiv.ru/mod/quiz/view.php?id=45"


@pytest.fixture(autouse=True)
def isolated(tmp_path, monkeypatch):
    monkeypatch.setattr(db, "DB_PATH", tmp_path / "test.db")
    monkeypatch.setattr(study.config, "MASTER_ID", 123)


def test_versions_quota_and_owner(monkeypatch):
    monkeypatch.setattr(worklog, "QUOTA", 6)
    a = worklog.record("a", "file", "pc", "X", "ok", name="x", content=b"one")
    assert worklog.artifact("a", a)["content"] == b"one"
    assert not worklog.artifact("b", a)
    b = worklog.record(
        "a", "file", "watch", "X", "ok", parent=a, name="y", content=b"next"
    )
    worklog.delivered("a", b, False)
    assert worklog.artifact("a")["id"] == b
    assert not worklog.artifact("a", a)
    assert worklog.history("a")[0]["delivery"] == "failed"
    assert worklog.history("a")[0]["parent"] == a
    worklog.forget("a")
    assert not worklog.history("a")


def test_concurrent_devices():
    with ThreadPoolExecutor(4) as pool:
        ids = list(
            pool.map(lambda i: worklog.record("a", "job", str(i), "t", "ok"), range(12))
        )
    assert len(set(ids)) == len(worklog.history("a", 30)) == 12


def test_grades_refresh():
    def put(account, score, stamp):
        worklog.observe("u", account, [{"quiz": Q, "score": score}], stamp)

    put("1", 88, 8)
    put("1", 80, 10)
    put("1", 80, 11)
    put("1", 91, 9)
    assert worklog.grades("u")[0]["stamp"] == 11
    assert [r["score"] for r in worklog.grades("u", since=0)] == [88, 80]
    put("2", 99, 14)
    with pytest.raises(ValueError):
        worklog.grades("u")
    assert worklog.grades("u", "2")[0]["score"] == 99
    assert not worklog.grades("other")


def page(url, kind, **info):
    return {"url": url, "moodle": {"page": kind, "account_id": "9"} | info}


def test_read_only_checkpoint_and_dedup():
    from sakura_core import browser_step

    task = bt.BrowserTask("demo", "проверка", campaign={"read_only": True})
    for obs, target in [
        (page(study.HOME, "dashboard", courses=[{"url": C, "name": "Курс"}] * 2), C),
        (
            page(
                C,
                "course",
                quizzes=[
                    {"url": Q, "name": "Тест"},
                    {"url": Q + "2", "locked": True},
                    {"url": Q + "&start=1"},
                    {"url": "https://other.invalid"},
                ],
            ),
            Q,
        ),
    ]:
        out = asyncio.run(browser_step.decide(task, {}, obs, []))
        assert out == {"action": {"tool": "tabs_navigate", "args": {"url": target}}}
        task = bt.BrowserTask.from_checkpoint(task.to_checkpoint())
    info = {
        "best_pct": 82,
        "attempts_done": 1,
        "attempts_max": 3,
        "can_attempt": True,
        "confirm_ref": "danger",
    }
    assert (
        asyncio.run(study.advance(task.campaign, page(Q, "quiz_view", quiz_info=info)))
        is None
    )
    a, b = worklog.grades("123")
    assert a["remaining"] == 2 and b["status"] == "Закрыт"


@pytest.mark.parametrize(
    "obs",
    [
        page(Q, "quiz_attempt"),
        page(C, "course"),
        page(study.HOME, "login"),
        page(study.HOME, "dashboard", account_id=""),
    ],
)
def test_abort(obs):
    with pytest.raises(ValueError):
        asyncio.run(study.advance({}, obs))


def test_review_only_after_matching_submit():
    task = bt.BrowserTask("demo", "job", campaign={"current_quiz": {"url": Q}})
    base = "https://e.muiv.ru/mod/quiz/"
    obs = page(
        base + "summary.php?attempt=42",
        "quiz_summary",
        summary_info={"confirm_ref": "x"},
    )
    study.track_submit(
        task, obs, {"tool": "page_act", "args": {"ref": "x", "action": "click"}}
    )
    for i in [43, 42]:
        review = page(
            base + f"review.php?attempt={i}",
            "quiz_review",
            review_info={"score_pct": 75},
        )
        asyncio.run(study.observe_card(review, task))
        assert bool(worklog.grades("123")) == (i == 42)
    asyncio.run(
        study.observe_card(page(Q, "quiz_view", quiz_info={"best_pct": 90}), task)
    )
    row = worklog.grades("123")[0]
    assert row["agent_score"] == 75 and row["score"] == 90 and row["remaining"] is None
