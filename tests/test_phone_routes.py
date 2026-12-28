"""Запросы к картам и приложениям идут только на выбранный телефон."""
import asyncio
from unittest.mock import AsyncMock

import pytest

from sakura_core import errands, job_devices, owner_memory
from sakura_core.job_requests import Request, for_history, parse


@pytest.mark.parametrize(("text", "payload"), [
    ("Сакура, проложи маршрут на телефоне пешком от метро до школы", "walking\nметро\nшколы"),
    ("построй маршрут на телефоне на машине до Тулы", "driving\n*\nТулы"),
    ("Покажи маршрут на телефоне на общественном транспорте до вокзала.", "transit\n*\nвокзала"),
    ("/phone_route на велосипеде | Парк | Проспект Мира, 1", "bicycling\nПарк\nПроспект Мира, 1"),
    ("/phone_route walking | * | ВДНХ", "walking\n*\nВДНХ"),
])
def test_route(text, payload):
    assert errands.match(text) == Request("phone.route", payload)
    assert for_history(text) == "Запрос к телефону"


@pytest.mark.parametrize(("app", "canonical"), [
    ("Яндекс Картах", "Яндекс Карты"), ("YouTube", "YouTube"), ("гугл картах", "Google Maps"),
    ("гугл плей", "Google Play"), ("браузере", "Браузер"), ("Википедии", "Wikipedia"), ("Хроме", "Chrome"),
])
def test_search_target(app, canonical):
    text = f"Найди на телефоне в {app} музей космонавтики"
    assert errands.match(text) == Request("phone.search", canonical + "\nмузей космонавтики")
    assert for_history(text) == "Запрос к телефону"


@pytest.mark.parametrize("text", [
    "/phone_route walking | * | *", "/phone_route пешком | | До", "/phone_route бегом | А | Б",
    "/phone_route walking | * | адрес\nрайон", "/phone_route driving | Адрес | Б | В",
    "/phone_route walking | * | " + "😀" * 80 + "А", "/phone_route walking | * | https://example.com",
    "покажи маршрут на телефоне до адреса", "найди на телефоне в Хроме пароль",
    "найди на телефоне в Google Maps", "поищи на телефоне в браузере\nфраза",
    "/phone_event 2027-02-29 12:00 45 | Встреча", "/phone_event 2027-03-01 24:00 1 | Обед",
    "/phone_event 2027-03-01 23:59 1441 | День", "/phone_event 2027-03-01 10:00 0 | Нет",
    "создай событие на телефоне 2027-03-01 в 11:00 на 5 минут пароль",
    "/phone_search Chrome | пароль", "/phone_event 2027-03-01 11:00 45 | " + "😀" * 51,
])
def test_bad_arguments_stay_out_of_history(text):
    assert parse(text).action == "jobs_help"
    assert for_history(text) == "Запрос к телефону"


def test_route_never_uses_quick_grant(monkeypatch):
    req = parse("/phone_route @ph transit | дом | парк")
    assert req.target == "ph" and req.action in job_devices.ACTIONS and req.action in owner_memory._PHONE
    request = AsyncMock(return_value={"status": "done", "ok": True})
    monkeypatch.setattr(job_devices, "request", request)
    monkeypatch.setattr(job_devices, "candidates", lambda _, target: [target])
    reply, _ = asyncio.run(errands.handle(req))
    assert "адреса" in reply and request.await_args.args == ("ph", "phone.route", "transit\nдом\nпарк")
    assert request.await_args.kwargs["allow_quick"] is False


def test_calendar_draft_stays_in_phone_local_time():
    text = "Создай событие на телефоне 2028-02-29 в 23:15 на 45 минут Встреча"
    payload = "2028-02-29\n23:15\n45\nВстреча"
    assert errands.match(text) == Request("phone.event", payload)
    assert for_history(text) == "Запрос к телефону"
    assert parse("/phone_event @ph 2028-02-29 23:15 45 | Встреча") == Request("phone.event", payload, "ph")
    assert "phone.event" in job_devices.ACTIONS & errands.PHONES.keys() & owner_memory._PHONE


def test_calendar_place_is_a_separate_capability():
    cmd = "/phone_event @ph 2027-01-20 15:30 45 | Встреча | "
    req = Request("phone.event_place", "2027-01-20\n15:30\n45\nВстреча\nМира, 10", "ph")
    assert parse(cmd + "Мира, 10") == req
    assert parse("Создай событие на телефоне 2027-01-20 в 15:30 на 45 минут Встреча, место Мира, 10").arg == req.arg
    assert req.action in job_devices.ACTIONS & errands.PHONES.keys() & owner_memory._PHONE
    for bad in ["*", "а" * 161, "", "http://example.org", "пароль", "x | y"]:
        assert parse(cmd + bad).action == "jobs_help"
        assert for_history(cmd + bad) == "Запрос к телефону"


@pytest.mark.parametrize(("text", "app"), [
    ("Найди на телефоне файл отчёт 2025 и подготовь в Телеграме", "Telegram"),
    ("/phone_sendfile Gmail | отчёт 2025", "Gmail"),
    ("/phone_sendfile * | отчёт 2025", "*"),
    ("/phone_sendfile WhatsApp | отчёт 2025", "WhatsApp"),
])
def test_local_file_handoff_no_recipient(text, app):
    assert errands.match(text) == Request("phone.sendfile", app + "\nотчёт 2025")
    assert "phone.sendfile" in job_devices.ACTIONS & errands.PHONES.keys() & owner_memory._PHONE
    assert for_history(text) == "Запрос к телефону"
    assert parse("/phone_sendfile @ph Outlook | файл").target == "ph"


@pytest.mark.parametrize("text", [
    "/phone_sendfile @ph Telegram | пароль", "/phone_sendfile Telegram | документ | Иван",
    "/phone_sendfile Telegram | ../документ", "/phone_sendfile Telegram | " + "я" * 181,
    "найди на телефоне файл отчёт и подготовь в Банк", "/phone_sendfile Telegram | a\nb",
])
def test_bad_handoff_is_private(text):
    assert parse(text).action == "jobs_help"
    assert for_history(text) == "Запрос к телефону"
