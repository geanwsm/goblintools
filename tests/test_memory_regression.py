import multiprocessing
import queue as queue_module
import resource
import sys
import time
from pathlib import Path

LARGE_PAGES = 200
SMALL_PAGES = 20
LINES_PER_PAGE = 40
MAX_GROWTH_KB = 100 * 1024


def _build_text_pdf(path: Path, pages: int) -> Path:
    from pypdf import PdfWriter
    from pypdf.generic import DecodedStreamObject, DictionaryObject, NameObject

    writer = PdfWriter()
    font = writer._add_object(DictionaryObject({
        NameObject("/Type"): NameObject("/Font"),
        NameObject("/Subtype"): NameObject("/Type1"),
        NameObject("/BaseFont"): NameObject("/Helvetica"),
    }))
    for number in range(pages):
        page = writer.add_blank_page(width=612, height=792)
        page[NameObject("/Resources")] = DictionaryObject({
            NameObject("/Font"): DictionaryObject({NameObject("/F1"): font})
        })
        lines = "".join(
            f"BT /F1 9 Tf 20 {780 - line * 12} Td (Pagina {number} linha {line} pregao eletronico aquisicao de materiais) Tj ET\n"
            for line in range(LINES_PER_PAGE)
        )
        stream = DecodedStreamObject()
        stream.set_data(lines.encode("latin-1"))
        page[NameObject("/Contents")] = writer._add_object(stream)
    with open(path, "wb") as handle:
        writer.write(handle)
    return path


def _peak_rss_kb(path: str, pages: int, queue) -> None:
    from goblintools import TextExtractor

    texts = TextExtractor()._pdfplumber_page_text(path, list(range(pages)))
    scale = 1 if sys.platform != "darwin" else 1024
    queue.put((len(texts), resource.getrusage(resource.RUSAGE_SELF).ru_maxrss // scale))


def _measure(path: Path, pages: int) -> int:
    context = multiprocessing.get_context("spawn")
    queue = context.Queue()
    process = context.Process(target=_peak_rss_kb, args=(str(path), pages, queue))
    process.start()
    deadline = time.monotonic() + 120
    while True:
        try:
            extracted, peak = queue.get(timeout=1)
            break
        except queue_module.Empty:
            if not process.is_alive() or time.monotonic() > deadline:
                process.join(timeout=5)
                raise AssertionError(f"measurement subprocess ended without a result (exit code {process.exitcode})")
    process.join(timeout=30)
    assert extracted == pages
    return peak


def test_pdfplumber_page_text_peak_memory_does_not_grow_with_page_count(tmp_path):
    small = _build_text_pdf(tmp_path / "small.pdf", SMALL_PAGES)
    large = _build_text_pdf(tmp_path / "large.pdf", LARGE_PAGES)

    small_peak = _measure(small, SMALL_PAGES)
    large_peak = _measure(large, LARGE_PAGES)

    assert large_peak - small_peak < MAX_GROWTH_KB
