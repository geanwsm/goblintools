import logging
import queue
import random
import threading
import time
from collections import Counter
from typing import Callable, Dict, Optional

from goblintools.ocr_entities import ENTITY_KINDS, entities, token_f1

logger = logging.getLogger(__name__)

F1_BUCKETS = ((0.5, "lt_0_50"), (0.8, "lt_0_80"), (0.9, "lt_0_90"), (0.95, "lt_0_95"), (0.99, "lt_0_99"))
F1_TOP_BUCKET = "ge_0_99"
LATENCY_BUCKETS_MS = (1000, 2000, 4000, 8000)
LATENCY_TOP_BUCKET = "gt_8000"


def _f1_bucket(value: float) -> str:
    for limit, name in F1_BUCKETS:
        if value < limit:
            return name
    return F1_TOP_BUCKET


def _latency_bucket(ms: float) -> str:
    for limit in LATENCY_BUCKETS_MS:
        if ms <= limit:
            return f"le_{limit}"
    return LATENCY_TOP_BUCKET


class ShadowSampler:
    def __init__(
        self,
        client_getter: Callable[[], object],
        rate: float,
        min_confidence: float,
        queue_size: int = 50,
        threads: int = 2,
        log_every: int = 50,
        random_fn: Callable[[], float] = random.random,
        clock: Callable[[], float] = time.monotonic,
    ) -> None:
        self._client_getter = client_getter
        self._rate = rate
        self._min_confidence = min_confidence
        self._queue: queue.Queue = queue.Queue(maxsize=queue_size)
        self._threads = threads
        self._log_every = log_every
        self._random = random_fn
        self._clock = clock
        self._stats: Counter = Counter()
        self._lock = threading.Lock()
        self._started = False

    def submit(self, img_bytes: bytes, textract_text: str) -> None:
        if self._rate <= 0 or self._random() >= self._rate:
            return
        self._ensure_started()
        try:
            self._queue.put_nowait((img_bytes, textract_text))
        except queue.Full:
            self._count("shadow_dropped")
            return
        self._count("shadow_sampled")

    def stats(self) -> Dict[str, float]:
        with self._lock:
            return dict(self._stats)

    def wait_idle(self, timeout_s: float = 5.0) -> bool:
        deadline = self._clock() + timeout_s
        while self._clock() < deadline:
            if self._queue.unfinished_tasks == 0:
                return True
            time.sleep(0.01)
        return self._queue.unfinished_tasks == 0

    def _count(self, key: str, amount: float = 1) -> None:
        with self._lock:
            self._stats[key] += amount

    def _ensure_started(self) -> None:
        with self._lock:
            if self._started:
                return
            self._started = True
        for _ in range(self._threads):
            threading.Thread(target=self._run, daemon=True, name="ocr-shadow").start()

    def _run(self) -> None:
        while True:
            img_bytes, textract_text = self._queue.get()
            try:
                self._compare(img_bytes, textract_text)
            finally:
                self._queue.task_done()

    def _compare(self, img_bytes: bytes, textract_text: str) -> None:
        started = self._clock()
        try:
            response = self._client_getter().detect_document_text(Document={"Bytes": img_bytes})
        except Exception as e:
            self._count("shadow_errors")
            self._count(f"shadow_error_{type(e).__name__}")
            return
        latency_ms = (self._clock() - started) * 1000
        lines = [b for b in response.get("Blocks", []) if b.get("BlockType") == "LINE" and b.get("Text")]
        ocr_text = "\n".join(b["Text"] for b in lines)
        chars = sum(len(b["Text"]) for b in lines)
        confidence: Optional[float] = (
            sum(float(b.get("Confidence", 0.0)) * len(b["Text"]) for b in lines) / chars if chars else None
        )
        f1 = token_f1(textract_text, ocr_text)
        ref, cand = entities(textract_text), entities(ocr_text)
        with self._lock:
            stats = self._stats
            stats["shadow_done"] += 1
            stats["shadow_f1_sum"] += f1
            stats[f"shadow_f1_{_f1_bucket(f1)}"] += 1
            stats["shadow_latency_ms_sum"] += latency_ms
            stats[f"shadow_latency_{_latency_bucket(latency_ms)}"] += 1
            if confidence is not None and confidence < self._min_confidence:
                stats["shadow_low_confidence"] += 1
            stats["shadow_entities_both"] += len(ref & cand)
            for kind in ENTITY_KINDS:
                stats[f"shadow_only_textract_{kind}"] += sum(1 for k, _ in ref - cand if k == kind)
                stats[f"shadow_only_ocr_api_{kind}"] += sum(1 for k, _ in cand - ref if k == kind)
            done = stats["shadow_done"]
            snapshot = dict(stats) if done % self._log_every == 0 else None
        if snapshot is not None:
            logger.info(
                "OCR shadow: %s",
                " ".join(f"{key}={round(value, 3) if isinstance(value, float) else value}" for key, value in sorted(snapshot.items()) if value),
            )
