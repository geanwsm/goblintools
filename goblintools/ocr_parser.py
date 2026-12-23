import hashlib
import os
import logging
import threading
from collections import Counter
from typing import AbstractSet, Dict, List, Mapping, Optional, Sequence, Tuple

import boto3
import numpy as np
from botocore.config import Config as BotoConfig
from botocore.exceptions import (
    ClientError,
    ConnectionClosedError,
    ConnectTimeoutError,
    EndpointConnectionError,
    ReadTimeoutError,
)
from io import BytesIO
from pathlib import Path
from pdf2image import convert_from_path
from PIL import Image, ImageDraw
from pypdf import PdfReader
import multiprocessing
from goblintools.circuit_breaker import breaker_for
from goblintools.config import OCRConfig
from goblintools.ocr_shadow import ShadowSampler
from goblintools.retry import retry_with_backoff, retry_until_deadline
from goblintools.log_policy import log_warning
from goblintools.pypdf_workarounds import with_relaxed_pypdf_limits
from goblintools.thread_state import ThreadLocalAttribute, ThreadLocalStateMixin

logger = logging.getLogger(__name__)

# DetectDocumentText (synchronous) rejects documents above 10 MB.
TEXTRACT_SYNC_MAX_BYTES = 10 * 1024 * 1024

# Error codes worth another attempt; anything else (AccessDenied, invalid image,
# unsupported document) will fail the same way every time.
_TEXTRACT_TRANSIENT_CODES = frozenset({
    "ThrottlingException",
    "ProvisionedThroughputExceededException",
    "InternalServerError",
    "ServiceUnavailableException",
    "LimitExceededException",
})

_TEXTRACT_RETRY_BASE_DELAY = 0.5
_TEXTRACT_RETRY_MAX_DELAY = 8.0

_OCR_FAILURE_THROTTLED = "throttled"
_OCR_FAILURE_REJECTED = "rejected"
_OCR_FAILURE_TOO_LARGE = "too_large"
_OCR_FAILURE_RASTERIZE = "rasterize"
_OCR_FAILURE_ERROR = "error"

_OCR_API_REJECTED_CODES = frozenset({
    "InvalidParameterException",
    "BadDocumentException",
    "UnsupportedDocumentException",
    "DocumentTooLargeException",
})
_OCR_API_THROTTLED_CODES = frozenset({
    "ThrottlingException",
    "ProvisionedThroughputExceededException",
})
_OCR_API_CONNECT_TIMEOUT_S = 2

STAT_PAGES_OCR_API = "pages_ocr_api"
STAT_PAGES_TEXTRACT = "pages_textract"
STAT_OCR_API_REJECTED = "ocr_api_rejected"
STAT_FALLBACK_PREFIX = "fallback_"
FALLBACK_LOW_CONFIDENCE = "low_confidence"
FALLBACK_LOW_COVERAGE = "low_coverage"
FALLBACK_BREAKER_OPEN = "breaker_open"
FALLBACK_THROTTLED = "throttled"
FALLBACK_SERVER_ERROR = "server_error"
FALLBACK_TIMEOUT = "timeout"
FALLBACK_CONNECTION = "connection"
FALLBACK_ERROR = "error"


def _route_bucket(identifier: str) -> int:
    return int(hashlib.sha256(identifier.encode("utf-8")).hexdigest(), 16) % 100


def _line_blocks(response) -> List[dict]:
    return [
        item for item in response.get('Blocks', [])
        if item.get('BlockType') == 'LINE' and item.get('Text')
    ]


def _mean_confidence(lines: List[dict]) -> Optional[float]:
    chars = sum(len(item['Text']) for item in lines)
    if not chars:
        return None
    return sum(float(item.get('Confidence', 0.0)) * len(item['Text']) for item in lines) / chars


_COVERAGE_SIDE_PX = 1000
_COVERAGE_INK_LEVEL = 128
_COVERAGE_MARGIN_X = 0.004
_COVERAGE_MARGIN_Y = 0.3


def _uncovered_ink(image, lines: List[dict]) -> Optional[float]:
    boxes = [item.get('Geometry', {}).get('BoundingBox') for item in lines]
    if not boxes or any(box is None for box in boxes):
        return None
    source = image if isinstance(image, Image.Image) else Image.fromarray(np.asarray(image))
    gray = source.convert('L')
    gray.thumbnail((_COVERAGE_SIDE_PX, _COVERAGE_SIDE_PX))
    ink = gray.point(lambda value: 255 if value < _COVERAGE_INK_LEVEL else 0)
    total = ink.histogram()[255]
    if not total:
        return None
    width, height = ink.size
    draw = ImageDraw.Draw(ink)
    for box in boxes:
        left, top = float(box['Left']), float(box['Top'])
        right, bottom = left + float(box['Width']), top + float(box['Height'])
        margin_y = float(box['Height']) * _COVERAGE_MARGIN_Y
        draw.rectangle(
            (
                (left - _COVERAGE_MARGIN_X) * width,
                (top - margin_y) * height,
                (right + _COVERAGE_MARGIN_X) * width,
                (bottom + margin_y) * height,
            ),
            fill=0,
        )
    return ink.histogram()[255] / total


@with_relaxed_pypdf_limits
def _pdf_page_count(pdf_path: str) -> int:
    """Page count without rasterizing; 0 when it cannot be read (pages are then probed)."""
    try:
        return len(PdfReader(pdf_path).pages)
    except Exception:
        return 0


class TextractTransientError(Exception):
    """Transient Textract failure (throttling / 5xx), eligible for retry."""


class TextractRejectedError(Exception):
    pass


def _encode_for_textract(image, max_bytes: int = TEXTRACT_SYNC_MAX_BYTES) -> Optional[bytes]:
    """JPEG-encode a page for DetectDocumentText under the synchronous size limit.

    Steps quality down, then scale, until the payload fits (quality 95 first, as
    before). Pillow only, so the Textract path does not need OpenCV. Returns None
    when nothing fits.
    """
    source = image if isinstance(image, Image.Image) else Image.fromarray(np.asarray(image))
    if source.mode not in ("RGB", "L"):
        source = source.convert("RGB")
    for scale in (1.0, 0.75, 0.5):
        if scale == 1.0:
            frame = source
        else:
            size = (max(1, int(source.width * scale)), max(1, int(source.height * scale)))
            frame = source.resize(size, Image.BOX)
        for quality in (95, 80, 60):
            buffer = BytesIO()
            frame.save(buffer, format="JPEG", quality=quality)
            if buffer.tell() <= max_bytes:
                return buffer.getvalue()
    return None


def _load_local_ocr():
    """(cv2, pytesseract, rotate) for Tesseract OCR, or None without goblintools[local-ocr]."""
    try:
        import cv2
        import pytesseract
        from scipy.ndimage import rotate
    except ImportError:
        return None
    return cv2, pytesseract, rotate


class OCRProcessor(ThreadLocalStateMixin):
    last_failed_pages = ThreadLocalAttribute(dict)
    _document_stats = ThreadLocalAttribute(Counter)

    def __init__(self, config: OCRConfig):
        self.config = config
        self._textract_client = None
        self._ocr_api_client = None
        self._stats: Counter = Counter()
        self._stats_lock = threading.Lock()
        self._breaker = self._build_breaker()
        self._shadow = self._build_shadow()
        has_keys = bool(config.aws_access_key and config.aws_secret_key)
        # Fall back to local OCR when use_aws=True but no credential source was chosen
        if config.use_aws and not has_keys and not config.use_default_aws_credentials:
            log_warning(
                logger,
                "AWS credentials not found; falling back to local Tesseract OCR. "
                "Provide aws_access_key and aws_secret_key in OCRConfig, or set "
                "use_default_aws_credentials=True to use the boto3 credential chain "
                "(e.g. an ECS task role), to use AWS Textract.",
            )
            self._use_aws_effective = False
        else:
            self._use_aws_effective = config.use_aws

    def _build_breaker(self):
        if not self.config.ocr_endpoint_url:
            return None
        return breaker_for(
            self.config.ocr_endpoint_url,
            self.config.ocr_breaker_failures,
            self.config.ocr_breaker_window_s,
            self.config.ocr_breaker_open_s,
        )

    def _build_shadow(self):
        if not self.config.ocr_endpoint_url or self.config.ocr_shadow_rate <= 0:
            return None
        return ShadowSampler(
            lambda: self.ocr_api_client,
            rate=self.config.ocr_shadow_rate,
            min_confidence=self.config.ocr_min_confidence,
            queue_size=self.config.ocr_shadow_queue_size,
            threads=self.config.ocr_shadow_threads,
        )

    def __getstate__(self):
        state = super().__getstate__()
        state.pop("_stats_lock", None)
        state.pop("_breaker", None)
        state.pop("_shadow", None)
        return state

    def __setstate__(self, state):
        self.__dict__.update(state)
        self._stats_lock = threading.Lock()
        self._breaker = self._build_breaker()
        self._shadow = self._build_shadow()

    def _local_ocr_available(self) -> bool:
        """True when Tesseract OCR can run; warns once per processor otherwise."""
        if _load_local_ocr() is not None:
            return True
        if not getattr(self, "_local_ocr_warned", False):
            log_warning(
                logger,
                "Local OCR (Tesseract) requires the optional dependencies: "
                "pip install 'goblintools[local-ocr]'. Returning no OCR text.",
            )
            self._local_ocr_warned = True
        return False

    @property
    def use_aws(self) -> bool:
        """Whether AWS Textract is effectively being used (False when credentials missing)."""
        return self._use_aws_effective

    @property
    def textract_client(self):
        """Lazy-loaded AWS Textract client.

        Explicit keys (plus the session token, required for temporary credentials)
        win; otherwise boto3 resolves credentials through its default chain.
        """
        if self._textract_client is None and self._use_aws_effective:
            kwargs = self._client_kwargs()
            kwargs['config'] = BotoConfig(
                retries={'mode': 'adaptive', 'total_max_attempts': 1},
                connect_timeout=10,
                read_timeout=60,
            )
            try:
                self._textract_client = boto3.client('textract', **kwargs)
            except Exception as e:
                # Type only: the message of a client-construction error may echo arguments.
                logger.error(f"Failed to initialize AWS Textract client: {type(e).__name__}")
                raise
        return self._textract_client

    def _client_kwargs(self) -> dict:
        kwargs = {'region_name': self.config.aws_region}
        if self.config.aws_access_key and self.config.aws_secret_key:
            kwargs.update(
                aws_access_key_id=self.config.aws_access_key,
                aws_secret_access_key=self.config.aws_secret_key,
                aws_session_token=self.config.aws_session_token,
            )
        return kwargs

    @property
    def ocr_api_client(self):
        if self._ocr_api_client is None and self.config.ocr_endpoint_url:
            kwargs = self._client_kwargs()
            kwargs['endpoint_url'] = self.config.ocr_endpoint_url
            kwargs['config'] = BotoConfig(
                retries={'total_max_attempts': 1},
                connect_timeout=_OCR_API_CONNECT_TIMEOUT_S,
                read_timeout=self.config.ocr_timeout_s,
            )
            try:
                self._ocr_api_client = boto3.client('textract', **kwargs)
            except Exception as e:
                logger.error(f"Failed to initialize the OCR API client: {type(e).__name__}")
                raise
        return self._ocr_api_client

    def routes_to_ocr_api(self, identifier: str) -> bool:
        percent = self.config.ocr_traffic_percent
        if not self.config.ocr_endpoint_url or percent <= 0 or not self._use_aws_effective:
            return False
        return _route_bucket(identifier) < percent

    def _count(self, key: str, amount: int = 1) -> None:
        with self._stats_lock:
            self._stats[key] += amount
        self._document_stats[key] += amount

    def _start_document_stats(self) -> None:
        self._document_stats = Counter()

    def _log_document_stats(self) -> None:
        stats = self._document_stats
        logger.info("OCR backends for document: %s", " ".join(f"{k}={v}" for k, v in sorted(stats.items()) if v))

    def ocr_backend_stats(self) -> Dict[str, int]:
        with self._stats_lock:
            stats = dict(self._stats)
        if self._breaker is not None:
            stats["breaker_opens"] = self._breaker.opens
        if self._shadow is not None:
            stats.update(self._shadow.stats())
        return stats

    def _fallback(self, reason: str) -> None:
        self._count(STAT_FALLBACK_PREFIX + reason)

    def _try_ocr_api(self, img_bytes: bytes, image=None) -> Optional[Tuple[str, str]]:
        if not self._breaker.allow():
            self._fallback(FALLBACK_BREAKER_OPEN)
            return None
        try:
            response = self.ocr_api_client.detect_document_text(Document={'Bytes': img_bytes})
        except ClientError as e:
            code = e.response.get('Error', {}).get('Code', '')
            if code in _OCR_API_REJECTED_CODES:
                self._breaker.record_success()
                self._count(STAT_OCR_API_REJECTED)
                log_warning(logger, f"OCR API rejected the page ({code}).")
                return "", f"{_OCR_FAILURE_REJECTED}:{code}"
            self._breaker.record_failure()
            self._fallback(FALLBACK_THROTTLED if code in _OCR_API_THROTTLED_CODES else FALLBACK_SERVER_ERROR)
            return None
        except (ReadTimeoutError, ConnectTimeoutError):
            self._breaker.record_failure()
            self._fallback(FALLBACK_TIMEOUT)
            return None
        except (EndpointConnectionError, ConnectionClosedError):
            self._breaker.record_failure()
            self._fallback(FALLBACK_CONNECTION)
            return None
        except Exception as e:
            logger.error(f"Error during OCR API processing: {type(e).__name__}")
            self._breaker.record_failure()
            self._fallback(FALLBACK_ERROR)
            return None
        self._breaker.record_success()
        lines = _line_blocks(response)
        confidence = _mean_confidence(lines)
        if confidence is not None and confidence < self.config.ocr_min_confidence:
            self._fallback(FALLBACK_LOW_CONFIDENCE)
            return None
        if image is not None and self._misses_lines(image, lines):
            self._fallback(FALLBACK_LOW_COVERAGE)
            return None
        self._count(STAT_PAGES_OCR_API)
        return '\n'.join(item['Text'] for item in lines), ""

    def _misses_lines(self, image, lines: List[dict]) -> bool:
        config = self.config
        if not config.ocr_coverage_check or not lines:
            return False
        uncovered = _uncovered_ink(image, lines)
        if uncovered is None:
            return False
        if uncovered >= config.ocr_coverage_uncovered_alone:
            return True
        doubtful = sum(float(item.get('Confidence', 0.0)) < config.ocr_coverage_low_confidence for item in lines)
        return uncovered >= config.ocr_coverage_uncovered and doubtful / len(lines) >= config.ocr_coverage_low_lines

    def _process_page_aws(self, image):
        return self._process_page_aws_with_reason(image)[0]

    def _process_page_aws_with_reason(self, image, use_ocr_api: bool = False) -> Tuple[str, str]:
        img_bytes = _encode_for_textract(image)
        if img_bytes is None:
            log_warning(
                logger,
                "Page image exceeds the Textract synchronous limit even after downscaling; page skipped.",
            )
            return "", _OCR_FAILURE_TOO_LARGE
        if use_ocr_api:
            outcome = self._try_ocr_api(img_bytes, image)
            if outcome is not None:
                return outcome
        self._count(STAT_PAGES_TEXTRACT)
        try:
            text = self._textract_detect(img_bytes)
        except TextractTransientError as e:
            log_warning(logger, f"AWS Textract unavailable after retries ({e}); page skipped.")
            return "", _OCR_FAILURE_THROTTLED
        except TextractRejectedError as e:
            log_warning(logger, f"AWS Textract rejected the page ({e}).")
            return "", f"{_OCR_FAILURE_REJECTED}:{e}"
        except Exception as e:
            logger.error(f"Error during AWS Textract processing: {type(e).__name__}")
            return "", _OCR_FAILURE_ERROR
        if self._shadow is not None and not use_ocr_api:
            self._shadow.submit(img_bytes, text)
        return text, ""

    def _textract_detect(self, img_bytes: bytes) -> str:
        return retry_until_deadline(
            lambda: self._textract_detect_once(img_bytes),
            max_wait_s=self.config.textract_max_wait_s,
            base_delay=_TEXTRACT_RETRY_BASE_DELAY,
            max_delay=_TEXTRACT_RETRY_MAX_DELAY,
            exceptions=(TextractTransientError,),
        )

    def _textract_detect_once(self, img_bytes: bytes) -> str:
        try:
            response = self.textract_client.detect_document_text(Document={'Bytes': img_bytes})
        except ClientError as e:
            code = e.response.get('Error', {}).get('Code', '')
            if code in _TEXTRACT_TRANSIENT_CODES:
                raise TextractTransientError(code) from e
            raise TextractRejectedError(code or 'unknown error') from e
        return '\n'.join(
            item['Text']
            for item in response.get('Blocks', [])
            if item.get('BlockType') == 'LINE' and item.get('Text')
        )

    def extract_text_from_image(self, image) -> str:
        """OCR one in-memory image (PIL image or ndarray) with the configured engine."""
        self.last_failed_pages = {}
        try:
            if self._use_aws_effective:
                pixels = np.asarray(image)
                use_ocr_api = self.routes_to_ocr_api(hashlib.sha256(pixels.tobytes()).hexdigest())
                if use_ocr_api:
                    self._start_document_stats()
                text, reason = self._process_page_aws_with_reason(pixels, use_ocr_api)
                if use_ocr_api:
                    self._log_document_stats()
                if reason:
                    self.last_failed_pages[0] = reason
                return (text or "").strip()
            if not self._local_ocr_available():
                return ""
            return (self._process_page_local(image) or "").strip()
        except Exception as e:
            logger.error(f"Error during image OCR: {type(e).__name__}")
            return ""

    @retry_with_backoff(max_retries=3, exceptions=(Exception,))
    def _process_page_local(self, image):
        cv2, pytesseract, rotate = _load_local_ocr()
        image = np.array(image)
        gray = cv2.cvtColor(image, cv2.COLOR_BGR2GRAY)
        _, thresh = cv2.threshold(gray, 0, 255, cv2.THRESH_BINARY_INV + cv2.THRESH_OTSU)

        def determine_score(arr, angle):
            data = rotate(arr, angle, reshape=False, order=0)
            histogram = np.sum(data, axis=1, dtype=float)
            return np.sum((histogram[1:] - histogram[:-1]) ** 2, dtype=float)

        delta = 1
        limit = 5
        scores = [determine_score(thresh, angle) for angle in range(-limit, limit + delta, delta)]
        best_angle = (np.argmax(scores) - limit) * delta

        (h, w) = image.shape[:2]
        center = (w // 2, h // 2)
        M = cv2.getRotationMatrix2D(center, best_angle, 1.0)
        corrected = cv2.warpAffine(image, M, (w, h), flags=cv2.INTER_CUBIC, borderMode=cv2.BORDER_REPLICATE)

        return pytesseract.image_to_string(corrected, lang=self.config.tesseract_lang)

    def _iter_page_images(self, pdf_path: str, skip: AbstractSet[int] = frozenset()):
        """Yield page images one at a time (0-based index, image).

        Rasterizing the whole document at once holds every page in memory
        (~12 MB per A4 page at 200 dpi — a 100-page scan exceeded 1 GB and killed
        the worker). Pages beyond ``max_ocr_pages`` (when set) are not rasterized;
        with an unknown page count, pages are probed until pdf2image returns none.
        """
        page_count = _pdf_page_count(pdf_path)
        limit = self.config.max_ocr_pages
        if limit is not None and page_count > limit:
            log_warning(
                logger,
                f"PDF has {page_count} pages; OCR stops at max_ocr_pages={limit}: {pdf_path}",
            )
        caps = [n for n in (page_count or None, limit) if n is not None]
        last_page = min(caps) if caps else None
        page_number = 0
        while last_page is None or page_number < last_page:
            page_number += 1
            if page_number - 1 in skip:
                yield page_number - 1, None
                continue
            try:
                images = convert_from_path(
                    pdf_path,
                    dpi=self.config.pdf_ocr_dpi,
                    first_page=page_number,
                    last_page=page_number,
                )
            except Exception as e:
                logger.warning("OCR skip page %s of %s: %s", page_number - 1, pdf_path, e)
                if not page_count:
                    return
                self.last_failed_pages[page_number - 1] = _OCR_FAILURE_RASTERIZE
                continue
            if not images:
                return
            yield page_number - 1, images[0]

    def extract_text_from_pdf(self, pdf_path: str, known: Optional[Mapping[int, str]] = None) -> str:
        return ' '.join(self.extract_text_from_pdf_by_pages(pdf_path, known=known)).strip()

    def extract_text_from_pdf_by_pages(
        self, pdf_path: str, known: Optional[Mapping[int, str]] = None
    ) -> List[str]:
        """Extract text from PDF returning a list of pages"""
        self.last_failed_pages = {}
        known = known or {}
        skip = frozenset(known)
        if self._use_aws_effective:
            use_ocr_api = self.routes_to_ocr_api(str(pdf_path))
            if use_ocr_api:
                self._start_document_stats()
            pages: List[str] = []
            for index, image in self._iter_page_images(pdf_path, skip):
                if image is None:
                    pages.append(known[index])
                    continue
                text, reason = self._process_page_aws_with_reason(np.array(image), use_ocr_api)
                if reason:
                    self.last_failed_pages[index] = reason
                pages.append(text or "")
            if use_ocr_api:
                self._log_document_stats()
            return pages

        if not self._local_ocr_available():
            return []
        # Tesseract keeps its parallelism, holding one batch of pages at a time.
        n_workers = max(1, multiprocessing.cpu_count())
        extracted: List[str] = []
        batch = []
        pending: List[Optional[str]] = []
        pool = None

        def flush(size: int):
            nonlocal pool, batch
            pool = pool or multiprocessing.Pool(processes=size).__enter__()
            results = iter(pool.map(self._process_page_local, batch))
            extracted.extend(next(results) if slot is None else slot for slot in pending)
            batch = []
            pending.clear()

        try:
            for index, image in self._iter_page_images(pdf_path, skip):
                if image is None:
                    pending.append(known[index])
                    continue
                batch.append(image)
                pending.append(None)
                if len(batch) == n_workers:
                    flush(n_workers)
            if batch:
                flush(min(n_workers, len(batch)))
            extracted.extend(pending)
        finally:
            if pool is not None:
                pool.__exit__(None, None, None)
        return [text if text else "" for text in extracted]

    def extract_text_from_pdf_page_indices(
        self, pdf_path: str, page_indices: Sequence[int]
    ) -> Dict[int, str]:
        """OCR only selected 0-based pages (e.g. PyPDF failures). Skips invalid indices."""
        out: Dict[int, str] = {}
        self.last_failed_pages = {}
        if not self._use_aws_effective and not self._local_ocr_available():
            return out
        use_ocr_api = self.routes_to_ocr_api(str(pdf_path))
        log_backends = use_ocr_api and self._use_aws_effective
        if log_backends:
            self._start_document_stats()
        for idx in page_indices:
            if idx < 0:
                continue
            try:
                images = convert_from_path(
                    pdf_path,
                    dpi=self.config.pdf_ocr_dpi,
                    first_page=idx + 1,
                    last_page=idx + 1,
                )
            except Exception as e:
                logger.warning("OCR skip page %s of %s: %s", idx, pdf_path, e)
                self.last_failed_pages[idx] = _OCR_FAILURE_RASTERIZE
                continue
            if not images:
                self.last_failed_pages[idx] = _OCR_FAILURE_RASTERIZE
                continue
            image = images[0]
            if self._use_aws_effective:
                text, reason = self._process_page_aws_with_reason(np.array(image), use_ocr_api)
                if reason:
                    self.last_failed_pages[idx] = reason
            else:
                text = self._process_page_local(image)
            out[idx] = (text or "").strip()
        if log_backends:
            self._log_document_stats()
        return out
