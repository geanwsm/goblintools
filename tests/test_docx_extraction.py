import logging
import os
import zipfile

import pytest

docx = pytest.importorskip("docx")

from goblintools import TextCleaner, TextExtractor

NS = (
    'xmlns:w="http://schemas.openxmlformats.org/wordprocessingml/2006/main" '
    'xmlns:r="http://schemas.openxmlformats.org/officeDocument/2006/relationships" '
    'xmlns:mc="http://schemas.openxmlformats.org/markup-compatibility/2006" '
    'xmlns:wps="http://schemas.microsoft.com/office/word/2010/wordprocessingShape" '
    'xmlns:v="urn:schemas-microsoft-com:vml"'
)
REL = "http://schemas.openxmlformats.org/officeDocument/2006/relationships"
CT = "application/vnd.openxmlformats-officedocument.wordprocessingml"
PART_TYPES = {
    "header": ("header", f"{CT}.header+xml"),
    "footer": ("footer", f"{CT}.footer+xml"),
    "footnotes": ("footnotes", f"{CT}.footnotes+xml"),
    "endnotes": ("endnotes", f"{CT}.endnotes+xml"),
}

ITEM_ROWS = [
    ("001.009.056", "ESPARADRAPO 10X 4,5", "RL", "375", "9,92", "3.720,00"),
    ("001.036.389", "ESPATULA DE AYRES DE MADEIRA COM CERCA DE 18CM PCT COM 100", "PCT", "23", "13,01", "299,23"),
    ("001.036.412", "ESPECULO VAGINAL ESTERIL TAMANHO G", "UN", "750", "2,15", "1.612,50"),
    ("001.036.043", "ESPECULO VAGINAL TAM: M", "UN", "750", "2,02", "1.515,00"),
]


def _p(text):
    return f"<w:p><w:r><w:t xml:space=\"preserve\">{text}</w:t></w:r></w:p>"


def _tbl(rows):
    trs = "".join("<w:tr>" + "".join(f"<w:tc>{c}</w:tc>" for c in row) + "</w:tr>" for row in rows)
    return f"<w:tbl>{trs}</w:tbl>"


def _ooxml(tmp_path, body, parts=None, name="edital.docx", prolog="", extra_rels="", absolute_targets=False):
    parts = parts or {}
    overrides = [f'<Override PartName="/word/document.xml" ContentType="{CT}.document.main+xml"/>']
    rels = []
    files = {}
    rid = 1
    for kind, bodies in parts.items():
        root_tag, content_type = PART_TYPES[kind]
        per_page = kind in ("header", "footer")
        element = {"header": "hdr", "footer": "ftr"}.get(kind, kind)
        for index, xml in enumerate(bodies, start=1):
            part = f"{kind}{index}.xml" if per_page else f"{kind}.xml"
            files[f"word/{part}"] = xml if xml.startswith("RAW:") else f"{prolog}<w:{element} {NS}>{xml}</w:{element}>"
            overrides.append(f'<Override PartName="/word/{part}" ContentType="{content_type}"/>')
            target = f"/word/{part}" if absolute_targets else part
            rels.append(f'<Relationship Id="rId{rid}" Type="{REL}/{root_tag}" Target="{target}"/>')
            rid += 1
    path = tmp_path / name
    with zipfile.ZipFile(path, "w") as archive:
        archive.writestr(
            "[Content_Types].xml",
            '<Types xmlns="http://schemas.openxmlformats.org/package/2006/content-types">'
            '<Default Extension="rels" ContentType="application/vnd.openxmlformats-package.relationships+xml"/>'
            '<Default Extension="xml" ContentType="application/xml"/>' + "".join(overrides) + "</Types>",
        )
        archive.writestr(
            "_rels/.rels",
            '<Relationships xmlns="http://schemas.openxmlformats.org/package/2006/relationships">'
            f'<Relationship Id="rId1" Type="{REL}/officeDocument" Target="word/document.xml"/></Relationships>',
        )
        archive.writestr(
            "word/_rels/document.xml.rels",
            '<Relationships xmlns="http://schemas.openxmlformats.org/package/2006/relationships">'
            + "".join(rels) + extra_rels + "</Relationships>",
        )
        archive.writestr("word/document.xml", f"<w:document {NS}><w:body>{body}</w:body></w:document>")
        for part_name, xml in files.items():
            archive.writestr(part_name, xml.removeprefix("RAW:"))
    return str(path)


BROKEN_RELS = (
    '<Relationship Id="rId90" Type="http://schemas.microsoft.com/office/2007/relationships/hdphoto" Target="NULL"/>'
    f'<Relationship Id="rId91" Type="{REL}/hyperlink" Target="https://example.com/edital" TargetMode="External"/>'
)


def _lines(text):
    return [line for line in text.split("\n") if line.strip()]


def _extract(path):
    return TextExtractor()._extract_docx(path)


def _items_document():
    document = docx.Document()
    document.add_paragraph("ANEXO I - TERMO DE REFERÊNCIA")
    table = document.add_table(rows=1, cols=6)
    for cell, header in zip(table.rows[0].cells, ("CÓDIGO", "DESCRIÇÃO", "UN", "QTD", "UNIT", "TOTAL")):
        cell.text = header
    for row in ITEM_ROWS:
        cells = table.add_row().cells
        for cell, value in zip(cells, row):
            cell.text = value
    document.add_paragraph("Valor global estimado conforme planilha.")
    return document


class TestDocxParagraphs:
    def test_paragraphs_come_out_one_per_line(self, tmp_path):
        assert _lines(_extract(_ooxml(tmp_path, _p("Primeiro parágrafo") + _p("Segundo parágrafo")))) == [
            "Primeiro parágrafo",
            "Segundo parágrafo",
        ]

    def test_runs_tabs_and_breaks_join_inside_the_paragraph(self, tmp_path):
        body = "<w:p><w:r><w:t>Espécu</w:t></w:r><w:r><w:t>lo</w:t><w:tab/><w:t>vaginal</w:t><w:br/><w:t>estéril</w:t></w:r></w:p>"
        assert _lines(_extract(_ooxml(tmp_path, body))) == ["Espéculo vaginal estéril"]

    def test_positional_tab_separates_words(self, tmp_path):
        body = "<w:p><w:r><w:t>Pregão</w:t><w:ptab/><w:t>Eletrônico</w:t></w:r></w:p>"
        assert _lines(_extract(_ooxml(tmp_path, body))) == ["Pregão Eletrônico"]

    def test_block_level_alternate_content_reads_one_branch(self, tmp_path):
        body = (
            "<mc:AlternateContent><mc:Choice Requires=\"wps\">" + _p("Versão nova") + "</mc:Choice>"
            "<mc:Fallback>" + _p("Versão nova") + "</mc:Fallback></mc:AlternateContent>" + _p("Seguinte")
        )
        assert _lines(_extract(_ooxml(tmp_path, body))) == ["Versão nova", "Seguinte"]

    def test_deleted_text_and_field_codes_are_left_out(self, tmp_path):
        body = (
            "<w:p><w:del><w:r><w:delText>removido</w:delText></w:r></w:del>"
            "<w:r><w:instrText>HYPERLINK \"x\"</w:instrText></w:r>"
            "<w:ins><w:r><w:t>inserido</w:t></w:r></w:ins>"
            "<w:hyperlink><w:r><w:t> link</w:t></w:r></w:hyperlink></w:p>"
        )
        text = _extract(_ooxml(tmp_path, body))
        assert "removido" not in text
        assert "HYPERLINK" not in text
        assert _lines(text) == ["inserido link"]

    def test_empty_document_returns_empty_text(self, tmp_path):
        assert _extract(_ooxml(tmp_path, "<w:p/>")) == ""

    def test_corrupt_docx_returns_empty_text_and_logs_error(self, tmp_path, caplog):
        path = tmp_path / "quebrado.docx"
        path.write_bytes(b"PK\x03\x04 not really a docx")
        with caplog.at_level(logging.ERROR):
            assert _extract(str(path)) == ""
        assert "quebrado.docx" in caplog.text


class TestDocxTables:
    def test_table_rows_come_out_one_per_line_with_cell_separator(self, tmp_path):
        body = _tbl([[_p("001.036.412"), _p("ESPECULO VAGINAL ESTERIL TAMANHO G"), _p("UN"), _p("750")]])
        assert _lines(_extract(_ooxml(tmp_path, body))) == ["001.036.412 | ESPECULO VAGINAL ESTERIL TAMANHO G | UN | 750"]

    def test_tables_keep_document_order_with_paragraphs(self, tmp_path):
        body = _p("Antes da tabela") + _tbl([[_p("Linha da tabela")]]) + _p("Depois da tabela")
        assert _lines(_extract(_ooxml(tmp_path, body))) == ["Antes da tabela", "Linha da tabela", "Depois da tabela"]

    def test_empty_cells_are_dropped_and_multi_paragraph_cells_are_joined(self, tmp_path):
        body = _tbl([[_p("Item"), "<w:p/>", _p("Seringa") + _p("descartável")]])
        assert _lines(_extract(_ooxml(tmp_path, body))) == ["Item | Seringa descartável"]

    def test_nested_table_flattens_into_its_cell_once(self, tmp_path):
        inner = _tbl([[_p("Lote 1"), _p("Gaze")], [_p("Lote 2"), _p("Luva")]])
        body = _tbl([[_p("Externa"), inner]])
        text = _extract(_ooxml(tmp_path, body))
        assert text.count("Gaze") == 1
        assert text.count("Luva") == 1
        assert _lines(text)[0].startswith("Externa | ")

    def test_merged_cells_are_not_repeated(self, tmp_path):
        document = docx.Document()
        table = document.add_table(rows=3, cols=3)
        table.cell(0, 0).merge(table.cell(0, 2)).text = "CABECALHO MESCLADO"
        table.cell(1, 0).merge(table.cell(2, 0)).text = "LOTE VERTICAL"
        table.cell(1, 1).text = "Gaze"
        table.cell(2, 1).text = "Luva"
        path = str(tmp_path / "mesclado.docx")
        document.save(path)
        text = _extract(path)
        assert text.count("CABECALHO MESCLADO") == 1
        assert text.count("LOTE VERTICAL") == 1
        assert "Gaze" in text and "Luva" in text

    def test_items_table_shaped_like_bidding_19603380_is_extracted(self, tmp_path):
        path = str(tmp_path / "edital.docx")
        _items_document().save(path)
        text = _extract(path)
        assert "001.036.412 | ESPECULO VAGINAL ESTERIL TAMANHO G | UN | 750 | 2,15 | 1.612,50" in _lines(text)
        assert _lines(text)[0] == "ANEXO I - TERMO DE REFERÊNCIA"
        assert _lines(text)[-1] == "Valor global estimado conforme planilha."

    def test_items_table_rows_survive_text_noise_removal(self, tmp_path):
        path = str(tmp_path / "edital.docx")
        _items_document().save(path)
        cleaned = TextCleaner().remove_text_noise(TextExtractor().extract_from_file(path))
        for row in ITEM_ROWS:
            assert " | ".join(row) in cleaned


class TestDocxContentControlsAndTextBoxes:
    def test_block_and_inline_content_controls_are_read_in_place(self, tmp_path):
        body = (
            _p("Antes")
            + "<w:sdt><w:sdtPr/><w:sdtContent>" + _p("Bloco controlado") + "</w:sdtContent></w:sdt>"
            + "<w:p><w:r><w:t>Órgão: </w:t></w:r><w:sdt><w:sdtContent><w:r><w:t>Prefeitura</w:t></w:r></w:sdtContent></w:sdt></w:p>"
        )
        assert _lines(_extract(_ooxml(tmp_path, body))) == ["Antes", "Bloco controlado", "Órgão: Prefeitura"]

    def test_text_box_is_read_once_right_after_its_anchor_paragraph(self, tmp_path):
        box = _p("Texto da caixa")
        body = (
            "<w:p><w:r><w:t>Âncora</w:t></w:r><w:r><mc:AlternateContent>"
            f"<mc:Choice Requires=\"wps\"><w:drawing><wps:txbx><w:txbxContent>{box}</w:txbxContent></wps:txbx></w:drawing></mc:Choice>"
            f"<mc:Fallback><w:pict><v:textbox><w:txbxContent>{box}</w:txbxContent></v:textbox></w:pict></mc:Fallback>"
            "</mc:AlternateContent></w:r></w:p>" + _p("Seguinte")
        )
        text = _extract(_ooxml(tmp_path, body))
        assert text.count("Texto da caixa") == 1
        assert _lines(text) == ["Âncora", "Texto da caixa", "Seguinte"]

    def test_text_box_only_in_fallback_is_read(self, tmp_path):
        body = (
            "<w:p><w:r><mc:AlternateContent><mc:Choice Requires=\"wps\"><w:drawing/></mc:Choice>"
            f"<mc:Fallback><w:pict><v:textbox><w:txbxContent>{_p('Só no fallback')}</w:txbxContent></v:textbox></w:pict></mc:Fallback>"
            "</mc:AlternateContent></w:r></w:p>"
        )
        assert _lines(_extract(_ooxml(tmp_path, body))) == ["Só no fallback"]

    def test_legacy_vml_text_box_is_read(self, tmp_path):
        body = f"<w:p><w:r><w:pict><v:textbox><w:txbxContent>{_p('Caixa VML')}</w:txbxContent></v:textbox></w:pict></w:r></w:p>"
        assert _lines(_extract(_ooxml(tmp_path, body))) == ["Caixa VML"]


class TestDocxHeadersFootersAndNotes:
    def test_headers_and_footers_come_after_the_body(self, tmp_path):
        path = _ooxml(
            tmp_path,
            _p("Corpo do edital"),
            {"header": [_p("Prefeitura Municipal")], "footer": [_p("Rua das Flores, 100")]},
        )
        assert _lines(_extract(path)) == ["Corpo do edital", "Prefeitura Municipal", "Rua das Flores, 100"]

    def test_repeated_headers_are_written_once(self, tmp_path):
        path = _ooxml(
            tmp_path,
            _p("Corpo"),
            {"header": [_p("Prefeitura Municipal"), _p("Prefeitura Municipal"), _p("Primeira página")]},
        )
        text = _extract(path)
        assert text.count("Prefeitura Municipal") == 1
        assert "Primeira página" in text

    def test_headers_from_python_docx_sections_are_read(self, tmp_path):
        document = docx.Document()
        document.add_paragraph("Corpo")
        document.sections[0].header.paragraphs[0].text = "Secretaria de Saúde"
        document.sections[0].footer.paragraphs[0].text = "Página de rodapé"
        path = str(tmp_path / "secoes.docx")
        document.save(path)
        assert _lines(_extract(path)) == ["Corpo", "Secretaria de Saúde", "Página de rodapé"]

    def test_footnotes_and_endnotes_are_read_without_separators(self, tmp_path):
        separator = '<w:footnote w:type="separator" w:id="-1"><w:p><w:r><w:t>SEPARADOR</w:t></w:r></w:p></w:footnote>'
        continuation = '<w:footnote w:type="continuationSeparator" w:id="0"><w:p><w:r><w:t>CONTINUACAO</w:t></w:r></w:p></w:footnote>'
        note = f'<w:footnote w:id="1">{_p("Nota de rodapé do edital")}</w:footnote>'
        endnote = f'<w:endnote w:id="1">{_p("Nota de fim do edital")}</w:endnote>'
        path = _ooxml(
            tmp_path,
            _p("Corpo"),
            {"footnotes": [separator + continuation + note], "endnotes": [endnote]},
        )
        text = _extract(path)
        assert "SEPARADOR" not in text and "CONTINUACAO" not in text
        assert _lines(text) == ["Corpo", "Nota de rodapé do edital", "Nota de fim do edital"]

    @pytest.mark.parametrize("broken", ["RAW:<w:footnotes><broken", "RAW:"])
    def test_unreadable_note_part_keeps_the_body_and_the_other_parts(self, tmp_path, caplog, broken):
        path = _ooxml(
            tmp_path,
            _p("Corpo do edital"),
            {"footer": [_p("Rodapé legível")], "footnotes": [broken], "endnotes": [f'<w:endnote w:id="1">{_p("Nota de fim legível")}</w:endnote>']},
        )
        with caplog.at_level(logging.WARNING):
            text = _extract(path)
        assert _lines(text) == ["Corpo do edital", "Rodapé legível", "Nota de fim legível"]
        assert "footnotes.xml" in caplog.text

    def test_entities_in_note_parts_are_not_expanded(self, tmp_path):
        prolog = '<?xml version="1.0"?><!DOCTYPE w:footnotes [<!ENTITY x "expandido">]>'
        path = _ooxml(
            tmp_path,
            _p("Corpo"),
            {"footnotes": ['<w:footnote w:id="1"><w:p><w:r><w:t>&x;</w:t></w:r></w:p></w:footnote>']},
            prolog=prolog,
        )
        assert "expandido" not in _extract(path)


class TestDocxNestingGuard:
    def test_pathological_nesting_keeps_the_rest_of_the_document(self, tmp_path, caplog):
        nested = _p("Fundo")
        for _ in range(40):
            nested = _tbl([[nested]])
        body = _p("Topo do edital") + nested + _p("Fim do edital")
        with caplog.at_level(logging.WARNING):
            text = _extract(_ooxml(tmp_path, body))
        assert "Topo do edital" in text
        assert "Fim do edital" in text
        assert "Fundo" not in text
        assert "nesting" in caplog.text.lower()


class TestDocxRoutes:
    def test_doc_that_is_docx_extracts_tables(self, tmp_path):
        path = str(tmp_path / "edital.doc")
        _items_document().save(path)
        assert "ESPECULO VAGINAL ESTERIL TAMANHO G" in TextExtractor()._extract_doc(path)

    def test_extensionless_docx_extracts_tables(self, tmp_path):
        path = str(tmp_path / "EDITAL")
        _items_document().save(path)
        assert "ESPECULO VAGINAL ESTERIL TAMANHO G" in TextExtractor().extract_from_file(path)

    @pytest.mark.skipif(
        not os.environ.get("GOBLINTOOLS_REAL_DOCX"),
        reason="set GOBLINTOOLS_REAL_DOCX=<path>[::<word>] to run against a real bidding DOCX",
    )
    def test_real_bidding_docx_contains_table_word(self):
        path, _, word = os.environ["GOBLINTOOLS_REAL_DOCX"].partition("::")
        text = TextCleaner().remove_text_noise(TextExtractor().extract_from_file(path)).lower()
        assert (word or "especulo").lower() in text


class TestDocxBrokenPackageFallback:
    def test_relationship_to_missing_part_keeps_body_and_tables(self, tmp_path, caplog):
        body = _p("PREGÃO ELETRÔNICO") + _tbl([[_p(c) for c in ITEM_ROWS[2][:2]]])
        with caplog.at_level(logging.WARNING):
            text = _extract(_ooxml(tmp_path, body, extra_rels=BROKEN_RELS))
        assert _lines(text) == ["PREGÃO ELETRÔNICO", "001.036.412 | ESPECULO VAGINAL ESTERIL TAMANHO G"]
        assert "fallback" in caplog.text.lower()

    def test_fallback_matches_the_regular_reading(self, tmp_path):
        body = _p("Corpo do edital") + _tbl([[_p("Item"), _p("Luva")]])
        parts = {
            "header": [_p("PREFEITURA MUNICIPAL")],
            "footer": [_p("Rua Principal, 100")],
            "footnotes": ['<w:footnote w:id="1"><w:p><w:r><w:t>Nota de rodapé</w:t></w:r></w:p></w:footnote>'],
        }
        regular = _extract(_ooxml(tmp_path, body, parts, name="regular.docx"))
        broken = _extract(_ooxml(tmp_path, body, parts, name="quebrado.docx", extra_rels=BROKEN_RELS))
        assert "PREFEITURA MUNICIPAL" in regular and "Nota de rodapé" in regular
        assert broken == regular

    def test_fallback_resolves_absolute_targets(self, tmp_path):
        path = _ooxml(tmp_path, _p("Corpo"), {"header": [_p("CABEÇALHO")]}, extra_rels=BROKEN_RELS, absolute_targets=True)
        assert _lines(_extract(path)) == ["Corpo", "CABEÇALHO"]

    def test_zip_without_document_part_returns_empty_text_and_logs_error(self, tmp_path, caplog):
        path = tmp_path / "sem_documento.docx"
        with zipfile.ZipFile(path, "w") as archive:
            archive.writestr("word/styles.xml", "<x/>")
        with caplog.at_level(logging.ERROR):
            assert _extract(str(path)) == ""
        assert "sem_documento.docx" in caplog.text

    def test_invalid_zip_returns_empty_text_and_logs_error(self, tmp_path, caplog):
        path = tmp_path / "quebrado.docx"
        path.write_bytes(b"PK\x03\x04 not really a docx")
        with caplog.at_level(logging.ERROR):
            assert _extract(str(path)) == ""
        assert "quebrado.docx" in caplog.text

    def test_unreadable_relationships_still_read_the_body(self, tmp_path, caplog):
        with caplog.at_level(logging.WARNING):
            text = _extract(_ooxml(tmp_path, _p("Corpo legível"), {"header": [_p("CABEÇALHO")]}, extra_rels="<quebrado"))
        assert _lines(text) == ["Corpo legível"]
        assert "fallback" in caplog.text.lower()
