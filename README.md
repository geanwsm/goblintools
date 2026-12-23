
# GoblinTools

**GoblinTools** is a Python library designed for text extraction, archive handling, OCR integration, and text cleaning. It supports a wide range of file formats and offers both local and cloud-based OCR options.

---

## Overview

GoblinTools provides a unified toolkit for extracting text from documents (PDF, DOCX, XLSX, etc.), handling archives (ZIP, RAR, 7z, 30+ formats), and cleaning text with Brazilian Portuguese support. OCR can use local Tesseract or AWS Textract. When AWS credentials are missing, the library falls back to local Tesseract with a warning. For native PDFs, optional **table extraction** (via [pdfplumber](https://pypi.org/project/pdfplumber/)) can detect grids and embed them as Markdown or return structured row matrices — useful for editais, planilhas orçamentárias, and similar bidding documents.

### Architecture

```
goblintools/
├── parser.py             # TextExtractor - main extraction, format parsers, broken-text-layer recovery
├── table_extractor.py    # PDF table detection (pdfplumber), Markdown, quality filters
├── structured/           # Parallel StructuredExtractor (HTML tables + quality gate)
├── pypdf_workarounds.py  # PyPDF monkey-patches (indirect font metrics) and stream cap (per-call Configuration on pypdf 6.18+)
├── ptbr_words.py         # Embedded PT-BR wordlist helpers (broken-text-layer corroboration)
├── extraction_report.py  # ExtractionReport / PageExtraction - per-page extraction provenance
├── file_handling.py      # FileManager, ArchiveHandler, FileValidator
├── text_cleaner.py       # TextCleaner - clean_text, remove_text_noise, stopwords
├── config.py             # GoblinConfig, OCRConfig
├── log_policy.py         # configure() - library warning verbosity
├── ocr_parser.py         # OCRProcessor - Tesseract / AWS Textract
├── retry.py              # retry_with_backoff utility
└── data/                 # palavras.txt.gz (PT-BR wordlist, MPL-2.0) + its LICENSE
```

### Processing Flow

1. **Text extraction**: File → parser by extension; if unknown or **no extension**, magic-byte sniffing (PDF, RTF, Office Open XML) → extracted text (with `file_path_pwd` tag)
2. **Folder extraction**: Each file’s tag uses the **path relative to the folder** (as inside a zip), e.g. `edital/arquivo.pdf` not the full filesystem path
3. **PDF text**: [pypdf](https://pypi.org/project/pypdf/) (≥ 6.15.0, < 8) with built-in workarounds for common producer bugs (e.g. font widths as indirect references). The reader tries the file as-is, merges text from an internal resave when some pages fail, then uses plain and layout extraction modes. Pages whose text turns out to be a **broken text layer** — glyph-code garbage *or* a per-glyph substitution cipher that still looks word-shaped (see below) — are retried with **pdfplumber → poppler `pdftotext` → per-page OCR**. A per-call `TextExtractor.last_extraction_report` records what happened to each page. **Optional OCR** (`ocr_handler=True`): full-document OCR when the PDF has images but almost no text or the whole text layer is a cipher, or **per-page OCR** for pages the text engines cannot decode (requires Poppler for `pdf2image` and Tesseract for local OCR)
4. **PDF tables** (opt-in on `TextExtractor`): with `extract_tables=True`, [pdfplumber](https://pypi.org/project/pdfplumber/) detects tables on each page; the library filters one-column text boxes, collapses split headers, merges continuation rows, and appends Markdown tables after that page’s text (or returns structured matrices via `extract_tables_from_pdf`)
5. **Structured extraction** (parallel API): `StructuredExtractor` extracts item-oriented tables from PDF / XLSX / CSV / DOCX into matrices + quality scores, and can render MinerU-compatible `full.md` with HTML `<table>` blocks — **without changing** plain `TextExtractor` behaviour
6. **Archive extraction**: Format handler → extract to temp → flatten with stable names (extensionless entries preserved) → optionally remove source. Misnamed archives (e.g. `.zip` that is a PDF) use **magic-byte fallbacks**

---

## Installation

```bash
pip install goblintools               # parsers, archives, OCR via AWS Textract
pip install "goblintools[local-ocr]"  # + local OCR with Tesseract (OpenCV, SciPy, pytesseract)
```

Local OCR's Python dependencies (~300 MB, mostly OpenCV and SciPy) are an optional extra since 0.13.0. Without it, `import goblintools`, every parser, archive handling and Textract OCR work normally; the Tesseract path logs a warning (`pip install 'goblintools[local-ocr]'`) and returns no OCR text.

## Requirements

- **Python**: 3.9 or newer
- **pypdf**: 6.15.0 or newer, below 8 (declared in package metadata; used for PDF text extraction)
- **pdfplumber**: Used for optional PDF table detection (`extract_tables=True` / `extract_tables_from_pdf`) and as a recovery engine for broken text layers
- **Tesseract OCR**: Required for local OCR support, together with the `local-ocr` extra ([Installation Guide](https://github.com/tesseract-ocr/tesseract))
  - **Portuguese Language Pack**: Install `tesseract-ocr-por` for Portuguese text recognition
- **Poppler**: Used by `pdf2image` (OCR) **and** by the `pdftotext` recovery step for broken text layers; install `poppler-utils` (Debian/Ubuntu) or your OS equivalent. If `pdftotext` is not on `PATH`, that recovery step is skipped with a warning.
- **AWS Credentials**: Required for AWS Textract cloud OCR
- **Embedded PT-BR wordlist**: `goblintools/data/palavras.txt.gz` (≈ 265k words) ships with the package and is used only to corroborate broken-text-layer detection. It is derived from [pythonprobr/palavras](https://github.com/pythonprobr/palavras) and distributed under the **MPL-2.0** (see `goblintools/data/palavras.LICENSE`); the rest of goblintools stays MIT.

### PDF extraction notes

- Importing `TextExtractor` applies **pypdf workarounds** once (idempotent): on older pypdf, safer `/Widths` / `space_width` handling; on pypdf 6.15+ the stock text extractor is kept (legacy monkey-patches would break RTL helpers) and only light font-width guards are applied.
- The library raises pypdf's array-based stream output limit to 120 MB so very large but legitimate content streams can still be decoded. On pypdf with the `Configuration` API (6.18+, required from 7.0) the limit is applied with `pypdf.apply_configuration` around each PDF read, in the calling thread — the legacy `MAX_ARRAY_BASED_STREAM_OUTPUT_LENGTH` constant is left untouched, since pypdf 7 refuses to open any PDF when it was changed. Older pypdf gets the limit through that constant; if it is missing (some forks), the step is skipped.
- For scanned PDFs or pages with no usable text layer, enable **`TextExtractor(ocr_handler=True)`** and install Poppler + Tesseract.
- Table extraction targets **native (digital) PDFs** with a text layer and visible table structure. Scanned pages need OCR first; table detection from scans (Textract TABLES / img2table) is not wired yet.
- **Broken font encoding (non-scanned PDFs)**: some PDFs use a font `/Encoding` with a `/Differences` array mapping character codes to non-standard glyph names, with no working `/ToUnicode` CMap. Neither pypdf nor pdfminer can recover real characters from that — the mapping genuinely isn't in the file, even though the PDF renders correctly in any viewer (rendering uses the embedded font program directly, not this metadata). The library detects the resulting garbage in three ways:
  - pypdf's raw `/143`-style glyph-name tokens and pdfminer/pdfplumber's `(cid:143)` markers;
  - a per-glyph substitution where codes land on ASCII punctuation/digits (low letter ratio);
  - a **per-glyph substitution cipher** that keeps word shape and letter/digit categories (e.g. `couvocnrónto`, `LICITAgAO`, `CaberÆ`, `R$ í47.200,04`) — flagged by the per-window rate of cipher-shaped tokens (a mid-word lowercase→UPPERCASE transition that is not two real words glued together), corroborated by a low PT-BR dictionary hit-rate. Clean prose editais sit at ~0; this class used to pass silently as "valid text". Heuristic — heavily tabular budgets and documents whose extracted text contains large non-prose sections (ad-tracking blobs, embedded XML, space-stripped tables) can also trip it; those are reported as low-confidence rather than silently trusted.

  Affected pages are retried with **pdfplumber → poppler `pdftotext`**, and **per-page OCR** only when the corruption is severe (page cipher rate well past the threshold, or unambiguous `/143`/`(cid:N)` garbage) so a false positive on a table page is not re-OCR'd. Whatever the outcome, `extract_from_file` still returns the best text it has (partially-readable content is not lost) and never replaces good text with an inferior engine's output; the result is summarised on `TextExtractor.last_extraction_report` (see below). Without an `ocr_handler`, unrecoverable pages come back as-is with a `text-layer confidence` warning logged.
- **`TextExtractor.last_extraction_report`**: after each `extract_from_file` on a **PDF**, this holds an `ExtractionReport` — `overall_status` is `clean` / `partially_recovered` / `corrupt_unrecoverable`, and `pages` lists the per-page `status` and the `engine` that produced each page (`pypdf` / `pdfplumber` / `poppler` / `ocr`). It is `None` before the first call and for inputs other than PDF, images and Office files (see *Office text coverage* below), and reflects **only the last call made by the current thread**: one `TextExtractor` can be shared across threads, and each thread reads its own report (another thread sees `None`). Downstream consumers should treat a non-`clean` status as "do not trust extracted numbers" (write `null` / needs-review rather than a confident `0`).
- **Whole-document OCR after a per-page fallback**: when the per-page OCR fallback ran and the document still trips the whole-document safety net, the full re-read reuses the pages OCR already returned and only reads the others.
- **`TextExtractor.last_extraction_reports`**: after `extract_from_folder`, a `dict` mapping each processed **PDF** (and Office file)'s relative path (same string as its `file_path_pwd` tag) to its `ExtractionReport`. Use this instead of `last_extraction_report` when processing a folder, since the single-value attribute would only reflect the last file. Files with identical content (SHA-256) are extracted once: the copies get the same text under their own tag and share the same report object.

---

### Office text coverage (DOCX, PPTX, ODT)

Office extraction does not fail when part of a document is skipped (tables, headings, text boxes): it just returns less text. To make that loss visible, every `extract_from_file` on a DOCX (including a `.doc` that is really OOXML), PPTX or ODT computes **`ExtractionReport.text_coverage`**: the share of the document's visible words (4+ characters, accent- and case-insensitive) found in the extracted text, read independently from the XML parts (`word/document.xml`, headers, footers, footnotes and endnotes; `ppt/slides/slideN.xml`; ODT `content.xml`). Hidden text stays out of the reference: tracked deletions and moves (`w:del`, `w:moveFrom`, ODT `text:tracked-changes`), field codes (`w:instrText`) and runs marked `w:vanish`.

The report is stored in `last_extraction_report` / `last_extraction_reports` with an empty `pages` list and `overall_status` `clean`. When `text_coverage` is below **`OFFICE_COVERAGE_WARN_THRESHOLD` = 0.95** (`goblintools.office_coverage`), a warning is logged (`Low text coverage ...`). The signal is advisory only: it never fails the extraction nor changes the returned text, and a file whose coverage cannot be computed (not a ZIP, no text) gets no report. The threshold was calibrated on a sample of 310 real biddings (581 Office files, 548 with a computable coverage) from the `indexador-de-editais` coverage harness: with the DOCX, PPTX and ODT fixes of 0.17.0 the lowest coverage of a correctly extracted file is 0.993, and the only file below the threshold is a real loss (an ODT saved as `.doc`, extracted as empty). With 0.16.0 the same sample has 284 files below 0.95.

## System Dependencies

### Archive Support
For complete archive format support, install these system tools (required by `patoolib`):

| OS | Command |
|----|---------|
| **Debian/Ubuntu** | `sudo apt install unrar p7zip-full p7zip-rar` |
| **Arch Linux** | `sudo pacman -S unrar p7zip` |
| **macOS** | `brew install unrar p7zip` |

### Word 97–2003 (.doc)
`.doc` files are read with [antiword](https://packages.debian.org/stable/antiword), called with UTF-8 output (`-m UTF-8.txt`), a 60 s timeout and a 64 MB output cap.

| OS | Command |
|----|---------|
| **Debian/Ubuntu** | `sudo apt install antiword` |
| **Arch Linux** | `sudo pacman -S antiword` |
| **macOS** | `brew install antiword` |

Without it, `.doc` files return no text and a single warning is logged per extractor.

### Tesseract OCR with Portuguese Support

| OS | Command |
|----|---------|
| **Debian/Ubuntu** | `sudo apt install tesseract-ocr tesseract-ocr-por` |
| **Arch Linux** | `sudo pacman -S tesseract tesseract-data-por` |
| **macOS** | `brew install tesseract tesseract-lang` |
| **Windows** | Download from [UB Mannheim](https://github.com/UB-Mannheim/tesseract/wiki) and select Portuguese during installation |

---

## Key Features

- **Broad File Support**: Extract text from 20+ document, spreadsheet, and presentation formats
- **Archive Handling**: Supports `.zip`, `.rar`, `.7z`, `.tar`, `.gz`, and 30+ more formats
- **OCR Integration**: Local Tesseract or cloud AWS Textract support
- **Text Cleaning**: `clean_text` (accent folding via unidecode, optional stopwords); `remove_text_noise` (spacing / repeated dots only, **preserves Unicode**)
- **Portuguese OCR**: Optimized for Brazilian Portuguese documents with Tesseract
- **Batch Processing**: Parallel archive extraction
- **File Management**: Comprehensive file/directory operations
- **File Path Tagging**: Automatically includes file path metadata in extracted text (relative paths for folder extraction)
- **Extensionless files**: PDFs and other types without a filename extension are detected from content
- **Robust PDF pipeline**: PyPDF workarounds, resave merge for partial failures, optional targeted OCR for stubborn pages when an OCR handler is configured
- **PDF table extraction**: Opt-in pdfplumber detection with quality filters; embed Markdown in extracted text or get structured `rows` matrices
- **Structured extraction**: Parallel `StructuredExtractor` for PDF/XLSX/CSV/DOCX → HTML `full.md` + `ok_for_items` quality gate (plain text path unchanged)
- **Quiet logs**: Optional suppression of GoblinTools warning logs via `configure()` or constructor flags

---

## Quick Start

### Basic Text Extraction

```python
from goblintools import TextExtractor

extractor = TextExtractor()
text = extractor.extract_from_file("document.pdf")
print(text[:200] + "..." if text else "No text extracted")

# Output includes file path tag:
# file_path_pwd:"document.pdf"
# [extracted text content...]
```

### From bytes (uploads, S3 objects)

```python
from goblintools import ArchiveLimits, GoblinConfig, extract_from_bytes

config = GoblinConfig(archive_limits=ArchiveLimits(max_members=40))
result = extract_from_bytes(data, "anexo.zip", config=config)

result.text            # text of every member, with file_path_pwd tags
result.reports         # {"edital.pdf": ExtractionReport, ...}
result.overall_status  # worst status: clean / partially_recovered / corrupt_unrecoverable
result.skipped         # what the limits left out, with the reason
```

### PDF table extraction

By default, PDF text is flattened (columns lost). Enable tables with `extract_tables=True` to append Markdown tables after each page’s text, or call `extract_tables_from_pdf` for structured data.

```python
from goblintools import TextExtractor, extract_pdf_tables, table_to_markdown

# 1) Embed Markdown tables in the usual str output (good for LLM / RAG)
extractor = TextExtractor(extract_tables=True)  # table_format="markdown"
text = extractor.extract_from_file("edital.pdf")
# file_path_pwd:"edital.pdf"
# ...page text...
#
# <!-- table page=26 index=0 -->
# | ITEM | DESCRIÇÃO | CÓDIGO | UND. | QUANT | VALOR . UNT. | VALOR TOTAL |
# | --- | --- | --- | --- | --- | --- | --- |
# | 1. | ... | ... | SERV | 12 | R$ 16.511,45 | R$ 198.137,40 |

# 2) Structured matrices (page is 1-based)
tables = extractor.extract_tables_from_pdf("edital.pdf")
# [{"page": 26, "index": 0, "rows": [["ITEM", ...], ["1.", ...], ...]}, ...]

# Optional page limit for large editais
tables = extractor.extract_tables_from_pdf("edital.pdf", max_pages=40)

# Helpers also importable directly
tables = extract_pdf_tables("edital.pdf")
print(table_to_markdown(tables[0]["rows"]))
```

What the pipeline does before returning tables:

- Drops likely false positives (e.g. single-column bordered text)
- Removes empty rows, collapses split headers, merges continuation lines into the previous item row

`extract_tables=False` (default) leaves PDF extraction unchanged.

Dev helper at the repo root:

```bash
python scripts/dev_extract_tables.py --max-pages 40
python scripts/dev_extract_tables.py --all-pages
```

### Structured extraction (parallel to plain text)

Use this when you need **HTML tables** and an item-quality gate (e.g. bidding item pipelines). It does **not** alter `TextExtractor.extract_from_file`.

```python
from goblintools import StructuredExtractor
# or: from goblintools.structured import StructuredExtractor

ext = StructuredExtractor()
doc = ext.extract_from_file("edital.pdf")
# doc.tables -> List[TableBlock] with rows + quality
# doc.ok_for_items -> True when at least one table looks like ITEM/DESCRIÇÃO/QTD

if doc.ok_for_items:
    md = ext.to_full_md(doc)          # prose + <table>...</table>
    ext.write_full_md(doc, "out/full.md")

# Also: .xlsx / .xlsm / .csv / .docx
docs = ext.extract_from_folder("prepared/")
```

Supported suffixes: `.pdf`, `.docx`, `.xlsx`, `.xlsm`, `.csv`. Other formats return an empty document with `ok_for_items=False`.

```bash
python scripts/dev_structured_extract.py --max-pages 40
python scripts/dev_structured_extract.py path/to/file.xlsx --write-md /tmp/out
```

### OCR-Enabled Extraction

```python
# Local OCR with Tesseract
extractor = TextExtractor(ocr_handler=True)
text = extractor.extract_from_file("scanned_document.pdf")
# Output: file_path_pwd:"scanned_document.pdf" [OCR extracted text]

# AWS Textract OCR
extractor = TextExtractor(
    ocr_handler=True,
    use_aws=True,
    aws_access_key="your-key",
    aws_secret_key="your-secret",
    aws_region="us-east-1"
)
text = extractor.extract_from_file("document.pdf")
# Output: file_path_pwd:"document.pdf" [AWS Textract extracted text]

# Temporary credentials (STS / assumed role): pass the session token too
extractor = TextExtractor(
    ocr_handler=True, use_aws=True,
    aws_access_key="ASIA...", aws_secret_key="...", aws_session_token="...",
)

# No explicit keys: let boto3 resolve them (env, profile, ECS task role).
# Opt-in — without it, use_aws=True and no keys falls back to Tesseract.
extractor = TextExtractor(ocr_handler=True, use_aws=True, use_default_aws_credentials=True)

# Standalone images (JPEG/PNG/TIFF) are OCR'd only when asked for, so callers
# that enable OCR for scanned PDFs do not start paying for every image.
extractor = TextExtractor(ocr_handler=True, ocr_images=True)
text = extractor.extract_from_file("atestado.png")
```

Textract calls are retried only on transient errors (throttling, 5xx); definitive errors (e.g. `AccessDeniedException`) are logged with their error code and the page is skipped. Pages above the 10 MB synchronous limit are re-encoded (lower JPEG quality, then smaller scale) before being sent. Credentials are never logged.

#### Self-hosted OCR endpoint (Textract-compatible)

A second OCR backend that speaks the `DetectDocumentText` protocol (for example the `ocr-api` service) can take part of the traffic, with Textract as the fallback:

```python
extractor = TextExtractor(
    ocr_handler=True, use_aws=True, use_default_aws_credentials=True,
    ocr_endpoint_url="http://ocr-api.internal:8080",
    ocr_traffic_percent=5,       # share of documents sent to the endpoint
    ocr_timeout_s=10.0,          # read timeout per page (connect timeout: 2 s)
    ocr_min_confidence=96.0,     # pages below this mean line confidence go to Textract
    ocr_coverage_check=True,     # pages whose ink lies outside the detected lines go to Textract
)
```

- **Routing is per document**: `sha256(pdf path) % 100 < ocr_traffic_percent`, so a whole document goes to the same backend and the choice is deterministic. Standalone images are routed by the hash of their pixels. With `ocr_endpoint_url` unset (the default) or `ocr_traffic_percent=0`, nothing changes.
- **One attempt per page** on the endpoint (no retries). The page goes to Textract, through the same retry path as any Textract page, when the endpoint returns a 5xx, a throttling error (`ThrottlingException`, `ProvisionedThroughputExceededException`), times out or cannot be reached, or when the page's mean line confidence (weighted by characters) is below `ocr_min_confidence`. Empty pages are accepted as they are.
- **Lines the endpoint did not detect** (`ocr_coverage_check`, default on): a page can come back with high confidence and still miss whole lines (a slightly skewed or curved scan, a photographed contract, a notarial stamp), because the detector drops them before recognition. The page goes to Textract (`fallback_low_coverage`) when, on a grayscale copy at most 1,000 px wide, at least `ocr_coverage_uncovered_alone` (0.7) of the ink lies outside the returned `LINE` boxes, or at least `ocr_coverage_uncovered` (0.35) does and at least `ocr_coverage_low_lines` (3%) of the lines have confidence below `ocr_coverage_low_confidence` (80). Pages without line geometry or without ink are not checked. On 355 measured pages (the 348-page golden set plus 13 pages reported by a client) with Textract as reference, pages losing more than 15% of the text went from 28 to 15 and the mean loss from 3.3% to 2.0%, with 16% of the pages on Textract instead of 3%.
- **Invalid input is not retried on Textract**: `InvalidParameterException`, `BadDocumentException`, `UnsupportedDocumentException` and `DocumentTooLargeException` from the endpoint put the page in `failed_pages` as `rejected:<code>`.
- **Circuit breaker per process and endpoint**: after `ocr_breaker_failures` failures (default 5) within `ocr_breaker_window_s` (60 s), every page goes straight to Textract for `ocr_breaker_open_s` (120 s); then a single probe call decides whether to close it again.
- **Counters**: `extractor.ocr_handler.ocr_backend_stats()` returns pages per backend (`pages_ocr_api`, `pages_textract`), fallbacks by reason (`fallback_low_confidence`, `fallback_low_coverage`, `fallback_server_error`, `fallback_throttled`, `fallback_timeout`, `fallback_connection`, `fallback_breaker_open`, `fallback_error`), `ocr_api_rejected` and `breaker_opens`. Each routed PDF also logs its per-document counts, never page content.
- The endpoint client signs requests with the same credentials as Textract (boto3 requires them); the endpoint may ignore the signature.
- **Shadow mode** (`ocr_shadow_rate`, a fraction from 0 to 1, default 0): a sample of the pages served by Textract (not the ones routed to the endpoint) is also sent to the endpoint in the background, only to measure. It never delays the real extraction: a bounded queue (`ocr_shadow_queue_size`, 50) and `ocr_shadow_threads` (2) background threads; a full queue drops the sample (`shadow_dropped`); one attempt, no retry, no fallback. Each sample compares the two texts with a light check (CNPJ/CPF with check digit, R$ amounts, dates and quantities present in one text and missing in the other, token F1, endpoint latency, and how many pages would fall below `ocr_min_confidence`). Aggregated counters and histograms (`shadow_*`) are in `ocr_backend_stats()` and logged every 50 samples as `OCR shadow: key=value ...`, never the text.

### Configuration Management

```python
from goblintools import GoblinConfig, OCRConfig, TextExtractor

# Create config programmatically
config = GoblinConfig(
    max_file_size=50 * 1024 * 1024,  # 50MB limit
    ocr=OCRConfig(
        use_aws=True,
        aws_access_key="your-key",
        aws_secret_key="your-secret",
        aws_region="us-west-2",
        tesseract_lang="por"  # Portuguese OCR (default)
    )
)

# Use config with extractor
extractor = TextExtractor(ocr_handler=True, config=config)

# Save config to file
config.to_file("goblin_config.json")

# Load config from file
config = GoblinConfig.from_file("goblin_config.json")
extractor = TextExtractor(ocr_handler=True, config=config)
```

**Example config file (`goblin_config.json`):**
```json
{
  "max_file_size": 52428800,
  "ocr": {
    "use_aws": false,
    "aws_access_key": null,
    "aws_secret_key": null,
    "aws_region": "us-east-1",
    "tesseract_lang": "por",
    "aws_session_token": null,
    "use_default_aws_credentials": false,
    "pdf_ocr_dpi": 200,
    "max_ocr_pages": null
  },
  "archive_limits": {
    "max_depth": 3,
    "max_members": 500,
    "max_member_bytes": 209715200,
    "max_total_bytes": 1073741824
  }
}
```

**Supported Tesseract Languages:**
- `"por"` - Portuguese (default)
- `"eng"` - English
- `"spa"` - Spanish
- `"por+eng"` - Portuguese + English (multi-language)
- See [Tesseract documentation](https://tesseract-ocr.github.io/tessdoc/Data-Files-in-different-versions.html) for more languages

### Warning logs (library-only)

GoblinTools can hide its own `warning` log lines (errors and third-party libraries such as **patool** are unchanged):

```python
import goblintools
from goblintools import TextExtractor, FileManager

goblintools.configure(suppress_warnings=True)

# Or per component:
extractor = TextExtractor(suppress_warnings=True)
file_manager = FileManager(suppress_warnings=True)
```

Passing `suppress_warnings=False` turns warnings back on. If you omit the argument on `TextExtractor()`, the current setting is left unchanged (so a prior `configure()` call still applies).

### Advanced Features

```python
# Extract from entire folder (respects max_file_size limit)
# Each file's tag uses the path RELATIVE to folder_path (stable layout after zip extract)
text = extractor.extract_from_folder("/path/to/documents")
# Example: file_path_pwd:"edital/anexo_1" ...  file_path_pwd:"anexo.pdf" ...

# Check if PDF needs OCR
if extractor.pdf_needs_ocr("document.pdf"):
    print("This PDF requires OCR processing")

# Validate installation
status = extractor.validate_installation()
print(f"Tesseract available: {status['tesseract']}")
if 'aws_textract' in status:
    print(f"AWS Textract available: {status['aws_textract']}")

# Add custom file parser
def custom_parser(file_path):
    # Your custom extraction logic
    return "extracted text"

extractor.add_parser('.custom', custom_parser)
text = extractor.extract_from_file("file.custom")
# Output: file_path_pwd:"file.custom" extracted text

# Direct OCR processing with config
from goblintools import OCRProcessor, OCRConfig

ocr_config = OCRConfig(use_aws=True, aws_access_key="key", aws_secret_key="secret")
ocr = OCRProcessor(ocr_config)
text = ocr.extract_text_from_pdf("scanned.pdf")
```

---

### File Path Tagging

All extracted text automatically includes the file path as metadata using the `file_path_pwd` tag:

```python
# Single file extraction — tag uses the path you pass in
text = extractor.extract_from_file("document.pdf")
# file_path_pwd:"document.pdf"

# Folder extraction — tag uses path relative to the folder (like inside a zip)
text = extractor.extract_from_folder("/cache/bidding_123")
# file_path_pwd:"edital/anexo_1"
# file_path_pwd:"docs/planilha.xlsx"
```

**File Path Tagging Features:**
- **Automatic tagging**: Every extracted text includes a source path in the tag
- **Folder mode**: Relative paths only (not the full `/cache/...` prefix), so tags stay stable across machines
- **Extensionless names**: Files like `anexo_1` (PDF without extension) are still parsed when content matches known types
- **Consistent format**: `file_path_pwd:"path/to/file"` prefix for easy parsing

---

Example helper script (repo root):

```bash
python scripts/extract_zip_and_text.py path/to/archive.zip [--ocr] [--suppress-warnings] [--work-dir DIR]
```

---

### Archive Extraction

```python
from goblintools import FileManager, FileValidator, ArchiveHandler

# Single archive extraction (handles nested archives); class methods work unchanged
FileManager.extract_files_recursive("archive.zip", "output_folder")

# Or construct FileManager if you need suppress_warnings=True for the session
fm = FileManager(suppress_warnings=True)
# fm.extract_files_recursive(...)  # same APIs as on the class

# Parallel batch extraction
results = FileManager.batch_extract(["file1.zip", "file2.rar"], "output_folder")
print(f"Extraction results: {results}")  # [True, False, ...]

# Batch extraction with progress tracking
def progress_callback(current, total):
    print(f"Progress: {current}/{total} ({current/total*100:.1f}%)")

results = FileManager.batch_extract(
    ["file1.zip", "file2.rar", "file3.7z"],
    "output_folder",
    progress_callback=progress_callback
)

# File validation
if FileValidator.is_archive("file.zip"):
    print("File is a supported archive")

if FileValidator.is_empty("file.txt"):
    print("File is empty")

# Direct archive handling (remove_source=True deletes archive after extraction)
ArchiveHandler.extract("archive.7z", "output")
ArchiveHandler.extract("archive.7z", "output", remove_source=False)  # Keep source

# Add custom archive format
ArchiveHandler.add_format('.custom', lambda f, d: custom_extract(f, d))

# Limits (decompression-bomb guard). Defaults are high (3 levels / 500 members /
# 200 MB per member / 1 GB total) so existing callers keep their results;
# tighten them for untrusted uploads and read what was left out.
from goblintools import ArchiveLimits, ExtractionBudget

budget = ExtractionBudget(ArchiveLimits(max_depth=3, max_members=40,
                                        max_member_bytes=25 * 1024 * 1024,
                                        max_total_bytes=80 * 1024 * 1024))
FileManager.extract_files_recursive("upload.zip", "output_folder", budget=budget)
print(budget.skipped)  # ["big.pdf: exceeds the per-member limit (...)", ...]
```

ZIP and RAR are extracted member by member and the caps are checked against the bytes actually decompressed (a lying header does not help a bomb); names with `..`, absolute paths or drive letters are skipped and symlinks are never created. Formats extracted through `patoolib` (7z, tar, ...) are checked **after** extraction — the excess never reaches the destination, but a hostile archive can still fill the temp dir while the tool runs. Archives nested deeper than `max_depth` stay closed and are listed in `budget.skipped`.

```python
# File operations with conflict resolution
FileManager.move_file("source.txt", "destination.txt")  # Auto-renames if exists
FileManager.delete_folder("temp_folder")
FileManager.move_files("folder_path")  # Flatten: relative paths → safe names (e.g. edital/arquivo.pdf → edital_arquivo.pdf); extensionless entries keep the basename
```

---

### Text Cleaning

```python
from goblintools import TextCleaner

# Default Portuguese stopwords
cleaner = TextCleaner()
raw_text = "Isso é um Teste com Acentos!"

# Basic cleaning (remove accents)
clean = cleaner.clean_text(raw_text)
# Output: "Isso e um Teste com Acentos!"

# Full cleaning (lowercase + remove stopwords)
clean = cleaner.clean_text(raw_text, lowercase=True, remove_stopwords=True)
# Output: "teste acentos"

# Custom stopwords
custom_cleaner = TextCleaner(custom_stopwords=['custom', 'words'])
clean = custom_cleaner.remove_stopwords("custom text with words")
# Output: "text with"

# Portuguese text processing example
portuguese_text = "Este é um documento em português com acentuação!"
clean_pt = cleaner.clean_text(portuguese_text, lowercase=True, remove_stopwords=True)
# Output: "documento portugues acentuacao"

# Light noise removal only (collapse whitespace, strip runs of dots) — keeps accents
noisy = "São   Paulo...  centro"
cleaner.remove_text_noise(noisy)
# Output: "São Paulo centro"
```

**`clean_text` vs `remove_text_noise`**

| | `clean_text` | `remove_text_noise` |
|---|----------------|---------------------|
| Repeated dots / extra spaces | Yes | Yes |
| Accent handling | ASCII fold (`unidecode`) | **Unchanged** (keeps ç, ã, etc.) |
| Stopwords / lowercase | Optional | No |

---

## Brazilian Portuguese Support

GoblinTools is optimized for Brazilian Portuguese users:

```python
from goblintools import TextExtractor, TextCleaner, OCRConfig

# Portuguese OCR configuration
config = OCRConfig(
    tesseract_lang="por",  # Portuguese language
    use_aws=False  # Use local Tesseract
)

# Extract Portuguese documents
extractor = TextExtractor(ocr_handler=True, config=config)
text = extractor.extract_from_file("documento_brasileiro.pdf")

# Clean Portuguese text (removes Portuguese stopwords)
cleaner = TextCleaner()  # Uses Portuguese stopwords by default
clean_text = cleaner.clean_text(
    "Este é um texto em português com acentos!",
    lowercase=True,
    remove_stopwords=True
)
print(clean_text)  # Output: "texto portugues acentos"

# Multi-language OCR (Portuguese + English)
multi_config = OCRConfig(tesseract_lang="por+eng")
extractor_multi = TextExtractor(ocr_handler=True, config=multi_config)
```

**Portuguese Features:**
- Default Portuguese stopwords (400+ words)
- Portuguese Tesseract OCR support
- Accent removal with `unidecode`
- Brazilian document format support

---

## Supported Formats

### Documents
`.pdf`, `.doc`, `.docx`, `.odt`, `.rtf`, `.txt`, `.csv`, `.xml`, `.html`

`.doc` (Word 97–2003) needs the `antiword` binary (see [System Dependencies](#system-dependencies)). A `.doc` whose content is actually RTF or DOCX is read with the matching extractor.

Files with no extension or an unknown one (for example `EDITAL` or `anexo.bin`) are recognised by content: PDF, RTF, images, ZIP, DOCX, Word 97–2003 (`.doc`) and Excel 97–2003 (`.xls`). `FileManager` copies them with the detected extension; anything else is skipped with a warning.

### Spreadsheets
`.xlsx`, `.xls`, `.ods`, `.dbf`

`.xlsx` and `.xlsm` are streamed in read-only mode, so memory stays flat even when formatting spans thousands of empty columns.

### Presentations
`.pptx`

### Images (OCR, opt-in)
`.jpg`, `.jpeg`, `.png`, `.tif`, `.tiff` (multi-page TIFF frame by frame; also detected without extension) — requires `TextExtractor(ocr_handler=True, ocr_images=True)`

### Archives
`.zip`, `.rar`, `.7z`, `.tar`, `.gz`, `.bz2`, `.iso`, `.deb`, `.rpm`, `.jar`, `.war`, `.ear`, `.cbz`, `.cbr`, `.cb7`, `.tgz`, `.txz`, `.cbt`, `.udf`, `.ace`, `.cba`, `.arj`, `.cab`, `.chm`, `.cpio`, `.dms`, `.lha`, `.lzh`, `.lzma`, `.lzo`, `.xz`, `.zst`, `.zoo`, `.adf`, `.alz`, `.arc`, `.shn`, `.rz`, `.lrz`, `.a`, `.Z`

---

## API Reference

### configure (module-level)
Import from the package: `from goblintools import configure` (or `import goblintools; goblintools.configure(...)`).

- `configure(suppress_warnings=None)` - If `True` / `False`, sets whether GoblinTools emits warning logs for the process. Omit or pass `None` for no change.

### TextExtractor
- `__init__(ocr_handler=False, use_aws=False, aws_access_key=None, aws_secret_key=None, aws_region='us-east-1', config=None, suppress_warnings=None, extract_tables=False, table_format='markdown')` - `suppress_warnings`: if `True`/`False`, updates library warning policy; if `None`, leaves current setting (e.g. from `configure()`). `extract_tables`: when `True`, detect PDF tables with pdfplumber and embed them in the text. `table_format`: currently only `"markdown"`
- `extract_from_file(file_path, display_path=None)` - Extract text from single file. Returns `str` with `file_path_pwd` tag; optional `display_path` overrides the tag path. For PDFs, images and Office files, populates `last_extraction_report`
- `extract_from_folder(folder_path)` - Extract text from all files in folder (recursively). Tags use **paths relative to** `folder_path`. Populates `last_extraction_reports` (dict keyed by relative path) for PDFs
- `last_extraction_report` / `last_extraction_reports` - `ExtractionReport` provenance for the last PDF (`extract_from_file`) / all PDFs of the last folder run (`extract_from_folder`)
- `extract_tables_from_pdf(file_path, max_pages=None)` - Return a list of `{"page", "index", "rows"}` from a PDF (does not require `extract_tables=True` on the constructor)
- `pdf_needs_ocr(pdf_path)` - Check if PDF requires OCR processing
- `add_parser(extension, parser_func)` - Add custom parser for file extension
- `validate_installation()` - Check if dependencies are properly installed

**Output Format:**
- Always returns `str` (string) with extracted text
- Each file's text is prefixed with a `file_path_pwd:"…"` tag (relative path for folder extraction)
- Multiple files are joined with blank lines between segments
- With `extract_tables=True`, Markdown tables are appended per page after markers like `<!-- table page=N index=M -->`

### Table helpers
Import from the package: `from goblintools import extract_pdf_tables, table_to_markdown, is_meaningful_table, normalize_table_rows`.

- `extract_pdf_tables(pdf_path, max_pages=None, ...)` - Detect and normalize tables; returns `[{"page", "index", "rows"}, ...]`
- `table_to_markdown(rows, header=True)` - Convert a cell matrix to a GitHub-flavored Markdown table
- `normalize_table_rows(rows)` - Drop empty rows, collapse split headers, merge continuation rows
- `is_meaningful_table(rows)` - Quality gate used to drop one-column / tiny fragments

### FileManager
- `__init__(suppress_warnings=None)` - If `True`/`False`, sets library warning suppression for the process
- `extract_files_recursive(archive_path, output_path)` - Extract archive recursively
- `batch_extract(archive_list, output_path, progress_callback=None)` - Extract multiple archives with optional progress tracking
- `move_file(source, destination)` - Move/rename file with conflict resolution and type safety
- `delete_folder(folder_path)` - Delete folder and contents
- `delete_if_empty(file_path)` - Delete file if empty
- `move_files(folder_path)` - Flatten directory structure and normalize filenames

### FileValidator
- `is_empty(file_path)` - Check if file is empty
- `is_archive(file_path)` - Check if file is a supported archive format
- `is_parseable_document(file_path)` - Known document extension (pdf, docx, …)
- `is_zip_by_magic(file_path)` - ZIP signature sniff (misnamed PDF-as-ZIP handling)
- `detect_extension_from_magic(file_path)` - Infer `.pdf`, `.rtf`, `.docx`, `.xlsx`, `.pptx` from content when the filename has no/wrong extension

### ArchiveHandler
- `extract(file_path, destination, remove_source=True)` - Extract archive with collision avoidance. When `remove_source=True` (default), deletes the archive after extraction; set to `False` to keep it.
- `add_format(extension, handler)` - Add support for new archive formats

### TextCleaner
- `__init__(custom_stopwords=None)` - Initialize with custom stopwords (defaults to Portuguese)
- `clean_text(text, lowercase=False, remove_stopwords=False)` - Normalize whitespace and dots, apply `unidecode`, optional lowercase and Portuguese stopword removal
- `remove_text_noise(text)` - Collapse repeated whitespace and strip runs of dots (`..`, `...`); **does not** transliterate accents (use when you need to keep UTF-8 as-is)
- `remove_stopwords(text)` - Remove stopwords from text

### OCRProcessor
- `__init__(config)` - Initialize OCR processor with OCRConfig
- `extract_text_from_pdf(pdf_path)` - Extract text from PDF using OCR

### GoblinConfig
- `__init__(max_file_size=104857600, ocr=None)` - Initialize configuration
- `from_file(config_path)` - Load configuration from JSON file
- `to_file(config_path)` - Save configuration to JSON file
- `default()` - Create default configuration

### OCRConfig
- `__init__(use_aws=False, aws_access_key=None, aws_secret_key=None, aws_region='us-east-1', tesseract_lang='por')` - Initialize OCR configuration
  - `tesseract_lang`: Language for Tesseract OCR (`'por'` for Portuguese, `'eng'` for English, `'por+eng'` for both)
---

## Scripts de Teste

Run tests locally with pytest:

```bash
# Activate venv first
source .venv/bin/activate  # or: .venv\Scripts\activate on Windows

# Run all tests
pytest tests/ -v

# Or
python -m pytest tests/ -v
```

---

## Estrutura do Projeto

```
goblintools/
├── goblintools/           # Package
│   ├── __init__.py
│   ├── parser.py          # TextExtractor
│   ├── table_extractor.py # PDF tables (pdfplumber)
│   ├── structured/        # StructuredExtractor (parallel API)
│   ├── file_handling.py   # FileManager, ArchiveHandler, FileValidator
│   ├── text_cleaner.py    # TextCleaner
│   ├── config.py          # GoblinConfig, OCRConfig
│   ├── log_policy.py      # configure()
│   ├── ocr_parser.py      # OCRProcessor
│   ├── bytes_api.py       # extract_from_bytes, BytesExtractionResult
│   └── retry.py           # retry_with_backoff
├── scripts/               # dev_extract_tables.py, dev_structured_extract.py, ...
├── tests/                 # Pytest tests
│   ├── conftest.py
│   ├── test_structured/
│   └── test_*.py
├── pytest.ini
├── pyproject.toml
└── requirements.txt
```

---

## Troubleshooting

### "Tesseract is not installed or it's not in your PATH"

Install Tesseract and the Portuguese language pack. See [System Dependencies](#system-dependencies) for OS-specific commands.

### "AWS credentials not found; falling back to local Tesseract OCR"

You set `use_aws=True` but did not provide `aws_access_key` and `aws_secret_key` in `OCRConfig`. The library falls back to local Tesseract. To use AWS Textract, pass credentials explicitly (plus `aws_session_token` for temporary credentials), or set `use_default_aws_credentials=True` to let boto3 use its default chain (e.g. an ECS task role).

### "No parser available for file extension"

The file format is not supported, or the file has no extension and content could not be identified. PDFs, RTF, and Office Open XML (ZIP) are sniffed automatically; use `extractor.add_parser('.ext', your_parser_func)` for other types.

### Archive extraction fails for RAR/7z

Install system tools: `unrar` and `p7zip`. See [Archive Support](#archive-support).

### Extracted PDF text is garbled — looks like `/143 /120 /108 ...` or `(cid:143)(cid:16)...`, or is readable-looking but not real words

The PDF's font maps character codes to custom glyph names with no working `/ToUnicode` CMap, so pypdf/pdfminer can't recover real characters (see [Broken font encoding](#pdf-extraction-notes) above). This includes the subtle case where the output *keeps word shape* (`couvocnrónto`, `R$ í47.200,04`) — the library now flags it via the rate of internal lowercase→UPPERCASE transitions plus a PT-BR dictionary check. It retries with **pdfplumber → poppler `pdftotext` → OCR** — pass `ocr_handler=True` (and `use_aws=True` with credentials, or install Tesseract + `tesseract-ocr-por` locally) so the fallback has somewhere to go. Without an OCR handler these pages come back unreadable; check `extractor.last_extraction_report.overall_status` (`corrupt_unrecoverable` / `partially_recovered`) and treat non-`clean` results as untrusted. There is no way to decode them from the text layer alone.

---

## Escopo e Limites

- **In scope**: Text extraction from documents, spreadsheets, presentations; optional native-PDF table extraction (pdfplumber → Markdown / row matrices); parallel `StructuredExtractor` (PDF/XLSX/CSV/DOCX → HTML `full.md` + quality); broken-text-layer detection + recovery (pdfplumber → poppler → OCR) with a per-call `ExtractionReport`; archive handling; OCR (Tesseract, AWS Textract); text cleaning (Portuguese-focused); file operations.
- **Out of scope**: Real-time streaming, document conversion to other formats, indexing/search, web scraping. OCR requires Tesseract (local) or AWS credentials (cloud). Table extraction from pure scans (Textract TABLES / img2table) is not included yet. Acting on `last_extraction_report` (e.g. writing `null` instead of a wrong value) is the consumer's responsibility.

---

## Release highlights (0.18.5)

Fixes the 0.18.4 coverage check on the page loops, which pass the page as a NumPy array: the check raised `AttributeError` and the file was left without text whenever the OCR endpoint answered. It now takes a PIL image or an array.

## Release highlights (0.18.4)

Pages the OCR endpoint read only in part now go to Textract.

- **Coverage check** (`ocr_coverage_check`, default on): after the confidence check, the page is compared with the endpoint's `LINE` boxes. When most of its ink lies outside them, or a good part does and some lines have low confidence, the page goes to Textract and counts as `fallback_low_coverage`. It catches the silent losses of skewed or curved scans, where the lines the endpoint returns are right (so the mean confidence stays above 96) and whole paragraphs are missing. Thresholds: `ocr_coverage_uncovered_alone` (0.7), `ocr_coverage_uncovered` (0.35), `ocr_coverage_low_lines` (0.03) and `ocr_coverage_low_confidence` (80). `TextExtractor(ocr_coverage_check=False)` turns it off.

## Release highlights (0.18.3)

The ``OCR backends for document: ...`` log line now accounts for every OCR page, so its totals can be reconciled with the OCR API and Textract request counts.

- **Counted per document on the calling thread**: the line reports only the pages of its own document. Before, it was the difference of a process-wide counter, so documents processed in parallel threads (one ``TextExtractor`` shared by several workers) added each other's pages to their lines.
- **Standalone images and selected pages**: ``extract_text_from_image`` and ``extract_text_from_pdf_page_indices`` (the per-page fallback for pages PyPDF could not read or with a broken text layer) also log the line when the document is routed to the OCR API.
- **``breaker_opens`` left out of the line**: opening the circuit breaker is a process-wide event, not a document's; ``ocr_backend_stats()`` still reports it.

## Release highlights (0.18.2)

Fewer false alarms of a broken text layer, so legitimate pages are not sent to OCR. On four samples of production PDFs that raised the alarm (341 files, distinct editais in each sample), OCR went from 7,211 pages to 795; every remaining page is a real case (glyph names, punctuation or control-character substitution, shifted-font cipher, poor or mirrored embedded OCR, a scanned page without text), and no page that 0.18.1 left alone is sent now. The rejected alarms were bid logs, price, unit, budget-code and traffic tables, summaries and separators, signature blocks, e-mail printouts, wrapped marketplace links, keyboard drawings, equations, CAD drawings and all-caps text with lowercase accents.

- **Never more alarms than 0.18.1**: the cipher score is the lower of the old and the new normalization, the cipher test must pass on both, and the fragmentation test keeps the old normalization, so every change below can only remove an alarm.
- **Letter density ignores structured content**: leaders and separators (``....``, ``____``, ``-:-:-``), well-formed numbers (dates, times, CNPJ/CPF, money, percentages, coordinates), digit-dominated codes (``(00246).02.021.001``, ``608A605A``) and pictographs are discounted, and what is left is judged on its distinct tokens, so a table repeating ``L/(>1000)`` collapses while substitution garbage does not. Glyph names (``/12``) are never discounted, and a page with no text at all still counts.
- **Cipher score ignores encoded runs and technical tokens**: base64/hash runs, URLs (also without a scheme, with query strings, or wrapped over several lines) and Unicode mathematical letters are removed; an all-caps word whose only lowercase letters are accented (``SEGURANçA``) and a chain of three or more title-case segments (``SysRqScreenPrint``) are not cipher tokens.
- **Whitespace fragmentation needs varied lone lowercase letters**: at least 8% of the alphabetic runs must be single lowercase letters, with at least 6 distinct ones (fragmented prose has 18-25), so code lists and repeated units (``100 m``) do not count.
- **Blank pages without images are not sent to OCR**: a whitespace-only page goes to OCR only when it may hold an image (any XObject or inline image).
- **Symbol-font text is decoded without OCR**: a page whose characters sit in U+F020-U+F0FF is shifted back and kept when the result reads as text.
- **Whole-document OCR needs the alarm on the whole text and on the pages not recovered one by one**: pages the per-page path already replaced no longer trigger a full re-read of an otherwise clean PDF. A document with no meaningful text is still re-read in full.

## Release highlights (0.18.1)

Less OCR for the same text. The extracted text does not change.

- **Identical files in a folder are read once**: `extract_from_folder` hashes each file (SHA-256) and, for a file with the same content as one already read, reuses its text under its own `file_path_pwd` tag and shares its `ExtractionReport`. An edital with the same 1,175-page scanned PDF attached three times went to OCR three times.
- **Whole-document OCR reuses the pages the per-page fallback already read**: when a PDF first sends its broken pages to OCR and then trips the whole-document safety net, those pages are neither rasterized nor sent to OCR again (`extract_text_from_pdf(..., known={page: text})`). The same edital spent 134 extra OCR pages per copy before the full re-read.

## Release highlights (0.18.0)

A second OCR backend that speaks the Textract `DetectDocumentText` protocol (the self-hosted `ocr-api` service) can now serve part of the OCR traffic, with Textract as the fallback. Nothing changes unless `ocr_endpoint_url` is set. See *Self-hosted OCR endpoint (Textract-compatible)* under OCR-Enabled Extraction.

- **Per-document routing**: `ocr_traffic_percent` sends a deterministic share of documents (by hash of the PDF path) to the endpoint, so a whole document uses the same backend.
- **Per-page fallback to Textract** on endpoint 5xx, throttling, timeout or connection errors, and when the page's mean line confidence is below `ocr_min_confidence` (default 96, the hybrid rule validated on a 348-page golden set: about 5% of pages go to Textract and entity recall matches Textract's). Invalid input from the endpoint is not retried on Textract and goes to `failed_pages`.
- **Circuit breaker per process and endpoint**: after repeated failures every page goes straight to Textract for a while, then a single probe decides whether to close it.
- **Shadow mode** (`ocr_shadow_rate`): a sample of Textract pages is also sent to the endpoint in the background to compare entities, token F1, latency and confidence, never delaying the real extraction and never logging page text.
- **Counters**: `ocr_backend_stats()` reports pages per backend, fallbacks by reason, rejections, breaker openings and shadow metrics.

## Release highlights (0.17.1)

Lower peak memory and less repeated parsing on PDFs with broken text layers or oversized content streams. Measured on six real bidding packages (OCR stubbed, same container image as production), with byte-identical extracted text on all six: the worst package went from 4,917 MB to 259 MB peak, three packages extracted concurrently went from 5,902 MB to 1,331 MB, and the total time of the six went from about 19 to 9 minutes.

- **pdfplumber pages closed in the broken-text-layer recovery**: the recovery that tries pdfplumber before OCR kept every parsed page cached until the file closed, so memory grew with the page count (a 923-page notice with 443 broken pages used 3.4 GB in this step alone). Each page is now closed after its text is read; the recovered text is unchanged.
- **No repeated parsing after a pypdf limit**: a page whose content stream exceeds a pypdf limit (`LimitReachedError`, e.g. CAD drawings with tens of MB of operators) was parsed again in layout mode and with the legacy API, and once more on a resaved copy, before falling back to OCR. The first `LimitReachedError` now ends pypdf's attempts on that page, and the resaved-copy retry is skipped when every failed page hit such a limit (`PyPDF resave skipped for <file>: N page(s) hit a pypdf limit (LimitReachedError)`). Those pages still go to the OCR fallback, so the output is the same.
- **Memory measurement script**: `scripts/measure_memory.py` measures peak RSS, time, allocation sites and the text hash per file (each in a fresh subprocess, OCR stubbed), plus a concurrent mode that reproduces several extractions in one process.
- **Peak-memory regression test**: the suite checks that pdfplumber recovery memory does not grow with the page count.

## Release highlights (0.17.0)

Office documents no longer lose text silently. Measured on a sample of 310 real bidding packages (581 Office files) against 0.16.1: DOCX word coverage went from 88.1% to 99.95% (table words from 34% to 99.99%), files below 95% coverage from 275 to 0, and empty extractions from 9 to 1 (a Word lock file); `.doc` coverage went from 73% to 100% and ODT from 98.6% to 100%, with no file losing words.

- **DOCX read in document order, tables included**: the extractor used to read only top-level paragraphs, so tables (often the whole item list of a bidding notice), nested tables, headers, footers, footnotes, endnotes, text boxes and content controls were dropped. The document body is now walked in order: each table row becomes one line with cells joined by ` | ` (merged cells written once, empty cells skipped), text boxes follow their anchor paragraph, and headers/footers (written once) and notes come after the body. Tracked deletions, moves and field codes stay out. Nesting deeper than 32 levels is skipped with a warning, and an unreadable note part is skipped without losing the rest.
- **DOCX packages that python-docx cannot open**: a relationship to a missing part (for example an `hdphoto` image with `Target="NULL"`, or a footer that is not in the ZIP) made `docx.Document()` raise and the whole document came out empty. The extractor now falls back to reading `word/document.xml` directly with the same walker, resolving headers, footers and notes only when the part exists, and logs a warning. About 1% of the sampled packages had such a file.
- **PPTX tables and grouped shapes**: tables are written one row per line with ` | ` between cells, and shapes inside groups (and groups inside groups, up to 32 levels) are read in slide order.
- **ODT headings**: `text:h` headings (section, lot and annex titles) were skipped; they are now read together with paragraphs in document order. Documents without headings produce byte-for-byte the same text.
- **ODT saved with another extension**: ODF content is detected by its `mimetype` member (`.odt` / `.ods`), so an ODT saved as `.doc`, or without an extension, reaches the ODT extractor instead of returning empty text.
- **ODS cell text**: text inside `text:span` and links (`text:a`) was dropped and `text:s` spaces glued words together; cells now keep their full text.
- **RTF with raw 8-bit text**: an RTF file with accented characters written as raw cp1252 bytes (instead of `\'xx` escapes) raised a decoding error and returned empty text. Files are now read as bytes, tried as UTF-8 first and then decoded with the declared `\ansicpgN` code page (default cp1252).
- **DBF encoding and memo files**: a DBF without a declared code page is decoded as cp1252, undecodable bytes are replaced instead of failing the whole file, and a missing `.dbt`/`.fpt` memo file no longer prevents reading the other fields.
- **XLS dates and numbers**: date cells come out as `DD/MM/YYYY` (with `HH:MM` when there is a time) instead of Excel serial numbers, zero is kept, and integers are written without `.0`.
- **Office text coverage signal**: `ExtractionReport.text_coverage` records, for DOCX, PPTX and ODT, the share of the document's visible words found in the extracted text, and a warning is logged below 0.95 (see *Office text coverage*). Office files therefore now get an `ExtractionReport` in `last_extraction_report` / `last_extraction_reports` (empty `pages`, `overall_status` `clean`). Advisory only: the extracted text is unchanged.
- **OCR log reports the pages actually sent to OCR**: after a per-page OCR fallback (or glyph-garbage recovery) a PDF read as `clean` logged `scanned PDF re-read end to end via OCR (N page(s))` with the total page count, as if the whole document had gone through OCR (and Textract billing). The message is now `OCR recovered K of N page(s)`, where K counts the pages re-read by OCR. The whole-document OCR path keeps the `re-read end to end` message. Log-only change: extraction output, `ExtractionReport` and statuses are unchanged.

## Release highlights (0.16.1)

- **XLSX/XLSM read in read-only mode**: the plain-text extractor used to load the whole workbook, building one styled cell object for every formatted cell, even empty ones. A 7.4 MB cost spreadsheet whose formatting spanned about 16,000 columns took 5.3 GB of RAM and killed a 4 GB worker. It is now streamed with `read_only=True`, the declared sheet dimension is reset so a wrong `<dimension>` tag cannot truncate the text, and the workbook is always closed. The same file peaks at about 120 MB, and the text is byte-for-byte identical.

## Release highlights (0.16.0)

- **Word 97–2003 `.doc` support**: `.doc` files used to return empty text ("No parser available"), so a bidding notice shipped only as `.doc` produced no content. They are now read with the `antiword` binary, with UTF-8 output so Portuguese accents survive, a 60 s timeout and a 64 MB output cap; a failure, timeout or oversized output returns empty text with a warning instead of raising. A `.doc` whose content is actually RTF or DOCX (a common rename) is routed by content to the RTF or DOCX extractor. Without `antiword` on `PATH`, `.doc` files return empty text and a single warning is logged per extractor. `.doc` is also a parseable document for `FileManager` now, so it is copied out of archives like `.docx`.
- **Files without a known extension are no longer dropped**: `FileManager.extract_files_recursive` only checked the content of a file with an archive extension, so a PDF saved without extension (or as `.bin`) returned `False` silently and never reached the extractor. Content detection now applies to any file without a known document extension: PDF, RTF and images are copied with the detected extension, a ZIP is opened by its signature even where `patool` cannot identify it (it relies on the `file` command, missing from slim container images), DOCX keeps working, and Word/Excel 97–2003 (OLE2) files are told apart by their internal streams (read with `xlrd`, already a dependency) and copied as `.doc` or `.xls`. A file whose type cannot be recognised is still skipped, now with a warning. Files with a known extension follow the same path as before.

## Release highlights (0.15.2)

- **Works with pypdf 7**: goblintools changed the legacy `pypdf.filters.MAX_ARRAY_BASED_STREAM_OUTPUT_LENGTH` on import, and pypdf 7.0 raises `DeprecationError` on every `PdfReader` when that constant differs from its default, so **every PDF failed to open** (empty text, `Failed to open PDF ... MAX_ARRAY_BASED_STREAM_OUTPUT_LENGTH is deprecated and was removed in pypdf 7.0.0`). On pypdf with the `Configuration` API the 120 MB stream cap is now applied per PDF read with `pypdf.apply_configuration`, which also reaches worker threads (they start from pypdf's default context); older pypdf keeps the legacy constant. pypdf is now declared as `>=6.15.0,<8`. Projects that pinned `pypdf<7` to work around it can drop the pin.

## Release highlights (0.15.1)

- **Extraction results are now per thread**: `TextExtractor.last_extraction_report`, `TextExtractor.last_extraction_reports` and `OCRProcessor.last_failed_pages` are stored per thread, so one extractor shared by several worker threads no longer mixes up reports or failed OCR pages between documents; each thread reads the result of its own last call. The extractor, the OCR processor and the Textract client (with its adaptive rate limiter) are still shared. Both classes remain picklable (the per-thread state is not pickled and starts empty after unpickling), so local Tesseract OCR with `multiprocessing` is unaffected. **Behaviour change**: reading these attributes from a thread other than the one that ran the extraction now returns `None` / `{}` instead of the other thread's result.

## Release highlights (0.15.0)

- **Pages lost to OCR are now reported instead of silently becoming empty text**: when OCR fails on a page, `PageExtraction.ocr_error` records why and `ExtractionReport.failed_ocr_pages` lists the 0-based indices of those pages (also available per file in `last_extraction_reports` after `extract_from_folder`). The reasons are `throttled` (Textract stayed unavailable until `textract_max_wait_s`), `rejected:<ErrorCode>` (Textract refused the page, e.g. `rejected:InvalidParameterException`), `too_large` (the page did not fit the synchronous 10 MB limit even after downscaling), `rasterize` (the page could not be converted to an image) and `error` (any other failure). A page that OCR read successfully but found no text on is not a failure. `OCRProcessor.last_failed_pages` exposes the same `{page_index: reason}` map for the last OCR call. **Behaviour change**: a scanned PDF re-read by whole-document OCR is no longer reported as `clean` when some of its pages failed OCR; those pages are `corrupt_unrecoverable` (engine `""`) and `overall_status` becomes `partially_recovered` or `corrupt_unrecoverable`. The extracted text is unchanged. Like `last_extraction_report`, `last_failed_pages` reflects only the last call on the instance, so do not share an extractor across threads if you rely on it.

## Release highlights (0.14.0)

- **Textract throttling no longer drops pages after ~3.5 s**: `DetectDocumentText` calls now go through botocore's adaptive client-side rate limiter (`retries={'mode': 'adaptive', 'total_max_attempts': 1}`), so each client slows down when Textract throttles and ramps up again when it stops, and goblintools retries transient errors with exponential backoff and full jitter until a per-page deadline instead of three fixed attempts. The deadline is `OCRConfig.textract_max_wait_s` (default 30 s; `0` means a single attempt). **Behaviour change**: under sustained throttling a page can now take up to the deadline before it is skipped (previously ~3.5 s). There is still a single retry layer (botocore does not retry on its own). In a local simulation with a 25 req/s quota and 100 concurrent clients (`scripts/dev_textract_throttle_sim.py`), dropped pages went from 51% with the previous policy to 0.7%.

## Release highlights (0.13.4)

- **Works with pypdf 6.20+**: pypdf 6.20 moved `Font` from `pypdf._font` to `pypdf.generic._font`, so `import goblintools` failed with `ModuleNotFoundError: No module named 'pypdf._font'` on any install that resolved pypdf 6.20 or newer. The pypdf workarounds now import `Font` from either location. Projects that pinned `pypdf<6.20` to work around it can drop the pin.

## Release highlights (0.13.3)

- **Table extraction skips huge drawing pages**: `extract_pdf_tables` (and `StructuredExtractor` on PDFs) skips pages whose decoded content stream is larger than `max_page_content_bytes` (default `DEFAULT_MAX_PAGE_CONTENT_BYTES`, 10 MB), with a warning, before pdfplumber parses them. These are large-format vector drawings (CAD sheets) where pdfminer builds one object per stroke: a single 34–41 MB page needed more than 4 GB, while pages up to 10 MB peak below ~0.8 GB. Text extraction of those pages is unchanged. Pass `max_page_content_bytes=None` to disable the limit.

## Release highlights (0.13.2)

- **Flat memory on long PDFs in table extraction**: `extract_pdf_tables` (and `StructuredExtractor` on PDFs) now closes each pdfplumber page as soon as it is processed, also when the page fails. pdfplumber kept every page's parsed objects until the file closed, so memory grew with page count: a 23-page PDF with dense vector drawings peaked at ~3.5 GB and a 797-page one exceeded 4 GB; both now stay around 0.4 GB. Extracted tables are unchanged.

## Release highlights (0.13.1)

- **Office files are documents, not archives**: `.docx .xlsx .xlsm .pptx .odt .ods` are ZIP containers, so `FileManager.extract_files_recursive` (and `extract_from_bytes`) used to explode them and feed their internal XML (`docProps`, styles, `Normal.dotm`…) to the parsers — the document text came back mixed with metadata. They are now copied whole, also when found inside an archive or saved with the wrong extension (`.zip`/`.pdf`/none, detected by content). **Behaviour change**: callers that extracted folders with Office files now get the parsed document text instead of raw XML parts.
- **Deterministic folder order**: `extract_from_folder` walks directories and files in sorted order, so the combined text (and `last_extraction_reports`) no longer depends on the filesystem.

## Release highlights (0.13.0)

- **Local OCR is an optional extra**: `opencv-python-headless`, `scipy` and `pytesseract` moved from the required dependencies to `goblintools[local-ocr]` and are imported only on the Tesseract path. A default install is ~300 MB lighter — relevant for Docker images that only use Textract. **Breaking for Tesseract users**: install `goblintools[local-ocr]`; without it the local path warns and returns empty text instead of failing.
- **Textract no longer needs OpenCV**: pages (and `StructuredExtractor` Textract TABLES) are JPEG-encoded with Pillow, same quality/scale steps and 10 MB limit as before.

## Release highlights (0.12.1)

- **PDF OCR rasterizes one page at a time**: `convert_from_path` used to turn the whole document into images at once (~12 MB per A4 page at 200 dpi — a 100-page scan went past 1 GB and killed the worker). Pages are now converted and OCR'd one by one (Tesseract keeps its parallelism, one batch of `cpu_count` pages at a time). New `OCRConfig.pdf_ocr_dpi` (default 200, pdf2image's own default) and `OCRConfig.max_ocr_pages` (default `None`, every page OCR'd) keep existing results unchanged; set e.g. `pdf_ocr_dpi=150, max_ocr_pages=100` to bound cost on huge scans (pages beyond the cap are skipped and logged). A 50-page scan now peaks at one page image (~12 MB at 150 dpi) instead of all pages at once (~330 MB).
- **Single retry layer for Textract**: the Textract client is built with `retries={"total_max_attempts": 1}`, `connect_timeout=10`, `read_timeout=60`, so botocore's own retries no longer multiply goblintools' transient-error retries under throttling.

## Release highlights (0.12.0)

- **Textract with temporary or role credentials**: `OCRConfig` / `TextExtractor` accept `aws_session_token`, and the opt-in `use_default_aws_credentials=True` lets boto3 resolve credentials itself (env, profile, ECS task role) instead of silently falling back to Tesseract. Previously temporary credentials failed on every call and the failure was swallowed.
- **Textract retries that actually retry**: the old decorator wrapped a function that already swallowed every exception, so it never fired. Now only transient errors (throttling, 5xx) are retried; definitive errors are logged with their code and not repeated. Pages above the 10 MB synchronous limit are re-encoded to fit. Credentials never reach the logs.
- **Standalone image OCR (opt-in)**: `.jpg/.jpeg/.png/.tif/.tiff` (and extensionless JPEG/PNG/TIFF by magic bytes) with `TextExtractor(ocr_handler=True, ocr_images=True)`; one `ExtractionReport` page per frame, capped at 100 frames. Images are now copied by `FileManager` like other documents; without `ocr_images` they stay empty, as before.
- **Archive limits**: `ArchiveLimits` / `ExtractionBudget` cap depth, member count, per-member and total bytes across nested archives. ZIP/RAR are streamed member by member counting real bytes, with zip-slip protection; patool formats are trimmed after extraction and symlinks dropped. High defaults keep existing results unchanged. `ArchiveHandler.extract`, `extract_zip` and `FileManager.extract_files_recursive` gain optional `limits` / `budget`.
- **`extract_from_bytes(data, filename)`**: one call from in-memory bytes to `BytesExtractionResult(text, reports, skipped)` with `overall_status`; archives expanded under `config.archive_limits`; a fresh extractor per call (thread-safe); never raises.

## Release highlights (0.10.2)

- **No-space extraction no longer reads as a cipher**: a PDF text layer that drops the spaces between words concatenates a whole clause into one CamelCase token (`NotadaPropostaFinanceira`, `ModelodeProposta`, `TenhamcontrariadoaLegislacao`) — the first internal capital tripped `_is_cipher_token` and flagged perfectly good Portuguese as corrupt. New `_looks_like_glued_words` decomposes such tokens at the lowercase→UPPERCASE boundaries and, if they split into ≥2 word-shaped runs (plausible Portuguese onset, healthy vowel ratio, no 5+ consonant run, no mid-word capital accented vowel), treats them as layout — not a per-glyph cipher. Wordlist-free by design: the embedded list lacks common inflected forms (`proposta`, `anexo`, `financeira`). Verified on production editais 19332563 / 19323311 / 19331819 (now clean) with every known-corrupt document still detected.
- **Detector ignores URL slugs**: the substitution-cipher heuristic now NFKC-folds its input (`ﬁ`→`fi`, `²`→`2`, `º`→`o`) and strips `http(s)://…` / `www.…` before tokenizing, so a Banco de Preços receipt whose noise lives inside a `?token=v6iHJuY…` query string (bidding 19332500) no longer flags. `TextExtractor` output for clean PDFs is unchanged — normalization applies only to the text the detector inspects.
- **`ExtractionReport` reports a fully OCR-recovered scan as `clean`**: when every flagged page was re-read end to end by OCR and none stayed `corrupt_unrecoverable`, `overall_status` is now `clean` instead of `partially_recovered` (`used_ocr` still records that OCR ran, and a single `INFO` log notes it). Removes the bulk of the low-value `partially_recovered` warnings on plain scanned documents. **Behaviour change**: consumers keying on `overall_status == "partially_recovered"` for scanned PDFs should check `used_ocr` instead.

## Release highlights (0.10.1)

- **Fewer substitution-cipher false positives**: engineering / Petrobras tenders tripped the heuristic on CamelCase alloy codes (`ENiCrFe`, `ERNiCrMo`) and on repeated jargon / brand names (`AltoQi`) in BOQ reference columns. The detector now (a) excludes `E`/`ER`-prefixed alloy designations, and (b) skips any sliding window whose "cipher-shaped" tokens are dominated by a few verbatim repeats — a real per-glyph cipher never emits the same token twice. Production flag rate on random editais dropped from ~3% to ~1%, with clean-prose editais still at ~0 and every known-corrupt document still detected.

## Release highlights (0.10.0)

- **Per-glyph substitution cipher detection**: a broken font `/Differences` map can produce text that keeps word shape and letter/digit categories (`EÍesentadas`, `couvocnrónto`, `R$ í47.200,04`, `Lei nº 14.í33`) — so `_has_meaningful_text` and `_looks_like_encoded_glyphs` both passed and the garbage was indexed as valid. New `_looks_like_substitution_cipher` flags it via the sliding-window rate of internal lowercase→UPPERCASE transitions (a 119-doc clean corpus peaked at 0.0025; corrupted docs run 0.05–0.28), corroborated by a low hit-rate against an **embedded PT-BR wordlist** (`goblintools/data/palavras.txt.gz`, MPL-2.0).
- **Recovery chain gains poppler**: broken pages are now retried **pdfplumber → poppler `pdftotext` → per-page OCR** (poppler via the `pdftotext` binary — no new Python build dependency; skipped with a warning if absent).
- **`TextExtractor.last_extraction_report`** (single file) / **`last_extraction_reports`** (dict, after `extract_from_folder`): an `ExtractionReport` records `overall_status` (`clean` / `partially_recovered` / `corrupt_unrecoverable`) and per-page `status` + `engine`. `extract_from_file` still returns `str` and its output for clean PDFs is unchanged; downstream consumers can now distinguish "trustworthy text" from "recovered / still corrupt" instead of silently storing wrong numbers.
- **Whole-document safety net** also triggers on a whole-document substitution cipher (previously only blank text or `/143`/`(cid:N)` garbage).

### Earlier (0.9.3)

- **Broken font encoding detection**: PDFs whose font `/Encoding /Differences` maps to non-standard glyph names with no `/ToUnicode` CMap used to silently pass through as "successfully extracted" garbage (pypdf's raw `/143`-style tokens counted as meaningful text). `_looks_like_encoded_glyphs` heuristic catches this — plus pdfminer's `(cid:143)` notation and a substitution-cipher variant (codes mapped into ASCII punctuation/digits, detectable via overall letter density) — and retries affected pages with pdfplumber, then per-page OCR when `ocr_handler` is configured.
- **OCR fallback no longer gated on `has_images`**: the whole-document OCR fallback used to only trigger when pypdf found an `/Image` XObject on the page. Broken font encoding has nothing to do with embedded images (it affects native, non-scanned text), so the gate was dropped — OCR now triggers on any unreadable extraction result, image or not.

### Earlier (0.8.0)

- **StructuredExtractor**: New parallel API (`goblintools.structured`) for item-oriented tables from PDF, XLSX/XLSM, CSV, and DOCX. Renders MinerU-compatible HTML `<table>` `full.md` and exposes `ok_for_items` quality gate. Does **not** change `TextExtractor` defaults or plain-text output.
- **Quality**: Footer/note row drop, light cell cleanup, itemish header detection (ITEM/DESCRIÇÃO/QTD), qty/value parse rates.

### Earlier (0.7.8)

- **PDF tables**: Opt-in `TextExtractor(extract_tables=True)` embeds Markdown tables in extracted text; `extract_tables_from_pdf` / `extract_pdf_tables` return structured `rows`. Quality filters drop single-column text boxes; headers and continuation rows are normalized.
- **Dependency**: `pdfplumber` declared for table detection on native PDFs.

### Earlier (0.7.6)

- **PyPDF reliability**: Runtime fixes for `IndirectObject` font metrics and related `extract_text()` failures on real-world editais; compatible with pypdf versions that omit `MAX_ARRAY_BASED_STREAM_OUTPUT_LENGTH` on `pypdf.filters`.
- **PDF extraction flow**: Read original PDF first, merge with an internal resave when needed, try multiple extraction modes, optional per-page OCR for gaps when `ocr_handler=True`.
- **Python**: Minimum version remains 3.9; `pypdf>=6.15.0` is required.

---

## License

MIT License
