from unittest.mock import MagicMock, patch

import pytest
from botocore.exceptions import ClientError, EndpointConnectionError, ReadTimeoutError
import numpy as np
from PIL import Image

import goblintools.ocr_parser as ocr_module
from goblintools.circuit_breaker import CircuitBreaker
from goblintools.config import OCRConfig
from goblintools.ocr_parser import OCRProcessor

ENDPOINT = "http://ocr-api.internal:8080"


def _client_error(code, status=500):
    return ClientError({"Error": {"Code": code, "Message": "x"}, "ResponseMetadata": {"HTTPStatusCode": status}}, "DetectDocumentText")


def _response(*lines, confidence=99.0):
    return {"Blocks": [{"BlockType": "LINE", "Text": text, "Confidence": confidence} for text in lines]}


def _processor(percent=100, **overrides):
    config = OCRConfig(
        use_aws=True,
        aws_access_key="AKIA_TEST",
        aws_secret_key="secret",
        ocr_endpoint_url=ENDPOINT,
        ocr_traffic_percent=percent,
        **overrides,
    )
    processor = OCRProcessor(config)
    processor._breaker = CircuitBreaker(5, 60.0, 120.0)
    processor._ocr_api_client = MagicMock()
    processor._textract_client = MagicMock()
    processor._textract_client.detect_document_text.return_value = _response("texto do textract")
    return processor


def _page():
    return Image.new("RGB", (40, 40), "white")


def test_without_endpoint_no_document_is_routed_to_the_ocr_api():
    processor = OCRProcessor(OCRConfig(use_aws=True, aws_access_key="a", aws_secret_key="b", ocr_traffic_percent=100))

    assert not processor.routes_to_ocr_api("edital.pdf")


def test_percent_zero_routes_nothing_and_percent_100_routes_everything():
    assert not _processor(percent=0).routes_to_ocr_api("edital.pdf")
    assert all(_processor(percent=100).routes_to_ocr_api(f"doc-{i}.pdf") for i in range(50))


def test_percent_5_routes_about_5_percent_of_documents_deterministically():
    processor = _processor(percent=5)
    ids = [f"s3://editais/{i}/edital.pdf" for i in range(4000)]

    routed = [doc for doc in ids if processor.routes_to_ocr_api(doc)]

    assert 0.035 <= len(routed) / len(ids) <= 0.065
    assert routed == [doc for doc in ids if _processor(percent=5).routes_to_ocr_api(doc)]


def test_routing_is_off_when_aws_is_not_effective():
    processor = OCRProcessor(OCRConfig(use_aws=False, ocr_endpoint_url=ENDPOINT, ocr_traffic_percent=100))

    assert not processor.routes_to_ocr_api("edital.pdf")


def test_confident_page_is_served_by_the_ocr_api():
    processor = _processor()
    processor._ocr_api_client.detect_document_text.return_value = _response("EDITAL", "R$ 1.234,56")

    text, reason = processor._process_page_aws_with_reason(_page(), use_ocr_api=True)

    assert (text, reason) == ("EDITAL\nR$ 1.234,56", "")
    processor._textract_client.detect_document_text.assert_not_called()
    assert processor.ocr_backend_stats()["pages_ocr_api"] == 1


def test_low_confidence_page_goes_to_textract():
    processor = _processor()
    processor._ocr_api_client.detect_document_text.return_value = _response("ruido", confidence=90.0)

    text, reason = processor._process_page_aws_with_reason(_page(), use_ocr_api=True)

    assert (text, reason) == ("texto do textract", "")
    stats = processor.ocr_backend_stats()
    assert stats["fallback_low_confidence"] == 1
    assert stats["pages_textract"] == 1


def test_confidence_is_weighted_by_characters():
    processor = _processor(ocr_min_confidence=96.0)
    processor._ocr_api_client.detect_document_text.return_value = {
        "Blocks": [
            {"BlockType": "LINE", "Text": "uma linha longa e bem lida pelo motor", "Confidence": 99.0},
            {"BlockType": "LINE", "Text": "x", "Confidence": 10.0},
        ]
    }

    _, reason = processor._process_page_aws_with_reason(_page(), use_ocr_api=True)

    assert reason == ""
    processor._textract_client.detect_document_text.assert_not_called()


def test_empty_page_from_the_ocr_api_is_accepted():
    processor = _processor()
    processor._ocr_api_client.detect_document_text.return_value = {"Blocks": []}

    assert processor._process_page_aws_with_reason(_page(), use_ocr_api=True) == ("", "")
    processor._textract_client.detect_document_text.assert_not_called()


@pytest.mark.parametrize(
    ("error", "reason"),
    [
        (_client_error("InternalServerError"), "server_error"),
        (_client_error("ProvisionedThroughputExceededException", 429), "throttled"),
        (_client_error("ThrottlingException", 400), "throttled"),
        (ReadTimeoutError(endpoint_url=ENDPOINT), "timeout"),
        (EndpointConnectionError(endpoint_url=ENDPOINT), "connection"),
        (RuntimeError("boom"), "error"),
    ],
)
def test_ocr_api_failures_fall_back_to_textract(error, reason):
    processor = _processor()
    processor._ocr_api_client.detect_document_text.side_effect = error

    text, failure = processor._process_page_aws_with_reason(_page(), use_ocr_api=True)

    assert (text, failure) == ("texto do textract", "")
    assert processor.ocr_backend_stats()[f"fallback_{reason}"] == 1


@pytest.mark.parametrize(
    "code",
    ["InvalidParameterException", "BadDocumentException", "UnsupportedDocumentException", "DocumentTooLargeException"],
)
def test_invalid_input_does_not_fall_back_and_is_reported(code):
    processor = _processor()
    processor._ocr_api_client.detect_document_text.side_effect = _client_error(code, 400)

    text, reason = processor._process_page_aws_with_reason(_page(), use_ocr_api=True)

    assert (text, reason) == ("", f"rejected:{code}")
    processor._textract_client.detect_document_text.assert_not_called()


def test_document_stays_complete_when_some_pages_fall_back(monkeypatch):
    processor = _processor()
    processor._ocr_api_client.detect_document_text.side_effect = [
        _response("pagina 1"),
        _client_error("InternalServerError"),
        _response("pagina 3"),
    ]
    monkeypatch.setattr(ocr_module, "_pdf_page_count", lambda path: 3)
    monkeypatch.setattr(ocr_module, "convert_from_path", lambda path, **kw: [_page()])

    pages = processor.extract_text_from_pdf_by_pages("edital.pdf")

    assert pages == ["pagina 1", "texto do textract", "pagina 3"]
    assert processor.last_failed_pages == {}


def test_open_breaker_sends_pages_straight_to_textract_and_probes_later():
    clock = [0.0]
    processor = _processor()
    processor._breaker = CircuitBreaker(2, 60.0, 30.0, clock=lambda: clock[0])
    processor._ocr_api_client.detect_document_text.side_effect = _client_error("InternalServerError")

    for _ in range(5):
        assert processor._process_page_aws_with_reason(_page(), use_ocr_api=True) == ("texto do textract", "")

    assert processor._ocr_api_client.detect_document_text.call_count == 2
    stats = processor.ocr_backend_stats()
    assert stats["fallback_breaker_open"] == 3
    assert stats["breaker_opens"] == 1

    clock[0] = 31.0
    processor._ocr_api_client.detect_document_text.side_effect = None
    processor._ocr_api_client.detect_document_text.return_value = _response("voltou")
    assert processor._process_page_aws_with_reason(_page(), use_ocr_api=True) == ("voltou", "")
    assert processor._breaker.state == "closed"


def test_document_not_routed_never_calls_the_ocr_api(monkeypatch):
    processor = _processor(percent=0)
    monkeypatch.setattr(ocr_module, "_pdf_page_count", lambda path: 2)
    monkeypatch.setattr(ocr_module, "convert_from_path", lambda path, **kw: [_page()])

    assert processor.extract_text_from_pdf_by_pages("edital.pdf") == ["texto do textract", "texto do textract"]
    processor._ocr_api_client.detect_document_text.assert_not_called()


def test_ocr_api_client_uses_endpoint_single_attempt_and_timeouts():
    processor = OCRProcessor(
        OCRConfig(use_aws=True, aws_access_key="a", aws_secret_key="b", ocr_endpoint_url=ENDPOINT, ocr_timeout_s=7.5)
    )
    with patch("goblintools.ocr_parser.boto3.client") as client:
        processor.ocr_api_client

    kwargs = client.call_args.kwargs
    assert kwargs["endpoint_url"] == ENDPOINT
    assert kwargs["aws_access_key_id"] == "a"
    config = kwargs["config"]
    assert config.read_timeout == 7.5
    assert config.connect_timeout == 2
    assert config.retries["total_max_attempts"] == 1


def test_text_extractor_exposes_the_ocr_api_settings():
    from goblintools.parser import TextExtractor

    extractor = TextExtractor(
        ocr_handler=True,
        use_aws=True,
        aws_access_key="a",
        aws_secret_key="b",
        ocr_endpoint_url=ENDPOINT,
        ocr_traffic_percent=5,
        ocr_timeout_s=8.0,
        ocr_min_confidence=95.0,
    )

    ocr = extractor.config.ocr
    assert (ocr.ocr_endpoint_url, ocr.ocr_traffic_percent, ocr.ocr_timeout_s, ocr.ocr_min_confidence) == (
        ENDPOINT, 5, 8.0, 95.0
    )
    assert ocr.use_aws and ocr.aws_access_key == "a"
    assert extractor.ocr_handler.routes_to_ocr_api("x") in (True, False)


def test_ocr_api_log_never_contains_page_text(monkeypatch, caplog):
    import logging

    processor = _processor()
    processor._ocr_api_client.detect_document_text.return_value = _response("CONTEUDO SIGILOSO 123")
    monkeypatch.setattr(ocr_module, "_pdf_page_count", lambda path: 1)
    monkeypatch.setattr(ocr_module, "convert_from_path", lambda path, **kw: [_page()])

    with caplog.at_level(logging.INFO):
        processor.extract_text_from_pdf_by_pages("edital.pdf")

    assert "CONTEUDO SIGILOSO" not in caplog.text
    assert "pages_ocr_api=1" in caplog.text


def test_processor_with_ocr_api_survives_pickle():
    import pickle

    processor = OCRProcessor(OCRConfig(use_aws=True, aws_access_key="a", aws_secret_key="b", ocr_endpoint_url=ENDPOINT))

    restored = pickle.loads(pickle.dumps(processor))

    assert restored.config == processor.config
    assert restored._breaker is not None
    assert restored.ocr_backend_stats() == {"breaker_opens": restored._breaker.opens}


def _backend_lines(caplog):
    return [r.getMessage() for r in caplog.records if r.getMessage().startswith("OCR backends for document:")]


def test_routed_image_logs_its_backends(caplog):
    import logging

    processor = _processor()
    processor._ocr_api_client.detect_document_text.return_value = _response("texto da imagem")

    with caplog.at_level(logging.INFO):
        assert processor.extract_text_from_image(_page()) == "texto da imagem"

    assert _backend_lines(caplog) == ["OCR backends for document: pages_ocr_api=1"]


def test_routed_image_logs_the_textract_fallback(caplog):
    import logging

    processor = _processor()
    processor._ocr_api_client.detect_document_text.side_effect = _client_error("InternalServerError")

    with caplog.at_level(logging.INFO):
        assert processor.extract_text_from_image(_page()) == "texto do textract"

    assert _backend_lines(caplog) == ["OCR backends for document: fallback_server_error=1 pages_textract=1"]


def test_image_not_routed_logs_no_backends(caplog):
    import logging

    processor = _processor(percent=0)

    with caplog.at_level(logging.INFO):
        assert processor.extract_text_from_image(_page()) == "texto do textract"

    assert _backend_lines(caplog) == []


def test_backend_line_counts_only_the_pages_of_its_own_document(monkeypatch, caplog):
    import logging
    import threading

    processor = _processor()
    other_done = threading.Event()

    def detect(**kwargs):
        if threading.current_thread().name == "other":
            raise _client_error("InternalServerError")
        return _response("pagina")

    def convert(path, first_page, last_page, **kw):
        if path == "a.pdf" and first_page == 2:
            assert other_done.wait(5)
        return [_page()]

    processor._ocr_api_client.detect_document_text.side_effect = detect
    monkeypatch.setattr(ocr_module, "_pdf_page_count", lambda path: 2 if path == "a.pdf" else 1)
    monkeypatch.setattr(ocr_module, "convert_from_path", convert)

    def run_other():
        processor.extract_text_from_pdf_by_pages("b.pdf")
        other_done.set()

    with caplog.at_level(logging.INFO):
        first = threading.Thread(target=processor.extract_text_from_pdf_by_pages, args=("a.pdf",), name="first")
        other = threading.Thread(target=run_other, name="other")
        first.start()
        other.start()
        first.join(10)
        other.join(10)

    assert sorted(_backend_lines(caplog)) == [
        "OCR backends for document: fallback_server_error=1 pages_textract=1",
        "OCR backends for document: pages_ocr_api=2",
    ]


def test_selected_pages_log_their_backends(monkeypatch, caplog):
    import logging

    processor = _processor()
    processor._ocr_api_client.detect_document_text.side_effect = [_response("pagina 2"), _client_error("InternalServerError")]
    monkeypatch.setattr(ocr_module, "convert_from_path", lambda path, **kw: [_page()])

    with caplog.at_level(logging.INFO):
        pages = processor.extract_text_from_pdf_page_indices("edital.pdf", [1, 3])

    assert pages == {1: "pagina 2", 3: "texto do textract"}
    assert _backend_lines(caplog) == ["OCR backends for document: fallback_server_error=1 pages_ocr_api=1 pages_textract=1"]


def _inked_page(rows):
    page = Image.new("RGB", (1000, 1000), "white")
    pixels = page.load()
    for top in rows:
        for y in range(top, top + 10):
            for x in range(100, 900):
                pixels[x, y] = (0, 0, 0)
    return page


def _line(text, top, confidence=99.0):
    return {
        "BlockType": "LINE",
        "Text": text,
        "Confidence": confidence,
        "Geometry": {"BoundingBox": {"Left": 0.1, "Top": top / 1000, "Width": 0.8, "Height": 0.01}},
    }


ROWS = [100 + 40 * i for i in range(20)]


def test_page_with_most_ink_outside_the_detected_lines_goes_to_textract():
    processor = _processor()
    processor._ocr_api_client.detect_document_text.return_value = {
        "Blocks": [_line("titulo", ROWS[0]), _line("assinatura", ROWS[-1])]
    }

    text, reason = processor._process_page_aws_with_reason(_inked_page(ROWS), use_ocr_api=True)

    assert (text, reason) == ("texto do textract", "")
    stats = processor.ocr_backend_stats()
    assert stats["fallback_low_coverage"] == 1
    assert stats["pages_textract"] == 1
    assert "pages_ocr_api" not in stats


def test_page_whose_ink_is_covered_by_the_detected_lines_stays_on_the_ocr_api():
    processor = _processor()
    processor._ocr_api_client.detect_document_text.return_value = {
        "Blocks": [_line(f"linha {i}", top) for i, top in enumerate(ROWS)]
    }

    text, reason = processor._process_page_aws_with_reason(_inked_page(ROWS), use_ocr_api=True)

    assert reason == ""
    assert text.startswith("linha 0")
    processor._textract_client.detect_document_text.assert_not_called()


def test_partly_uncovered_page_goes_to_textract_only_with_low_confidence_lines():
    covered = ROWS[:12]
    confident = {"Blocks": [_line(f"linha {i}", top) for i, top in enumerate(covered)]}
    doubtful = {"Blocks": [_line(f"linha {i}", top, 70.0 if i == 0 else 99.0) for i, top in enumerate(covered)]}

    confident_processor = _processor()
    confident_processor._ocr_api_client.detect_document_text.return_value = confident
    doubtful_processor = _processor()
    doubtful_processor._ocr_api_client.detect_document_text.return_value = doubtful

    assert confident_processor._process_page_aws_with_reason(_inked_page(ROWS), use_ocr_api=True)[1] == ""
    confident_processor._textract_client.detect_document_text.assert_not_called()
    assert doubtful_processor._process_page_aws_with_reason(_inked_page(ROWS), use_ocr_api=True) == ("texto do textract", "")
    assert doubtful_processor.ocr_backend_stats()["fallback_low_coverage"] == 1


def test_coverage_check_is_skipped_when_lines_have_no_geometry():
    processor = _processor()
    processor._ocr_api_client.detect_document_text.return_value = _response("sem caixa")

    assert processor._process_page_aws_with_reason(_inked_page(ROWS), use_ocr_api=True) == ("sem caixa", "")


def test_coverage_check_can_be_turned_off():
    processor = _processor(ocr_coverage_check=False)
    processor._ocr_api_client.detect_document_text.return_value = {"Blocks": [_line("titulo", ROWS[0])]}

    assert processor._process_page_aws_with_reason(_inked_page(ROWS), use_ocr_api=True) == ("titulo", "")
    processor._textract_client.detect_document_text.assert_not_called()


def test_coverage_thresholds_are_configurable():
    processor = _processor(ocr_coverage_uncovered_alone=0.99)
    processor._ocr_api_client.detect_document_text.return_value = {"Blocks": [_line("titulo", ROWS[0])]}

    assert processor._process_page_aws_with_reason(_inked_page(ROWS), use_ocr_api=True) == ("titulo", "")


def test_text_extractor_can_turn_the_coverage_check_off():
    from goblintools.parser import TextExtractor

    common = dict(ocr_handler=True, use_aws=True, aws_access_key="a", aws_secret_key="b", ocr_endpoint_url=ENDPOINT)

    assert TextExtractor(**common).config.ocr.ocr_coverage_check is True
    assert TextExtractor(**common, ocr_coverage_check=False).config.ocr.ocr_coverage_check is False


@pytest.mark.parametrize("mode", ["RGB", "L"])
def test_coverage_check_accepts_the_pixel_array_the_page_loops_pass(mode):
    page = np.array(_inked_page(ROWS).convert(mode))
    uncovered = _processor()
    uncovered._ocr_api_client.detect_document_text.return_value = {"Blocks": [_line("titulo", ROWS[0])]}
    covered = _processor()
    covered._ocr_api_client.detect_document_text.return_value = {
        "Blocks": [_line(f"linha {i}", top) for i, top in enumerate(ROWS)]
    }

    assert uncovered._process_page_aws_with_reason(page, use_ocr_api=True) == ("texto do textract", "")
    assert uncovered.ocr_backend_stats()["fallback_low_coverage"] == 1
    assert covered._process_page_aws_with_reason(page, use_ocr_api=True)[0].startswith("linha 0")
    covered._textract_client.detect_document_text.assert_not_called()


def test_extract_text_from_image_runs_the_coverage_check_on_a_pil_page():
    processor = _processor()
    processor._ocr_api_client.detect_document_text.return_value = {"Blocks": [_line("titulo", ROWS[0])]}

    assert processor.extract_text_from_image(_inked_page(ROWS)) == "texto do textract"
    assert processor.ocr_backend_stats()["fallback_low_coverage"] == 1
