"""Production readers must preserve defaults, atomic edits and ownership."""
import pytest

from modules import context, mem_cache, rules, tasks, timeline


@pytest.mark.parametrize("mod,attr,read,save,first,second", [
    (rules, "RULES_FILE", rules.load_rules, rules.save_rules, {"style": ["abc"]}, {"style": ["xyz"]}),
    (tasks, "TASKS_FILE", tasks.load_tasks, tasks.save_tasks, [{"id": 1}], [{"id": 2}]),
    (timeline, "TIMELINE_FILE", timeline.load_timeline, timeline.save_timeline, [{"a": "x"}], [{"a": "y"}]),
])
def test_collection_cache(monkeypatch, tmp_path, mod, attr, read, save, first, second):
    file = tmp_path / "records.json"
    monkeypatch.setattr(mod, attr, str(file))
    assert isinstance(read(), type(first))
    save(first)
    read().clear()
    assert read() == first
    save(second)
    assert read() == second
    file.write_text("invalid", encoding="utf8")
    assert isinstance(read(), type(first)) and read() != second
    file.unlink()
    assert read() != second


def test_context_cache_preserves_independent_snapshots(monkeypatch):
    calls = []
    def get(window):
        calls.append(window)
        return {"nested": {"value": window}}
    monkeypatch.setattr(context, "get_full_context", get)
    mem_cache.patch_context_module()
    cached = context.get_full_context
    mem_cache.patch_context_module()
    assert context.get_full_context is cached
    cached()["nested"].clear()
    assert cached()["nested"] == {"value": None}
    assert cached("None")["nested"] == {"value": "None"}
    assert calls == [None, "None"]
