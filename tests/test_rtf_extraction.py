import logging

from goblintools import TextExtractor

HEADER = r"{\rtf1\ansi\ansicpg1252\deff0{\fonttbl{\f0 Arial;}}" "\n"
TABLE = (
    r"\trowd\cellx3000\cellx9000 \intbl C\'d3DIGO\cell DESCRI\'c7\'c3O\cell\row" "\n"
    r"\trowd\cellx3000\cellx9000 \intbl 001.036.412\cell ESPECULO VAGINAL ESTERIL\cell\row" "\n"
)


def _extract(path):
    return TextExtractor()._extract_rtf(str(path))


class TestRtfEncoding:
    def test_escaped_accents_and_tables_are_unchanged(self, tmp_path):
        path = tmp_path / "edital.rtf"
        path.write_text(HEADER + r"Antes da tabela\par" "\n" + TABLE + r"Depois \u233?lan\par}", encoding="ascii")
        assert _extract(path) == (
            "Antes da tabela\nCÓDIGO|DESCRIÇÃO|\n001.036.412|ESPECULO VAGINAL ESTERIL|\nDepois élan\n"
        )

    def test_raw_cp1252_bytes_are_decoded(self, tmp_path):
        path = tmp_path / "edital.rtf"
        path.write_bytes((HEADER + "Objeto da licita\xe7\xe3o\\par\n" + TABLE + "}").encode("cp1252"))
        text = _extract(path)
        assert "Objeto da licitação" in text
        assert "001.036.412|ESPECULO VAGINAL ESTERIL|" in text

    def test_declared_code_page_is_used_for_raw_bytes(self, tmp_path):
        path = tmp_path / "edital.rtf"
        header = HEADER.replace(r"\ansicpg1252", r"\ansicpg1251")
        path.write_bytes((header + "Лот 1\\par}").encode("cp1251"))
        assert "Лот 1" in _extract(path)

    def test_raw_utf8_text_still_works(self, tmp_path):
        path = tmp_path / "edital.rtf"
        path.write_bytes((HEADER + "Pregão eletrônico\\par}").encode("utf-8"))
        assert "Pregão eletrônico" in _extract(path)

    def test_missing_file_returns_empty_text_and_logs_error(self, tmp_path, caplog):
        with caplog.at_level(logging.ERROR):
            assert _extract(tmp_path / "ausente.rtf") == ""
        assert "ausente.rtf" in caplog.text
