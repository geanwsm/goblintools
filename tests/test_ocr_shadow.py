import logging
import threading
import time
from unittest.mock import MagicMock

from PIL import Image

from goblintools.config import OCRConfig
from goblintools.ocr_entities import entities, token_f1
from goblintools.ocr_parser import OCRProcessor
from goblintools.ocr_shadow import ShadowSampler

ENDPOINT = "http://ocr-api.shadow.test:8080"
TEXTRACT_TEXT = "Pregão 12/2026 CNPJ 11.222.333/0001-81 valor R$ 1.234,56 em 15/03/2026"


def _response(text, confidence=99.0):
    return {"Blocks": [{"BlockType": "LINE", "Text": line, "Confidence": confidence} for line in text.split("\n")]}


def _processor(rate=1.0, **overrides):
    processor = OCRProcessor(
        OCRConfig(
            use_aws=True,
            aws_access_key="a",
            aws_secret_key="b",
            ocr_endpoint_url=ENDPOINT,
            ocr_shadow_rate=rate,
            **overrides,
        )
    )
    processor._textract_client = MagicMock()
    processor._textract_client.detect_document_text.return_value = _response(TEXTRACT_TEXT)
    processor._ocr_api_client = MagicMock()
    return processor


def _page():
    return Image.new("RGB", (40, 40), "white")


def test_entities_keep_valid_documents_amounts_and_dates_only():
    found = entities("CNPJ 11.222.333/0001-81 e 11.222.333/0001-82, CPF 529.982.247-25, R$ 1.234,56, 31/02/2026, 10 kg")

    assert found == {
        ("cnpj", "11222333000181"),
        ("cpf", "52998224725"),
        ("amount", "1234.56"),
        ("quantity", "10 kg"),
    }


def test_token_f1_is_one_for_equal_text_and_zero_for_disjoint_text():
    assert token_f1("Edital de pregão", "edital DE pregão") == 1.0
    assert token_f1("abc", "xyz") == 0.0
    assert token_f1("", "") == 1.0


def test_slow_shadow_does_not_delay_the_real_processing():
    processor = _processor(rate=1.0)

    def slow_call(**kwargs):
        time.sleep(1.0)
        return _response(TEXTRACT_TEXT)

    processor._ocr_api_client.detect_document_text.side_effect = slow_call
    started = time.monotonic()
    results = [processor._process_page_aws_with_reason(_page()) for _ in range(5)]
    elapsed = time.monotonic() - started

    assert elapsed < 0.5
    assert results == [(TEXTRACT_TEXT, "")] * 5
    assert processor.ocr_backend_stats()["shadow_sampled"] == 5


def test_full_queue_drops_samples_and_counts_them():
    release = threading.Event()
    client = MagicMock()
    client.detect_document_text.side_effect = lambda **kwargs: release.wait(5) and _response("x")
    sampler = ShadowSampler(lambda: client, rate=1.0, min_confidence=96.0, queue_size=1, threads=1)

    for _ in range(6):
        sampler.submit(b"img", "texto")
    stats = sampler.stats()
    release.set()

    assert stats["shadow_dropped"] >= 4
    assert stats["shadow_sampled"] + stats["shadow_dropped"] == 6


def test_shadow_metrics_compare_entities_and_never_log_page_text(caplog):
    client = MagicMock()
    client.detect_document_text.return_value = _response("Pregão 12/2026 CNPJ 11.222.333/0001-81 valor em 15/03/2026", 90.0)
    sampler = ShadowSampler(lambda: client, rate=1.0, min_confidence=96.0, log_every=1)

    with caplog.at_level(logging.INFO):
        sampler.submit(b"img", TEXTRACT_TEXT)
        assert sampler.wait_idle()

    stats = sampler.stats()
    assert stats["shadow_done"] == 1
    assert stats["shadow_only_textract_amount"] == 1
    assert stats["shadow_entities_both"] == 2
    assert stats["shadow_low_confidence"] == 1
    assert 0.0 < stats["shadow_f1_sum"] < 1.0
    assert "OCR shadow:" in caplog.text
    assert "shadow_only_textract_amount=1" in caplog.text
    assert "11.222.333" not in caplog.text
    assert "Pregão" not in caplog.text


def test_shadow_errors_are_counted_without_retry_or_fallback():
    client = MagicMock()
    client.detect_document_text.side_effect = TimeoutError("slow")
    sampler = ShadowSampler(lambda: client, rate=1.0, min_confidence=96.0)

    sampler.submit(b"img", "texto")
    assert sampler.wait_idle()

    assert sampler.stats()["shadow_errors"] == 1
    assert client.detect_document_text.call_count == 1


def test_rate_controls_the_sample_size():
    values = iter([0.05, 0.5, 0.09, 0.95])
    sampler = ShadowSampler(MagicMock, rate=0.1, min_confidence=96.0, random_fn=lambda: next(values))
    sampler._ensure_started = lambda: None

    for _ in range(4):
        sampler.submit(b"img", "t")

    assert sampler.stats()["shadow_sampled"] == 2


def test_pages_routed_to_the_ocr_api_are_not_shadowed():
    processor = _processor(rate=1.0, ocr_traffic_percent=100)
    processor._ocr_api_client.detect_document_text.return_value = _response("ruido", confidence=50.0)

    text, _ = processor._process_page_aws_with_reason(_page(), use_ocr_api=True)

    assert text == TEXTRACT_TEXT
    assert "shadow_sampled" not in processor.ocr_backend_stats()


def test_shadow_is_off_without_rate_or_endpoint():
    assert _processor(rate=0.0)._shadow is None
    assert OCRProcessor(OCRConfig(use_aws=True, aws_access_key="a", aws_secret_key="b", ocr_shadow_rate=1.0))._shadow is None


def test_text_extractor_exposes_the_shadow_rate():
    from goblintools.parser import TextExtractor

    extractor = TextExtractor(
        ocr_handler=True, use_aws=True, aws_access_key="a", aws_secret_key="b",
        ocr_endpoint_url=ENDPOINT, ocr_shadow_rate=0.2,
    )

    assert extractor.config.ocr.ocr_shadow_rate == 0.2
    assert extractor.ocr_handler._shadow is not None
