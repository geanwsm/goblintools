import os
import zipfile

import pytest

odf = pytest.importorskip("odf")

from odf.opendocument import OpenDocumentSpreadsheet, OpenDocumentText
from odf.table import Table, TableCell, TableRow
from odf.text import P

from goblintools import FileManager, FileValidator, TextExtractor

OLE2_HEADER = b"\xd0\xcf\x11\xe0\xa1\xb1\x1a\xe1"


def _odt(path, *paragraphs):
    doc = OpenDocumentText()
    for value in paragraphs:
        doc.text.addElement(P(text=value))
    doc.save(str(path))
    return str(path)


def _ods(path, value):
    doc = OpenDocumentSpreadsheet()
    table = Table(name="Itens")
    row = TableRow()
    cell = TableCell()
    cell.addElement(P(text=value))
    row.addElement(cell)
    table.addElement(row)
    doc.spreadsheet.addElement(table)
    doc.save(str(path))
    return str(path)


def _renamed(source, target):
    os.replace(source, target)
    return str(target)


class TestMagicDetection:
    def test_odt_content_is_detected_as_odt(self, tmp_path):
        path = _renamed(_odt(tmp_path / "a.odt", "Edital"), tmp_path / "Edital2.doc")
        assert FileValidator.detect_extension_from_magic(path) == ".odt"

    def test_ods_content_is_detected_as_ods(self, tmp_path):
        path = _renamed(_ods(tmp_path / "a.ods", "Planilha"), tmp_path / "planilha")
        assert FileValidator.detect_extension_from_magic(path) == ".ods"

    def test_zip_with_other_mimetype_is_not_detected(self, tmp_path):
        path = tmp_path / "outro.zip"
        with zipfile.ZipFile(path, "w") as archive:
            archive.writestr("mimetype", "application/epub+zip")
            archive.writestr("content.xml", "<x/>")
        assert FileValidator.detect_extension_from_magic(str(path)) is None

    def test_oversized_mimetype_member_is_ignored(self, tmp_path):
        path = tmp_path / "grande.zip"
        with zipfile.ZipFile(path, "w") as archive:
            archive.writestr("mimetype", b"application/vnd.oasis.opendocument.text" + b" " * 4096)
        assert FileValidator.detect_extension_from_magic(str(path)) is None


class TestOdtSavedAsDoc:
    def test_doc_that_is_odt_is_extracted(self, tmp_path):
        path = _renamed(_odt(tmp_path / "a.odt", "Pregão eletrônico", "Espéculo vaginal"), tmp_path / "Edital2.doc")
        text = TextExtractor().extract_from_file(path)
        assert "Pregão eletrônico" in text and "Espéculo vaginal" in text

    def test_extensionless_odt_is_extracted(self, tmp_path):
        path = _renamed(_odt(tmp_path / "a.odt", "Termo de referência"), tmp_path / "anexo")
        assert "Termo de referência" in TextExtractor().extract_from_file(path)

    def test_doc_that_is_odt_inside_an_archive_is_extracted(self, tmp_path):
        source = _odt(tmp_path / "a.odt", "Estudo técnico preliminar")
        archive = tmp_path / "edital.zip"
        with zipfile.ZipFile(archive, "w") as zf:
            zf.write(source, "Edital2.doc")
        out = tmp_path / "out"
        FileManager.extract_files_recursive(str(archive), str(out))
        assert "Estudo técnico preliminar" in TextExtractor().extract_from_folder(str(out))

    def test_word_97_doc_with_embedded_zip_still_goes_to_antiword(self, tmp_path, monkeypatch):
        theme = tmp_path / "theme.zip"
        with zipfile.ZipFile(theme, "w") as archive:
            archive.writestr("mimetype", "application/vnd.oasis.opendocument.text")
        path = tmp_path / "arquivo_3.doc"
        path.write_bytes(OLE2_HEADER + b"\0" * 1024 + theme.read_bytes())
        calls = []
        monkeypatch.setattr(TextExtractor, "_antiword_text", lambda self, file_path: calls.append(file_path) or "texto do antiword")
        assert TextExtractor()._extract_doc(str(path)) == "texto do antiword"
        assert calls == [str(path)]
