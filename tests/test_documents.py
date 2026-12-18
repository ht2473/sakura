import io
import zipfile

import pytest

from sakura_core import documents as d


@pytest.mark.parametrize("ext", sorted(d.FORMATS))
def test_roundtrip(ext):
    data = d.render(ext, "Журнал", rows=[["Имя", "Часы"], ["Саша", 17]])
    if ext == "png":
        from PIL import Image

        Image.open(io.BytesIO(data)).verify()
    else:
        fields = d.read("job." + ext, data)
        assert "Саша" in str(fields) and "17" in str(fields)


def test_xlsx_no_user_formula():
    import openpyxl

    rows = [["Участник", "Пропуски"], ["=1+1", 4], ["@x", 2]]
    data = d.render("xlsx", "Т", rows=rows, total=True, chart=True, highlight=(2, 3))
    sheet = openpyxl.load_workbook(io.BytesIO(data)).active
    assert sheet["A2"].data_type == "s" and sheet["B4"].value == "=SUM(B2:B3)"
    assert sheet["B2"].fill.fgColor.rgb.endswith("FFC6CF")
    assert len(sheet._charts) == 1
    assert "'=1+1" in d.render("csv", "Т", rows=rows).decode("utf-8-sig")


@pytest.mark.parametrize(
    "name,data",
    [
        ("a.pdf", b"fake"),
        ("a.xlsm", b"macros"),
        ("a.txt", b"t" * 4_194_305),
        ("a.txt", b"\0"),
    ],
    ids=["fake", "macro", "large", "binary"],
)
def test_bad_files(name, data):
    with pytest.raises(ValueError):
        d.read(name, data)


def test_reject_macro_package():
    out = io.BytesIO()
    with zipfile.ZipFile(out, "w") as package:
        package.writestr("xl/vbaProject.bin", "fake")
    with pytest.raises(ValueError, match="Активное"):
        d.file_reader.check_package(out.getvalue())
