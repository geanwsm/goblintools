import importlib.util
import json
import os
import re
import subprocess
import sys
from pathlib import Path

import pytest
from PIL import Image, ImageDraw

SCRIPT = Path(__file__).resolve().parent.parent / "scripts" / "measure_memory.py"

sys.path.insert(0, str(SCRIPT.parent))
spec = importlib.util.spec_from_file_location("measure_memory", SCRIPT)
measure_memory = importlib.util.module_from_spec(spec)
sys.modules["measure_memory"] = measure_memory
spec.loader.exec_module(measure_memory)


def _text_pdf(path: Path, text: str = "Pregao eletronico numero 1234 para aquisicao de materiais") -> Path:
    from pypdf import PdfWriter
    from pypdf.generic import DecodedStreamObject, DictionaryObject, NameObject

    writer = PdfWriter()
    page = writer.add_blank_page(width=612, height=792)
    font = DictionaryObject({
        NameObject("/Type"): NameObject("/Font"),
        NameObject("/Subtype"): NameObject("/Type1"),
        NameObject("/BaseFont"): NameObject("/Helvetica"),
    })
    page[NameObject("/Resources")] = DictionaryObject({
        NameObject("/Font"): DictionaryObject({NameObject("/F1"): writer._add_object(font)})
    })
    stream = DecodedStreamObject()
    stream.set_data(f"BT /F1 12 Tf 72 700 Td ({text}) Tj ET".encode("latin-1"))
    page[NameObject("/Contents")] = writer._add_object(stream)
    with open(path, "wb") as handle:
        writer.write(handle)
    return path


def _scanned_pdf(path: Path) -> Path:
    image = Image.new("RGB", (400, 200), "white")
    ImageDraw.Draw(image).text((20, 80), "scan", fill="black")
    image.save(path, "PDF")
    return path


@pytest.fixture(autouse=True)
def restore_textract_detect(monkeypatch):
    from goblintools.ocr_parser import OCRProcessor

    monkeypatch.setattr(OCRProcessor, "_textract_detect", OCRProcessor._textract_detect)


@pytest.fixture
def text_pdf(tmp_path):
    return _text_pdf(tmp_path / "edital.pdf")


@pytest.fixture
def forbid_textract(monkeypatch):
    from goblintools.ocr_parser import OCRProcessor

    calls = []

    def boom(self, img_bytes):
        calls.append(1)
        raise AssertionError("textract called")

    monkeypatch.setattr(OCRProcessor, "_textract_detect_once", boom)
    return calls


def test_measure_file_returns_expected_fields(text_pdf):
    result = measure_memory.measure_file(str(text_pdf))

    assert result["file"] == "edital.pdf"
    assert result["peak_rss_mb"] > 0
    assert result["seconds"] >= 0
    assert re.fullmatch(r"[0-9a-f]{64}", result["text_sha256"])
    assert result["text_chars"] > 0
    assert result["tracemalloc_peak_mb"] is None
    assert result["top_sites"] == []


def test_measure_file_with_tracemalloc_reports_sites(text_pdf):
    result = measure_memory.measure_file(str(text_pdf), tracemalloc_top=3)

    assert result["tracemalloc_peak_mb"] >= 0
    assert 0 < len(result["top_sites"]) <= 3


def test_measure_file_stubs_ocr_and_never_calls_textract(tmp_path, forbid_textract, monkeypatch):
    captured = {}
    real_extract = measure_memory._extract

    def spy(source):
        text = real_extract(source)
        captured["text"] = text
        return text

    monkeypatch.setattr(measure_memory, "_extract", spy)
    scanned = _scanned_pdf(tmp_path / "scan.pdf")

    result = measure_memory.measure_file(str(scanned))

    assert measure_memory.OCR_STUB_TEXT in captured["text"]
    assert forbid_textract == []
    assert result["text_chars"] > 0


def test_measure_file_accepts_directory(tmp_path):
    folder = tmp_path / "pasta"
    folder.mkdir()
    _text_pdf(folder / "a.pdf")

    result = measure_memory.measure_file(str(folder))

    assert result["file"] == "pasta"
    assert result["text_chars"] > 0


def test_run_isolated_returns_same_shape_in_subprocess(text_pdf):
    result = measure_memory.run_isolated(str(text_pdf))

    assert result["file"] == "edital.pdf"
    assert result["peak_rss_mb"] > 0
    assert len(result["text_sha256"]) == 64


def test_measure_sequence_reports_rss_per_file(tmp_path):
    paths = [str(_text_pdf(tmp_path / f"doc{i}.pdf")) for i in range(2)]

    result = measure_memory.measure_sequence(paths, 2)

    assert result["workers"] == 2
    assert set(result["rss_after_mb"]) == set(paths)
    assert result["peak_rss_mb"] > 0
    assert result["rss_end_mb"] > 0


def test_cli_writes_one_line_per_file_and_sequence_line(text_pdf, tmp_path):
    out = tmp_path / "results.jsonl"

    completed = subprocess.run(
        [sys.executable, str(SCRIPT), "--out", str(out), "--sequence", "2", str(text_pdf)],
        capture_output=True, text=True, timeout=120,
    )

    assert completed.returncode == 0, completed.stderr
    lines = [json.loads(line) for line in out.read_text().splitlines()]
    assert len(lines) == 2
    assert lines[0]["file"] == "edital.pdf"
    assert lines[1]["sequence"]["workers"] == 2


def test_cli_without_sequence_writes_only_file_lines(text_pdf, tmp_path):
    out = tmp_path / "results.jsonl"

    code = measure_memory.main(["--out", str(out), str(text_pdf)])

    assert code == 0
    lines = [json.loads(line) for line in out.read_text().splitlines()]
    assert len(lines) == 1 and "sequence" not in lines[0]


def _exit_without_result(code):
    os._exit(code)


def test_in_subprocess_raises_when_the_child_dies_without_a_result():
    with pytest.raises(RuntimeError, match="exit code 3"):
        measure_memory._in_subprocess(_exit_without_result, 3)
