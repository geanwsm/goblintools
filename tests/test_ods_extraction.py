import logging
import zipfile

import pytest

odf = pytest.importorskip("odf")

from goblintools import TextExtractor

ODS_NS = (
    'xmlns:office="urn:oasis:names:tc:opendocument:xmlns:office:1.0" '
    'xmlns:text="urn:oasis:names:tc:opendocument:xmlns:text:1.0" '
    'xmlns:table="urn:oasis:names:tc:opendocument:xmlns:table:1.0" '
    'xmlns:xlink="http://www.w3.org/1999/xlink"'
)
MANIFEST = (
    '<manifest:manifest xmlns:manifest="urn:oasis:names:tc:opendocument:xmlns:manifest:1.0" manifest:version="1.2">'
    '<manifest:file-entry manifest:full-path="/" manifest:media-type="application/vnd.oasis.opendocument.spreadsheet"/>'
    '<manifest:file-entry manifest:full-path="content.xml" manifest:media-type="text/xml"/></manifest:manifest>'
)


def _ods(tmp_path, cells, name="planilha.ods"):
    row = "".join(f'<table:table-cell office:value-type="string">{cell}</table:table-cell>' for cell in cells)
    content = (
        f'<office:document-content {ODS_NS} office:version="1.2"><office:body><office:spreadsheet>'
        f'<table:table table:name="Itens"><table:table-row>{row}</table:table-row></table:table>'
        "</office:spreadsheet></office:body></office:document-content>"
    )
    path = tmp_path / name
    with zipfile.ZipFile(path, "w") as archive:
        archive.writestr("mimetype", "application/vnd.oasis.opendocument.spreadsheet")
        archive.writestr("META-INF/manifest.xml", MANIFEST)
        archive.writestr("content.xml", content)
    return str(path)


def _extract(path):
    return TextExtractor()._extract_ods(path)


class TestOdsCellText:
    def test_plain_cells_are_unchanged(self, tmp_path):
        path = _ods(tmp_path, ["<text:p>Item simples</text:p>", "<text:p>750</text:p>"])
        assert _extract(path) == "Item simples\n750"

    def test_text_inside_spans_is_kept(self, tmp_path):
        path = _ods(tmp_path, ["<text:p><text:span>ESPECULO</text:span> VAGINAL <text:span>ESTERIL</text:span></text:p>"])
        assert _extract(path) == "ESPECULO VAGINAL ESTERIL"

    def test_link_text_is_kept(self, tmp_path):
        path = _ods(tmp_path, ['<text:p>Ver <text:a xlink:href="https://exemplo.gov.br">Portal de Compras</text:a></text:p>'])
        assert _extract(path) == "Ver Portal de Compras"

    def test_space_elements_do_not_glue_words(self, tmp_path):
        path = _ods(tmp_path, ['<text:p>VAGINAL<text:s/>ESTERIL<text:s text:c="2"/>TAM</text:p>'])
        assert _extract(path) == "VAGINAL ESTERIL  TAM"

    def test_corrupt_ods_returns_empty_text_and_logs_error(self, tmp_path, caplog):
        path = tmp_path / "quebrado.ods"
        path.write_bytes(b"PK\x03\x04 not really an ods")
        with caplog.at_level(logging.ERROR):
            assert _extract(str(path)) == ""
        assert "quebrado.ods" in caplog.text
