import logging

import pytest

pptx = pytest.importorskip("pptx")

from pptx.util import Inches

from goblintools import TextCleaner, TextExtractor

ITEM_ROWS = [
    ("001.036.412", "ESPECULO VAGINAL ESTERIL TAMANHO G", "UN", "750"),
    ("001.036.043", "ESPECULO VAGINAL TAM: M", "UN", "750"),
]


def _lines(text):
    return [line for line in text.split("\n") if line.strip()]


def _extract(path):
    return TextExtractor()._extract_pptx(path)


def _blank_slide(presentation):
    return presentation.slides.add_slide(presentation.slide_layouts[6])


def _textbox(shapes, text, top=0):
    box = shapes.add_textbox(Inches(0.5), Inches(0.5 + top), Inches(4), Inches(0.5))
    box.text_frame.text = text
    return box


def _table(shapes, rows, top=1):
    frame = shapes.add_table(len(rows), len(rows[0]), Inches(0.5), Inches(top), Inches(8), Inches(2))
    for r, row in enumerate(rows):
        for c, value in enumerate(row):
            frame.table.cell(r, c).text = value
    return frame.table


def _save(presentation, tmp_path, name="apresentacao.pptx"):
    path = str(tmp_path / name)
    presentation.save(path)
    return path


class TestPptxText:
    def test_text_boxes_come_out_one_paragraph_per_line_in_slide_order(self, tmp_path):
        presentation = pptx.Presentation()
        _textbox(_blank_slide(presentation).shapes, "Slide um\nSegunda linha")
        _textbox(_blank_slide(presentation).shapes, "Slide dois")
        assert _lines(_extract(_save(presentation, tmp_path))) == ["Slide um", "Segunda linha", "Slide dois"]

    def test_empty_presentation_returns_empty_text(self, tmp_path):
        presentation = pptx.Presentation()
        _blank_slide(presentation)
        assert _extract(_save(presentation, tmp_path)) == ""

    def test_corrupt_pptx_returns_empty_text_and_logs_error(self, tmp_path, caplog):
        path = tmp_path / "quebrado.pptx"
        path.write_bytes(b"PK\x03\x04 not really a pptx")
        with caplog.at_level(logging.ERROR):
            assert _extract(str(path)) == ""
        assert "quebrado.pptx" in caplog.text


class TestPptxTables:
    def test_table_rows_come_out_one_per_line_with_cell_separator(self, tmp_path):
        presentation = pptx.Presentation()
        _table(_blank_slide(presentation).shapes, [("CÓDIGO", "DESCRIÇÃO", "UN", "QTD")] + ITEM_ROWS)
        assert _lines(_extract(_save(presentation, tmp_path))) == [
            "CÓDIGO | DESCRIÇÃO | UN | QTD",
            "001.036.412 | ESPECULO VAGINAL ESTERIL TAMANHO G | UN | 750",
            "001.036.043 | ESPECULO VAGINAL TAM: M | UN | 750",
        ]

    def test_table_keeps_shape_order_with_text_boxes(self, tmp_path):
        presentation = pptx.Presentation()
        shapes = _blank_slide(presentation).shapes
        _textbox(shapes, "Antes da tabela")
        _table(shapes, [("Linha da tabela", "")])
        _textbox(shapes, "Depois da tabela", top=4)
        assert _lines(_extract(_save(presentation, tmp_path))) == ["Antes da tabela", "Linha da tabela", "Depois da tabela"]

    def test_merged_cells_are_not_repeated(self, tmp_path):
        presentation = pptx.Presentation()
        table = _table(_blank_slide(presentation).shapes, [("", "", ""), ("Lote 1", "Gaze", "10"), ("", "Luva", "20")])
        table.cell(0, 0).merge(table.cell(0, 2))
        table.cell(0, 0).text = "CABECALHO MESCLADO"
        table.cell(1, 0).merge(table.cell(2, 0))
        text = _extract(_save(presentation, tmp_path))
        assert text.count("CABECALHO MESCLADO") == 1
        assert text.count("Lote 1") == 1
        assert "Luva | 20" in text

    def test_multi_paragraph_cell_is_joined_in_its_row(self, tmp_path):
        presentation = pptx.Presentation()
        _table(_blank_slide(presentation).shapes, [("Item", "Seringa\ndescartável")])
        assert _lines(_extract(_save(presentation, tmp_path))) == ["Item | Seringa descartável"]

    def test_table_rows_survive_text_noise_removal(self, tmp_path):
        presentation = pptx.Presentation()
        _table(_blank_slide(presentation).shapes, ITEM_ROWS)
        cleaned = TextCleaner().remove_text_noise(TextExtractor().extract_from_file(_save(presentation, tmp_path)))
        for row in ITEM_ROWS:
            assert " | ".join(row) in cleaned


class TestPptxGroups:
    def test_grouped_shapes_are_read(self, tmp_path):
        presentation = pptx.Presentation()
        shapes = _blank_slide(presentation).shapes
        group = shapes.add_group_shape()
        _textbox(group.shapes, "Texto agrupado")
        table = _table(shapes, [("Tabela", "agrupada")])
        group._element.append(table._graphic_frame._element)
        assert _lines(_extract(_save(presentation, tmp_path))) == ["Texto agrupado", "Tabela | agrupada"]

    def test_group_inside_group_is_read(self, tmp_path):
        presentation = pptx.Presentation()
        outer = _blank_slide(presentation).shapes.add_group_shape()
        _textbox(outer.shapes, "Fora")
        inner = outer.shapes.add_group_shape()
        _textbox(inner.shapes, "Dentro")
        assert _lines(_extract(_save(presentation, tmp_path))) == ["Fora", "Dentro"]

    def test_pathological_group_nesting_keeps_the_rest_of_the_slide(self, tmp_path, caplog):
        presentation = pptx.Presentation()
        shapes = _blank_slide(presentation).shapes
        _textbox(shapes, "Topo do slide")
        group = shapes.add_group_shape()
        for _ in range(40):
            group = group.shapes.add_group_shape()
        _textbox(group.shapes, "Fundo")
        _textbox(shapes, "Fim do slide", top=4)
        with caplog.at_level(logging.WARNING):
            text = _extract(_save(presentation, tmp_path))
        assert "Topo do slide" in text and "Fim do slide" in text
        assert "Fundo" not in text
        assert "nesting" in caplog.text.lower()
