"""Тесты мульти-тестовой изоляции, Moodle-оркестратора ЛК и верификации Gemma (85+)."""

from __future__ import annotations

import asyncio
import json
from types import SimpleNamespace

import pytest

import config
from sakura_core import browser_step as bs
from sakura_core import browser_task as bt
from sakura_core import llm
from sakura_core import moodle_orchestrator as mo
from sakura_core import quiz_solver as qs


def _resp(payload: dict, model: str = "gemma-4-31b-it", tokens: int = 120):
    raw = SimpleNamespace(
        text=json.dumps(payload, ensure_ascii=False),
        candidates=[SimpleNamespace(finish_reason="STOP")],
    )
    return llm.AgentResponse(model=model, response=raw, tokens=tokens)


@pytest.fixture
def env(tmp_path, monkeypatch):
    bt.reset()
    monkeypatch.setattr(bt, "TASKS_DIR", tmp_path / "tasks")
    monkeypatch.setattr(config, "BROWSER_AGENT", True)
    monkeypatch.setattr(config, "BROWSER_CONFIRM_SENSITIVE", False)
    monkeypatch.setattr(config, "QUIZ_TARGET_SCORE", 85.0)
    monkeypatch.setattr(config, "QUIZ_MAX_RETRIES", 5)
    monkeypatch.setattr(config, "QUIZ_VERIFY", True)
    tg, orb = [], []

    async def fake_tg(text):
        tg.append(text)
        return SimpleNamespace(message_id=len(tg))

    async def fake_orb(text):
        orb.append(text)

    monkeypatch.setattr(bs, "tg_send", fake_tg)
    monkeypatch.setattr(bs, "tg_edit", lambda m, t: asyncio.sleep(0, result=True))
    monkeypatch.setattr(bs, "orb", fake_orb)
    yield SimpleNamespace(tg=tg, orb=orb)
    bt.reset()


# ── 1. Изоляция попыток (multi-quiz) ─────────────────────────────────

def test_sync_attempt_isolates_second_quiz_indices(env, monkeypatch):
    """Тест №2 (attempt=202) с тем же вопросом #1 не пропускается из-за ответов Теста №1 (attempt=101)."""
    calls = []

    async def fake_gen(contents, **kw):
        calls.append(kw)
        return _resp({"reasoning": "ок", "confidence": 95, "answer": {"refs": ["f0:e11"]}})

    monkeypatch.setattr(llm, "generate_agent", fake_gen)
    task = bt.new_task("пройди тесты", device_id="pc")

    q1 = [{"index": 1, "kind": "single", "text": "Вопрос теста 1", "ref": "f0:e10",
           "options": [{"ref": "f0:e11", "name": "Да"}, {"ref": "f0:e12", "name": "Нет"}]}]
    q2 = [{"index": 1, "kind": "single", "text": "Вопрос теста 2", "ref": "f0:e10",
           "options": [{"ref": "f0:e11", "name": "Да"}, {"ref": "f0:e12", "name": "Нет"}]}]
    u1 = "https://e.muiv.ru/mod/quiz/attempt.php?attempt=101&page=0"
    u2 = "https://e.muiv.ru/mod/quiz/attempt.php?attempt=202&page=0"
    els = [{"ref": "f0:e11", "role": "radio", "name": "Да", "checked": True},
           {"ref": "f0:e50", "role": "button", "name": "Следующая страница", "enabled": True}]

    async def run():
        r1 = await bs.decide(task, {"step": 1}, {"url": u1, "elements": els}, [])
        assert r1["action"]["tool"] == "page_questions"
        r2 = await bs.decide(task, {"step": 2, "last_result": {"status": "done", "questions": q1}},
                             {"url": u1, "elements": els}, [])
        assert r2["action"]["tool"] == "page_fill_form"
        r3 = await bs.decide(task, {"step": 3, "last_result": {"status": "done"}},
                             {"url": u1, "elements": els}, [])
        assert r3["action"]["tool"] == "page_act"
        assert len(task.answers) == 1 and task.answers[0]["status"] == "verified"

        # Переход на новый тест (attempt=202) с тем же index=1
        r4 = await bs.decide(task, {"step": 4}, {"url": u2, "elements": els}, [])
        assert r4["action"]["tool"] == "page_questions"
        assert len(task.quiz_history) == 1
        assert task.answers == []
        r5 = await bs.decide(task, {"step": 5, "last_result": {"status": "done", "questions": q2}},
                             {"url": u2, "elements": els}, [])
        assert r5["action"]["tool"] == "page_fill_form"

    asyncio.run(run())
    assert len(calls) == 2


# ── 2. Полный сквозной обход ЛК за 0 вызовов навигатора LLM ──────────

def test_full_lk_campaign_with_blind_retake_zero_nav_llm(env, monkeypatch):
    """Дашборд → 2 курса → пропуск сданного (90%) → проход + автопересдача (70%→95%) → locked → done."""
    nav_calls = []
    solver_prompts = []

    async def fake_gen(contents, **kw):
        if kw.get("tools") is not None:
            nav_calls.append(kw)
            raise AssertionError("Навигатор LLM не должен вызываться в стандартном обходе Moodle!")
        prompt = contents[-1].text
        solver_prompts.append(prompt)
        # Попытка 1: низкая уверенность + спор; попытка 2: уверенный консенсус
        if len(solver_prompts) == 1:
            return _resp({"reasoning": "не уверен", "confidence": 65, "answer": {"refs": ["f0:e11"]}},
                         model="gemma-4-31b-it")
        if len(solver_prompts) == 2:
            return _resp({"reasoning": "думаю B", "confidence": 75, "answer": {"refs": ["f0:e12"]}},
                         model="gemma-4-26b-a4b-it")
        if len(solver_prompts) == 3:
            # Арбитр на попытке 1 выбрал A (и получил 70%)
            return _resp({"reasoning": "выбираю A", "confidence": 70, "answer": {"refs": ["f0:e11"]}},
                         model="gemma-4-31b-it")
        # Попытка 2: модель видит retry_hint и выбирает B (95%)
        return _resp({"reasoning": "исправил на B", "confidence": 96, "answer": {"refs": ["f0:e12"]}},
                     model="gemma-4-31b-it")

    monkeypatch.setattr(llm, "generate_agent", fake_gen)
    task = bt.new_task("пройди все тесты в лк вуза на 85+", device_id="pc")
    step_n = 0

    async def step(obs, last_result=None):
        nonlocal step_n
        step_n += 1
        data = {"step": step_n}
        if last_result is not None:
            data["last_result"] = last_result
        return await bs.decide(task, data, obs, [])

    q_item = [{"index": 1, "kind": "single", "text": "Сложный вопрос по праву", "ref": "f0:e10",
               "options": [{"ref": "f0:e11", "name": "Вариант А"}, {"ref": "f0:e12", "name": "Вариант Б"}]}]

    async def run():
        # 1. /my/ — 2 курса: переход в той же вкладке (tabs_navigate, без открытия новых)
        r = await step({"url": "https://e.muiv.ru/my/", "tab_id": 1, "moodle": {
            "page": "dashboard",
            "courses": [
                {"url": "https://e.muiv.ru/course/view.php?id=10", "name": "Право"},
                {"url": "https://e.muiv.ru/course/view.php?id=20", "name": "Физика"},
            ],
        }})
        assert r["action"] == {"tool": "tabs_navigate", "args": {"url": "https://e.muiv.ru/course/view.php?id=10"}}

        # 2. Курс 1 (в той же вкладке 1!): два теста (Тест 1 уже 90%, Тест 2 не сдан)
        r = await step({"url": "https://e.muiv.ru/course/view.php?id=10", "tab_id": 1, "moodle": {
            "page": "course", "course_title": "Право",
            "quizzes": [
                {"url": "https://e.muiv.ru/mod/quiz/view.php?id=101", "name": "Тест 1", "locked": False},
                {"url": "https://e.muiv.ru/mod/quiz/view.php?id=102", "name": "Тест 2", "locked": False},
            ],
        }})
        assert r["action"] == {"tool": "tabs_navigate", "args": {"url": "https://e.muiv.ru/mod/quiz/view.php?id=101"}}

        # 4. Тест 1: уже 90% ≥ 85% → сразу переход к Тесту 2
        r = await step({"url": "https://e.muiv.ru/mod/quiz/view.php?id=101", "tab_id": 2, "moodle": {
            "page": "quiz_view", "course_title": "Право", "quiz_title": "Тест 1",
            "quiz_info": {"best_pct": 90.0, "attempts_done": 1, "can_attempt": True, "action_ref": "f0:e5"},
        }})
        assert r["action"]["args"]["url"] == "https://e.muiv.ru/mod/quiz/view.php?id=102"

        # 5. Тест 2: 0 попыток → старт
        r = await step({"url": "https://e.muiv.ru/mod/quiz/view.php?id=102", "tab_id": 2, "moodle": {
            "page": "quiz_view", "course_title": "Право", "quiz_title": "Тест 2",
            "quiz_info": {"best_pct": None, "attempts_done": 0, "can_attempt": True, "action_ref": "f0:e6"},
        }})
        assert r["action"] == {"tool": "page_act", "args": {"ref": "f0:e6", "action": "click"}}

        # 6. Попытка 1 (attempt=501): вопросы → заполнение → завершить → summary → модалка → review (70%)
        u_a1 = "https://e.muiv.ru/mod/quiz/attempt.php?attempt=501&cmid=102"
        obs_a1 = {"url": u_a1, "tab_id": 2, "elements": [{"ref": "f0:e11", "checked": True}],
                  "moodle": {"page": "quiz_attempt", "course_title": "Право", "quiz_title": "Тест 2",
                             "attempt_info": {"attempt_id": "501", "finish_ref": "f0:e99"}}}
        assert (await step(obs_a1))["action"]["tool"] == "page_questions"
        assert (await step(obs_a1, {"status": "done", "questions": q_item}))["action"]["tool"] == "page_fill_form"
        assert (await step(obs_a1, {"status": "done"}))["action"] == {
            "tool": "page_act", "args": {"ref": "f0:e99", "action": "click"}}

        # summary: сначала кнопка пропала → Ctrl+F5 (tabs_reload), затем появилась → клик → модалка
        obs_sum = {"url": "https://e.muiv.ru/mod/quiz/summary.php?attempt=501", "tab_id": 2,
                   "moodle": {"page": "quiz_summary", "summary_info": {}}}
        assert (await step(obs_sum))["action"] == {"tool": "tabs_reload", "args": {"bypass_cache": True}}
        obs_sum["moodle"]["summary_info"]["submit_ref"] = "f0:e70"
        assert (await step(obs_sum))["action"]["args"]["ref"] == "f0:e70"
        obs_sum["moodle"]["summary_info"]["confirm_ref"] = "f0:e71"
        assert (await step(obs_sum))["action"]["args"]["ref"] == "f0:e71"

        # review 70% < 85% → назад к view.php
        r = await step({"url": "https://e.muiv.ru/mod/quiz/review.php?attempt=501", "tab_id": 2,
                        "moodle": {"page": "quiz_review", "review_info": {"score_pct": 70.0}}})
        assert r["action"]["args"]["url"] == "https://e.muiv.ru/mod/quiz/view.php?id=102"
        assert any("70.0%" in msg for msg in env.tg)

        # view.php с 70% → автопересдача (попытка #2)!
        r = await step({"url": "https://e.muiv.ru/mod/quiz/view.php?id=102", "tab_id": 2, "moodle": {
            "page": "quiz_view", "course_title": "Право", "quiz_title": "Тест 2",
            "quiz_info": {"best_pct": 70.0, "attempts_done": 1, "can_attempt": True, "action_ref": "f0:e6"},
        }})
        assert r["action"] == {"tool": "page_act", "args": {"ref": "f0:e6", "action": "click"}}

        # Попытка 2 (attempt=502) → решатель должен получить retry_hint с 70% и прежним ответом!
        u_a2 = "https://e.muiv.ru/mod/quiz/attempt.php?attempt=502&cmid=102"
        obs_a2 = {"url": u_a2, "tab_id": 2, "elements": [{"ref": "f0:e12", "checked": True}],
                  "moodle": {"page": "quiz_attempt", "course_title": "Право", "quiz_title": "Тест 2",
                             "attempt_info": {"attempt_id": "502", "finish_ref": "f0:e99"}}}
        assert (await step(obs_a2))["action"]["tool"] == "page_questions"
        r_fill2 = await step(obs_a2, {"status": "done", "questions": q_item})
        assert r_fill2["action"]["tool"] == "page_fill_form"
        assert r_fill2["action"]["args"]["fields"] == [{"ref": "f0:e12", "checked": True}]
        assert (await step(obs_a2, {"status": "done"}))["action"]["args"]["ref"] == "f0:e99"

        # review 95% ≥ 85% → возврат на view.php → переход ко 2-му курсу!
        await step({"url": "https://e.muiv.ru/mod/quiz/review.php?attempt=502", "tab_id": 2,
                    "moodle": {"page": "quiz_review", "review_info": {"score_pct": 95.0}}})
        r = await step({"url": "https://e.muiv.ru/mod/quiz/view.php?id=102", "tab_id": 2, "moodle": {
            "page": "quiz_view", "course_title": "Право", "quiz_title": "Тест 2",
            "quiz_info": {"best_pct": 95.0, "attempts_done": 2, "can_attempt": True, "action_ref": "f0:e6"},
        }})
        assert r["action"]["args"]["url"] == "https://e.muiv.ru/course/view.php?id=20"

        # Курс 2: только закрытый тест → done!
        r = await step({"url": "https://e.muiv.ru/course/view.php?id=20", "tab_id": 2, "moodle": {
            "page": "course", "course_title": "Физика",
            "quizzes": [{"url": "https://e.muiv.ru/mod/quiz/view.php?id=201", "name": "Экзамен", "locked": True}],
        }})
        assert r["status"] == "done"
        assert "Право" in r["summary"] and "95.0%" in r["summary"] and "90.0%" in r["summary"]

    asyncio.run(run())
    assert nav_calls == []
    # В промпт решателя переданы контекст курса/теста и retry_hint на 2-й попытке
    assert "Курс: Право | Тест: Тест 2" in solver_prompts[0]
    assert "70%" in solver_prompts[3] and "Вариант А" in solver_prompts[3] and "Вариант Б" in solver_prompts[3]


def test_login_page_pauses_for_auth(env):
    task = bt.new_task("реши все тесты в лк", device_id="pc")
    r = asyncio.run(bs.decide(task, {"step": 1}, {
        "url": "https://e.muiv.ru/login/index.php",
        "moodle": {"page": "login"},
    }, []))
    assert r["status"] == "paused"
    assert task.pause_kind == "auth"


# ── 3. Консенсус Gemma 31b ↔ 26b + Арбитр 31b ───────────────────────

def test_gemma_consensus_and_arbiter(monkeypatch):
    chains_used = []
    responses = [
        _resp({"reasoning": "похоже 1", "confidence": 72, "answer": {"refs": ["f0:e1"]}}, model="gemma-4-31b-it"),
        _resp({"reasoning": "точно 2", "confidence": 80, "answer": {"refs": ["f0:e2"]}}, model="gemma-4-26b-a4b-it"),
        _resp({"reasoning": "А ошибся, верный 2", "confidence": 91, "answer": {"refs": ["f0:e2"]}}, model="gemma-4-31b-it"),
    ]

    async def fake_gen(contents, **kw):
        chains_used.append(kw["chain"])
        return responses.pop(0)

    monkeypatch.setattr(llm, "generate_agent", fake_gen)
    q = {"index": 1, "kind": "single", "text": "?",
         "options": [{"ref": "f0:e1", "name": "Один"}, {"ref": "f0:e2", "name": "Два"}]}
    res = asyncio.run(qs.solve(q, verify=True))
    assert res["answer"] == {"refs": ["f0:e2"]}
    assert res["agreed"] is False
    assert res["alt_label"] == "Один"
    assert res["tokens"] == 360
    # Строго только Gemma-цепочки
    assert chains_used == [config.QUIZ_MODEL_CHAIN, config.QUIZ_VERIFY_CHAIN, config.QUIZ_MODEL_CHAIN]
    assert all(m.startswith("gemma-") for ch in chains_used for m in ch)


def test_gemma_consensus_agreement_boosts_confidence(monkeypatch):
    responses = [
        _resp({"reasoning": "r1", "confidence": 80, "answer": {"text": "12.5"}}, model="gemma-4-31b-it"),
        _resp({"reasoning": "r2", "confidence": 82, "answer": {"text": "12,50"}}, model="gemma-4-26b-a4b-it"),
    ]

    async def fake_gen(contents, **kw):
        return responses.pop(0)

    monkeypatch.setattr(llm, "generate_agent", fake_gen)
    q = {"index": 1, "kind": "number", "text": "25 / 2"}
    res = asyncio.run(qs.solve(q, verify=True))
    assert res["agreed"] is True
    assert res["confidence"] >= 92
    assert responses == []  # арбитр не вызывался


def test_confident_consensus_skips_retry_hint(env):
    """На слепой пересдаче уверенный консенсус (>=90%) не получает retry_hint."""
    task = bt.new_task("реши все тесты в лк на 85+", device_id="pc")
    task.campaign = {"active": True, "target_score": 85.0,
                     "current_quiz": {"url": "https://e.muiv.ru/mod/quiz/view.php?id=5"},
                     "attempt_memory": {}}
    task.quiz = {"attempt_key": "attempt:1"}
    q = {"index": 1, "kind": "single", "text": "2+2?", "options": [{"ref": "e1", "name": "4"}]}
    mo.record_attempt_memory(task, q, {"confidence": 95, "agreed": True, "alt_label": ""}, "4")
    mo.mark_attempt_score(task, "https://e.muiv.ru/mod/quiz/view.php?id=5", 70.0)
    task.quiz = {"attempt_key": "attempt:2"}
    assert mo.build_retry_hint(task, q) is None


# ── 4. Новые виды вопросов: blanks (Cloze) и gapselect с разными choices ──

def test_blanks_and_per_row_match_choices():
    q_blanks = {
        "index": 3, "kind": "blanks",
        "text": "Столица — [___1___], цвет — [___2___]",
        "fields": [
            {"ref": "f0:e1", "label": "Пропуск 1", "kind": "text"},
            {"ref": "f0:e2", "label": "Пропуск 2", "kind": "select", "choices": ["синий", "красный"]},
        ],
    }
    prompt = qs.build_prompt(q_blanks, has_crop=False, short=False)
    assert "f0:e1" in prompt and "синий | красный" in prompt
    ans = qs.validate(q_blanks, {"blanks": [{"ref": "f0:e1", "value": "Москва"}, {"ref": "f0:e2", "value": "Синий"}]})
    assert ans == {"blanks": [{"ref": "f0:e1", "value": "Москва"}, {"ref": "f0:e2", "value": "синий"}]}
    assert qs.fill_fields(q_blanks, ans) == [{"ref": "f0:e1", "value": "Москва"}, {"ref": "f0:e2", "value": "синий"}]
    assert qs.verify(q_blanks, ans, [{"ref": "f0:e1", "value": "Москва"}, {"ref": "f0:e2", "value": "синий"}]) is True

    # Индивидуальные списки в gapselect (row 2 не принимает вариант из row 1)
    q_gap = {
        "index": 4, "kind": "match", "text": "Небо [___1___], трава [___2___]",
        "rows": [
            {"row_ref": "f0:e1", "text": "Пропуск 1", "choices": ["синее", "серое"]},
            {"row_ref": "f0:e2", "text": "Пропуск 2", "choices": ["зелёная", "жёлтая"]},
        ],
    }
    with pytest.raises(qs.SolveError):
        qs.validate(q_gap, {"pairs": [{"row_ref": "f0:e1", "option_text": "синее"},
                                      {"row_ref": "f0:e2", "option_text": "синее"}]})
    ok_pairs = qs.validate(q_gap, {"pairs": [{"row_ref": "f0:e1", "option_text": "синее"},
                                             {"row_ref": "f0:e2", "option_text": "зелёная"}]})
    assert len(ok_pairs["pairs"]) == 2


def test_checkpoint_persists_campaign_and_quiz_history(env):
    task = bt.new_task("пройди все тесты в лк", device_id="pc")
    task.campaign = {"active": True, "scope": "lk", "target_score": 85.0, "results": [{"quiz": "Т1", "score_pct": 90.0}]}
    task.quiz_history = [{"attempt_key": "attempt:1", "answers": [{"index": 1, "status": "verified"}]}]
    bt.checkpoint(task)
    bt.reset()
    loaded = bt.get(task.task_id)
    assert loaded is not None
    assert loaded.campaign["target_score"] == 85.0
    assert loaded.campaign["results"][0]["score_pct"] == 90.0
    assert loaded.quiz_history[0]["attempt_key"] == "attempt:1"


def test_muiv_dashboard_direct_quizzes_skip_zero_attempts_and_passed(env):
    """На /my/ МУИВ прямые тесты с attempts_left=0 и score>=85 отсеиваются сразу, остальные идут в очередь."""
    task = bt.new_task("Пройди все тесты на 85+", device_id="pc")
    r = asyncio.run(bs.decide(task, {"step": 1}, {
        "url": "https://e.muiv.ru/my/",
        "tab_id": 1,
        "moodle": {
            "page": "dashboard",
            "quizzes": [
                {"url": "https://e.muiv.ru/mod/quiz/view.php?id=501", "name": "Тест 1",
                 "course_name": "Мат. методы", "attempts_left": 0, "score_pct": 57},
                {"url": "https://e.muiv.ru/mod/quiz/view.php?id=502", "name": "Тест 2",
                 "course_name": "Мат. методы", "attempts_left": 1, "score_pct": 92},
                {"url": "https://e.muiv.ru/mod/quiz/view.php?id=503", "name": "Тест 4",
                 "course_name": "Мат. методы", "attempts_left": 1, "score_pct": 67},
                {"url": "https://e.muiv.ru/mod/quiz/view.php?id=504", "name": "Тест 5",
                 "course_name": "Хранение данных"},
            ],
        },
    }, []))
    assert r["action"] == {"tool": "tabs_navigate", "args": {"url": "https://e.muiv.ru/mod/quiz/view.php?id=503"}}
    statuses = {x["url"]: x["status"] for x in task.campaign["results"]}
    assert statuses["https://e.muiv.ru/mod/quiz/view.php?id=501"] == "exhausted"
    assert statuses["https://e.muiv.ru/mod/quiz/view.php?id=502"] == "already_passed"
    assert [q["url"] for q in task.campaign["quiz_queue"]] == ["https://e.muiv.ru/mod/quiz/view.php?id=504"]


def test_router_matches_multi_quiz_commands(monkeypatch):
    """Команда «Пройди все тесты на 85+» маршрутизируется в browser.task без ухода в чат."""
    monkeypatch.setattr(config, "BROWSER_AGENT", True)
    from sakura_core import bridge
    # bridge applies feature flags at import, which may precede this fixture.
    monkeypatch.setattr(bridge, "_declarations", bridge._gate(bridge._load_registry()))
    monkeypatch.setattr(bridge, "_router", None)
    r = bridge.get_router()
    for phrase in ("Пройди все тесты на 85+", "Пройди все тесты в ЛК на 85+",
                   "Реши все тесты в этом курсе на 85+", "Пересдай тесты на 90+"):
        d = asyncio.run(r.route(phrase))
        assert d.action == "browser.task", (phrase, d)
        assert d.param and "тест" in d.param.lower()


def test_browser_commands_are_gated(monkeypatch):
    from sakura_core import bridge
    monkeypatch.setattr(config, "BROWSER_AGENT", False)
    assert not any(d.id in bridge.BROWSER_AGENT_IDS for d in bridge._gate(bridge._load_registry()))



def test_safe_calc_and_security():
    assert qs.safe_calc("2 + 2 * 3") == "8"
    assert qs.safe_calc("x = [1, 2, 3, 4]; y = [2, 4, 6, 8]; ols(x, y)['b']") == "2"
    assert qs.safe_calc("xs = [10, 20, 30]; round(mean(xs) + sqrt(16), 2)") == "24"
    # Небезопасные конструкции отклоняются
    assert qs.safe_calc("__import__('os').system('echo 1')") is None
    assert qs.safe_calc("open('/etc/passwd')") is None
    assert qs.safe_calc("2 ** 100000") is None


def test_text_capitalization_rule_and_case_sensitive_consensus(monkeypatch):
    q = {"index": 5, "kind": "text", "ref": "f0:e5", "text": "[___1___] — процесс определения состояния системы."}
    prompt = qs.build_prompt(q, has_crop=False, short=False)
    assert "ПРАВИЛО РЕГИСТРА" in prompt
    assert "ЗАГЛАВНОЙ" in prompt and "СТРОЧНОЙ" in prompt
    assert qs.answers_equal(q, {"text": "Диагностика"}, {"text": "диагностика"}) is False
    assert qs.answers_equal(q, {"text": "Диагностика"}, {"text": "Диагностика"}) is True

    calls = []

    async def fake_gen(contents, *, chain, **kw):
        calls.append(chain[0])
        if len(calls) == 1:
            return _resp({"reasoning": "начало", "confidence": 90, "answer": {"text": "диагностика"}}, model=chain[0])
        if len(calls) == 2:
            return _resp({"reasoning": "начало предложения", "confidence": 92, "answer": {"text": "Диагностика"}}, model=chain[0])
        return _resp({"reasoning": "в начале предложения — заглавная", "confidence": 95, "answer": {"text": "Диагностика"}}, model=chain[0])

    monkeypatch.setattr(llm, "generate_agent", fake_gen)
    res = asyncio.run(qs.solve(q, verify=True))
    assert calls == ["gemma-4-31b-it", "gemma-4-31b-it", "gemma-4-31b-it"]
    assert res["answer"] == {"text": "Диагностика"}


def test_calc_refinement_and_missing_confidence_still_verifies(monkeypatch):
    q = {
        "index": 16, "kind": "single", "ref": "f0:q16", "text": "Найдите значение",
        "options": [{"ref": "f0:e1", "text": "10,178"}, {"ref": "f0:e2", "text": "- 7,583"}],
    }
    calls = []

    async def fake_gen(contents, *, chain, **kw):
        calls.append((chain[0], kw.get("max_tokens"), kw.get("thinking_level")))
        if len(calls) == 1:
            # Модель ошиблась в ментальной арифметике, но дала верную формулу calc и не указала confidence
            return _resp({
                "reasoning": "считаю", "calc": "-91 / 12",
                "answer": {"refs": ["f0:e1"]},
            }, model=chain[0])
        if len(calls) == 2:
            # Уточнение на 31b с точным результатом Python (-7.583333)
            assert "-7.583333" in contents[-1].text
            return _resp({"reasoning": "исправлено по Python", "confidence": 95, "answer": {"refs": ["f0:e2"]}}, model=chain[0])
        # Верификация на 26b (должна запуститься несмотря на crop и пропущенный confidence в 1-м проходе)
        return _resp({"reasoning": "согласна", "confidence": 94, "answer": {"refs": ["f0:e2"]}}, model=chain[0])

    monkeypatch.setattr(llm, "generate_agent", fake_gen)
    res = asyncio.run(qs.solve(q, crop=b"jpg", verify=True))
    assert res["answer"] == {"refs": ["f0:e2"]}
    assert [c[0] for c in calls] == ["gemma-4-31b-it", "gemma-4-31b-it", "gemma-4-31b-it"]
    assert calls[0][1] >= 3072
    assert calls[2][2] == "high"


def test_pairs_loose_validation_and_verifier_31b_fallback(monkeypatch):
    q_match = {
        "index": 7, "kind": "match", "text": "Сопоставьте термины",
        "rows": [
            {"row_ref": "f0:e1", "text": "объединение в единое целое"},
            {"row_ref": "f0:e2", "text": "разбиение на части"},
        ],
        "options": [{"text": "агрегирование"}, {"text": "анализ"}],
    }
    # row_ref по тексту строки + лишняя точка/кавычки в option_text
    ans = qs.validate(q_match, {"pairs": [
        {"row_ref": "объединение в единое целое", "option_text": "«агрегирование»."},
        {"row_ref": "f0:e2", "option_text": "анализ;"},
    ]})
    assert ans == {"pairs": [
        {"row_ref": "f0:e1", "option_text": "агрегирование"},
        {"row_ref": "f0:e2", "option_text": "анализ"},
    ]}

    # Если в QUIZ_VERIFY_CHAIN стоит 26b и он вернул битый JSON — резервная верификация идёт на 31b
    monkeypatch.setattr(config, "QUIZ_VERIFY_CHAIN", ("gemma-4-26b-a4b-it", "gemma-4-31b-it"))
    calls = []

    async def fake_gen(contents, *, chain, **kw):
        calls.append(chain[0])
        if len(calls) == 1:
            return _resp({"reasoning": "ок", "confidence": 90, "answer": ans}, model=chain[0])
        if len(calls) == 2:
            return SimpleNamespace(model=chain[0], tokens=100, response=SimpleNamespace(text="{broken"))
        return _resp({"reasoning": "проверила на 31b", "confidence": 93, "answer": ans}, model=chain[0])

    monkeypatch.setattr(llm, "generate_agent", fake_gen)
    res = asyncio.run(qs.solve(q_match, verify=True))
    assert calls == ["gemma-4-31b-it", "gemma-4-26b-a4b-it", "gemma-4-31b-it"]
    assert res["agreed"] is True and res["confidence"] >= 94


def test_finish_ref_does_not_reload_when_not_campaign(env):
    task = bt.new_task("Пройди тест", device_id="pc")
    url = "https://e.muiv.ru/mod/quiz/attempt.php?attempt=100&page=19"
    task.quiz = {"url": url, "attempt_key": "attempt:100", "page_idxs": [20]}
    task.answers = [{"index": 20, "kind": "single", "status": "verified"}]
    obs = {
        "url": url,
        "elements": [],
        "moodle": {"page": "quiz_attempt", "attempt_info": {"attempt_id": "100", "finish_ref": "f0:e99"}},
    }
    act = mo.step(task, obs, url, quiz_solved=True)
    assert act is None  # отдаём навигатору, НЕ делаем tabs_reload со сбросом вопроса 20!


def test_match_codes_yo_normalization_and_smart_retry(monkeypatch):
    q = {
        "index": 12, "kind": "match", "text": "Установите соответствие",
        "rows": [
            {"row_ref": "f0:e1", "text": "строка 1"},
            {"row_ref": "f0:e2", "text": "строка 2"},
        ],
        "options": [{"text": "система национального счёта"}, {"text": "линейная функция — модель"}],
    }
    prompt = qs.build_prompt(q, has_crop=False, short=False)
    assert "[A]" in prompt and "[B]" in prompt
    # Код [A] + ё->е и тире->дефис
    ans = qs.validate(q, {"pairs": [
        {"row_ref": "f0:e1", "option_text": "A"},
        {"row_ref": "f0:e2", "option_text": "линейная функция - модель"},
    ]})
    assert ans == {"pairs": [
        {"row_ref": "f0:e1", "option_text": "система национального счёта"},
        {"row_ref": "f0:e2", "option_text": "линейная функция — модель"},
    ]}

    # При SolveError на попытке 1 попытка 2 остаётся на high-мышлении (не падает в minimal!)
    levels = []

    async def fake_gen(contents, *, chain, **kw):
        levels.append(kw.get("thinking_level"))
        if len(levels) == 1:
            return _resp({"reasoning": "ой", "confidence": 80, "calc": "", "answer": {"pairs": [{"row_ref": "f0:e1", "option_text": "A"}]}}, model=chain[0])
        return _resp({"reasoning": "исправила", "confidence": 95, "calc": "", "answer": ans}, model=chain[0])

    monkeypatch.setattr(llm, "generate_agent", fake_gen)
    res = asyncio.run(qs.solve(q, verify=False))
    assert res["answer"] == ans
    assert levels == ["high", "high"]


def test_quiz_web_search_grounding_in_solver(monkeypatch):
    from sakura_core import quiz_search
    q = {"index": 8, "kind": "text", "ref": "f0:e8", "text": "Вставьте пропущенное слово: процесс поиска [___1___] функции."}
    qs_list = quiz_search.build_queries(q, context={"course": "Математические методы / Магистр [77179]"})
    assert qs_list and "процесс поиска" in qs_list[0].lower()

    async def fake_search(question, *, context=None, deep=False, timeout=6.0):
        return "- [Учебник] Процесс поиска оптимума функции называется оптимизацией."

    monkeypatch.setattr(quiz_search, "search_for_question", fake_search)
    seen_prompts = []

    async def fake_gen(contents, *, chain, **kw):
        seen_prompts.append(contents[-1].text)
        return _resp({"reasoning": "по учебнику", "confidence": 96, "calc": "", "answer": {"text": "оптимума"}}, model=chain[0])

    monkeypatch.setattr(llm, "generate_agent", fake_gen)
    res = asyncio.run(qs.solve(q, verify=True, web_search=True))
    assert res["answer"] == {"text": "оптимума"}
    assert "СПРАВКА ИЗ ИНТЕРНЕТА" in seen_prompts[0]
    assert "оптимума функции" in seen_prompts[0]


def test_disabled_next_button_waits_before_tabs_reload(env):
    task = bt.new_task("Пройди тест на 85+", device_id="pc")
    url = "https://e.muiv.ru/mod/quiz/attempt.php?attempt=200&page=2"
    task.quiz = {"url": url, "attempt_key": "attempt:200", "page_idxs": [3]}
    task.answers = [{"index": 3, "kind": "single", "status": "verified"}]
    obs_disabled = {
        "url": url,
        "elements": [{"ref": "f0:e50", "role": "button", "name": "Следующая страница", "enabled": False}],
        "moodle": {"page": "quiz_attempt", "attempt_info": {"attempt_id": "200"}},
    }
    a1 = mo.step(task, obs_disabled, url, quiz_solved=True)
    assert a1 == {"_wait": 2}
    a2 = mo.step(task, obs_disabled, url, quiz_solved=True)
    assert a2["tool"] == "page_observe"
    a3 = mo.step(task, obs_disabled, url, quiz_solved=True)
    assert a3 == {"_wait": 3}
    a4 = mo.step(task, obs_disabled, url, quiz_solved=True)
    assert a4["tool"] == "page_observe"
    a5 = mo.step(task, obs_disabled, url, quiz_solved=True)
    assert a5["tool"] == "tabs_reload"
