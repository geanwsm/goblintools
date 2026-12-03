import argparse
import hashlib
import json
import multiprocessing
import os
import queue as queue_module
import resource
import shutil
import sys
import tempfile
import time
import tracemalloc
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path
from typing import Dict, List, Optional

OCR_STUB_TEXT = "ocr stub"


def _rss_mb() -> float:
    with open("/proc/self/statm") as f:
        resident_pages = int(f.read().split()[1])
    return resident_pages * os.sysconf("SC_PAGE_SIZE") / 1048576


def _peak_rss_mb() -> float:
    return resource.getrusage(resource.RUSAGE_SELF).ru_maxrss / 1024


def _stub_ocr() -> None:
    from goblintools.ocr_parser import OCRProcessor
    OCRProcessor._textract_detect = lambda self, img_bytes: OCR_STUB_TEXT


def _extract(source: Path) -> str:
    from goblintools import FileManager, TextExtractor
    work = Path(tempfile.mkdtemp(prefix="measure-"))
    try:
        raw = work / "raw"
        raw.mkdir()
        if source.is_dir():
            shutil.copytree(source, raw, dirs_exist_ok=True)
        else:
            shutil.copy2(source, raw / source.name)
        for item in list(raw.iterdir()):
            FileManager.extract_files_recursive(str(item), str(work))
        shutil.rmtree(raw, ignore_errors=True)
        extractor = TextExtractor(ocr_handler=True, use_aws=True, aws_access_key="stub", aws_secret_key="stub")
        return extractor.extract_from_folder(str(work))
    finally:
        shutil.rmtree(work, ignore_errors=True)


def measure_file(path: str, tracemalloc_top: int = 0) -> Dict:
    _stub_ocr()
    source = Path(path)
    if tracemalloc_top:
        tracemalloc.start(25)
    started = time.monotonic()
    text = _extract(source)
    seconds = time.monotonic() - started
    top_sites: List[str] = []
    traced_peak: Optional[float] = None
    if tracemalloc_top:
        _, peak = tracemalloc.get_traced_memory()
        traced_peak = peak / 1048576
        snapshot = tracemalloc.take_snapshot()
        top_sites = [str(stat) for stat in snapshot.statistics("lineno")[:tracemalloc_top]]
        tracemalloc.stop()
    return {
        "file": source.name,
        "peak_rss_mb": round(_peak_rss_mb(), 1),
        "seconds": round(seconds, 2),
        "text_sha256": hashlib.sha256(text.encode("utf-8", "surrogatepass")).hexdigest(),
        "text_chars": len(text),
        "tracemalloc_peak_mb": None if traced_peak is None else round(traced_peak, 1),
        "top_sites": top_sites,
    }


def _child(target, args, queue) -> None:
    queue.put(target(*args))


def _in_subprocess(target, *args):
    context = multiprocessing.get_context("spawn")
    queue = context.Queue()
    process = context.Process(target=_child, args=(target, args, queue))
    process.start()
    while True:
        try:
            result = queue.get(timeout=1)
            break
        except queue_module.Empty:
            if not process.is_alive():
                process.join()
                raise RuntimeError(f"measurement subprocess ended without a result (exit code {process.exitcode})")
    process.join()
    return result


def run_isolated(path: str, tracemalloc_top: int = 0) -> Dict:
    return _in_subprocess(measure_file, path, tracemalloc_top)


def _sequence(paths: List[str], workers: int) -> Dict:
    _stub_ocr()
    rss_after: Dict[str, float] = {}

    def one(path: str) -> None:
        _extract(Path(path))
        rss_after[path] = round(_rss_mb(), 1)

    with ThreadPoolExecutor(max_workers=workers) as pool:
        list(pool.map(one, paths))
    return {"workers": workers, "rss_after_mb": rss_after, "peak_rss_mb": round(_peak_rss_mb(), 1),
            "rss_end_mb": round(_rss_mb(), 1)}


def measure_sequence(paths: List[str], workers: int) -> Dict:
    return _in_subprocess(_sequence, paths, workers)


def main(argv: Optional[List[str]] = None) -> int:
    parser = argparse.ArgumentParser()
    parser.add_argument("paths", nargs="+")
    parser.add_argument("--out", required=True)
    parser.add_argument("--top", type=int, default=0)
    parser.add_argument("--sequence", type=int, default=0)
    args = parser.parse_args(argv)
    with open(args.out, "w", encoding="utf-8") as out:
        for path in args.paths:
            result = run_isolated(path, args.top)
            out.write(json.dumps(result) + "\n")
            print(f"{result['file']}: peak {result['peak_rss_mb']} MB, {result['seconds']} s, "
                  f"{result['text_chars']} chars")
        if args.sequence:
            result = measure_sequence(args.paths, args.sequence)
            out.write(json.dumps({"sequence": result}) + "\n")
            print(f"sequence x{args.sequence}: peak {result['peak_rss_mb']} MB, end {result['rss_end_mb']} MB")
    return 0


if __name__ == "__main__":
    sys.exit(main())
