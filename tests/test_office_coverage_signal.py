import logging
import zipfile

import pytest

docx = pytest.importorskip("docx")
pptx = pytest.importorskip("pptx")

from odf.opendocument import OpenDocumentText
from odf.text import P

from goblintools import ExtractionReport, TextExtractor
from goblintools.office_coverage import OFFICE_COVERAGE_WARN_THRESHOLD, reference_words, text_coverage

NS = 'xmlns:w="http://schemas.openxmlformats.org/wordprocessingml/2006/main"'
ODF_NS = (
    'xmlns:office="urn:oasis:names:tc:opendocument:xmlns:office:1.0" '
    'xmlns:text="urn:oasis:names:tc:opendocument:xmlns:text:1.0"'
)


def _docx(tmp_path, body, name="edital.docx", parts=None):
    path = tmp_path / name
    with zipfile.ZipFile(path, "w") as archive:
        archive.writestr(
            "[Content_Types].xml",
            '<Types xmlns="http://schemas.openxmlformats.org/package/2006/content-types">'
            '<Default Extension="rels" ContentType="application/vnd.openxmlformats-package.relationships+xml"/>'
            '<Default Extension="xml" ContentType="application/xml"/>'
            '<Override PartName="/word/document.xml" '
            'ContentType="application/vnd.openxmlformats-officedocument.wordprocessingml.document.main+xml"/></Types>',
        )
        archive.writestr(
            "_rels/.rels",
            '<Relationships xmlns="http://schemas.openxmlformats.org/package/2006/relationships">'
            '<Relationship Id="rId1" Type="http://schemas.openxmlformats.org/officeDocument/2006/relationships/officeDocument" '
            'Target="word/document.xml"/></Relationships>',
        )
        archive.writestr("word/document.xml", f"<w:document {NS}><w:body>{body}</w:body></w:document>")
        for part, xml in (parts or {}).items():
            archive.writestr(part, xml)
    return str(path)


def _p(*runs):
    return "<w:p>" + "".join(f'<w:r><w:t xml:space="preserve">{run}</w:t></w:r>' for run in runs) + "</w:p>"


def _odt_raw(tmp_path, body):
    path = tmp_path / "complemento.odt"
    with zipfile.ZipFile(path, "w") as archive:
        archive.writestr("mimetype", "application/vnd.oasis.opendocument.text")
        archive.writestr(
            "content.xml",
            f"<office:document-content {ODF_NS}><office:body><office:text>{body}</office:text></office:body>"
            "</office:document-content>",
        )
    return str(path)


def _returning(monkeypatch, method, text):
    monkeypatch.setattr(TextExtractor, method, lambda self, path: text)


class TestReportCarriesCoverage:
    def test_complete_docx_has_full_coverage_and_no_warning(self, tmp_path, caplog):
        path = _docx(tmp_path, _p("Pregão eletrônico para aquisição") + _p("Espéculo vaginal estéril"))
        extractor = TextExtractor()
        with caplog.at_level(logging.WARNING):
            extractor.extract_from_file(path)
        report = extractor.last_extraction_report
        assert isinstance(report, ExtractionReport)
        assert report.path == path
        assert report.text_coverage == 1.0
        assert report.is_clean
        assert "coverage" not in caplog.text.lower()

    def test_pptx_has_coverage(self, tmp_path):
        presentation = pptx.Presentation()
        slide = presentation.slides.add_slide(presentation.slide_layouts[6])
        slide.shapes.add_textbox(0, 0, 100, 100).text_frame.text = "Apresentação da proposta comercial"
        path = str(tmp_path / "proposta.pptx")
        presentation.save(path)
        extractor = TextExtractor()
        extractor.extract_from_file(path)
        assert extractor.last_extraction_report.text_coverage == 1.0

    def test_odt_has_coverage(self, tmp_path):
        doc = OpenDocumentText()
        doc.text.addElement(P(text="Termo de referência do pregão"))
        path = str(tmp_path / "termo.odt")
        doc.save(path)
        extractor = TextExtractor()
        extractor.extract_from_file(path)
        assert extractor.last_extraction_report.text_coverage == 1.0

    def test_folder_reports_include_office_files(self, tmp_path):
        folder = tmp_path / "edital"
        folder.mkdir()
        _docx(folder, _p("Pregão eletrônico"), name="edital.docx")
        (folder / "leia.txt").write_text("arquivo de texto simples")
        extractor = TextExtractor()
        extractor.extract_from_folder(str(folder))
        assert sorted(extractor.last_extraction_reports) == ["edital.docx"]
        assert extractor.last_extraction_reports["edital.docx"].text_coverage == 1.0

    def test_text_files_still_have_no_report(self, tmp_path):
        path = tmp_path / "leia.txt"
        path.write_text("arquivo de texto simples")
        extractor = TextExtractor()
        extractor.extract_from_file(str(path))
        assert extractor.last_extraction_report is None


class TestSilentLossWarning:
    def test_simulated_loss_warns_and_keeps_the_returned_text(self, tmp_path, caplog, monkeypatch):
        body = _p("Pregão eletrônico") + "".join(_p(f"ESPECULO VAGINAL TAMANHO {size}") for size in ("PEQUENO", "MEDIO", "GRANDE"))
        path = _docx(tmp_path, body)
        _returning(monkeypatch, "_extract_docx", "Pregão eletrônico")
        extractor = TextExtractor()
        with caplog.at_level(logging.WARNING):
            text = extractor.extract_from_file(path)
        assert text.endswith("\nPregão eletrônico")
        assert extractor.last_extraction_report.text_coverage < OFFICE_COVERAGE_WARN_THRESHOLD
        assert "coverage" in caplog.text.lower() and "edital.docx" in caplog.text

    def test_empty_extraction_of_a_document_with_text_warns(self, tmp_path, caplog, monkeypatch):
        path = _docx(tmp_path, _p("Estudo técnico preliminar da contratação"))
        _returning(monkeypatch, "_extract_docx", "")
        extractor = TextExtractor()
        with caplog.at_level(logging.WARNING):
            assert extractor.extract_from_file(path) == ""
        assert extractor.last_extraction_report.text_coverage == 0.0
        assert "coverage" in caplog.text.lower()

    def test_corrupt_office_file_has_no_report_and_does_not_raise(self, tmp_path):
        path = tmp_path / "quebrado.docx"
        path.write_bytes(b"PK\x03\x04 not really a docx")
        extractor = TextExtractor()
        assert extractor.extract_from_file(str(path)) == ""
        assert extractor.last_extraction_report is None

    def test_coverage_failure_never_breaks_extraction(self, tmp_path, monkeypatch):
        path = _docx(tmp_path, _p("Pregão eletrônico"))

        def boom(file_path, extracted_text):
            raise RuntimeError("falha no cálculo")

        monkeypatch.setattr("goblintools.parser.text_coverage", boom)
        extractor = TextExtractor()
        assert extractor.extract_from_file(path).endswith("Pregão eletrônico")
        assert extractor.last_extraction_report is None


class TestHiddenTextIsNotCounted:
    def test_docx_deletions_field_codes_moves_and_hidden_runs_are_excluded(self, tmp_path):
        body = (
            '<w:p><w:r><w:t xml:space="preserve">Texto visível </w:t></w:r>'
            "<w:del><w:r><w:delText>TRECHOEXCLUIDO</w:delText></w:r></w:del>"
            "<w:moveFrom><w:r><w:t>TRECHOMOVIDO</w:t></w:r></w:moveFrom>"
            '<w:r><w:instrText> HYPERLINK "https://exemplo.gov.br/edital" </w:instrText></w:r>'
            "<w:r><w:rPr><w:vanish/></w:rPr><w:t>TRECHOOCULTO</w:t></w:r>"
            '<w:r><w:rPr><w:vanish w:val="0"/></w:rPr><w:t>reexibido</w:t></w:r></w:p>'
        )
        path = _docx(tmp_path, body)
        assert reference_words(path) == {"texto", "visivel", "reexibido"}
        assert text_coverage(path, "Texto visível reexibido") == 1.0

    def test_odt_tracked_deletions_are_excluded(self, tmp_path):
        body = (
            "<text:tracked-changes><text:changed-region><text:deletion><text:p>TRECHOEXCLUIDO</text:p>"
            "</text:deletion></text:changed-region></text:tracked-changes>"
            "<text:h>Edital</text:h><text:p>Corpo<text:line-break/>visível</text:p>"
        )
        assert reference_words(_odt_raw(tmp_path, body)) == {"edital", "corpo", "visivel"}

    def test_word_split_across_runs_is_one_word(self, tmp_path):
        path = _docx(tmp_path, _p("Espécu", "lo vaginal"))
        assert reference_words(path) == {"especulo", "vaginal"}

    def test_breaks_and_paragraphs_separate_words(self, tmp_path):
        body = "<w:p><w:r><w:t>MEDIDAS</w:t><w:br/><w:t>PESO</w:t><w:tab/><w:t>ALTURA</w:t></w:r></w:p>" + _p("LARGURA")
        assert reference_words(_docx(tmp_path, body)) == {"medidas", "peso", "altura", "largura"}

    def test_entities_are_not_expanded(self, tmp_path):
        path = tmp_path / "entidade.docx"
        with zipfile.ZipFile(path, "w") as archive:
            archive.writestr(
                "word/document.xml",
                f'<?xml version="1.0"?><!DOCTYPE d [<!ENTITY x "EXPANDIDOENTIDADE">]>'
                f"<w:document {NS}><w:body><w:p><w:r><w:t>Corpo &x;</w:t></w:r></w:p></w:body></w:document>",
            )
        assert "expandidoentidade" not in (reference_words(str(path)) or set())

    def test_document_without_text_has_no_coverage(self, tmp_path):
        assert text_coverage(_docx(tmp_path, "<w:p/>"), "") is None

    def test_word_97_file_with_embedded_theme_zip_has_no_coverage(self, tmp_path):
        theme = tmp_path / "theme.zip"
        with zipfile.ZipFile(theme, "w") as archive:
            archive.writestr("[Content_Types].xml", "<Types/>")
            archive.writestr("theme/theme/theme1.xml", "<a:theme/>")
        path = tmp_path / "arquivo_3.doc"
        path.write_bytes(b"\xd0\xcf\x11\xe0\xa1\xb1\x1a\xe1" + b"\0" * 1024 + theme.read_bytes())
        assert zipfile.is_zipfile(path)
        assert text_coverage(str(path), "texto extraído pelo antiword") is None
