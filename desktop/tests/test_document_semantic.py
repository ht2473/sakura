"""Локальный вывод в ONNX Runtime. Веса и токенизатор тестов создаются без сети."""
from __future__ import annotations

import base64
import socket

import pytest
from PIL import Image

from desktop.core.control import document_semantic as S
from desktop.core.control import documents as D


@pytest.fixture
def roots(tmp_path, monkeypatch):
    root = tmp_path / "Pictures" / "Для поиска"
    root.mkdir(parents=True)
    monkeypatch.setenv("USERPROFILE", str(tmp_path))
    monkeypatch.delenv("OneDrive", raising=False)
    monkeypatch.delenv("SAKURA_DOCUMENT_OCR", raising=False)
    monkeypatch.setenv("SAKURA_DOCUMENT_ROOTS", str(root))
    monkeypatch.setenv("SAKURA_DOCUMENT_SEMANTIC", "1")
    monkeypatch.setenv("SAKURA_DOCUMENT_E5_DIR", str(tmp_path / "text"))
    monkeypatch.setenv("SAKURA_DOCUMENT_CLIP_DIR", str(tmp_path / "image"))
    monkeypatch.setattr(socket.socket, "connect", lambda *_: pytest.fail("сетевой запрос при локальном поиске"))
    assert D.allowed_roots() == (root,)
    return D.allowed_roots()


def _deps():
    pytest.importorskip("onnxruntime")
    pytest.importorskip("tokenizers")


def _tiny(folder, *, clip):
    """Реальные графы с небольшим словарём, проекцией цвета и теми же входами, что у E5/CLIP."""
    _deps()
    pytest.importorskip("onnx")
    from onnx import TensorProto as T
    from onnx import helper as h
    from tokenizers import Tokenizer, models, pre_tokenizers

    folder.mkdir()
    words = ["[UNK]", "red", "blue", "солнце", "жара", "снег", "зима", "пляж", "beach"]
    tokenizer = Tokenizer(models.WordLevel({word: i for i, word in enumerate(words)}, unk_token="[UNK]"))
    tokenizer.pre_tokenizer = pre_tokenizers.Whitespace()
    tokenizer.save(str(folder / "tokenizer.json"))
    red, blue = [1., 0., 0.], [0., 0., 1.]
    weights = [0., 0.001, 0.] + red + blue + red + red + blue + blue + red + red
    lookup = h.make_tensor("table", T.FLOAT, [len(words), 3], weights)

    def save(name, inputs, output, shape, nodes, params=()):
        graph = h.make_graph(nodes, "tiny", inputs, [h.make_tensor_value_info(output, T.FLOAT, shape)], list(params))
        model = h.make_model(graph, opset_imports=[h.make_opsetid("", 12)], ir_version=8)
        (folder / name).write_bytes(model.SerializeToString())

    tokens = [h.make_tensor_value_info("input_ids", T.INT64, [1, "n"])]
    gather = h.make_node("Gather", ["table", "input_ids"], ["last_hidden_state"])
    if not clip:
        tokens.extend(h.make_tensor_value_info(name, T.INT64, [1, "n"])
                      for name in ("attention_mask", "token_type_ids"))
        save("model_quantized.onnx", tokens, "last_hidden_state", [1, "n", 3], [gather], [lookup])
        return
    (folder / "onnx").mkdir()
    pool = h.make_node("ReduceMean", ["last_hidden_state"], ["text_embeds"], axes=[1], keepdims=0)
    save("onnx/text_model_quantized.onnx", tokens, "text_embeds", [1, 3], [gather, pool], [lookup])
    image = h.make_tensor_value_info("pixel_values", T.FLOAT, [1, 3, 224, 224])
    avg = h.make_node("ReduceMean", ["pixel_values"], ["channels"], axes=[2, 3], keepdims=0)
    save("onnx/vision_model_quantized.onnx", [image], "image_embeds", [1, 3],
         [avg, h.make_node("Relu", ["channels"], ["image_embeds"])])


def _find(offers, roots, query):
    return offers.semantic(query, roots, lambda: True)


def test_no_implicit_install_or_remote_path(roots, monkeypatch):
    monkeypatch.setenv("SAKURA_DOCUMENT_CLIP_DIR", "https://example.invalid/model")
    monkeypatch.setenv("SAKURA_DOCUMENT_E5_DIR", r"\\server\folder")
    monkeypatch.setattr(S, "_session", lambda *_: pytest.fail("попытка загрузить модель"))
    assert not D.semantic_configured()
    assert _find(D.Offers(), roots, "пляж")["reason"] == "model_unavailable"
    for query in ("", "фото", "вчера", "а" * 401):
        assert _find(D.Offers(), roots, query)["reason"] == "invalid_query"
    assert D.Offers().semantic("солнце", roots, lambda: False)["reason"] == "busy"


def test_real_local_e5_ranks_paraphrases(roots, monkeypatch):
    _deps()
    if not S._local(S.DEFAULT_E5, S._E5):
        pytest.skip("многоязычная E5 не установлена")
    monkeypatch.delenv("SAKURA_DOCUMENT_E5_DIR")
    (roots[0] / "A.txt").write_text("Сервисный центр заменил масло и фильтры в автомобиле.", encoding="utf-8")
    (roots[0] / "B.txt").write_text("Квитанция на услуги стоматолога. Восстановление эмали и пломбирование.",
                                    encoding="utf-8")
    offers = D.Offers()
    assert D.semantic_configured()
    msg = _find(offers, roots, "лечение зубов")
    assert msg["ok"] and msg["text"] and not msg["visual"]
    assert msg["files"][0]["name"] == "B.txt"
    assert _find(offers, roots, "обслуживание машины")["files"][0]["name"] == "A.txt"


def test_clip_pixels_and_manual_choice_only(roots, tmp_path, monkeypatch):
    _tiny(tmp_path / "image", clip=True)
    for name, color in (("x", "red"), ("y", "blue")):
        with Image.new("RGB", (192, 72), color) as picture:
            picture.save(roots[0] / (name + ".png"))
    assert D.semantic_configured()
    offers = D.Offers()
    msg = _find(offers, roots, "фото пляж")
    assert msg["ok"] and msg["visual"] and not msg["text"]
    record, = msg["files"]
    assert record["match"] == "по изображению" and record["name"] == "x.png"
    assert not {"exact", "strong"} & record.keys()
    assert str(roots[0]) not in str(msg) and "data" not in record
    assert _find(offers, roots, "фото blue")["files"][0]["name"] == "y.png"
    assert _find(offers, roots, "таблица пляж")["reason"] == "model_unavailable"
    data = offers.fetch(record["token"], roots)["document"]["data"]
    assert base64.b64decode(data) == (roots[0] / "x.png").read_bytes()
    assert not offers.fetch(record["token"], roots)["ok"]
    monkeypatch.delenv("SAKURA_DOCUMENT_SEMANTIC")
    assert not D.semantic_configured()
    assert _find(offers, roots, "фото пляж")["reason"] == "model_unavailable"
    assert not offers.models.vectors


def test_text_guards_and_long_passages(roots, tmp_path):
    _tiny(tmp_path / "text", clip=False)
    folder = roots[0]
    (folder / "солнце.txt").write_text("солнце пляж", encoding="utf-8")
    (folder / "черновик.txt").write_text("солнце жара", encoding="utf-8")
    (folder / "нельзя.txt").write_text("солнце пляж password=abc", encoding="utf-8")
    (folder / "закрыт.txt").write_text("снег зима", encoding="utf-8")
    (folder / "конец.txt").write_text("машина " * 1200 + "солнце жара", encoding="utf-8")
    offers = D.Offers()
    result = _find(offers, roots, "жара без черновика")
    assert result["partial"] and {r["name"] for r in result["files"]} == {"солнце.txt", "конец.txt"}
    for query in ("солнце.txt", "солнце пляж", "жара «солнце пляж»"):
        rows = _find(offers, roots, query)["files"]
        row = rows[0]
        if query != "солнце пляж":
            assert len(rows) == 1
        assert row["name"] == "солнце.txt" and not {"exact", "strong"} & row.keys()
    assert _find(offers, roots, "жара сегодня -солнце")["reason"] == "no_results"
    (folder / "солнце.txt").write_text("снег зима", encoding="utf-8")
    assert not offers.fetch(row["token"], roots)["ok"]
    assert not _find(offers, roots, "жара «солнце пляж»")["ok"]


def test_ocr_labels_and_mixed_modalities(roots, tmp_path, monkeypatch):
    _tiny(tmp_path / "text", clip=False)
    _tiny(tmp_path / "image", clip=True)
    with Image.new("RGB", (100, 100), "blue") as picture:
        picture.save(roots[0] / "IMG.png")
    offers = D.Offers()
    assert _find(offers, roots, "фото пляж")["reason"] == "no_results"
    monkeypatch.setenv("SAKURA_DOCUMENT_LABELS", '{"Для поиска/IMG.png":"жара"}')
    assert _find(offers, roots, "фото пляж")["files"][0]["match"] == "по смыслу"
    monkeypatch.delenv("SAKURA_DOCUMENT_LABELS")
    monkeypatch.setenv("SAKURA_DOCUMENT_OCR", "1")
    monkeypatch.setattr("desktop.core.ocr.recognize", lambda *_: "жара")
    row, = _find(offers, roots, "фото пляж")["files"]
    assert row["ocr"] and row["match"] == "по смыслу" and "жара" not in str(row)
    assert _find(offers, roots, "фото пляж -жара")["reason"] == "no_results"


def test_incompatible_model_and_bound_cache(roots, tmp_path, monkeypatch):
    _tiny(tmp_path / "text", clip=False)
    (roots[0] / "1.txt").write_text("жара", encoding="utf-8")
    monkeypatch.setattr(S, "_MAX_VECTORS", 1)
    offers = D.Offers()
    assert _find(offers, roots, "солнце")["ok"] and len(offers.models.vectors) == 1
    (tmp_path / "text" / "model_quantized.onnx").write_bytes(b"broken")
    msg = _find(offers, roots, "солнце")
    assert msg["reason"] == "model_unavailable" and not offers.models.vectors and str(tmp_path) not in str(msg)
    assert offers.search("жара", roots, lambda: True)["ok"]


def test_broken_visual_model_does_not_disable_e5(roots, tmp_path):
    _tiny(tmp_path / "text", clip=False)
    _tiny(tmp_path / "image", clip=True)
    (tmp_path / "image" / "onnx" / "vision_model_quantized.onnx").write_bytes(b"broken")
    (roots[0] / "A.txt").write_text("жара", encoding="utf-8")
    result = _find(D.Offers(), roots, "солнце")
    assert result["ok"] and result["partial"] and result["text"] and not result["visual"]


def test_too_many_candidates_and_window_expiry(roots, tmp_path, monkeypatch):
    _tiny(tmp_path / "text", clip=False)
    offers = D.Offers()
    for i in range(4):
        (roots[0] / f"{i}.txt").write_text("жара", encoding="utf-8")
    msg = _find(offers, roots, "солнце")
    assert msg["partial"] and len(msg["files"]) == 3
    before = len(offers.offers)
    monkeypatch.setattr(S, "MAX_SECONDS", 0)
    msg = _find(offers, roots, "солнце")
    assert not msg["ok"] and msg["partial"] and len(offers.offers) == before
