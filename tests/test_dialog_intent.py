"""Контракты диалога. Синтетические действия проверяют независимость от домена."""
import asyncio
from unittest.mock import AsyncMock

import pytest

from modules import state
from sakura_core import bridge, llm
from sakura_core.nlu import IntentParse, LlmUnavailable
from sakura_core.registry import Declaration, Param
from sakura_core.router import Router


def run(awaitable):
    return asyncio.run(awaitable)


def action(name, trigger, param=None):
    return Declaration(id="demo." + name, desc=name, triggers=(trigger,),
                       executor="agent", reversible=True, confirm=False, param=param)


@pytest.fixture
def router():
    return Router([
        action("a", "подними штору"),
        action("b", "опусти штору"),
        action("c", "поверни стол"),
        action("find", "найди макет", Param(name="query", pattern=r"макет\s+(.+)", required="ask")),
    ], llm_parse=AsyncMock(side_effect=LlmUnavailable("offline")))


@pytest.mark.parametrize("first", ["подними штору", "опусти штору", "поверни стол"])
@pytest.mark.parametrize("suffix", [
    ", хотя нет, оставь как есть", " ой нет не надо", " — отбой",
    ", передумала", " нет ничего не делай", ", отмени, пожалуйста",
])
def test_withdraw_any_action(router, first, suffix):
    result = run(router.route("Сакура, " + first + suffix))
    assert result.actions == () and result.reply
    router._parse.assert_not_awaited()


@pytest.mark.parametrize("connector", [", нет, ", " хотя нет ", " — точнее, ", ", вернее ", " нет лучше "])
def test_replace_before_planning(router, connector):
    result = run(router.route("подними штору" + connector + "поверни стол"))
    assert result.actions == ("demo.c",)
    assert result.chat_tail is None
    router._parse.assert_not_awaited()


def test_coordinated_actions_are_not_corrections(router):
    assert run(router.route("подними штору, затем поверни стол")).actions == ("demo.a", "demo.c")


@pytest.mark.parametrize("literal", ["«нет, поверни стол»", '"хотя нет, отмени"', "почему нет сети"])
def test_argument_preserved(router, literal):
    decision = run(router.route("найди макет " + literal))
    assert decision.action == "demo.find" and decision.param == literal


def test_narrative_does_not_promote_a_correction(router):
    for text in ("он сказал подними штору, нет, опусти штору",
                 "если я скажу «подними штору, нет, поверни стол», что будет?"):
        assert not run(router.route(text)).actions


def test_answer_belongs_to_turn_source_and_expires(router):
    for device in ["pc", "phone"]:
        assert run(router.route("найди макет", source=device)).pending_kind == "clarify"
    assert run(router.route("чертёж", source="phone")).param == "чертёж"
    assert router.session.pending_for("phone") is None
    assert router.session.pending_for("pc") is not None
    router.session.pending_for("pc").until = 0
    assert not run(router.route("чертёж", source="pc")).actions


def test_followup_switches_goal_without_turning_it_into_argument(router):
    run(router.route("найди макет", source="pc"))
    assert run(router.route("поверни стол", source="pc")).action == "demo.c"
    assert router.session.pending is None


@pytest.mark.parametrize("answer", ["нет", "не надо", "отмени", "передумала"])
def test_cancel_reply(router, answer):
    run(router.route("найди макет", source="pc"))
    assert not run(router.route(answer, source="pc")).actions
    assert router.session.pending is None


def test_llm_question_has_same_scope(router):
    router._parse = AsyncMock(return_value=IntentParse((("demo.find", None),)))
    assert run(router.route("где моя модель", source="pc")).pending_kind == "clarify"
    assert not router.session.pending_for("phone")
    assert run(router.route("Альфа", source="pc")).param == "Альфа"
    router._parse.assert_awaited_once()


@pytest.mark.parametrize("first", ["demo.find", "unknown.action"])
def test_missing_first_step_never_starts_the_next(router, first):
    router._parse = AsyncMock(return_value=IntentParse(((first, None), ("demo.c", None))))
    decision = run(router.route("повтори наш план"))
    assert decision.reply and not decision.actions


def test_ambiguous_revision_of_a_plan_does_not_dispatch(router):
    result = run(router.route("подними штору и поверни стол, хотя нет, не надо"))
    assert result.reply and not result.actions


def test_indirect_replacement_passes_only_the_final_request_to_model(router):
    router._parse = AsyncMock(return_value=IntentParse((("demo.b", None),)))
    decision = run(router.route("поверни стол, хотя нет, тут слишком светло"))
    assert decision.actions == ("demo.b",)
    assert router._parse.await_args.args[0] == "тут слишком светло"


@pytest.fixture
def pipeline(monkeypatch):
    monkeypatch.setattr(bridge, "_router", None)
    monkeypatch.setattr(bridge, "_executor", None)
    monkeypatch.setattr(llm, "generate", AsyncMock(return_value=""))
    monkeypatch.setattr(state, "connected_devices", {k: AsyncMock() for k in ("pc", "phone")})
    monkeypatch.setattr(state, "device_track", lambda _: {"title": "demo", "status": "playing"})
    calls = []

    async def record(d, **kwargs):
        if not d.action:
            return False, None
        calls.append((d.action, d.param, kwargs["device_id"], kwargs["text"]))
        return True, "fake"

    monkeypatch.setattr(bridge, "execute_decision", record)
    return calls


def turn(text, device="pc"):
    return run(bridge.v3_fast_path(text, device_ws=state.connected_devices[device],
                                   data={}, device_id=device, source=device, register_command=None))


def test_clarify_not_consumed_by_confirmation_check(pipeline):
    turn("запусти игру на компьютере", "phone")
    assert not run(bridge.handle_v3_confirm("шахматы", source="phone"))
    turn("шахматы", "phone")
    assert pipeline == [("app.launch", "шахматы", "pc", "шахматы")]


def test_other_device_can_ask_unrelated_question(pipeline):
    turn("запусти игру")
    turn("какая погода", "phone")
    turn("шахматы")
    assert [row[:3] for row in pipeline] == [("weather.now", None, "phone"),
                                             ("app.launch", "шахматы", "pc")]


def test_device_reference_in_note_is_literal(pipeline):
    text = "добавь задачу проверить фотографии на телефоне"
    turn(text)
    assert pipeline == [("task.add", None, "pc", text)]


def test_explicit_target_offline_does_not_switch_to_source(pipeline):
    del state.connected_devices["pc"]
    assert turn("сделай потише на компьютере", "phone")
    assert not pipeline


def test_no_stale_redirect_after_offline_followup(pipeline):
    turn("запусти игру на компьютере", "phone")
    del state.connected_devices["pc"]
    assert turn("шахматы", "phone")
    assert not pipeline
    assert bridge.get_router().session.pending_for("phone") is None


@pytest.mark.parametrize(("answer", "number"), [("80 градусов", "80"), ("до восьмидесяти", "80"),
                                                  ("восемьдесят пять", "85")])
def test_invalid_numeric_answer_reprompts(pipeline, answer, number):
    turn("нагрей воду")
    turn("потеплее")
    assert not pipeline
    turn(answer)
    assert pipeline[0][:2] == ("kettle.heat", number)


@pytest.mark.parametrize("phrase", [
    "на ПК сделай потише", "Сакура, на компьютере, сделай потише", "сделай потише на десктопе",
])
def test_source_is_not_the_target(pipeline, phrase):
    turn(phrase, "phone")
    assert pipeline == [("music.volume_down", None, "pc", "сделай потише")]


@pytest.mark.parametrize("text", [
    "поставь на паузу нет оставь как есть", "предыдущий трек перешли коллеге",
    "открой ютуб, хотя нет, не надо", "напомни через 10 минут позвонить, отбой",
    "добавь задачу купить молоко, передумал",
])
def test_no_side_effect_even_without_model(pipeline, text):
    turn(text)
    assert not pipeline


def test_only_new_request_reaches_executor(pipeline):
    turn("следующий трек, хотя нет, добавь задачу полить цветы")
    assert pipeline == [("task.add", None, "pc", "добавь задачу полить цветы")]


@pytest.mark.parametrize(("phrase", "action_id", "number"), [
    ("громкость на 30, точнее на 45", "system.volume", "45"),
    ("громкость на тридцать нет сорок два", "system.volume", "42"),
    ("нагрей воду до 70, вернее до 80 градусов", "kettle.heat", "80"),
])
def test_replace_just_the_number(pipeline, phrase, action_id, number):
    turn(phrase)
    assert [row[:2] for row in pipeline] == [(action_id, number)]


def test_parameter_is_never_permission(monkeypatch):
    router = Router(bridge._declarations)
    monkeypatch.setattr(bridge, "_router", router)
    execute = AsyncMock(return_value=("подтвердить?", True))
    monkeypatch.setattr(bridge.get_executor(), "execute", execute)
    run(router.route("забудь про", source="pc"))
    d = run(router.route("завтрак", source="pc"))
    assert d.pending_kind == "clarify"
    run(bridge.execute_decision(d, device_ws=None, device_id="pc", register_command=None))
    assert not execute.await_args.args[1].extra["confirmed"]
