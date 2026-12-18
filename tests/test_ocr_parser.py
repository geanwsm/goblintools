"""Tests for OCRProcessor (with mocked Tesseract/AWS)."""
import pytest
from unittest.mock import patch, MagicMock

from goblintools import OCRConfig
from goblintools.ocr_parser import OCRProcessor


def test_ocr_processor_fallback_when_aws_creds_missing(caplog):
    """Test that OCRProcessor falls back to local when use_aws=True but credentials missing."""
    config = OCRConfig(use_aws=True, aws_access_key=None, aws_secret_key=None)
    processor = OCRProcessor(config)

    assert processor.use_aws is False
    assert "falling back to local" in caplog.text.lower() or "credentials not found" in caplog.text.lower()


def test_ocr_processor_uses_aws_when_creds_provided():
    """Test that OCRProcessor uses AWS when credentials are provided."""
    config = OCRConfig(
        use_aws=True,
        aws_access_key="test-key",
        aws_secret_key="test-secret"
    )
    processor = OCRProcessor(config)
    assert processor.use_aws is True


def test_ocr_processor_local_by_default():
    """Test that OCRProcessor uses local when use_aws=False."""
    config = OCRConfig(use_aws=False)
    processor = OCRProcessor(config)
    assert processor.use_aws is False


# --- Textract credentials, retry and page size (0.12.0) -------------------

import numpy as np
from botocore.exceptions import ClientError

from goblintools.ocr_parser import _encode_for_textract


def _client_error(code):
    return ClientError({"Error": {"Code": code, "Message": "boom"}}, "DetectDocumentText")


def _lines_response(*lines):
    return {"Blocks": [{"BlockType": "LINE", "Text": line} for line in lines]}


def _processor_with_client(client):
    processor = OCRProcessor(OCRConfig(use_aws=True, use_default_aws_credentials=True))
    processor._textract_client = client
    return processor


def test_default_credentials_option_enables_textract_without_keys():
    """use_default_aws_credentials lets Textract run on the boto3 chain (e.g. an ECS task role)."""
    processor = OCRProcessor(OCRConfig(use_aws=True, use_default_aws_credentials=True))
    assert processor.use_aws is True


def test_default_credentials_client_is_built_without_explicit_keys():
    """With the default chain no key kwargs are passed, so boto3 resolves the role itself."""
    processor = OCRProcessor(OCRConfig(use_aws=True, use_default_aws_credentials=True, aws_region="sa-east-1"))
    with patch("goblintools.ocr_parser.boto3.client") as client:
        processor.textract_client
    assert client.call_args.args == ("textract",)
    assert client.call_args.kwargs["region_name"] == "sa-east-1"
    assert "aws_access_key_id" not in client.call_args.kwargs


def test_explicit_keys_and_session_token_reach_boto3():
    """Temporary credentials need the session token or every Textract call is rejected."""
    config = OCRConfig(use_aws=True, aws_access_key="AKIA", aws_secret_key="SECRET", aws_session_token="TOKEN")
    with patch("goblintools.ocr_parser.boto3.client") as client:
        OCRProcessor(config).textract_client
    kwargs = client.call_args.kwargs
    assert kwargs["aws_access_key_id"] == "AKIA"
    assert kwargs["aws_secret_access_key"] == "SECRET"
    assert kwargs["aws_session_token"] == "TOKEN"


@pytest.fixture
def fake_time(monkeypatch):
    from goblintools import retry

    state = {"now": 0.0, "slept": []}

    def sleep(seconds):
        state["slept"].append(seconds)
        state["now"] += seconds

    monkeypatch.setattr(retry.time, "sleep", sleep)
    monkeypatch.setattr(retry.time, "monotonic", lambda: state["now"])
    monkeypatch.setattr(retry.random, "random", lambda: 1.0)
    return state


def test_throttling_is_retried_then_succeeds(fake_time):
    client = MagicMock()
    client.detect_document_text.side_effect = [_client_error("ThrottlingException"), _lines_response("EDITAL")]
    processor = _processor_with_client(client)

    text = processor._process_page_aws(np.zeros((20, 20, 3), dtype=np.uint8))

    assert text == "EDITAL"
    assert client.detect_document_text.call_count == 2


def test_throttling_that_clears_within_the_budget_is_not_dropped(fake_time):
    client = MagicMock()
    client.detect_document_text.side_effect = [_client_error("ThrottlingException")] * 5 + [_lines_response("EDITAL")]
    processor = _processor_with_client(client)

    text = processor._process_page_aws(np.zeros((20, 20, 3), dtype=np.uint8))

    assert text == "EDITAL"
    assert sum(fake_time["slept"]) <= processor.config.textract_max_wait_s


def test_transient_error_exhausted_returns_empty_with_warning(fake_time, caplog):
    client = MagicMock()
    client.detect_document_text.side_effect = _client_error("ProvisionedThroughputExceededException")
    processor = _processor_with_client(client)

    text = processor._process_page_aws(np.zeros((20, 20, 3), dtype=np.uint8))

    assert text == ""
    assert client.detect_document_text.call_count > 4
    assert sum(fake_time["slept"]) <= processor.config.textract_max_wait_s
    assert "unavailable" in caplog.text.lower()


def test_max_wait_from_config_bounds_the_retries(fake_time):
    client = MagicMock()
    client.detect_document_text.side_effect = _client_error("ThrottlingException")
    processor = OCRProcessor(OCRConfig(use_aws=True, use_default_aws_credentials=True, textract_max_wait_s=0))
    processor._textract_client = client

    assert processor._process_page_aws(np.zeros((20, 20, 3), dtype=np.uint8)) == ""
    assert client.detect_document_text.call_count == 1
    assert fake_time["slept"] == []


def test_definitive_error_is_not_retried(fake_time):
    client = MagicMock()
    client.detect_document_text.side_effect = _client_error("AccessDeniedException")
    processor = _processor_with_client(client)

    text = processor._process_page_aws(np.zeros((20, 20, 3), dtype=np.uint8))

    assert text == ""
    assert client.detect_document_text.call_count == 1
    assert fake_time["slept"] == []


def test_credentials_never_appear_in_logs(caplog):
    """Secrets passed in OCRConfig must not leak through warning or error logs."""
    config = OCRConfig(use_aws=True, aws_access_key="AKIAXXSECRET", aws_secret_key="VERYSECRET", aws_session_token="TOKENSECRET")
    processor = OCRProcessor(config)
    client = MagicMock()
    client.detect_document_text.side_effect = _client_error("AccessDeniedException")
    processor._textract_client = client

    processor._process_page_aws(np.zeros((20, 20, 3), dtype=np.uint8))

    for secret in ("AKIAXXSECRET", "VERYSECRET", "TOKENSECRET"):
        assert secret not in caplog.text


def test_encode_for_textract_fits_under_the_cap():
    """A page too large at full quality is re-encoded smaller instead of being rejected."""
    rng = np.random.default_rng(0)
    noisy = rng.integers(0, 255, size=(600, 600, 3), dtype=np.uint8)
    full = len(_encode_for_textract(noisy, max_bytes=10**9))

    encoded = _encode_for_textract(noisy, max_bytes=full // 2)

    assert encoded is not None
    assert len(encoded) <= full // 2


def test_encode_for_textract_gives_up_when_it_cannot_fit():
    """If no quality/scale fits the synchronous limit the page is reported as skipped."""
    rng = np.random.default_rng(1)
    noisy = rng.integers(0, 255, size=(200, 200, 3), dtype=np.uint8)
    assert _encode_for_textract(noisy, max_bytes=10) is None


def test_extract_text_from_image_uses_textract_when_enabled():
    """The public image entry point dispatches to Textract when AWS is effective."""
    client = MagicMock()
    client.detect_document_text.return_value = _lines_response("CERTIDÃO", "NEGATIVA")
    processor = _processor_with_client(client)

    assert processor.extract_text_from_image(np.zeros((20, 20, 3), dtype=np.uint8)) == "CERTIDÃO\nNEGATIVA"


# --- Page-by-page PDF OCR and single retry layer (0.12.1) ---------------------

import tracemalloc

import goblintools.ocr_parser as ocr_module

A4_150DPI = (1754, 1240, 3)


def _page_image():
    return np.ones(A4_150DPI, dtype=np.uint8)


def _aws_processor(**config_overrides):
    config = OCRConfig(use_aws=True, use_default_aws_credentials=True, **config_overrides)
    processor = OCRProcessor(config)
    processor._process_page_aws_with_reason = MagicMock(side_effect=lambda image, *args: ("pagina", ""))
    return processor


def test_pdf_ocr_rasterizes_one_page_at_a_time(monkeypatch):
    """Each page is converted on its own, so memory holds one page image at a time."""
    calls = []

    def fake_convert(path, **kwargs):
        calls.append(kwargs)
        return [_page_image()]

    monkeypatch.setattr(ocr_module, "convert_from_path", fake_convert)
    monkeypatch.setattr(ocr_module, "_pdf_page_count", lambda path: 3)
    processor = _aws_processor()

    pages = processor.extract_text_from_pdf_by_pages("scan.pdf")

    assert pages == ["pagina", "pagina", "pagina"]
    assert [(c["first_page"], c["last_page"]) for c in calls] == [(1, 1), (2, 2), (3, 3)]
    assert all(c["dpi"] == 200 for c in calls)


def test_pdf_ocr_dpi_is_configurable(monkeypatch):
    """pdf_ocr_dpi controls rasterization resolution."""
    calls = []
    monkeypatch.setattr(ocr_module, "convert_from_path", lambda path, **kw: calls.append(kw) or [_page_image()])
    monkeypatch.setattr(ocr_module, "_pdf_page_count", lambda path: 1)

    _aws_processor(pdf_ocr_dpi=100).extract_text_from_pdf("scan.pdf")

    assert calls[0]["dpi"] == 100


def test_pdf_ocr_has_no_page_cap_by_default(monkeypatch):
    """Without max_ocr_pages every page is OCR'd, as before 0.12.1."""
    calls = []
    monkeypatch.setattr(ocr_module, "convert_from_path", lambda path, **kw: calls.append(kw) or [_page_image()])
    monkeypatch.setattr(ocr_module, "_pdf_page_count", lambda path: 150)
    processor = _aws_processor()
    processor._process_page_aws_with_reason = lambda image, *args: ("pagina", "")

    assert len(processor.extract_text_from_pdf_by_pages("scan.pdf")) == 150
    assert len(calls) == 150


def test_pdf_ocr_stops_at_the_page_cap(monkeypatch, caplog):
    """Pages beyond max_ocr_pages are not rasterized and the cut is logged."""
    calls = []
    monkeypatch.setattr(ocr_module, "convert_from_path", lambda path, **kw: calls.append(kw) or [_page_image()])
    monkeypatch.setattr(ocr_module, "_pdf_page_count", lambda path: 5)

    pages = _aws_processor(max_ocr_pages=2).extract_text_from_pdf_by_pages("scan.pdf")

    assert len(pages) == 2
    assert len(calls) == 2
    assert "max_ocr_pages" in caplog.text


def test_pdf_ocr_probes_pages_when_the_count_is_unknown(monkeypatch):
    """Without a page count, pages are converted until pdf2image returns nothing."""
    monkeypatch.setattr(ocr_module, "_pdf_page_count", lambda path: 0)
    monkeypatch.setattr(
        ocr_module,
        "convert_from_path",
        lambda path, **kw: [_page_image()] if kw["first_page"] <= 2 else [],
    )

    assert _aws_processor().extract_text_from_pdf_by_pages("scan.pdf") == ["pagina", "pagina"]


def test_whole_document_text_keeps_the_previous_join(monkeypatch):
    """extract_text_from_pdf still joins pages with a space, as before."""
    monkeypatch.setattr(ocr_module, "convert_from_path", lambda path, **kw: [_page_image()])
    monkeypatch.setattr(ocr_module, "_pdf_page_count", lambda path: 2)

    assert _aws_processor().extract_text_from_pdf("scan.pdf") == "pagina pagina"


def test_local_ocr_processes_pages_in_worker_sized_batches(monkeypatch):
    """Tesseract keeps its parallelism but only holds one batch of page images."""
    calls = []
    monkeypatch.setattr(ocr_module, "convert_from_path", lambda path, **kw: calls.append(kw) or [_page_image()])
    monkeypatch.setattr(ocr_module, "_pdf_page_count", lambda path: 5)
    monkeypatch.setattr(ocr_module.multiprocessing, "cpu_count", lambda: 2)
    batches = []

    class _FakePool:
        def __init__(self, processes):
            self.processes = processes

        def __enter__(self):
            return self

        def __exit__(self, *exc):
            return False

        def map(self, func, items):
            batches.append(len(items))
            return ["local" for _ in items]

    monkeypatch.setattr(ocr_module.multiprocessing, "Pool", _FakePool)
    processor = OCRProcessor(OCRConfig(use_aws=False))

    pages = processor.extract_text_from_pdf_by_pages("scan.pdf")

    assert pages == ["local"] * 5
    assert batches == [2, 2, 1]
    assert len(calls) == 5


def test_pdf_ocr_memory_peak_stays_low_for_a_50_page_scan(monkeypatch):
    """A 50-page scan never holds more than a couple of page images (< 300 MB peak)."""

    def fake_convert(path, **kwargs):
        if "first_page" not in kwargs:
            return [_page_image() for _ in range(50)]
        return [_page_image()]

    monkeypatch.setattr(ocr_module, "convert_from_path", fake_convert)
    monkeypatch.setattr(ocr_module, "_pdf_page_count", lambda path: 50)
    processor = _aws_processor()
    # A MagicMock would keep every page in call_args_list; use a plain function.
    processor._process_page_aws_with_reason = lambda image, *args: ("pagina", "")

    tracemalloc.start()
    try:
        processor.extract_text_from_pdf("scan.pdf")
        _, peak = tracemalloc.get_traced_memory()
    finally:
        tracemalloc.stop()

    assert peak < 300 * 1024 * 1024


def test_textract_client_uses_adaptive_rate_limiting_without_botocore_retries():
    processor = OCRProcessor(OCRConfig(use_aws=True, use_default_aws_credentials=True))
    with patch("goblintools.ocr_parser.boto3.client") as client:
        processor.textract_client
    boto_config = client.call_args.kwargs["config"]
    assert boto_config.retries == {"mode": "adaptive", "total_max_attempts": 1}
    assert boto_config.connect_timeout == 10
    assert boto_config.read_timeout == 60


def test_real_textract_client_registers_the_adaptive_limiter():
    config = OCRConfig(use_aws=True, aws_access_key="AKIA", aws_secret_key="SECRET")
    client = OCRProcessor(config).textract_client
    assert client.meta.config.retries["mode"] == "adaptive"
    assert client.meta.config.retries["total_max_attempts"] == 1


# --- Optional local OCR / Textract without OpenCV (0.13.0) --------------------

import subprocess
from pathlib import Path
import sys


def test_encode_for_textract_produces_jpeg_bytes():
    """The Textract payload is a JPEG built with Pillow (no OpenCV needed)."""
    encoded = _encode_for_textract(np.zeros((40, 30, 3), dtype=np.uint8))
    assert encoded[:3] == b"\xff\xd8\xff"


def test_encode_for_textract_accepts_grayscale_and_pil_images():
    """Grayscale arrays and PIL images are encoded as well."""
    from PIL import Image

    assert _encode_for_textract(np.zeros((40, 30), dtype=np.uint8))[:3] == b"\xff\xd8\xff"
    assert _encode_for_textract(Image.new("RGBA", (30, 40)))[:3] == b"\xff\xd8\xff"


def test_local_ocr_without_the_extra_warns_and_returns_empty(monkeypatch, caplog):
    """Without goblintools[local-ocr] the Tesseract path degrades to empty text, never an exception."""
    monkeypatch.setattr(ocr_module, "_load_local_ocr", lambda: None)
    monkeypatch.setattr(ocr_module, "_pdf_page_count", lambda path: 2)
    monkeypatch.setattr(ocr_module, "convert_from_path", lambda path, **kw: [_page_image()])
    processor = OCRProcessor(OCRConfig(use_aws=False))

    assert processor.extract_text_from_pdf("scan.pdf") == ""
    assert processor.extract_text_from_pdf_page_indices("scan.pdf", [0]) == {}
    assert processor.extract_text_from_image(np.zeros((20, 20, 3), dtype=np.uint8)) == ""
    assert "goblintools[local-ocr]" in caplog.text


def test_textract_path_does_not_need_the_local_ocr_extra(monkeypatch):
    """OCR through Textract works when OpenCV/SciPy/pytesseract are absent."""
    monkeypatch.setattr(ocr_module, "_load_local_ocr", lambda: None)
    client = MagicMock()
    client.detect_document_text.return_value = _lines_response("EDITAL")
    processor = _processor_with_client(client)

    assert processor.extract_text_from_image(np.zeros((20, 20, 3), dtype=np.uint8)) == "EDITAL"


def test_package_imports_and_parses_without_the_local_ocr_extra(tmp_path):
    """import goblintools, text parsers and extract_from_bytes work with cv2/scipy/pytesseract blocked."""
    docx = pytest.importorskip("docx")
    document = docx.Document()
    document.add_paragraph("Declaração sem OCR local")
    path = tmp_path / "declaracao.docx"
    document.save(path)
    code = (
        "import sys\n"
        "for name in ('cv2', 'scipy', 'scipy.ndimage', 'pytesseract'):\n"
        "    sys.modules[name] = None\n"
        "import goblintools\n"
        "from goblintools import TextExtractor, extract_from_bytes\n"
        f"data = open({str(path)!r}, 'rb').read()\n"
        "print(extract_from_bytes(data, 'declaracao.docx').text)\n"
    )

    result = subprocess.run([sys.executable, "-c", code], capture_output=True, text=True, cwd=str(Path(__file__).resolve().parents[1]))

    assert result.returncode == 0, result.stderr
    assert "Declaração sem OCR local" in result.stdout


def _pdf_pages(monkeypatch, count, failing_page=None):
    def fake_convert(path, **kw):
        if kw["first_page"] == failing_page:
            raise RuntimeError("poppler crashed")
        return [_page_image()]

    monkeypatch.setattr(ocr_module, "convert_from_path", fake_convert)
    monkeypatch.setattr(ocr_module, "_pdf_page_count", lambda path: count)


def _textract_processor(client, **overrides):
    processor = OCRProcessor(OCRConfig(use_aws=True, use_default_aws_credentials=True, **overrides))
    processor._textract_client = client
    return processor


def test_new_processor_has_no_failed_pages():
    assert OCRProcessor(OCRConfig()).last_failed_pages == {}


def test_throttled_page_is_reported_in_last_failed_pages(monkeypatch):
    _pdf_pages(monkeypatch, 2)
    client = MagicMock()
    client.detect_document_text.side_effect = [_lines_response("EDITAL"), _client_error("ThrottlingException")]
    processor = _textract_processor(client, textract_max_wait_s=0)

    assert processor.extract_text_from_pdf_by_pages("scan.pdf") == ["EDITAL", ""]
    assert processor.last_failed_pages == {1: "throttled"}


def test_rejected_page_reports_the_error_code(monkeypatch):
    _pdf_pages(monkeypatch, 1)
    client = MagicMock()
    client.detect_document_text.side_effect = _client_error("AccessDeniedException")
    processor = _textract_processor(client)

    processor.extract_text_from_pdf_by_pages("scan.pdf")

    assert processor.last_failed_pages == {0: "rejected:AccessDeniedException"}


def test_page_too_large_for_textract_is_reported(monkeypatch):
    _pdf_pages(monkeypatch, 1)
    monkeypatch.setattr(ocr_module, "_encode_for_textract", lambda image: None)
    client = MagicMock()
    processor = _textract_processor(client)

    processor.extract_text_from_pdf_by_pages("scan.pdf")

    assert processor.last_failed_pages == {0: "too_large"}
    client.detect_document_text.assert_not_called()


def test_unexpected_textract_error_is_reported(monkeypatch):
    _pdf_pages(monkeypatch, 1)
    client = MagicMock()
    client.detect_document_text.side_effect = RuntimeError("socket closed")
    processor = _textract_processor(client)

    assert processor.extract_text_from_pdf_by_pages("scan.pdf") == [""]
    assert processor.last_failed_pages == {0: "error"}


def test_page_that_fails_to_rasterize_is_reported(monkeypatch):
    _pdf_pages(monkeypatch, 2, failing_page=2)
    client = MagicMock()
    client.detect_document_text.return_value = _lines_response("EDITAL")
    processor = _textract_processor(client)

    assert processor.extract_text_from_pdf_by_pages("scan.pdf") == ["EDITAL"]
    assert processor.last_failed_pages == {1: "rasterize"}


def test_selected_page_that_fails_to_rasterize_is_reported(monkeypatch):
    _pdf_pages(monkeypatch, 3, failing_page=3)
    client = MagicMock()
    client.detect_document_text.return_value = _lines_response("EDITAL")
    processor = _textract_processor(client)

    assert processor.extract_text_from_pdf_page_indices("scan.pdf", [0, 2]) == {0: "EDITAL"}
    assert processor.last_failed_pages == {2: "rasterize"}


def test_selected_page_with_throttling_is_reported(monkeypatch):
    _pdf_pages(monkeypatch, 2)
    client = MagicMock()
    client.detect_document_text.side_effect = [_client_error("ThrottlingException"), _lines_response("EDITAL")]
    processor = _textract_processor(client, textract_max_wait_s=0)

    assert processor.extract_text_from_pdf_page_indices("scan.pdf", [0, 1]) == {0: "", 1: "EDITAL"}
    assert processor.last_failed_pages == {0: "throttled"}


def test_blank_page_read_by_textract_is_not_a_failure(monkeypatch):
    _pdf_pages(monkeypatch, 1)
    client = MagicMock()
    client.detect_document_text.return_value = _lines_response()
    processor = _textract_processor(client)

    assert processor.extract_text_from_pdf_by_pages("scan.pdf") == [""]
    assert processor.last_failed_pages == {}


def test_image_ocr_failure_is_reported_at_index_zero():
    client = MagicMock()
    client.detect_document_text.side_effect = _client_error("AccessDeniedException")
    processor = _textract_processor(client)

    assert processor.extract_text_from_image(np.zeros((20, 20, 3), dtype=np.uint8)) == ""
    assert processor.last_failed_pages == {0: "rejected:AccessDeniedException"}


def test_failed_pages_are_reset_on_every_call(monkeypatch):
    _pdf_pages(monkeypatch, 1)
    client = MagicMock()
    client.detect_document_text.side_effect = [_client_error("ThrottlingException"), _lines_response("EDITAL")]
    processor = _textract_processor(client, textract_max_wait_s=0)

    processor.extract_text_from_pdf_by_pages("scan.pdf")
    assert processor.last_failed_pages == {0: "throttled"}

    processor.extract_text_from_pdf_by_pages("scan.pdf")
    assert processor.last_failed_pages == {}


def test_failed_pages_are_isolated_per_thread():
    import threading

    barrier = threading.Barrier(2, timeout=5)

    def detect(Document):
        barrier.wait()
        if threading.current_thread().name == "rejected":
            raise _client_error("AccessDeniedException")
        return _lines_response("EDITAL")

    client = MagicMock()
    client.detect_document_text.side_effect = detect
    processor = _textract_processor(client)
    seen = {}

    done = threading.Barrier(2, timeout=5)

    def worker():
        processor.extract_text_from_image(np.zeros((20, 20, 3), dtype=np.uint8))
        done.wait()
        seen[threading.current_thread().name] = dict(processor.last_failed_pages)

    threads = [threading.Thread(target=worker, name=n) for n in ("rejected", "ok")]
    for thread in threads:
        thread.start()
    for thread in threads:
        thread.join()

    assert seen == {"rejected": {0: "rejected:AccessDeniedException"}, "ok": {}}


def test_processor_survives_pickle_without_its_thread_state():
    import pickle

    processor = OCRProcessor(OCRConfig())
    processor.last_failed_pages[0] = "rasterize"

    restored = pickle.loads(pickle.dumps(processor))

    assert restored.last_failed_pages == {}
    assert restored.config == processor.config


def test_known_pages_are_neither_rasterized_nor_sent_to_ocr(monkeypatch):
    converted = []
    monkeypatch.setattr(
        ocr_module, "convert_from_path", lambda path, **kw: converted.append(kw["first_page"]) or [_page_image()]
    )
    monkeypatch.setattr(ocr_module, "_pdf_page_count", lambda path: 4)
    processor = _aws_processor()

    pages = processor.extract_text_from_pdf_by_pages("scan.pdf", known={1: "lida antes", 3: "tambem"})

    assert pages == ["pagina", "lida antes", "pagina", "tambem"]
    assert converted == [1, 3]
    assert processor._process_page_aws_with_reason.call_count == 2


def test_whole_document_text_with_known_pages_keeps_the_join(monkeypatch):
    monkeypatch.setattr(ocr_module, "convert_from_path", lambda path, **kw: [_page_image()])
    monkeypatch.setattr(ocr_module, "_pdf_page_count", lambda path: 2)

    assert _aws_processor().extract_text_from_pdf("scan.pdf", known={0: "conhecida"}) == "conhecida pagina"


def test_local_ocr_skips_known_pages(monkeypatch):
    monkeypatch.setattr(ocr_module, "convert_from_path", lambda path, **kw: [_page_image()])
    monkeypatch.setattr(ocr_module, "_pdf_page_count", lambda path: 3)
    monkeypatch.setattr(ocr_module.multiprocessing, "cpu_count", lambda: 2)
    mapped = []

    class _FakePool:
        def __init__(self, processes):
            pass

        def __enter__(self):
            return self

        def __exit__(self, *exc):
            return False

        def map(self, func, items):
            mapped.append(len(items))
            return ["local" for _ in items]

    monkeypatch.setattr(ocr_module.multiprocessing, "Pool", _FakePool)
    processor = OCRProcessor(OCRConfig(use_aws=False))
    monkeypatch.setattr(processor, "_local_ocr_available", lambda: True)

    pages = processor.extract_text_from_pdf_by_pages("scan.pdf", known={1: "conhecida"})

    assert pages == ["local", "conhecida", "local"]
    assert sum(mapped) == 2
