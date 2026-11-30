import logging

import pytest

xlrd = pytest.importorskip("xlrd")

from xlrd.sheet import Cell

from goblintools import TextExtractor
import goblintools.parser as parser_module


class _Sheet:
    def __init__(self, rows):
        self._rows = rows
        self.nrows = len(rows)

    def row(self, index):
        return self._rows[index]


class _Book:
    datemode = 0

    def __init__(self, rows):
        self._sheet = _Sheet(rows)

    def sheets(self):
        return [self._sheet]


def _extract_rows(monkeypatch, rows):
    monkeypatch.setattr(parser_module.xlrd, "open_workbook", lambda path, **kw: _Book(rows))
    return TextExtractor()._extract_xls("planilha.xls")


def _text(value):
    return Cell(xlrd.XL_CELL_TEXT, value)


def _number(value):
    return Cell(xlrd.XL_CELL_NUMBER, value)


def _date(value):
    return Cell(xlrd.XL_CELL_DATE, value)


class TestXlsCellValues:
    def test_dates_come_out_as_day_month_year(self, monkeypatch):
        assert _extract_rows(monkeypatch, [[_text("Abertura"), _date(46371.0)]]) == "Abertura 15/12/2026"

    def test_date_with_time_keeps_the_time(self, monkeypatch):
        assert _extract_rows(monkeypatch, [[_date(46371.375)]]) == "15/12/2026 09:00"

    def test_time_only_cell_comes_out_as_time(self, monkeypatch):
        assert _extract_rows(monkeypatch, [[_date(0.5)]]) == "12:00"

    def test_zero_is_kept(self, monkeypatch):
        assert _extract_rows(monkeypatch, [[_text("Desconto"), _number(0.0)]]) == "Desconto 0"

    def test_integers_have_no_decimal_suffix_and_decimals_are_kept(self, monkeypatch):
        assert _extract_rows(monkeypatch, [[_number(750.0), _number(2.15)]]) == "750 2.15"

    def test_text_empty_and_formula_like_cells_are_unchanged(self, monkeypatch):
        rows = [[_text("ESPECULO VAGINAL"), Cell(xlrd.XL_CELL_EMPTY, ""), _text(""), _text("=SOMA(A1)")]]
        assert _extract_rows(monkeypatch, rows) == "ESPECULO VAGINAL"

    def test_corrupt_xls_returns_empty_text_and_logs_error(self, tmp_path, caplog):
        path = tmp_path / "quebrado.xls"
        path.write_bytes(b"not an excel file")
        with caplog.at_level(logging.ERROR):
            assert TextExtractor()._extract_xls(str(path)) == ""
        assert "quebrado.xls" in caplog.text
