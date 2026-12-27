"""Проверка расположения без вмешательства в рабочий стол."""
from dataclasses import replace
from types import SimpleNamespace

import pytest

from desktop.core.platform import window_pair


@pytest.fixture
def windows(monkeypatch):
    state = {
        h: window_pair.Window(h, (name, h + 100, 123, 10, "example"), (0, 3, (), (), (0, 0, 500, 300)))
        for h, name in enumerate(("a.exe", "b.exe"), 1)
    }
    api = SimpleNamespace(
        choose=lambda name: next(w for w in state.values() if w.identity[0] == name),
        capture=state.__getitem__,
        boxes=lambda _: ((0, 0, 400, 600), (400, 0, 800, 600)),
        move=lambda h, box: state.update({h: replace(state[h], placement=(0, 1, (), (), box))}),
        fits=lambda h, box: state[h].placement[-1] == box,
        restore=lambda w: state.update({w.handle: w}),
    )
    monkeypatch.setattr(window_pair, "Windows", lambda: api)
    pair = window_pair.Pair()
    return state, api, lambda arg: pair.run(arg, lambda: True)


def test_move_and_return(windows):
    state, api, run = windows
    original = state.copy()
    assert run("a.exe b.exe")["ok"]
    assert tuple(w.placement[-1] for w in state.values()) == api.boxes(1)
    assert run("undo")["ok"]
    assert state == original and not run("undo")["ok"]


@pytest.mark.parametrize("reason", ["manual", "new", "gone"])
def test_changed_window_is_left_alone(windows, reason):
    state, _, run = windows
    original = state.copy()
    assert run("a.exe b.exe")["ok"]
    if reason == "manual":
        state[1] = replace(state[1], placement=(0, 2, (), (), ()))
    elif reason == "new":
        state[1] = replace(state[1], identity=("a.exe", 101, 321, 10, "example"))
    else:
        state.pop(1)
    changed = state.get(1)
    assert not run("undo")["ok"]
    assert state.get(1) == changed and state[2] == original[2]


def test_rollback_when_application_refuses_size(windows):
    state, api, run = windows
    original = state.copy()
    api.fits = lambda h, box: h == 1
    assert not run("a.exe b.exe")["ok"]
    assert state == original
    assert not run("undo")["ok"]


@pytest.mark.parametrize("arg", ["a.exe missing.exe", "a.exe a.exe", "c:/a.exe b.exe", "a.exe b.exe c.exe"])
def test_no_move_on_bad_request(windows, arg):
    state, _, run = windows
    original = state.copy()
    assert not run(arg)["ok"] and state == original
