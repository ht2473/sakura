import wave
from unittest.mock import Mock

import pytest

from desktop.tools.bench.speech import errors, measure, words


def test_token_distance():
    assert errors(words("Всё, старт!"), words("все старт")) == 0
    assert errors(words("а б в"), words("а г")) == 2
    assert errors([], words("б")) == 1


def test_offline_measures_only_scored_clips(tmp_path):
    for name in ("a", "b"):
        with wave.open(str(tmp_path / (name + ".wav")), "wb") as file:
            file.setparams((1, 2, 16000, 0, "NONE", ""))
            file.writeframes(bytes(32000))
        (tmp_path / (name + ".txt")).write_text("Два слова", encoding="utf-8")
    fn = Mock(side_effect=["прогрев", "два слова", "слова"])
    result = measure(tmp_path, fn)
    assert fn.call_count == 3
    assert result["wer_percent"] == 25
    assert result["clips"] == 2 and result["exact"] == 1
    assert result["p95_ms"] >= result["median_ms"]


def test_empty_folder(tmp_path):
    with pytest.raises(ValueError):
        measure(tmp_path, None)
