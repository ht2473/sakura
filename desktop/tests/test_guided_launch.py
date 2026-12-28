"""Подставные установки приложений. Реальные программы в этих тестах не запускаются."""
from types import SimpleNamespace as NS
from unittest.mock import ANY, Mock

import psutil
import pytest

from desktop.core.platform import guided_launch as launch
from desktop.core.platform import guided_windows as windows
from desktop.core.platform.guided_uia import Stopped


@pytest.fixture
def install(tmp_path, monkeypatch):
    executable = tmp_path / "notepad.exe"
    executable.write_bytes(b"fixture")
    monkeypatch.setattr(launch, "_folders", lambda name: iter([tmp_path]))
    monkeypatch.setattr(psutil, "process_iter", Mock(return_value=[]))
    monkeypatch.setattr(windows, "find", Mock(side_effect=windows.MissingWindow("нет окна")))
    monkeypatch.setattr(launch.subprocess, "Popen", Mock())
    return executable


def test_closed_list_and_second_check_before_launch(install, monkeypatch):
    monkeypatch.setenv("SAKURA_TEST_TOKEN", "test-token")
    path = launch.prepare("notepad.exe")
    assert path == install
    guard = Mock()
    child = launch.start("notepad.exe", path, guard)
    assert child is launch.subprocess.Popen.return_value
    guard.assert_called_once()
    windows.find.assert_called_once_with(("process", "notepad.exe"))
    assert psutil.process_iter.call_count == 2
    launch.subprocess.Popen.assert_called_once_with(
        [str(path)], executable=str(path), cwd=str(path.parent), shell=False, env=ANY,
        stdin=launch.subprocess.DEVNULL, stdout=launch.subprocess.DEVNULL, stderr=launch.subprocess.DEVNULL)
    assert "SAKURA_TEST_TOKEN" not in launch.subprocess.Popen.call_args.kwargs["env"]


@pytest.mark.parametrize("name", ["cmd.exe", "../notepad.exe", r"C:\Windows\notepad.exe", "chrome.exe",
                                  "notepad.exe note.txt", "notepad.exe & foo", "powershell.exe", "telegram.exe"])
def test_no_arbitrary_path_or_args(install, name):
    with pytest.raises(Stopped):
        launch.start(name, install, Mock())
    launch.subprocess.Popen.assert_not_called()


@pytest.mark.parametrize("event", ["new_window", "incomplete", "new_process", "path_change", "disabled", "many"])
def test_races_stop_before_popen(install, monkeypatch, event):
    guard = Mock()
    path = launch.prepare("notepad.exe")
    if event == "new_window":
        windows.find.side_effect = None
    if event == "incomplete":
        windows.find.side_effect = Stopped("не проверено")
    if event == "new_process":
        psutil.process_iter.return_value = [NS(info={"name": "NotePad.exe"})]
    if event == "path_change":
        path = install.with_name("fake.exe")
    if event == "disabled":
        guard.side_effect = Stopped("выключено")
    if event == "many":
        other = install.parent / "second"
        other.mkdir()
        (other / install.name).write_bytes(b"fixture")
        monkeypatch.setattr(launch, "_folders", lambda name: iter([install.parent, other]))
    with pytest.raises(Stopped):
        launch.start("notepad.exe", path, guard)
    launch.subprocess.Popen.assert_not_called()


def test_pid_must_still_belong_to_same_executable(install, monkeypatch):
    child = NS(pid=112, poll=Mock(return_value=None))
    process = NS(exe=Mock(return_value=str(install)))
    monkeypatch.setattr(psutil, "Process", Mock(return_value=process))
    launch.check_process(child, install)
    psutil.Process.assert_called_once_with(112)
    process.exe.return_value = str(install.with_name("other.exe"))
    with pytest.raises(Stopped):
        launch.check_process(child, install)
    process.exe.return_value = str(install)
    child.poll.return_value = 0
    with pytest.raises(Stopped):
        launch.check_process(child, install)
