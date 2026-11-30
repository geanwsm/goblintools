import logging

import pytest

odf = pytest.importorskip("odf")

from odf import teletype, text
from odf.opendocument import OpenDocumentText, load
from odf.style import Header, MasterPage, PageLayout
from odf.table import Table, TableCell, TableColumn, TableRow
from odf.text import H, List, ListItem, P

from goblintools import TextExtractor


def _extract(path):
    return TextExtractor()._extract_odt(path)


def _paragraphs_only(path):
    doc = load(path)
    return " ".join(teletype.extractText(element) for element in doc.getElementsByType(text.P))


def _save(doc, tmp_path, name="complemento.odt"):
    path = str(tmp_path / name)
    doc.save(path)
    return path


def _table(rows):
    table = Table(name="Itens")
    table.addElement(TableColumn(numbercolumnsrepeated=len(rows[0])))
    for row in rows:
        table_row = TableRow()
        for value in row:
            cell = TableCell()
            cell.addElement(P(text=value))
            table_row.addElement(cell)
        table.addElement(table_row)
    return table


def _with_page_header(doc, value):
    layout = PageLayout(name="pm1")
    doc.automaticstyles.addElement(layout)
    master = MasterPage(name="Standard", pagelayoutname=layout)
    header = Header()
    header.addElement(P(text=value))
    master.addElement(header)
    doc.masterstyles.addElement(master)


class TestOdtHeadings:
    def test_heading_text_is_extracted(self, tmp_path):
        doc = OpenDocumentText()
        doc.text.addElement(H(outlinelevel=1, text="ANEXO I - TERMO DE REFERÊNCIA"))
        doc.text.addElement(P(text="Objeto da contratação"))
        assert "ANEXO I - TERMO DE REFERÊNCIA" in _extract(_save(doc, tmp_path))

    def test_headings_and_paragraphs_keep_document_order(self, tmp_path):
        doc = OpenDocumentText()
        doc.text.addElement(H(outlinelevel=1, text="LOTE 1"))
        doc.text.addElement(P(text="Gaze estéril"))
        doc.text.addElement(H(outlinelevel=2, text="LOTE 2"))
        doc.text.addElement(P(text="Espéculo vaginal"))
        assert _extract(_save(doc, tmp_path)) == "LOTE 1 Gaze estéril LOTE 2 Espéculo vaginal"

    def test_document_made_only_of_headings_is_not_empty(self, tmp_path):
        doc = OpenDocumentText()
        doc.text.addElement(H(outlinelevel=1, text="ESTUDO TÉCNICO PRELIMINAR"))
        doc.text.addElement(H(outlinelevel=2, text="Necessidade da contratação"))
        assert _extract(_save(doc, tmp_path)) == "ESTUDO TÉCNICO PRELIMINAR Necessidade da contratação"

    def test_heading_inside_a_list_is_extracted_once(self, tmp_path):
        doc = OpenDocumentText()
        outline = List()
        item = ListItem()
        item.addElement(H(outlinelevel=1, text="DO OBJETO"))
        outline.addElement(item)
        doc.text.addElement(outline)
        doc.text.addElement(P(text="Aquisição de materiais"))
        assert _extract(_save(doc, tmp_path)) == "DO OBJETO Aquisição de materiais"


class TestOdtTables:
    def test_table_cells_are_not_duplicated_and_follow_the_heading(self, tmp_path):
        doc = OpenDocumentText()
        doc.text.addElement(H(outlinelevel=1, text="ITENS"))
        doc.text.addElement(_table([("001.036.412", "ESPECULO VAGINAL ESTERIL TAMANHO G"), ("001.036.043", "ESPECULO VAGINAL TAM: M")]))
        doc.text.addElement(P(text="Fim da tabela"))
        extracted = _extract(_save(doc, tmp_path))
        assert extracted == "ITENS 001.036.412 ESPECULO VAGINAL ESTERIL TAMANHO G 001.036.043 ESPECULO VAGINAL TAM: M Fim da tabela"
        assert extracted.count("ESPECULO VAGINAL ESTERIL") == 1


class TestOdtWithoutHeadingsIsUnchanged:
    def test_paragraphs_lists_and_tables_match_the_previous_output(self, tmp_path):
        doc = OpenDocumentText()
        doc.text.addElement(P(text="Primeiro parágrafo"))
        items = List()
        for value in ("Item a", "Item b"):
            item = ListItem()
            item.addElement(P(text=value))
            items.addElement(item)
        doc.text.addElement(items)
        doc.text.addElement(_table([("Código", "Descrição"), ("1", "Luva")]))
        doc.text.addElement(P(text="Último parágrafo"))
        path = _save(doc, tmp_path)
        assert _extract(path) == _paragraphs_only(path)

    def test_page_header_keeps_its_previous_position(self, tmp_path):
        doc = OpenDocumentText()
        _with_page_header(doc, "PREFEITURA MUNICIPAL")
        doc.text.addElement(P(text="Corpo do documento"))
        path = _save(doc, tmp_path)
        assert "PREFEITURA MUNICIPAL" in _extract(path)
        assert _extract(path) == _paragraphs_only(path)

    def test_page_header_and_headings_together(self, tmp_path):
        doc = OpenDocumentText()
        _with_page_header(doc, "PREFEITURA MUNICIPAL")
        doc.text.addElement(H(outlinelevel=1, text="EDITAL"))
        doc.text.addElement(P(text="Corpo do documento"))
        assert _extract(_save(doc, tmp_path)) == "EDITAL Corpo do documento PREFEITURA MUNICIPAL"


class TestOdtErrorsAndRoutes:
    def test_corrupt_odt_returns_empty_text_and_logs_error(self, tmp_path, caplog):
        path = tmp_path / "quebrado.odt"
        path.write_bytes(b"PK\x03\x04 not really an odt")
        with caplog.at_level(logging.ERROR):
            assert _extract(str(path)) == ""
        assert "quebrado.odt" in caplog.text

    def test_extract_from_file_routes_odt_headings(self, tmp_path):
        doc = OpenDocumentText()
        doc.text.addElement(H(outlinelevel=1, text="ANEXO II"))
        extracted = TextExtractor().extract_from_file(_save(doc, tmp_path))
        assert "ANEXO II" in extracted
