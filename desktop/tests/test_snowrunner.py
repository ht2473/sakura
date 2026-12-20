"""Тесты для модуля desktop.core.snowrunner и детектора SnowRunner."""

import json
import sys
from types import SimpleNamespace

from desktop.core import snowrunner as sr
from desktop.core.game_detect import classify
from desktop.core.game_hud.brain import GameHudDirector
from desktop.core.game_hud.types import GameState
from desktop.core.offline_intent import OfflineIntents


def test_detect_snowrunner():
    g = classify("SnowRunner.exe", r"C:\Stuff\SnowRunner.exe")
    assert g is not None
    assert g.name == "SnowRunner"
    assert g.key == "snowrunner.exe"


def test_dispatch_keybinds_and_cruise_fallback(monkeypatch):
    pressed = []
    ok, msg = sr.dispatch_action(
        "awd",
        key_sender=lambda keys: pressed.append(keys) or True,
    )
    assert ok
    assert pressed == [("e",)]
    assert "привод" in msg.lower()

    ok_gear, _ = sr.dispatch_action(
        "gear_low",
        key_sender=lambda keys: pressed.append(keys) or True,
    )
    assert ok_gear
    assert pressed[-1] == ("lshift", "left")

    # Если vgamepad не установлен, круиз честно сообщает об этом, а не падает
    monkeypatch.setitem(sys.modules, "vgamepad", None)
    ctrl = sr.CruiseController()
    ok_c, msg_c = ctrl.set_throttle(45)
    assert not ok_c
    assert "vgamepad" in msg_c


def test_parse_save_and_backup(tmp_path):
    save_dir = tmp_path / "storage" / "12345"
    save_dir.mkdir(parents=True)
    save_file = save_dir / "CompleteSave.cfg"

    payload = {
        "CompleteSave": {
            "SslType": "SaveObject",
            "SslValue": {
                "lastLoadedLevel": "level_us_01_01",
                "persistentProfileData": {
                    "money": 124500,
                    "experience": 8500,
                    "rank": 12,
                    "trucksInGarage": [{"type": "us_gmc_mh9500"}],
                    "ownedTrucks": {"us_gmc_mh9500": 1, "ru_tayga_6436": 1},
                    "finishedObjs": ["c1", "c2", "c3"],
                },
                "saveGameData": {
                    "world": {
                        "trucks": [{"type": "ru_tayga_6436"}],
                    }
                },
            },
        }
    }
    save_file.write_bytes(json.dumps(payload).encode("utf-8") + b"\x00")

    ok, summary, info = sr.read_save_summary([tmp_path])
    assert ok
    assert info is not None
    assert info["money"] == 124500
    assert info["rank"] == 12
    assert "Tayga 6436" in info["world_trucks"]
    assert "Gmc Mh9500" in info["garage_trucks"]
    assert "124 500" in summary

    ok_b, msg_b = sr.backup_save([tmp_path], backup_root=tmp_path / "backups")
    assert ok_b
    assert list((tmp_path / "backups").rglob("CompleteSave.cfg"))
    assert "бэкап" in msg_b.lower()


def test_read_log_issues(tmp_path):
    (tmp_path / "ModMapError.txt").write_text("ok line\nERROR: missing texture in mod X\n", encoding="utf-8")
    ok, msg = sr.read_log_issues(tmp_path)
    assert ok
    assert "1 ошибок" in msg
    assert "missing texture" in msg


def test_build_route_ink_shapes_and_render(monkeypatch):
    plan = {
        "mode": "open_world",
        "route_points": [[850, 500], [650, 420], [450, 380]],
        "winch_points": [[400, 300]],
        "hazards": [[500, 550, 700, 750]],
        "advice": "Держись левее по кромке.",
    }
    shapes = sr.build_route_ink_shapes(plan, width=1000, height=1000)
    kinds = [s.kind for s in shapes]
    assert kinds.count("arrow") == 2
    assert kinds.count("circle") == 1
    assert kinds.count("box") == 1

    rendered = []
    fake_ink = SimpleNamespace(
        current_drawing=SimpleNamespace(shapes=[], duration=0.0, created_at=0.0),
        _dispatch=lambda: rendered.append(list(fake_ink.current_drawing.shapes)),
    )
    monkeypatch.setattr("desktop.core.features.get_ink_manager", lambda: fake_ink)
    ok, msg = sr.render_route_ink(json.dumps(plan))
    assert ok
    assert len(rendered) == 1
    assert len(rendered[0]) == len(shapes)


def test_voice_matching_and_navigate_bypass():
    assert sr.match_snowrunner_voice("Сакура включи полный привод") == ("awd", "")
    assert sr.match_snowrunner_voice("врубай пониженную передачу") == ("gear_low", "")
    assert sr.match_snowrunner_voice("держи газ 35") == ("cruise", "35")
    assert sr.match_snowrunner_voice("отцепи лебёдку") == ("winch_release", "")
    # Навигация по открытому миру должна уходить на серверный Vision, а не перехватываться локально
    assert sr.match_snowrunner_voice("где лучше проехать") is None
    assert sr.match_snowrunner_voice("покажи где проехать по грязи") is None
    assert sr.match_snowrunner_voice("куда тут лебёдку цеплять") is None


def test_hud_low_fuel_and_damage_triggers():
    events = []
    director = GameHudDirector(on_event=lambda k, d: events.append((k, d)))
    st = GameState(
        game_id="snowrunner.exe",
        game_name="SnowRunner",
        metrics={"fuel_pct": 15.0, "damage_bar": 75.0},
    )
    director._check_triggers(st, now=100.0)
    kinds = [k for k, _ in events]
    assert "low_fuel" in kinds
    assert "damage" in kinds


def test_offline_intents_include_snowrunner():
    oi = OfflineIntents()
    assert oi.match("полный привод") == ("snowrunner.awd", "")
    assert oi.match("отцепи лебёдку") == ("snowrunner.winch_release", "")
