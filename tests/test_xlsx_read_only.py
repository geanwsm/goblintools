import zipfile
from unittest.mock import patch

import openpyxl
import pytest
from openpyxl.styles import Font, PatternFill

from goblintools import TextExtractor


def _sparse_styled_workbook(path):
    wb = openpyxl.Workbook()
    ws = wb.active
    ws.title = "Posto"
    ws["A1"] = "Planilha de Custos"
    ws["C2"] = 1234.5
    ws["B3"] = "Salário base"
    ws["D3"] = 7
    fill = PatternFill("solid", fgColor="FFFF00")
    for row in range(1, 6):
        ws.cell(row=row, column=16384).fill = fill
        ws.cell(row=row, column=900).font = Font(bold=True)
    ws["E2"] = "=C2*2"
    other = wb.create_sheet("Resumo")
    other["A1"] = "Total"
    other["B1"] = 99
    wb.save(path)
    _inject_cached_value(path, "xl/worksheets/sheet1.xml", "<f>C2*2</f><v></v>", "<f>C2*2</f><v>2469</v>")


def _inject_cached_value(path, member, old, new):
    with zipfile.ZipFile(path) as source:
        parts = {item: source.read(item.filename) for item in source.infolist()}
    with zipfile.ZipFile(path, "w", zipfile.ZIP_DEFLATED) as target:
        for item, data in parts.items():
            if item.filename == member:
                xml = data.decode("utf-8")
                assert old in xml
                data = xml.replace(old, new).encode("utf-8")
            target.writestr(item, data)


def _text_in_full_mode(path):
    wb = openpyxl.load_workbook(path, data_only=True)
    texts = [
        str(cell)
        for sheet in wb.worksheets
        for row in sheet.iter_rows(values_only=True)
        for cell in row
        if cell is not None
    ]
    return " ".join(texts)


@pytest.fixture
def sparse_xlsx(tmp_path):
    path = tmp_path / "pcfp.xlsx"
    _sparse_styled_workbook(path)
    return str(path)


def test_xlsx_text_matches_full_mode(sparse_xlsx):
    text = TextExtractor()._extract_xlsx(sparse_xlsx)

    assert text == _text_in_full_mode(sparse_xlsx)
    assert text == "Planilha de Custos 1234.5 2469 Salário base 7 Total 99"


def test_xlsx_opens_read_only_and_closes(sparse_xlsx):
    real_load = openpyxl.load_workbook
    opened = []

    def spy(*args, **kwargs):
        wb = real_load(*args, **kwargs)
        opened.append((kwargs, wb))
        return wb

    with patch("goblintools.parser.openpyxl.load_workbook", side_effect=spy):
        TextExtractor()._extract_xlsx(sparse_xlsx)

    assert len(opened) == 1
    kwargs, wb = opened[0]
    assert kwargs.get("read_only") is True
    assert kwargs.get("data_only") is True
    assert wb._archive.fp is None


def test_xlsx_closes_workbook_when_iteration_fails(sparse_xlsx):
    real_load = openpyxl.load_workbook
    opened = []

    def spy(*args, **kwargs):
        wb = real_load(*args, **kwargs)
        opened.append(wb)
        return wb

    with patch("goblintools.parser.openpyxl.load_workbook", side_effect=spy), patch(
        "openpyxl.worksheet._read_only.ReadOnlyWorksheet.iter_rows",
        side_effect=RuntimeError("boom"),
    ):
        assert TextExtractor()._extract_xlsx(sparse_xlsx) == ""

    assert opened[0]._archive.fp is None


def test_xlsm_routes_to_read_only_extractor(tmp_path):
    path = tmp_path / "macro.xlsm"
    _sparse_styled_workbook(path)

    text = TextExtractor().extract_from_file(str(path))

    assert "Planilha de Custos" in text
    assert "Total 99" in text


@pytest.mark.parametrize("declared", ['<dimension ref="A1"/>', '<dimension ref="A1:B2"/>'])
def test_xlsx_reads_every_cell_when_declared_dimension_is_wrong(tmp_path, declared):
    path = tmp_path / "dimension.xlsx"
    wb = openpyxl.Workbook()
    ws = wb.active
    for row in range(1, 6):
        for column in range(1, 5):
            ws.cell(row=row, column=column, value=f"v{row}{column}")
    wb.save(path)
    _inject_cached_value(path, "xl/worksheets/sheet1.xml", '<dimension ref="A1:D5"/>', declared)

    text = TextExtractor()._extract_xlsx(str(path))

    assert text.split() == [f"v{row}{column}" for row in range(1, 6) for column in range(1, 5)]
