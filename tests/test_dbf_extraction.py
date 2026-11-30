import logging
import struct

import pytest

pytest.importorskip("dbfread")

from goblintools import TextExtractor

FIELDS = [("CODIGO", "C", 12), ("DESCRICAO", "C", 40)]
ROW = ("001.036.412", "ESPECULO VAGINAL ESTÉRIL")


def _dbf(path, fields, rows, code_page=0x03, version=0x03, encoding="cp1252"):
    header_len = 32 + 32 * len(fields) + 1
    record_len = 1 + sum(size for _, _, size in fields)
    data = bytearray(struct.pack("<BBBBIHH20x", version, 126, 11, 30, len(rows), header_len, record_len))
    data[29] = code_page
    for name, kind, size in fields:
        data += struct.pack("<11sc4xBB14x", name.encode(), kind.encode(), size, 0)
    data += b"\r"
    for row in rows:
        data += b" " + b"".join(value.encode(encoding).ljust(size)[:size] for value, (_, _, size) in zip(row, fields))
    data += b"\x1a"
    path.write_bytes(bytes(data))
    return str(path)


def _extract(path):
    return TextExtractor()._extract_dbf(path)


class TestDbfEncodingAndMemo:
    def test_declared_code_page_is_unchanged(self, tmp_path):
        path = _dbf(tmp_path / "itens.dbf", FIELDS, [ROW])
        assert _extract(path) == "CODIGO: 001.036.412 DESCRICAO: ESPECULO VAGINAL ESTÉRIL"

    def test_missing_code_page_with_accents_falls_back_to_cp1252(self, tmp_path):
        path = _dbf(tmp_path / "itens.dbf", FIELDS, [ROW], code_page=0x00)
        assert _extract(path) == "CODIGO: 001.036.412 DESCRICAO: ESPECULO VAGINAL ESTÉRIL"

    def test_undecodable_bytes_do_not_lose_the_file(self, tmp_path):
        path = _dbf(tmp_path / "itens.dbf", FIELDS, [("001.036.412", "ITEM 1ª ESPECULO VAGINAL")], code_page=0xCB)
        text = _extract(path)
        assert "001.036.412" in text and "ESPECULO VAGINAL" in text

    def test_missing_memo_file_keeps_the_other_fields(self, tmp_path):
        fields = [("CODIGO", "C", 12), ("OBS", "M", 10)]
        path = _dbf(tmp_path / "itens.dbf", fields, [("001.036.412", "1")], version=0x83)
        assert "CODIGO: 001.036.412" in _extract(path)

    def test_corrupt_dbf_returns_empty_text_and_logs_error(self, tmp_path, caplog):
        path = tmp_path / "quebrado.dbf"
        path.write_bytes(b"\x03 not a dbf")
        with caplog.at_level(logging.ERROR):
            assert _extract(str(path)) == ""
        assert "quebrado.dbf" in caplog.text
