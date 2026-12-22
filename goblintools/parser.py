import dataclasses
import codecs
import csv
import datetime
import hashlib
import logging
import os
import posixpath
import re
import shutil
import subprocess
import unicodedata
import zipfile
from collections import Counter
from typing import Callable, Dict, List, Optional, Set, Tuple
from pathlib import Path
import xml.etree.ElementTree as ET
from bs4 import BeautifulSoup
from striprtf.striprtf import rtf_to_text
from dbfread import DBF
from pptx import Presentation
from pptx.shapes.group import GroupShape
from pypdf import PdfReader, PdfWriter
from pypdf.errors import LimitReachedError
from pypdf.generic import IndirectObject

from goblintools.pypdf_workarounds import apply_pypdf_extraction_workarounds, with_relaxed_pypdf_limits

apply_pypdf_extraction_workarounds()
import openpyxl
import xlrd
from odf import teletype
from odf.namespaces import TEXTNS
from odf.opendocument import load
from odf.text import P
import docx
from docx.opc.constants import RELATIONSHIP_TYPE as RT
from docx.oxml import parse_xml
from lxml.etree import XMLSyntaxError
from PIL import Image, ImageSequence
from goblintools.ocr_parser import OCRProcessor
from goblintools.thread_state import ThreadLocalAttribute, ThreadLocalStateMixin
from goblintools.config import GoblinConfig, OCRConfig
from goblintools.log_policy import _set_suppress_warnings, log_warning
from goblintools.file_handling import FileValidator
from goblintools.office_coverage import OFFICE_COVERAGE_WARN_THRESHOLD, text_coverage
from goblintools.ptbr_words import dict_hit_rate, is_probably_portuguese
from goblintools.extraction_report import (
    CLEAN,
    CORRUPT_UNRECOVERABLE,
    RECOVERED,
    ExtractionReport,
    PageExtraction,
)
from goblintools.table_extractor import (
    extract_pdf_tables,
    format_tables_for_page,
    tables_by_page,
)

logger = logging.getLogger(__name__)

_ODT_TEXT_BLOCKS = frozenset({(TEXTNS, "p"), (TEXTNS, "h")})


def _odt_text_blocks(doc):
    roots = [doc.body] + [node for node in doc.topnode.childNodes if node is not doc.body]
    stack = list(reversed(roots))
    while stack:
        node = stack.pop()
        if node.nodeType != node.ELEMENT_NODE:
            continue
        if node.qname in _ODT_TEXT_BLOCKS:
            yield node
        stack.extend(reversed(node.childNodes))

_OFFICE_COVERAGE_EXTENSIONS = frozenset({".docx", ".doc", ".pptx", ".odt"})


_RTF_CODE_PAGE = re.compile(rb"\\ansicpg(\d+)")


def _rtf_source_text(raw: bytes) -> str:
    try:
        return raw.decode("utf-8")
    except UnicodeDecodeError:
        pass
    match = _RTF_CODE_PAGE.search(raw[:4096])
    encoding = f"cp{match.group(1).decode()}" if match else "cp1252"
    try:
        codecs.lookup(encoding)
    except LookupError:
        encoding = "cp1252"
    return raw.decode(encoding, errors="replace")

_DBF_LANGUAGE_DRIVER_OFFSET = 29


def _dbf_declares_code_page(file_path: str) -> bool:
    with open(file_path, "rb") as file:
        file.seek(_DBF_LANGUAGE_DRIVER_OFFSET)
        return file.read(1) not in (b"", b"\x00")


def _xls_cell_text(cell, datemode: int) -> Optional[str]:
    value = cell.value
    if cell.ctype == xlrd.XL_CELL_DATE:
        try:
            moment = xlrd.xldate.xldate_as_datetime(value, datemode)
        except (xlrd.xldate.XLDateError, ValueError, OverflowError):
            return str(value)
        if value < 1:
            return moment.strftime("%H:%M")
        if moment.time() == datetime.time(0, 0):
            return moment.strftime("%d/%m/%Y")
        return moment.strftime("%d/%m/%Y %H:%M")
    if cell.ctype == xlrd.XL_CELL_NUMBER:
        return str(int(value)) if float(value).is_integer() else str(value)
    if value and not str(value).startswith('='):
        return str(value)
    return None

def _has_meaningful_text(text: str) -> bool:
    """True if *text* has at least one letter, number, punctuation, symbol, or mark.

    Corrupt or blank PDFs often yield only whitespace, zero-width spaces (U+200B), or
    other format/control characters that survive :meth:`str.strip` but carry no content.
    """
    for ch in text:
        cat = unicodedata.category(ch)
        if cat[0] in ("L", "N", "P", "S", "M"):
            return True
    return False


_GLYPH_NAME_TOKEN_RE = re.compile(r"^/[A-Za-z]{0,4}\d{1,5}$")
_CID_TOKEN_RE = re.compile(r"\(cid:\d+\)")


_LEADER_RE = re.compile(r"[.\u2026_\-\u2013\u2014=\u00b7*:~]{3,}|(?:[.\u00b7] ?){3,}")
_COORDINATE_RE = re.compile(
    r"(?<!\S)-?\d{1,3}(?:[.,]\d+)?\u00b0(?:\s?\d{1,2}(?:[.,]\d+)?['\u2032])?"
    r"(?:\s?\d{1,2}(?:[.,]\d+)?[\"\u2033])?[NSEWOL]?(?!\S)"
    r"|(?<!\S)\d+(?:[.,]\d+)?[\"\u2033][NSEWOL](?!\S)"
)
_STRUCTURED_TOKEN_RE = re.compile(
    r"(?<!\S)[(\[]?(?:R\$|US\$)?[+\-\u2010\u2013\u2212]?"
    r"[0-9A-Z]*[0-9][0-9A-Z]*(?:[.,:/\-\u2010\u2013][0-9A-Z]+)*[%\u00ba\u00aa]?[)\]]?[.,;:]?(?!\S)"
)
_LONE_MARK_RE = re.compile(r"(?<!\S)(?:R\$|US\$|%|[|/:;,.\-\u2013\u2014()\[\]#\u00ba\u00aa])(?!\S)")


_NUMERIC_CODE_RE = re.compile(r"(?<!\S)[0-9A-Z.,:/\-\u2010\u2013\u2212()\[\]%\u00ba\u00aa$]+(?!\S)")


def _drop_numeric_code(match: "re.Match[str]") -> str:
    token = match.group(0)
    if _GLYPH_NAME_TOKEN_RE.match(token):
        return token
    digits = sum(c.isdigit() for c in token)
    letters = sum(c.isalpha() for c in token)
    return " " if digits and digits >= letters else token


def _strip_structured_content(text: str) -> str:
    text = _LEADER_RE.sub(" ", text)
    text = _COORDINATE_RE.sub(" ", text)
    text = "".join(" " if unicodedata.category(c) == "So" else c for c in text)
    text = _STRUCTURED_TOKEN_RE.sub(" ", text)
    text = _NUMERIC_CODE_RE.sub(_drop_numeric_code, text)
    return _LONE_MARK_RE.sub(" ", text)


def _letter_ratio(text: str) -> float:
    """Fraction of non-whitespace characters in *text* that are letters (any script)."""
    non_space = [c for c in text if not c.isspace()]
    if not non_space:
        return 0.0
    return sum(1 for c in non_space if c.isalpha()) / len(non_space)


def _looks_like_encoded_glyphs(
    text: str,
    *,
    min_tokens: int = 8,
    ratio_threshold: float = 0.4,
    min_len: int = 40,
    cid_char_ratio_threshold: float = 0.3,
    min_letter_ratio: float = 0.3,
) -> bool:
    """True if *text* looks like an undecoded/garbled PDF text layer rather than
    real extracted content.

    Covers three concrete failure modes seen in practice, all stemming from the
    same root cause — a font ``/Encoding`` with a ``/Differences`` array mapping
    character codes to non-standard glyph names, combined with no working
    ``/ToUnicode`` CMap, so no text-layer library can recover the real characters
    (the mapping information genuinely is not in the file; the PDF still renders
    correctly in any viewer because rendering uses the embedded font program
    directly, not this code-to-Unicode mapping):

    1. pypdf-style raw glyph-name tokens (``/143``, ``/j0``) — pypdf falls back to
       emitting the PDF name object itself when it can't resolve it.
    2. pdfminer/pdfplumber-style CID markers (``(cid:143)``) — same fallback, pdfminer's
       own notation.
    3. Byte-substitution garbage: some pdfminer fallback paths map each character
       code into some other single ASCII punctuation/digit character instead of
       raising, producing a per-glyph substitution cipher that still *looks*
       word-shaped (correct spacing) because only the space glyph happens to
       resolve correctly — no simple constant shift recovers it. Neither pattern
       above catches this, so it needs a general, format-agnostic signal: real
       prose in any language is dominated by letters even in fairly numeric
       documents (headers, labels, connecting words); text this ``[A-Za-z]``-poor
       relative to its digit/punctuation content is not real language.

    All three still count as "meaningful" for :func:`_has_meaningful_text`
    (digits/slashes/parens are letters, numbers or punctuation), so they pass
    through silently otherwise — and none of this is detectable via the presence
    of images (unlike a scanned/image-only page).
    """
    tokens = text.split()
    if len(tokens) >= min_tokens:
        glyph_like = sum(1 for t in tokens if _GLYPH_NAME_TOKEN_RE.match(t))
        if (glyph_like / len(tokens)) >= ratio_threshold:
            return True

    if len(text) >= min_len:
        cid_chars = sum(len(m) for m in _CID_TOKEN_RE.findall(text))
        if cid_chars and (cid_chars / len(text)) >= cid_char_ratio_threshold:
            return True
        if _letter_ratio(text) < min_letter_ratio and _letter_poor_beyond_structure(
            text, min_letter_ratio
        ):
            return True

    return False


def _letter_poor_beyond_structure(text: str, min_letter_ratio: float) -> bool:
    if not any(not c.isspace() for c in text):
        return True
    rest = " ".join(dict.fromkeys(_strip_structured_content(text).split()))
    if sum(1 for c in rest if not c.isspace()) < _STRUCTURED_MIN_REST_CHARS:
        return False
    return _letter_ratio(rest) < min_letter_ratio


_STRUCTURED_MIN_REST_CHARS = 20

_WORD_TOKEN_RE = re.compile(r"[^\W\d_]{2,}", re.UNICODE)

_SUBST_CIPHER_MIN_TOKENS = 80
_SUBST_CIPHER_WINDOW = 400
_SUBST_CIPHER_STEP = 200
_SUBST_CIPHER_MIDCAP_HARD = 0.05    # worst-window cipher-token rate at/above this
_SUBST_CIPHER_MIDCAP_SOFT = 0.035   # soft band needs the dict to also be poor
_SUBST_CIPHER_MIDCAP_STRONG = 0.10  # bar to spend OCR / whole-document re-OCR
_SUBST_CIPHER_DICT_HARD = 0.72      # window this Portuguese-dense is not a cipher
_SUBST_CIPHER_DICT_SOFT = 0.55
# A per-glyph cipher never emits the same token twice (each occurrence gets
# different wrong glyphs). A window whose cipher-shaped tokens are dominated by a
# few verbatim repeats is repeated jargon / brand names / table headers
# (``AltoQi``, ``ArcWelding``, ``nomeSancionad``), not corruption — skip it.
_SUBST_CIPHER_MIN_DISTINCT_RATIO = 0.30
_SUBST_CIPHER_MAX_TOKEN_SHARE = 0.40

# Guard against swapping a page's text for an equivalent one on a false-positive
# detection: a recovery candidate must beat the original's PT-BR dictionary rate by
# this margin, over at least this many tokens.
_RECOVERY_MIN_CANDIDATE_TOKENS = 20
_RECOVERY_DICT_GAIN = 0.15

# poppler pdftotext per-page limits (bytes of text kept / seconds).
_POPPLER_TIMEOUT = 60
_POPPLER_MAX_PAGE_BYTES = 8_000_000

# poppler pdftotext whole-document limits (single call for document-wide fragmentation).
_POPPLER_DOC_TIMEOUT_CAP = 300
_POPPLER_MAX_DOC_BYTES = 64_000_000

_ANTIWORD_TIMEOUT = 60
_ANTIWORD_MAX_BYTES = 64_000_000
_OLE2_MAGIC = b"\xd0\xcf\x11\xe0\xa1\xb1\x1a\xe1"

# Standalone images (OCR only, opt-in via TextExtractor(ocr_images=True)).
# Frame cap bounds OCR cost on hostile multi-page TIFFs.
_IMAGE_MAX_FRAMES = 100

# --- whitespace-fragmented text layer ---------------------------------------
# A producer that positions glyphs individually makes pypdf insert a space between
# almost every glyph pair: characters correct and in order, word segmentation
# destroyed (``"12 0 ( c e nto e v i nt e)"`` for ``"120 (cento e vinte)"``). Distinct
# from glyph-name garbage and substitution ciphers (there the characters are wrong).
# ``_WORD_TOKEN_RE`` already discards 1-char tokens, so the signal is the fraction of
# exactly-2-char tokens per window. Measured: fragmented pages ~0.77-0.81; a clean
# corpus of ~75 editais + engineering-project PDFs stays <= 0.41.
_FRAGMENT_MIN_TOKENS = 60
_FRAGMENT_WINDOW = 400
_FRAGMENT_STEP = 200
_FRAGMENT_RATIO_THRESHOLD = 0.5
# Corroborator: the 2-char tokens of fragmented Portuguese prose are mostly real
# words (de/da/do/em/os/as) -> ~0.75 dict-rate; a dense budget worksheet's 2-char
# tokens (un/m2/kg) miss the wordlist -> excluded by this floor.
_FRAGMENT_DICT_FLOOR = 0.6
# Whole-document recovery gate: try one pdftotext call when at least this fraction of
# the broken pages look fragmented (a document-wide producer trait, not per-page).
_FRAGMENT_DOC_PAGE_FRACTION = 0.4
_FRAGMENT_MIN_LONE_LOWER = 0.08
_FRAGMENT_MIN_DISTINCT_LONE = 6
_FRAGMENT_LONE_STOPWORDS = frozenset({"e", "a", "o", "é", "à", "y"})
_ALPHA_RUN_RE = re.compile(r"[^\W\d_]+", re.UNICODE)


def _lone_lowercase_ratio(text: str) -> float:
    runs = _ALPHA_RUN_RE.findall(text)
    if not runs:
        return 0.0
    lone = [r for r in runs if len(r) == 1 and r.islower() and r not in _FRAGMENT_LONE_STOPWORDS]
    if len(set(lone)) < _FRAGMENT_MIN_DISTINCT_LONE:
        return 0.0
    return len(lone) / len(runs)


def _tokenize_words(text: str) -> List[str]:
    return _WORD_TOKEN_RE.findall(text)


def _two_char_token_ratio(tokens: List[str]) -> float:
    """Fraction of word-tokens that are exactly two characters long.

    ``_WORD_TOKEN_RE`` already drops 1-char tokens, so this is the whitespace-
    fragmentation signal. Clean Portuguese prose sits at ~0.2, a fragmented text
    layer at ~0.75+.
    """
    if not tokens:
        return 0.0
    return sum(1 for t in tokens if len(t) == 2) / len(tokens)


def _two_char_dict_rate(tokens: List[str]) -> float:
    """PT-BR dictionary hit-rate over just the two-char tokens (0.0 if none)."""
    return dict_hit_rate([t for t in tokens if len(t) == 2])


# AWS/ASME welding filler-metal classifications and similar alloy codes:
# ``E``/``ER`` followed by run-together element symbols (``ENiCrFe``, ``ERNiCrMo``,
# ``ENiCrCoMo``). Common in engineering / Petrobras tenders; not corruption.
_ALLOY_CODE_RE = re.compile(r"^ER?(?:[A-Z][a-z]?){2,}[0-9-]*$")

# --- glued-words vs. substitution cipher ------------------------------------
# A no-space PDF text extraction concatenates real words into one CamelCase token
# (``NotadaPropostaFinanceira``, ``ModelodeProposta``, ``KitGNSScompostopor``);
# a per-glyph cipher instead deforms individual short words (``coMPoslçAo``,
# ``manHdo``). Both trip the mid-word case-transition test in :func:`_is_cipher_token`,
# so the detector needs to tell them apart. The embedded PT-BR wordlist is missing
# common forms (``proposta``, ``anexo``, ``financeira``), so this is structural, not
# dictionary-based: glued text decomposes into word-shaped runs, a cipher does not.
_DETECT_VOWELS = frozenset("aeiouyàáâãäåéêëíîïóôõöúûü")
# two-letter clusters that can legitimately start a Portuguese word
_PT_WORD_ONSETS = frozenset({
    "bl", "br", "cl", "cr", "dr", "fl", "fr", "gl", "gr", "pl", "pr",
    "tr", "vr", "ch", "lh", "nh", "ps", "gn", "mn",
})
_ROMAN_NUMERAL_RE = re.compile(
    r"^(?=[MDCLXVI])M{0,3}(CM|CD|D?C{0,3})(XC|XL|L?X{0,3})(IX|IV|V?I{0,3})$"
)
_ACRONYM_RE = re.compile(r"^[A-Z]{2,6}$")
_LEADING_ACRONYM_RE = re.compile(r"^[A-Z]{2,6}(?=[a-zà-ÿ])")
# URLs leave CamelCase path/query slugs (``/CertificadoAutenticidade?token=v6iHJuY``)
# that look cipher-shaped; strip them before the detector tokenizes.
_URL_RE = re.compile(
    r"https?://\S+|\bwww\.\S+"
    r"|\b[\w-]+(?:\.[\w-]+)+/\S*"
    r"|\S*[?&][\w.-]+=\S*",
    re.IGNORECASE,
)
_LEGACY_URL_RE = re.compile(r"https?://\S+|\bwww\.\S+", re.IGNORECASE)
_BASE64_RUN_RE = re.compile(r"[A-Za-z0-9+/=_-]{24,}")
_MATH_ALNUM_RE = re.compile("[\U0001D400-\U0001D7FF]")


def _is_encoded_run(match: "re.Match[str]") -> str:
    run = match.group(0)
    if any(c.isdigit() for c in run) or "+" in run or "/" in run:
        return " "
    if any(c.isupper() for c in run[1:]) and any(c.islower() for c in run):
        return " "
    return run


_URL_TAIL_RE = re.compile(r"(?:https?://|\bwww\.)\S*\s*$", re.IGNORECASE)


def _drop_wrapped_urls(text: str) -> str:
    kept = []
    in_url = False
    for line in text.splitlines():
        stripped = line.strip()
        if in_url and stripped and " " not in stripped and not _URL_TAIL_RE.match(stripped):
            continue
        in_url = False
        tail = _URL_TAIL_RE.search(line)
        if tail:
            in_url = True
            line = line[: tail.start()]
        kept.append(line)
    return "\n".join(kept)


def _legacy_normalize_for_detection(text: str) -> str:
    return _LEGACY_URL_RE.sub(" ", unicodedata.normalize("NFKC", text))


def _normalize_for_detection(text: str) -> str:
    """NFKC-fold (``ﬁ``->``fi``, ``²``->``2``, ``º``->``o``) and drop URLs so the
    substitution-cipher heuristic judges only real prose. Applied to the text the
    detector inspects — never to the text :class:`TextExtractor` returns."""
    text = _drop_wrapped_urls(_MATH_ALNUM_RE.sub(" ", text))
    text = _URL_RE.sub(" ", unicodedata.normalize("NFKC", text))
    return _BASE64_RUN_RE.sub(_is_encoded_run, text)


def _is_accented(ch: str) -> bool:
    return any(unicodedata.combining(c) for c in unicodedata.normalize("NFD", ch))


def _detect_vowel_ratio(s: str) -> float:
    letters = [c for c in s if c.isalpha()]
    if not letters:
        return 0.0
    return sum(c.lower() in _DETECT_VOWELS for c in letters) / len(letters)


def _max_consonant_run(s: str) -> int:
    run = longest = 0
    for c in s:
        if c.isalpha() and c.lower() not in _DETECT_VOWELS:
            run += 1
            longest = max(longest, run)
        else:
            run = 0
    return longest


def _case_segments(token: str) -> List[str]:
    """Split *token* at every lowercase->UPPERCASE boundary (word-initial caps)."""
    cuts = (
        [0]
        + [i for i in range(1, len(token))
           if token[i].isupper() and token[i - 1].islower()]
        + [len(token)]
    )
    return [token[a:b] for a, b in zip(cuts, cuts[1:])]


def _plausible_word_start(core: str) -> bool:
    if not core:
        return False
    if core[0].isupper() and _is_accented(core[0]):
        return False  # ``Í`` / ``É`` / ``Á`` mid-token is a cipher glyph, not a word
    if core[0].lower() in _DETECT_VOWELS:
        return True
    if len(core) >= 2 and core[1].lower() in _DETECT_VOWELS:
        return True
    return core[:2].lower() in _PT_WORD_ONSETS


def _is_word_shaped_segment(seg: str) -> bool:
    """True if *seg* could be one or more real Portuguese words glued together."""
    core = _LEADING_ACRONYM_RE.sub("", seg, count=1)
    return (
        len(core) >= 4
        and _plausible_word_start(core)
        and _detect_vowel_ratio(core) >= 0.28
        and _max_consonant_run(core) < 5
    )


def _looks_like_glued_words(token: str) -> bool:
    """True if *token* is CamelCase-concatenated real words from a no-space text
    extraction rather than a per-glyph substitution cipher. Wordlist-free: a cipher
    deforms individual short words, while glued text decomposes into word-shaped runs
    at the lowercase->UPPERCASE boundaries."""
    token = unicodedata.normalize("NFKC", token)
    if len(token) < 8:
        return False
    segs = _case_segments(token)
    while segs and segs[-1].isupper() and _ROMAN_NUMERAL_RE.match(segs[-1]):
        segs = segs[:-1]
    if len(segs) < 2:
        return False
    good = sum(1 for s in segs if _is_word_shaped_segment(s))
    if good >= 2:
        return True
    # one long real-word run plus an acronym (``bateriasparareceptorGNSS``)
    return (
        good >= 1
        and any(_ACRONYM_RE.match(s) for s in segs)
        and any(_is_word_shaped_segment(s) and len(s) >= 10 for s in segs)
    )


_TITLE_CASE_CHAIN_RE = re.compile(r"^(?:[A-Z][a-z]{1,}){3,}[A-Z]{0,3}$")
_LOWER_ACCENTED = frozenset("áàâãäéèêëíìîïóòôõöúùûüçñ")


def _is_caps_word_with_lowercase_accents(token: str) -> bool:
    lowers = [c for c in token if c.islower()]
    return (
        bool(lowers)
        and all(c in _LOWER_ACCENTED for c in lowers)
        and sum(1 for c in token if c.isupper()) >= 2
    )


def _is_cipher_token(token: str) -> bool:
    """True if *token* carries a mid-word lowercase->UPPERCASE transition that is
    not just two real words glued together or a technical code.

    Real Portuguese tokens are lowercase, Capitalized (one leading cap) or ALL-CAPS.
    A per-glyph substitution cipher breaks that (``soQdaJHP``, ``LICITAgAO``,
    ``idenAﬁcadas``). Excluded: unit columns glued to a description (``unRolo``,
    ``kgChapa`` — split into ``<prefix><real word>``) and CamelCase alloy codes
    (``ENiCrFe``, ``ERNiCrMo``) — both are layout / nomenclature, not corruption.
    """
    if len(token) < 4:
        return False
    if _ALLOY_CODE_RE.match(token):
        return False
    if _is_caps_word_with_lowercase_accents(token):
        return False
    if _TITLE_CASE_CHAIN_RE.match(token):
        return False
    idx = next(
        (i for i in range(2, len(token)) if token[i].isupper() and token[i - 1].islower()),
        None,
    )
    if idx is None:
        return False
    right = token[idx:]
    if len(right) >= 3 and is_probably_portuguese(right):
        return False
    return True


def _cipher_windows(text, window, step, min_tokens, normalize=None):
    """Yield ``(cipher_token_rate, window_tokens)`` for each sliding window, skipping
    windows with no cipher-shaped tokens and windows whose cipher tokens are
    repetition-dominated (jargon, not corruption — see
    ``_SUBST_CIPHER_MIN_DISTINCT_RATIO``)."""
    tokens = _tokenize_words((normalize or _normalize_for_detection)(text))
    n = len(tokens)
    if n < min_tokens:
        return
    is_cipher = [
        _is_cipher_token(t) and not _looks_like_glued_words(t) for t in tokens
    ]
    for i in range(0, max(1, n - window + 1), step):
        seg_tok = tokens[i : i + window]
        seg_flag = is_cipher[i : i + window]
        cipher_toks = [t for t, f in zip(seg_tok, seg_flag) if f]
        if not cipher_toks:
            continue
        counts = Counter(t.lower() for t in cipher_toks)
        if len(counts) / len(cipher_toks) < _SUBST_CIPHER_MIN_DISTINCT_RATIO:
            continue
        if counts.most_common(1)[0][1] / len(cipher_toks) > _SUBST_CIPHER_MAX_TOKEN_SHARE:
            continue
        yield len(cipher_toks) / len(seg_tok), seg_tok


def _substitution_cipher_score(
    text: str,
    *,
    window: int = _SUBST_CIPHER_WINDOW,
    step: int = _SUBST_CIPHER_STEP,
    min_tokens: int = _SUBST_CIPHER_MIN_TOKENS,
) -> float:
    """Worst sliding-window fraction of word-tokens that look cipher-shaped
    (see :func:`_is_cipher_token`). 0.0 when there is not enough text to judge."""
    try:
        return min(
            max(
                (rate for rate, _ in _cipher_windows(text, window, step, min_tokens, normalize)),
                default=0.0,
            )
            for normalize in (_normalize_for_detection, _legacy_normalize_for_detection)
        )
    except Exception:
        return 0.0


def _looks_like_substitution_cipher(
    text: str,
    *,
    window: int = _SUBST_CIPHER_WINDOW,
    step: int = _SUBST_CIPHER_STEP,
    min_tokens: int = _SUBST_CIPHER_MIN_TOKENS,
    midcap_hard: float = _SUBST_CIPHER_MIDCAP_HARD,
    midcap_soft: float = _SUBST_CIPHER_MIDCAP_SOFT,
    dict_hard: float = _SUBST_CIPHER_DICT_HARD,
    dict_soft: float = _SUBST_CIPHER_DICT_SOFT,
) -> bool:
    """True if *text* looks like a per-glyph substitution cipher, not real prose.

    Targets a font ``/Differences`` map with no working ``/ToUnicode``: the output
    keeps word shape and letter/digit categories (so :func:`_looks_like_encoded_glyphs`
    and :func:`_has_meaningful_text` both pass), but the words are not real
    (``EÍesentadas``, ``couvocnrónto``, ``LICITAgAO``). Signal: rate of cipher-shaped
    tokens per sliding window (corruption is often per-page), ignoring windows whose
    cipher tokens are just a few verbatim repeats (technical nomenclature like
    ``ENiCrFe`` / ``ArcWelding``, repeated table headers). A 119-doc clean-prose
    corpus from production sits at ~0; a low PT-BR dictionary hit-rate in the same
    window corroborates the softer band. Heavily tabular budgets and web-scraped
    documents can still trip this — the recovery step guards against actually
    replacing good text (see :func:`_recovery_is_improvement`).
    """
    try:
        return all(
            _any_cipher_window(
                _cipher_windows(text, window, step, min_tokens, normalize),
                midcap_hard, midcap_soft, dict_hard, dict_soft,
            )
            for normalize in (_normalize_for_detection, _legacy_normalize_for_detection)
        )
    except Exception:
        return False


def _any_cipher_window(windows, midcap_hard, midcap_soft, dict_hard, dict_soft) -> bool:
    for rate, seg in windows:
        if rate < midcap_soft:
            continue
        dr = dict_hit_rate(seg)
        if rate >= midcap_hard and dr < dict_hard:
            return True
        if midcap_soft <= rate < midcap_hard and dr < dict_soft:
            return True
    return False


def _fragment_windows(text: str, window: int, step: int, min_tokens: int):
    """Yield ``(two_char_ratio, two_char_dict_rate)`` for each sliding window."""
    normalized = _legacy_normalize_for_detection(text)
    if _lone_lowercase_ratio(normalized) < _FRAGMENT_MIN_LONE_LOWER:
        return
    tokens = _tokenize_words(normalized)
    n = len(tokens)
    if n < min_tokens:
        return
    for i in range(0, max(1, n - window + 1), step):
        seg = tokens[i : i + window]
        yield _two_char_token_ratio(seg), _two_char_dict_rate(seg)


def _whitespace_fragment_score(
    text: str,
    *,
    window: int = _FRAGMENT_WINDOW,
    step: int = _FRAGMENT_STEP,
    min_tokens: int = _FRAGMENT_MIN_TOKENS,
) -> float:
    """Worst-window fraction of 2-char word-tokens, over windows whose 2-char tokens
    are also mostly real Portuguese (fragmented, not unit-heavy). 0.0 when there is
    not enough text to judge."""
    try:
        return max(
            (
                ratio
                for ratio, drate in _fragment_windows(text, window, step, min_tokens)
                if drate >= _FRAGMENT_DICT_FLOOR
            ),
            default=0.0,
        )
    except Exception:
        return 0.0


def _looks_like_whitespace_fragmented(
    text: str,
    *,
    window: int = _FRAGMENT_WINDOW,
    step: int = _FRAGMENT_STEP,
    min_tokens: int = _FRAGMENT_MIN_TOKENS,
    ratio_threshold: float = _FRAGMENT_RATIO_THRESHOLD,
    dict_floor: float = _FRAGMENT_DICT_FLOOR,
) -> bool:
    """True if *text* is a whitespace-fragmented PDF text layer: characters correct
    and in order, but spurious spaces inserted mid-word so word segmentation is
    destroyed (``"12 0 ( c e nto e v i nt e)"`` for ``"120 (cento e vinte)"``).

    Distinct from :func:`_looks_like_encoded_glyphs` and
    :func:`_looks_like_substitution_cipher` — there the characters are wrong; here
    only the segmentation is. Signal: a sliding window where >= *ratio_threshold* of
    word-tokens are exactly two characters (``_WORD_TOKEN_RE`` already discards
    1-char tokens), corroborated by those two-char tokens being mostly real PT-BR
    words (>= *dict_floor*) — a per-glyph split of Portuguese prose lands on
    ``de``/``da``/``do``/``em``/``os``/``as``, whereas a dense budget worksheet's
    two-char tokens (``un``/``m2``/``kg``) miss the wordlist and are excluded.
    Measured: fragmented pages ~0.77 ratio / ~0.75 two-char dict-rate; a clean corpus
    of ~75 editais and engineering-project PDFs stays <= 0.41 ratio.
    """
    try:
        for ratio, drate in _fragment_windows(text, window, step, min_tokens):
            if ratio >= ratio_threshold and drate >= dict_floor:
                return True
        return False
    except Exception:
        return False


def _text_layer_looks_broken(text: str) -> bool:
    """Glyph-name / CID / low-letter garbage, a per-glyph substitution cipher, or a
    whitespace-fragmented text layer."""
    return (
        _looks_like_encoded_glyphs(text)
        or _looks_like_substitution_cipher(text)
        or _looks_like_whitespace_fragmented(text)
    )


def _recovery_is_improvement(original: str, candidate: str) -> bool:
    """Guard against cosmetic engine swaps on a false-positive detection.

    If the original is unambiguous glyph-name/CID garbage, any clean candidate wins.
    If the original looks whitespace-fragmented, accept a candidate that de-fragments
    it (far fewer 2-char tokens, token count collapsing) without losing Portuguese.
    Otherwise (only the substitution-cipher heuristic flagged it) the candidate must
    be clearly more Portuguese before the page is replaced.
    """
    if _looks_like_encoded_glyphs(original):
        return True
    cand_tokens = _tokenize_words(candidate)
    if len(cand_tokens) < _RECOVERY_MIN_CANDIDATE_TOKENS:
        return False
    orig_tokens = _tokenize_words(original)

    # De-fragmentation: a whitespace-fragmented original barely moves the whole-text
    # dict hit-rate when fixed (~0.06 gain), so the plain test below never clears it.
    # Accept a candidate that collapses the 2-char-token glut and the token count
    # without losing Portuguese.
    if _looks_like_whitespace_fragmented(original) and not _looks_like_whitespace_fragmented(
        candidate
    ):
        orig_ratio = _two_char_token_ratio(orig_tokens)
        if (
            orig_ratio > 0
            and _two_char_token_ratio(cand_tokens) <= 0.5 * orig_ratio
            and len(cand_tokens) <= 0.7 * len(orig_tokens)
            and dict_hit_rate(cand_tokens) >= dict_hit_rate(orig_tokens) - 0.02
        ):
            return True

    gain = dict_hit_rate(cand_tokens) - dict_hit_rate(orig_tokens)
    return gain >= _RECOVERY_DICT_GAIN


def _annotate_short_token_ratios(
    report: ExtractionReport, page_texts: List[str]
) -> None:
    """Record each page's whitespace-fragmentation score on the report so downstream
    consumers can distrust extracted numbers even when a page could not be recovered.
    Uses :func:`_whitespace_fragment_score` (corroborated worst window), so a merely
    unit-heavy table scores ~0 while a fragmented prose page scores ~0.8."""
    for pe, txt in zip(report.pages, page_texts):
        pe.short_token_ratio = round(_whitespace_fragment_score(txt or ""), 3)


_W = "{http://schemas.openxmlformats.org/wordprocessingml/2006/main}"
_MC = "{http://schemas.openxmlformats.org/markup-compatibility/2006}"
_DOCX_MAX_NESTING_DEPTH = 32
_DOCX_CELL_SEPARATOR = " | "
_DOCX_SPACE_TAGS = frozenset({_W + "tab", _W + "ptab", _W + "br", _W + "cr"})
_DOCX_SKIPPED_TAGS = frozenset({
    _W + "del", _W + "delText", _W + "instrText", _W + "moveFrom",
    _W + "pPr", _W + "rPr", _W + "sdtPr", _W + "sdtEndPr", _W + "tblPr", _W + "tcPr", _W + "trPr",
})
_DOCX_BLOCK_WRAPPERS = frozenset({_W + "sdt", _W + "sdtContent", _W + "customXml"})
_DOCX_RAW_DOCUMENT = "word/document.xml"
_DOCX_RAW_RELS = "word/_rels/document.xml.rels"
_DOCX_RAW_MAX_PART_BYTES = 64_000_000
_DOCX_NOTE_SEPARATOR_TYPES = frozenset({"separator", "continuationSeparator", "continuationNotice"})


class _DocxTextWalker:
    def __init__(self) -> None:
        self.truncated = False

    def blocks(self, container, depth: int = 0) -> List[str]:
        if depth > _DOCX_MAX_NESTING_DEPTH:
            self.truncated = True
            return []
        lines: List[str] = []
        for child in container:
            if child.tag == _W + "p":
                lines.extend(self._paragraph(child, depth))
            elif child.tag == _W + "tbl":
                lines.extend(self._table(child, depth + 1))
            elif child.tag in _DOCX_BLOCK_WRAPPERS:
                lines.extend(self.blocks(child, depth + 1))
            elif child.tag == _MC + "AlternateContent":
                for branch in child:
                    branch_lines = self.blocks(branch, depth + 1)
                    if branch_lines:
                        lines.extend(branch_lines)
                        break
        return lines

    def related_parts(self, parts_of_type: Callable[[str], List[Tuple[str, bytes]]]) -> List[str]:
        lines: List[str] = []
        seen: Set[str] = set()
        for reltype in (RT.HEADER, RT.FOOTER):
            for part in parts_of_type(reltype):
                root = self._parsed(*part)
                text = "\n".join(self.blocks(root)) if root is not None else ""
                if text and text not in seen:
                    seen.add(text)
                    lines.append(text)
        for reltype in (RT.FOOTNOTES, RT.ENDNOTES):
            for part in parts_of_type(reltype):
                root = self._parsed(*part)
                for note in root if root is not None else ():
                    if note.get(_W + "type") not in _DOCX_NOTE_SEPARATOR_TYPES:
                        lines.extend(self.blocks(note))
        return lines

    @staticmethod
    def _parsed(partname: str, blob: bytes):
        try:
            return parse_xml(blob)
        except (XMLSyntaxError, ValueError) as e:
            log_warning(logger, f"Skipping unreadable DOCX part {partname}: {e}")
            return None

    def _paragraph(self, paragraph, depth: int) -> List[str]:
        parts: List[str] = []
        boxes: List = []
        self._inline(paragraph, parts, boxes)
        text = " ".join("".join(parts).split())
        lines = [text] if text else []
        for box in boxes:
            lines.extend(self.blocks(box, depth + 1))
        return lines

    def _inline(self, element, parts: List[str], boxes: List) -> None:
        for child in element:
            tag = child.tag
            if tag == _W + "t":
                parts.append(child.text or "")
            elif tag in _DOCX_SPACE_TAGS:
                parts.append(" ")
            elif tag == _W + "noBreakHyphen":
                parts.append("-")
            elif tag in _DOCX_SKIPPED_TAGS:
                continue
            elif tag == _W + "txbxContent":
                boxes.append(child)
            elif tag == _MC + "AlternateContent":
                self._alternate(child, parts, boxes)
            else:
                self._inline(child, parts, boxes)

    def _alternate(self, element, parts: List[str], boxes: List) -> None:
        for branch in element:
            branch_parts: List[str] = []
            branch_boxes: List = []
            self._inline(branch, branch_parts, branch_boxes)
            if "".join(branch_parts).strip() or branch_boxes:
                parts.extend(branch_parts)
                boxes.extend(branch_boxes)
                return

    def _table(self, table, depth: int) -> List[str]:
        if depth > _DOCX_MAX_NESTING_DEPTH:
            self.truncated = True
            return []
        lines: List[str] = []
        for row in self._unwrapped(table, _W + "tr"):
            cells = [" ".join(self.blocks(cell, depth)) for cell in self._unwrapped(row, _W + "tc")]
            text = _DOCX_CELL_SEPARATOR.join(c for c in cells if c)
            if text:
                lines.append(text)
        return lines

    def _unwrapped(self, element, tag: str):
        for child in element:
            if child.tag == tag:
                yield child
            elif child.tag in _DOCX_BLOCK_WRAPPERS:
                yield from self._unwrapped(child, tag)


def _docx_related_parts(document_part) -> Callable[[str], List[Tuple[str, bytes]]]:
    def parts_of_type(reltype: str) -> List[Tuple[str, bytes]]:
        return [
            (str(rel.target_part.partname), rel.target_part.blob)
            for rel in document_part.rels.values()
            if not rel.is_external and rel.reltype == reltype
        ]
    return parts_of_type


class _DocxRawPackage:
    def __init__(self, archive: zipfile.ZipFile) -> None:
        self._archive = archive
        self._names = set(archive.namelist())
        self._rels: List[Tuple[str, str]] = []
        if _DOCX_RAW_RELS in self._names:
            try:
                rels = parse_xml(self._read(_DOCX_RAW_RELS))
            except (XMLSyntaxError, ValueError) as e:
                log_warning(logger, f"Skipping unreadable DOCX relationships {_DOCX_RAW_RELS}: {e}")
                rels = ()
            for rel in rels:
                if rel.get("TargetMode") == "External":
                    continue
                target = rel.get("Target") or ""
                name = target.lstrip("/") if target.startswith("/") else posixpath.normpath(posixpath.join("word", target))
                self._rels.append((rel.get("Type") or "", name))

    def body(self):
        return parse_xml(self._read(_DOCX_RAW_DOCUMENT)).find(_W + "body")

    def parts_of_type(self, reltype: str) -> List[Tuple[str, bytes]]:
        return [
            ("/" + name, self._read(name))
            for type_, name in self._rels
            if type_ == reltype and name in self._names
        ]

    def _read(self, name: str) -> bytes:
        if self._archive.getinfo(name).file_size > _DOCX_RAW_MAX_PART_BYTES:
            raise ValueError(f"DOCX part {name} exceeds {_DOCX_RAW_MAX_PART_BYTES} bytes")
        return self._archive.read(name)


_PPTX_MAX_GROUP_DEPTH = 32
_PPTX_CELL_SEPARATOR = " | "


def _pptx_paragraph_lines(text: str) -> List[str]:
    return [" ".join(line.split()) for line in text.splitlines() if line.strip()]


def _pptx_table_lines(table) -> List[str]:
    lines = []
    for row in table.rows:
        cells = [
            " ".join(_pptx_paragraph_lines(cell.text))
            for cell in row.cells
            if not cell.is_spanned
        ]
        text = _PPTX_CELL_SEPARATOR.join(c for c in cells if c)
        if text:
            lines.append(text)
    return lines


def _pptx_shape_lines(shapes, depth: int, truncated: List[bool]) -> List[str]:
    lines: List[str] = []
    for shape in shapes:
        if isinstance(shape, GroupShape):
            if depth >= _PPTX_MAX_GROUP_DEPTH:
                truncated[0] = True
                continue
            lines.extend(_pptx_shape_lines(shape.shapes, depth + 1, truncated))
        elif getattr(shape, "has_table", False) and shape.has_table:
            lines.extend(_pptx_table_lines(shape.table))
        elif getattr(shape, "has_text_frame", False) and shape.has_text_frame:
            lines.extend(_pptx_paragraph_lines(shape.text_frame.text))
    return lines



def _file_digest(file_path: str) -> Optional[str]:
    digest = hashlib.sha256()
    try:
        with open(file_path, "rb") as fh:
            for chunk in iter(lambda: fh.read(1024 * 1024), b""):
                digest.update(chunk)
    except OSError:
        return None
    return digest.hexdigest()



def _page_may_hold_image(page) -> bool:
    try:
        resources = page.get("/Resources")
        if isinstance(resources, IndirectObject):
            resources = resources.get_object()
        if resources and "/XObject" in resources:
            xobject = resources["/XObject"]
            if isinstance(xobject, IndirectObject):
                xobject = xobject.get_object()
            if len(xobject):
                return True
        contents = page.get_contents()
        if contents is None:
            return False
        return re.search(rb"(?:^|\s)BI(?:\s|$)", contents.get_data()) is not None
    except Exception:
        return True



_SYMBOL_FONT_FIRST = 0xF020
_SYMBOL_FONT_LAST = 0xF0FF
_SYMBOL_FONT_MIN_SHARE = 0.3


def _decode_symbol_font_char(ch: str) -> str:
    code = ord(ch)
    if not _SYMBOL_FONT_FIRST <= code <= _SYMBOL_FONT_LAST:
        return ch
    byte = bytes([code - 0xF000])
    try:
        return byte.decode("cp1252")
    except UnicodeDecodeError:
        return byte.decode("latin-1")


def _decode_symbol_font_text(text: str) -> Optional[str]:
    visible = [c for c in text if not c.isspace()]
    if not visible:
        return None
    shifted = sum(1 for c in visible if _SYMBOL_FONT_FIRST <= ord(c) <= _SYMBOL_FONT_LAST)
    if shifted < _SYMBOL_FONT_MIN_SHARE * len(visible):
        return None
    return "".join(_decode_symbol_font_char(c) for c in text)


class TextExtractor(ThreadLocalStateMixin):
    """Main class for handling text extraction from various file formats."""

    last_extraction_report = ThreadLocalAttribute(lambda: None)
    last_extraction_reports = ThreadLocalAttribute(dict)
    _pypdf_limit_failures = ThreadLocalAttribute(set)

    def __init__(
        self,
        ocr_handler=False,
        use_aws=False,
        aws_access_key=None,
        aws_secret_key=None,
        aws_region='us-east-1',
        config: Optional[GoblinConfig] = None,
        suppress_warnings: Optional[bool] = None,
        extract_tables: bool = False,
        table_format: str = "markdown",
        aws_session_token=None,
        use_default_aws_credentials: bool = False,
        ocr_images: bool = False,
        ocr_endpoint_url: Optional[str] = None,
        ocr_traffic_percent: int = 0,
        ocr_timeout_s: Optional[float] = None,
        ocr_min_confidence: Optional[float] = None,
        ocr_shadow_rate: float = 0.0,
        ocr_coverage_check: Optional[bool] = None,
    ):
        """
        Initialize the text extractor.

        Args:
            ocr_handler: Enable OCR for image-based PDFs
            use_aws: Use AWS Textract for OCR
            aws_access_key: AWS access key
            aws_secret_key: AWS secret key
            aws_region: AWS region
            aws_session_token: Session token for temporary AWS credentials
            use_default_aws_credentials: With ``use_aws`` and no explicit keys, let
                boto3 resolve credentials (env, profile, ECS task role) instead of
                falling back to Tesseract
            ocr_images: OCR standalone images (JPEG/PNG/TIFF). Opt-in so callers that
                already enable ``ocr_handler`` for PDFs do not start paying for image
                OCR; requires ``ocr_handler``
            config: GoblinConfig object (overrides other parameters)
            suppress_warnings: If True/False, sets warning suppression for the process.
                If None (default), leaves the current setting unchanged (use
                ``goblintools.configure(suppress_warnings=True)`` at startup, or pass
                ``FileManager(suppress_warnings=True)`` before extraction).
            extract_tables: When True, detect PDF tables (pdfplumber) and embed them
                in the extracted text (currently Markdown only).
            table_format: Output format for embedded tables (``"markdown"``).
        """
        self.config = config or GoblinConfig.default()

        # Override config with explicit parameters if provided
        if any([
            use_aws, aws_access_key, aws_secret_key, aws_region != 'us-east-1',
            aws_session_token, use_default_aws_credentials,
        ]):
            self.config.ocr = OCRConfig(
                use_aws, aws_access_key, aws_secret_key, aws_region,
                aws_session_token=aws_session_token,
                use_default_aws_credentials=use_default_aws_credentials,
            )

        if ocr_endpoint_url:
            overrides = {
                "ocr_endpoint_url": ocr_endpoint_url,
                "ocr_traffic_percent": ocr_traffic_percent,
                "ocr_shadow_rate": ocr_shadow_rate,
            }
            if ocr_timeout_s is not None:
                overrides["ocr_timeout_s"] = ocr_timeout_s
            if ocr_min_confidence is not None:
                overrides["ocr_min_confidence"] = ocr_min_confidence
            if ocr_coverage_check is not None:
                overrides["ocr_coverage_check"] = ocr_coverage_check
            self.config.ocr = dataclasses.replace(self.config.ocr, **overrides)

        if suppress_warnings is not None:
            _set_suppress_warnings(suppress_warnings)

        if table_format != "markdown":
            raise ValueError(
                f"Unsupported table_format={table_format!r}; only 'markdown' is supported"
            )
        self.extract_tables = extract_tables
        self.table_format = table_format
        self.ocr_images = ocr_images

        if ocr_handler:
            self.ocr_handler = OCRProcessor(self.config.ocr)
        else:
            self.ocr_handler = None

        self._parsers = None  # Lazy initialization

    @property
    def parsers(self) -> Dict[str, Callable]:
        """Lazy-loaded parsers dictionary"""
        if self._parsers is None:
            self._parsers = self._initialize_parsers()
        return self._parsers

    def _initialize_parsers(self) -> Dict[str, Callable]:
        """Initialize all available text extraction parsers."""
        return {
            '.pdf': self._extract_pdf,
            '.doc': self._extract_doc,
            '.docx': self._extract_docx,
            '.txt': self._extract_txt,
            '.pptx': self._extract_pptx,
            '.html': self._extract_html,
            '.odt': self._extract_odt,
            '.rtf': self._extract_rtf,
            '.csv': self._extract_csv,
            '.xml': self._extract_xml,
            '.xlsx': self._extract_xlsx,
            '.xlsm': self._extract_xlsx,
            '.xls': self._extract_xls,
            '.ods': self._extract_ods,
            '.dbf': self._extract_dbf,
            '.jpg': self._extract_image,
            '.jpeg': self._extract_image,
            '.png': self._extract_image,
            '.tif': self._extract_image,
            '.tiff': self._extract_image,
        }

    def add_parser(self, extension: str, parser_func: Callable) -> None:
        """Add or override a parser for a specific file extension."""
        self.parsers[extension.lower()] = parser_func

    def extract_from_file(self, file_path: str, display_path: Optional[str] = None) -> str:
        """
        Extract text from a single file.

        Args:
            file_path: Path to the file to extract text from
            display_path: Optional path for the file_path_pwd tag (e.g. relative path from inside archive).
                          If None, uses file_path.

        Returns:
            Extracted text as string with file_path_pwd tag at the beginning
        """
        self.last_extraction_report = None

        if not os.path.exists(file_path):
            log_warning(logger, f"File not found: {file_path}")
            return ""

        file_extension = Path(file_path).suffix.lower()
        parser = self.parsers.get(file_extension)

        if not parser:
            detected = FileValidator.detect_extension_from_magic(file_path)
            if detected:
                parser = self.parsers.get(detected)
                if parser:
                    file_extension = detected

        if not parser:
            log_warning(
                logger,
                f"No parser available for file extension: {file_extension or '(none)'}",
            )
            return ""

        try:
            extracted_text = parser(file_path)
            if file_extension in _OFFICE_COVERAGE_EXTENSIONS:
                self._record_office_coverage(file_path, str(extracted_text or ""))
            if not extracted_text or not _has_meaningful_text(str(extracted_text)):
                return ""
            path_for_tag = display_path if display_path is not None else file_path
            return f'file_path_pwd:"{path_for_tag}"\n{extracted_text}'

        except Exception as e:
            logger.error(f"Error extracting text from {file_path}: {e}")
            return ""

    def _record_office_coverage(self, file_path: str, extracted_text: str) -> None:
        try:
            coverage = text_coverage(file_path, extracted_text)
        except Exception as e:
            log_warning(logger, f"Could not compute text coverage for {file_path}: {e}")
            return
        if coverage is None:
            return
        self.last_extraction_report = ExtractionReport(path=file_path, text_coverage=coverage)
        if coverage < OFFICE_COVERAGE_WARN_THRESHOLD:
            log_warning(
                logger,
                f"Low text coverage {coverage:.0%} (below {OFFICE_COVERAGE_WARN_THRESHOLD:.0%}) in {file_path}: "
                "part of the document text may have been lost",
            )

    def extract_from_folder(self, folder_path: str) -> str:
        """
        Extract text from all supported files in a folder (recursively).

        Args:
            folder_path: Path to the folder to process

        Returns:
            Combined extracted text with file_path_pwd tags for each file

        Note:
            ``last_extraction_report`` holds only the *last* PDF processed here.
            For per-file confidence use ``last_extraction_reports`` — a dict keyed
            by the same relative path as the ``file_path_pwd`` tag.
        """
        self.last_extraction_reports = {}

        if not os.path.exists(folder_path):
            log_warning(logger, f"Folder not found: {folder_path}")
            return ""

        all_texts = []
        seen: Dict[str, Tuple[str, str, Optional[ExtractionReport]]] = {}
        # Sorted walk: text order must not depend on the filesystem.
        for root, dirs, files in os.walk(folder_path):
            dirs.sort()
            for file in sorted(files):
                file_path = os.path.join(root, file)
                try:
                    if os.path.getsize(file_path) > self.config.max_file_size:
                        log_warning(logger, f"Skipping large file: {file_path}")
                        continue
                except OSError:
                    continue

                rel_path = os.path.relpath(file_path, folder_path)
                digest = _file_digest(file_path)
                if digest is not None and digest in seen:
                    first_path, body, first_report = seen[digest]
                    logger.info("%s: same content as %s; text reused", rel_path, first_path)
                    if first_report is not None:
                        self.last_extraction_reports[rel_path] = first_report
                    if body:
                        all_texts.append(f'file_path_pwd:"{rel_path}"\n{body}')
                    continue
                text = self.extract_from_file(file_path, display_path=rel_path)
                if self.last_extraction_report is not None:
                    self.last_extraction_reports[rel_path] = self.last_extraction_report
                if text:
                    all_texts.append(text)
                if digest is not None:
                    tag = f'file_path_pwd:"{rel_path}"\n'
                    body = text[len(tag):] if text.startswith(tag) else ""
                    seen[digest] = (rel_path, body, self.last_extraction_report)

        return '\n\n'.join(all_texts)

    def extract_tables_from_pdf(
        self, file_path: str, *, max_pages: Optional[int] = None
    ) -> List[Dict]:
        """Extract structured tables from a PDF (pdfplumber).

        Returns a list of dicts with keys ``page`` (1-based), ``index``, and ``rows``.
        """
        return extract_pdf_tables(file_path, max_pages=max_pages)

    @with_relaxed_pypdf_limits
    def pdf_needs_ocr(self, file_path: str) -> bool:
        """Check if PDF needs OCR processing"""
        try:
            with open(file_path, 'rb') as f:
                reader = PdfReader(f)
                for page in reader.pages:
                    try:
                        text = self._pypdf_try_extract_text(page)
                    except Exception:
                        continue
                    if text and not text.isspace():
                        return False
            return True
        except Exception as e:
            logger.error(f"Error checking PDF {file_path}: {e}")
            return True

    def _pypdf_try_extract_text(self, page) -> str:
        """Try plain then layout (newer pypdf); fall back to legacy extract_text()."""
        last_error: Optional[Exception] = None
        for mode in ("plain", "layout"):
            try:
                t = page.extract_text(extraction_mode=mode)
                if t:
                    return t
            except TypeError:
                break
            except LimitReachedError:
                raise
            except Exception as e:
                last_error = e
                continue
        try:
            return page.extract_text() or ""
        except Exception:
            if last_error:
                raise last_error
            raise

    def _pdf_page_has_images(self, page) -> bool:
        resources = page.get("/Resources")
        if isinstance(resources, IndirectObject):
            resources = resources.get_object()
        if not resources or "/XObject" not in resources:
            return False
        xobject = resources["/XObject"]
        if isinstance(xobject, IndirectObject):
            xobject = xobject.get_object()
        return any(
            xobject[obj].get("/Subtype") == "/Image" for obj in xobject
        )

    @with_relaxed_pypdf_limits
    def _pypdf_extract_pages(
        self, pdf_path: str
    ) -> Tuple[List[str], Set[int], bool]:
        """Per-page PyPDF text; failed indices; whether any page references images."""
        reader = PdfReader(pdf_path)
        texts: List[str] = []
        failed: Set[int] = set()
        has_images = False
        self._pypdf_limit_failures = set()
        for i, page in enumerate(reader.pages):
            try:
                text = self._pypdf_try_extract_text(page)
                texts.append(text or "")
            except Exception as e:
                if isinstance(e, LimitReachedError):
                    self._pypdf_limit_failures.add(i)
                log_warning(logger, f"Error reading page {i} of {pdf_path}: {e}")
                texts.append("")
                failed.add(i)
            try:
                if not has_images and self._pdf_page_has_images(page):
                    has_images = True
            except Exception:
                pass
        return texts, failed, has_images

    def _pdfplumber_page_text(self, pdf_path: str, indices: List[int]) -> Dict[int, str]:
        """Best-effort text for specific 0-based pages via pdfplumber.

        Tried as a cheaper alternative to OCR when pypdf's font/``/Differences``
        resolution fails (see :func:`_looks_like_encoded_glyphs`): pdfplumber
        (pdfminer.six) has independent font-handling code that sometimes succeeds
        where pypdf's does not, and it's already a goblintools dependency (used for
        table extraction), so trying it first costs nothing extra to install.
        """
        out: Dict[int, str] = {}
        try:
            import pdfplumber
        except ImportError:
            return out
        try:
            with pdfplumber.open(pdf_path) as pdf:
                for idx in indices:
                    if idx < 0 or idx >= len(pdf.pages):
                        continue
                    page = pdf.pages[idx]
                    try:
                        out[idx] = page.extract_text() or ""
                    except Exception as e:
                        log_warning(
                            logger, f"pdfplumber failed on page {idx} of {pdf_path}: {e}"
                        )
                    finally:
                        close = getattr(page, "close", None)
                        if close is not None:
                            close()
        except Exception as e:
            log_warning(logger, f"pdfplumber failed to open {pdf_path}: {e}")
        return out

    def _poppler_page_text(self, pdf_path: str, indices: List[int]) -> Dict[int, str]:
        """Best-effort text for specific 0-based pages via poppler's ``pdftotext``.

        Tried after pdfplumber and before OCR in the broken-text-layer recovery
        chain: a third independent engine (poppler, not pdfminer or pypdf) with no
        Python build dependency — just the ``pdftotext`` binary that ``pdf2image``
        already needs. One subprocess per page keeps each call's output bounded.
        """
        out: Dict[int, str] = {}
        exe = shutil.which("pdftotext")
        if not exe:
            log_warning(
                logger,
                "pdftotext (poppler-utils) not found on PATH; skipping poppler "
                "recovery step.",
            )
            return out
        for idx in indices:
            if idx < 0:
                continue
            page_no = str(idx + 1)
            try:
                proc = subprocess.run(
                    [exe, "-q", "-f", page_no, "-l", page_no, "--", pdf_path, "-"],
                    capture_output=True,
                    timeout=_POPPLER_TIMEOUT,
                    check=False,
                )
            except (subprocess.SubprocessError, OSError) as e:
                log_warning(
                    logger, f"pdftotext failed on page {idx} of {pdf_path}: {e}"
                )
                continue
            if proc.returncode != 0:
                log_warning(
                    logger,
                    f"pdftotext exited {proc.returncode} on page {idx} of {pdf_path}",
                )
                continue
            if len(proc.stdout) > _POPPLER_MAX_PAGE_BYTES:
                log_warning(
                    logger,
                    f"pdftotext output for page {idx} of {pdf_path} exceeds "
                    f"{_POPPLER_MAX_PAGE_BYTES} bytes; discarding.",
                )
                continue
            out[idx] = proc.stdout.decode("utf-8", "replace")
        return out

    def _poppler_whole_doc_text(
        self, pdf_path: str, n_pages: int
    ) -> Optional[List[str]]:
        """Best-effort per-page text for the whole PDF via a single ``pdftotext`` call.

        Used when whitespace fragmentation looks document-wide: one subprocess instead
        of one per page. ``pdftotext`` emits a form-feed (``\\f``) between pages, so the
        output splits into *n_pages* blocks. Returns ``None`` (caller falls back to the
        per-page chain) on any failure or when the block count does not match *n_pages*.
        """
        exe = shutil.which("pdftotext")
        if not exe:
            log_warning(
                logger,
                "pdftotext (poppler-utils) not found on PATH; skipping whole-doc "
                "poppler recovery step.",
            )
            return None
        timeout = min(
            _POPPLER_TIMEOUT * max(1, (n_pages + 9) // 10), _POPPLER_DOC_TIMEOUT_CAP
        )
        try:
            proc = subprocess.run(
                [exe, "-q", "--", pdf_path, "-"],
                capture_output=True,
                timeout=timeout,
                check=False,
            )
        except (subprocess.SubprocessError, OSError) as e:
            log_warning(logger, f"whole-doc pdftotext failed for {pdf_path}: {e}")
            return None
        if proc.returncode != 0:
            log_warning(
                logger, f"whole-doc pdftotext exited {proc.returncode} for {pdf_path}"
            )
            return None
        if len(proc.stdout) > _POPPLER_MAX_DOC_BYTES:
            log_warning(
                logger,
                f"whole-doc pdftotext output for {pdf_path} exceeds "
                f"{_POPPLER_MAX_DOC_BYTES} bytes; discarding.",
            )
            return None
        blocks = proc.stdout.decode("utf-8", "replace").split("\f")
        if blocks and not blocks[-1].strip():
            blocks = blocks[:-1]
        if len(blocks) != n_pages:
            log_warning(
                logger,
                f"whole-doc pdftotext for {pdf_path}: {len(blocks)} page block(s) vs "
                f"{n_pages} pypdf page(s); using per-page fallback.",
            )
            return None
        return blocks[:n_pages]

    def _recover_glyph_garbage_pages(
        self,
        file_path: str,
        page_texts: List[str],
        skip_indices: Set[int],
        report: Optional[ExtractionReport] = None,
    ) -> List[str]:
        """Replace pages whose text layer looks broken — glyph-name garbage, a
        per-glyph substitution cipher, or a whitespace-fragmented layer.

        Chain: one whole-doc ``pdftotext`` call when fragmentation looks document-wide,
        then pdfplumber -> poppler ``pdftotext`` (per page) -> per-page OCR (if a
        handler is set). Pages in *skip_indices* (already handled as pypdf read
        failures) are left alone. Mutates and returns *page_texts*; fills *report*
        page statuses when a report is given.
        """
        broken_pages = {
            i
            for i, t in enumerate(page_texts)
            if i not in skip_indices and _text_layer_looks_broken(t)
        }
        if report is not None:
            for i in broken_pages:
                if 0 <= i < len(report.pages):
                    report.pages[i].broken_before = True
        if not broken_pages:
            return page_texts

        log_warning(
            logger,
            f"{len(broken_pages)} page(s) of {file_path} have a broken text layer "
            "(glyph-name garbage, per-glyph substitution cipher, or whitespace "
            "fragmentation); trying pdfplumber, then poppler, then OCR.",
        )

        def _mark(idx: int, status: str, engine: str) -> None:
            if report is not None and 0 <= idx < len(report.pages):
                report.pages[idx].status = status
                report.pages[idx].engine = engine

        def _accept(idx: int, cand: str) -> bool:
            if not cand or not _has_meaningful_text(cand):
                return False
            if _text_layer_looks_broken(cand):
                return False
            return _recovery_is_improvement(page_texts[idx], cand)

        remaining = set(broken_pages)

        for idx in sorted(remaining):
            cand = _decode_symbol_font_text(page_texts[idx])
            if cand is not None and _accept(idx, cand):
                page_texts[idx] = cand
                _mark(idx, RECOVERED, "symbol-font")
                remaining.discard(idx)

        # Whitespace fragmentation is usually a document-wide producer trait, not
        # per-page corruption: when most broken pages are fragmented, one whole-doc
        # pdftotext call is far cheaper than a subprocess per page.
        frag_pages = {
            i for i in broken_pages if _looks_like_whitespace_fragmented(page_texts[i])
        }
        if frag_pages and len(frag_pages) >= _FRAGMENT_DOC_PAGE_FRACTION * len(
            broken_pages
        ):
            whole = self._poppler_whole_doc_text(file_path, len(page_texts))
            if whole:
                for idx in sorted(frag_pages):
                    cand = whole[idx] if idx < len(whole) else ""
                    if _accept(idx, cand):
                        page_texts[idx] = cand
                        _mark(idx, RECOVERED, "poppler")
                        remaining.discard(idx)

        for engine_name, getter in (
            ("pdfplumber", self._pdfplumber_page_text),
            ("poppler", self._poppler_page_text),
        ):
            if not remaining:
                break
            try:
                got = getter(file_path, sorted(remaining))
            except Exception as e:  # never abort the caller
                log_warning(
                    logger, f"{engine_name} recovery failed for {file_path}: {e}"
                )
                got = {}
            for idx in sorted(remaining):
                cand = got.get(idx, "")
                if _accept(idx, cand):
                    page_texts[idx] = cand
                    _mark(idx, RECOVERED, engine_name)
                    remaining.discard(idx)

        # Spend OCR only on pages with strong evidence of corruption — unambiguous
        # glyph-name garbage, a cipher rate well past the detection threshold, or a
        # whitespace-fragmented layer the text engines could not de-fragment.
        # Milder flags (heavily tabular pages, borderline corruption) are reported
        # as corrupt rather than OCR'd, since OCR of a table is usually worse.
        ocr_worthy = {
            idx
            for idx in remaining
            if _looks_like_encoded_glyphs(page_texts[idx])
            or _substitution_cipher_score(page_texts[idx]) >= _SUBST_CIPHER_MIDCAP_STRONG
            or _looks_like_whitespace_fragmented(page_texts[idx])
        }
        ocr_worthy -= self._blank_pages_without_images(file_path, ocr_worthy, page_texts)
        if ocr_worthy and self.ocr_handler:
            logger.info(
                "OCR fallback for %d page(s) of %s (pypdf, pdfplumber and poppler "
                "all produced a broken text layer)",
                len(ocr_worthy),
                file_path,
            )
            ocr_by_page = self.ocr_handler.extract_text_from_pdf_page_indices(
                file_path, sorted(ocr_worthy)
            )
            ocr_failures = self._ocr_failures()
            for idx in sorted(ocr_worthy):
                cand = ocr_by_page.get(idx, "")
                if cand:
                    page_texts[idx] = cand
                    _mark(idx, RECOVERED, "ocr")
                    remaining.discard(idx)
            self._mark_ocr_failures(report, ocr_failures)

        for idx in sorted(remaining):
            _mark(idx, CORRUPT_UNRECOVERABLE, "")
            log_warning(
                logger,
                f"page {idx} of {file_path} still has a broken text layer after "
                + (
                    "pdfplumber, poppler and OCR"
                    if self.ocr_handler
                    else "pdfplumber and poppler, and no OCR handler was provided"
                ),
            )

        return page_texts

    @with_relaxed_pypdf_limits
    def _blank_pages_without_images(
        self, file_path: str, indices: Set[int], page_texts: List[str]
    ) -> Set[int]:
        blank = {i for i in indices if not page_texts[i].strip()}
        if not blank:
            return set()
        try:
            with open(file_path, "rb") as fh:
                reader = PdfReader(fh)
                return {i for i in blank if not _page_may_hold_image(reader.pages[i])}
        except Exception:
            return set()

    def _ocr_failures(self) -> Dict[int, str]:
        failures = getattr(self.ocr_handler, "last_failed_pages", None)
        return dict(failures) if isinstance(failures, dict) else {}

    @staticmethod
    def _mark_ocr_failures(report: Optional[ExtractionReport], failures: Dict[int, str]) -> None:
        if report is None:
            return
        for idx, reason in failures.items():
            if 0 <= idx < len(report.pages):
                page = report.pages[idx]
                page.status = CORRUPT_UNRECOVERABLE
                page.engine = ""
                page.ocr_error = reason

    def _merge_page_texts(
        self, primary: List[str], secondary: List[str]
    ) -> Tuple[List[str], Set[int]]:
        """Fill empty primary slots from secondary; return merged list and still-empty indices."""
        n = max(len(primary), len(secondary))
        merged = []
        for i in range(n):
            a = primary[i] if i < len(primary) else ""
            b = secondary[i] if i < len(secondary) else ""
            merged.append(a if (a and a.strip()) else (b or ""))
        failed = {i for i, t in enumerate(merged) if not (t and t.strip())}
        return merged, failed

    @with_relaxed_pypdf_limits
    def _resave_pdf(self, file_path: str) -> str:
        """Resave PDF to fix potential xref/stream issues (used as second attempt)."""
        reader = PdfReader(file_path)
        writer = PdfWriter()
        for page in reader.pages:
            writer.add_page(page)

        output_path = Path(file_path).with_suffix(".resaved.pdf")
        with open(output_path, "wb") as f:
            writer.write(f)

        return str(output_path)

    def validate_installation(self) -> Dict[str, bool]:
        """Check if all dependencies are properly installed"""
        results = {}

        # Check Tesseract
        try:
            import pytesseract
            pytesseract.get_tesseract_version()
            results['tesseract'] = True
        except Exception:
            results['tesseract'] = False

        # Check AWS credentials (use ocr_handler.use_aws in case we fell back to local)
        if self.ocr_handler and self.ocr_handler.use_aws:
            try:
                self.ocr_handler.textract_client.list_document_analysis_jobs
                results['aws_textract'] = True
            except Exception:
                results['aws_textract'] = False

        return results

    # Individual parser methods
    @with_relaxed_pypdf_limits
    def _extract_pdf(self, file_path: str) -> str:
        """PyPDF text; resave retry; pdfplumber/poppler/OCR recovery for broken text
        layers; per-page OCR for gaps when a handler is set."""
        temp_file: Optional[str] = None
        page_texts: List[str] = []
        has_images = False
        extracted_text = ""
        ocr_known: Dict[int, str] = {}
        report = ExtractionReport(path=file_path)

        def run_pypdf(path: str) -> Tuple[List[str], Set[int], bool]:
            return self._pypdf_extract_pages(path)

        try:
            try:
                page_texts, failed, has_images = run_pypdf(file_path)
            except Exception as e:
                log_warning(
                    logger,
                    f"PyPDF read failed on original {file_path}: {e}; trying resaved copy.",
                )
                page_texts, failed, has_images = [], set(), False
                temp_file = self._resave_pdf(file_path)
                page_texts, failed, has_images = run_pypdf(temp_file)
            else:
                limit_failures = set(self._pypdf_limit_failures)
                if failed and not failed - limit_failures:
                    logger.info(
                        "PyPDF resave skipped for %s: %d page(s) hit a pypdf limit (LimitReachedError)",
                        file_path,
                        len(failed),
                    )
                elif failed:
                    try:
                        temp_file = self._resave_pdf(file_path)
                        alt_texts, _alt_failed, alt_img = run_pypdf(temp_file)
                        page_texts, still_failed = self._merge_page_texts(
                            page_texts, alt_texts
                        )
                        has_images = has_images or alt_img
                        failed = still_failed
                    except Exception as e:
                        log_warning(
                            logger,
                            f"PyPDF resave retry failed for {file_path}: {e}",
                        )

            report.pages = [
                PageExtraction(index=i, engine="pypdf")
                for i in range(len(page_texts))
            ]

            if failed and self.ocr_handler:
                logger.info(
                    "OCR fallback for %d page(s) of %s (PyPDF could not decode them)",
                    len(failed),
                    file_path,
                )
                ocr_by_page = self.ocr_handler.extract_text_from_pdf_page_indices(
                    file_path, sorted(failed)
                )
                for idx in failed:
                    if idx in ocr_by_page and ocr_by_page[idx]:
                        page_texts[idx] = ocr_by_page[idx]
                        if 0 <= idx < len(report.pages):
                            report.pages[idx].status = RECOVERED
                            report.pages[idx].engine = "ocr"
                self._mark_ocr_failures(report, self._ocr_failures())

            page_texts = self._recover_glyph_garbage_pages(
                file_path, page_texts, failed, report
            )
            ocr_known = {
                pe.index: page_texts[pe.index]
                for pe in report.pages
                if pe.status == RECOVERED and pe.engine == "ocr"
                and 0 <= pe.index < len(page_texts) and page_texts[pe.index]
            }

            if self.extract_tables and page_texts:
                page_texts = self._merge_tables_into_page_texts(file_path, page_texts)

            extracted_text = "\n".join(page_texts)

        except Exception as e:
            logger.error(f"Failed to open PDF {file_path}: {e}")
            self.last_extraction_report = None
            return ""
        finally:
            if temp_file and os.path.exists(temp_file):
                try:
                    os.remove(temp_file)
                except OSError:
                    pass

        for pe, txt in zip(report.pages, page_texts):
            if pe.status == CLEAN and not (txt and txt.strip()):
                pe.status = CORRUPT_UNRECOVERABLE
                pe.engine = ""

        _annotate_short_token_ratios(report, page_texts)

        # Whole-document safety net: catches pages that individually stayed under the
        # per-page thresholds but still add up to unreadable output, the pre-existing
        # blank/corrupt-page case, and a whole-document substitution cipher. Not gated
        # on has_images: OCR rasterizes regardless, and a broken font /Differences
        # encoding has nothing to do with embedded images.
        unhandled_text = "\n".join(
            txt for pe, txt in zip(report.pages, page_texts) if pe.status != RECOVERED
        ) if len(report.pages) == len(page_texts) else extracted_text
        if (
            not _has_meaningful_text(extracted_text)
            or (_looks_like_encoded_glyphs(extracted_text) and _looks_like_encoded_glyphs(unhandled_text))
            or min(
                _substitution_cipher_score(extracted_text),
                _substitution_cipher_score(unhandled_text),
            ) >= _SUBST_CIPHER_MIDCAP_STRONG
        ):
            if self.ocr_handler:
                logger.info(f"OCR required for file: {file_path}")
                if ocr_known:
                    logger.info(
                        "%s: reusing %d page(s) already read by OCR",
                        file_path,
                        len(ocr_known),
                    )
                    ocr_text = self.ocr_handler.extract_text_from_pdf(file_path, known=ocr_known)
                else:
                    ocr_text = self.ocr_handler.extract_text_from_pdf(file_path)
                report.used_ocr = True
                for pe in report.pages:
                    if pe.status in (CLEAN, CORRUPT_UNRECOVERABLE):
                        pe.status = RECOVERED
                        pe.engine = "ocr"
                    pe.ocr_error = ""
                self._mark_ocr_failures(report, self._ocr_failures())
                report.recompute_overall()
                if report.demote_to_clean_if_fully_ocr_recovered():
                    logger.info(
                        "%s: scanned PDF re-read end to end via OCR (%d page(s))",
                        file_path,
                        len(report.pages),
                    )
                self.last_extraction_report = report
                self._log_report_warning(report)
                return ocr_text
            log_warning(
                logger,
                f"The file {file_path} requires OCR but no handler was provided.",
            )
            for pe in report.pages:
                if pe.status == CLEAN:
                    pe.status = CORRUPT_UNRECOVERABLE
                    pe.engine = ""

        report.recompute_overall()
        if report.demote_to_clean_if_fully_ocr_recovered():
            logger.info(
                "%s: OCR recovered %d of %d page(s)",
                file_path,
                sum(1 for pe in report.pages if pe.status == RECOVERED and pe.engine == "ocr"),
                len(report.pages),
            )
        self.last_extraction_report = report
        self._log_report_warning(report)
        return extracted_text

    def _log_report_warning(self, report: ExtractionReport) -> None:
        """Emit one structured warning when the last extraction is not fully clean."""
        if report.is_clean:
            return
        n_recovered = sum(1 for p in report.pages if p.status == RECOVERED)
        n_corrupt = sum(1 for p in report.pages if p.status == CORRUPT_UNRECOVERABLE)
        by_engine: Dict[str, int] = {}
        for p in report.pages:
            if p.status == RECOVERED and p.engine:
                by_engine[p.engine] = by_engine.get(p.engine, 0) + 1
        detail = ", ".join(f"{k}:{v}" for k, v in sorted(by_engine.items())) or "none"
        log_warning(
            logger,
            f"{report.path}: text-layer confidence '{report.overall_status}' "
            f"({len(report.pages)} pages, {n_recovered} recovered [{detail}], "
            f"{n_corrupt} still corrupt)",
        )

    def _merge_tables_into_page_texts(
        self, file_path: str, page_texts: List[str]
    ) -> List[str]:
        """Append Markdown tables after each page's pypdf text."""
        try:
            tables = extract_pdf_tables(file_path, max_pages=len(page_texts))
        except ImportError as e:
            log_warning(logger, str(e))
            return page_texts
        except Exception as e:
            log_warning(logger, f"Table extraction skipped for {file_path}: {e}")
            return page_texts

        if not tables:
            return page_texts

        by_page = tables_by_page(tables)
        merged: List[str] = []
        for i, text in enumerate(page_texts):
            page_num = i + 1
            page_tables = by_page.get(page_num, [])
            if not page_tables:
                merged.append(text)
                continue
            block = format_tables_for_page(
                page_tables, page=page_num, table_format=self.table_format
            )
            if block:
                base = text.rstrip()
                merged.append(f"{base}\n\n{block}" if base else block)
            else:
                merged.append(text)
        return merged

    def _extract_image(self, file_path: str) -> str:
        """OCR a standalone image (JPEG/PNG/TIFF; multi-page TIFF frame by frame).

        Opt-in: without ``ocr_images`` and an OCR handler the image stays empty
        (the pre-0.12 behaviour), logged at DEBUG so folders full of images do not
        flood consumers' logs. Either way the report records what happened.
        """
        report = ExtractionReport(path=file_path)
        self.last_extraction_report = report
        if not (self.ocr_images and self.ocr_handler is not None):
            logger.debug(
                "Image OCR disabled (TextExtractor(ocr_handler=True, ocr_images=True)); skipping %s",
                file_path,
            )
            report.pages.append(PageExtraction(index=0, status=CORRUPT_UNRECOVERABLE, engine=""))
            report.recompute_overall()
            return ""

        texts: List[str] = []
        with Image.open(file_path) as image:
            for index, frame in enumerate(ImageSequence.Iterator(image)):
                if index >= _IMAGE_MAX_FRAMES:
                    log_warning(
                        logger,
                        f"Image has more than {_IMAGE_MAX_FRAMES} frames; OCR stopped at the cap: {file_path}",
                    )
                    break
                frame_text = self.ocr_handler.extract_text_from_image(frame.convert("RGB"))
                report.pages.append(PageExtraction(
                    index=index,
                    status=CLEAN if frame_text else CORRUPT_UNRECOVERABLE,
                    engine="ocr",
                    ocr_error=self._ocr_failures().get(0, ""),
                ))
                if frame_text:
                    texts.append(frame_text)
        report.recompute_overall()
        return "\n\n".join(texts)

    def _extract_doc(self, file_path: str) -> str:
        try:
            with open(file_path, 'rb') as f:
                header = f.read(len(_OLE2_MAGIC))
        except OSError as e:
            log_warning(logger, f"Could not read DOC file {file_path}: {e}")
            return ""
        if header == _OLE2_MAGIC:
            return self._antiword_text(file_path)
        detected = FileValidator.detect_extension_from_magic(file_path)
        if detected == '.rtf':
            return self._extract_rtf(file_path)
        if detected == '.docx':
            return self._extract_docx(file_path)
        if detected == '.odt':
            return self._extract_odt(file_path)
        log_warning(
            logger,
            f"DOC file {file_path} is not Word 97-2003, RTF, DOCX or ODT content; skipping.",
        )
        return ""

    def _antiword_text(self, file_path: str) -> str:
        exe = shutil.which("antiword")
        if not exe:
            if not getattr(self, "_antiword_warned", False):
                log_warning(
                    logger,
                    "antiword not found on PATH; Word 97-2003 .doc files return no text.",
                )
                self._antiword_warned = True
            return ""
        try:
            proc = subprocess.run(
                [exe, "-m", "UTF-8.txt", "--", file_path],
                capture_output=True,
                timeout=_ANTIWORD_TIMEOUT,
                check=False,
            )
        except (subprocess.SubprocessError, OSError) as e:
            log_warning(logger, f"antiword failed for {file_path}: {e}")
            return ""
        if proc.returncode != 0:
            log_warning(logger, f"antiword exited {proc.returncode} for {file_path}")
            return ""
        if len(proc.stdout) > _ANTIWORD_MAX_BYTES:
            log_warning(
                logger,
                f"antiword output for {file_path} exceeds {_ANTIWORD_MAX_BYTES} bytes; discarding.",
            )
            return ""
        return proc.stdout.decode("utf-8", "replace")

    def _extract_docx(self, file_path: str) -> str:
        """Extract text from DOCX files."""
        walker = _DocxTextWalker()
        try:
            document = docx.Document(file_path)
        except Exception as e:
            lines = self._extract_docx_raw(file_path, walker, e)
            if lines is None:
                return ""
        else:
            try:
                lines = walker.blocks(document.element.body)
                lines.extend(walker.related_parts(_docx_related_parts(document.part)))
            except Exception as e:
                logger.error(f"Error processing DOCX file {file_path}: {e}")
                return ""
        if walker.truncated:
            log_warning(
                logger,
                f"DOCX nesting deeper than {_DOCX_MAX_NESTING_DEPTH} levels skipped in {file_path}",
            )
        return "\n".join(lines)

    @staticmethod
    def _extract_docx_raw(file_path: str, walker: "_DocxTextWalker", open_error: Exception) -> Optional[List[str]]:
        try:
            with zipfile.ZipFile(file_path) as archive:
                package = _DocxRawPackage(archive)
                body = package.body()
                if body is None:
                    raise ValueError("word/document.xml has no w:body")
                lines = walker.blocks(body)
                lines.extend(walker.related_parts(package.parts_of_type))
        except Exception as e:
            logger.error(f"Error processing DOCX file {file_path}: {open_error}; fallback read failed: {e}")
            return None
        log_warning(logger, f"python-docx could not open {file_path} ({open_error}); used fallback read of word/document.xml")
        return lines

    def _extract_txt(self, file_path: str) -> str:
        """Extract text from plain text files."""
        try:
            with open(file_path, 'r', encoding='utf-8') as file:
                return file.read()
        except UnicodeDecodeError:
            try:
                with open(file_path, 'r', encoding='latin-1') as file:
                    return file.read()
            except Exception as e:
                logger.error(f"Error processing TXT file {file_path}: {e}")
                return ""

    def _extract_pptx(self, file_path: str) -> str:
        """Extract text from PowerPoint files."""
        try:
            prs = Presentation(file_path)
            truncated = [False]
            lines: List[str] = []
            for slide in prs.slides:
                lines.extend(_pptx_shape_lines(slide.shapes, 0, truncated))
            if truncated[0]:
                log_warning(
                    logger,
                    f"PPTX group nesting deeper than {_PPTX_MAX_GROUP_DEPTH} levels skipped in {file_path}",
                )
            return "\n".join(lines)
        except Exception as e:
            logger.error(f"Error processing PPTX file {file_path}: {e}")
            return ""

    def _extract_html(self, file_path: str) -> str:
        """Extract text from HTML files."""
        encodings = ['utf-8', 'latin-1']
        for encoding in encodings:
            try:
                with open(file_path, 'r', encoding=encoding) as file:
                    soup = BeautifulSoup(file.read(), 'html.parser')
                    return soup.get_text(separator=' ', strip=True)
            except UnicodeDecodeError:
                continue
            except Exception as e:
                logger.error(f"Error processing HTML file {file_path}: {e}")
                break
        return ""

    def _extract_odt(self, file_path: str) -> str:
        """Extract text from OpenDocument Text files."""
        try:
            doc = load(file_path)
            return ' '.join(
                teletype.extractText(element)
                for element in _odt_text_blocks(doc)
            )
        except Exception as e:
            logger.error(f"Error processing ODT file {file_path}: {e}")
            return ""

    def _extract_rtf(self, file_path: str) -> str:
        """Extract text from RTF files."""
        try:
            with open(file_path, 'rb') as file:
                return rtf_to_text(_rtf_source_text(file.read()), errors='ignore')
        except Exception as e:
            logger.error(f"Error processing RTF file {file_path}: {e}")
            return ""

    def _extract_csv(self, file_path: str) -> str:
        """Extract text from CSV files."""
        try:
            with open(file_path, 'r', encoding='utf-8') as file:
                return ' '.join(
                    ' '.join(row)
                    for row in csv.reader(file)
                    if any(field.strip() for field in row)
                )
        except Exception as e:
            logger.error(f"Error processing CSV file {file_path}: {e}")
            return ""

    def _extract_xml(self, file_path: str) -> str:
        """Extract text from XML files."""
        try:
            tree = ET.parse(file_path)
            return ' '.join(
                elem.text.strip()
                for elem in tree.iter()
                if elem.text and elem.text.strip()
            )
        except Exception as e:
            logger.error(f"Error processing XML file {file_path}: {e}")
            return ""

    def _extract_xlsx(self, file_path: str) -> str:
        """Extract evaluated text content from Excel files."""
        try:
            wb = openpyxl.load_workbook(file_path, data_only=True, read_only=True)
            try:
                texts = []
                for sheet in wb.worksheets:
                    sheet.reset_dimensions()
                    for row in sheet.iter_rows(values_only=True):
                        for cell in row:
                            if cell is not None:
                                texts.append(str(cell))
                return ' '.join(texts)
            finally:
                wb.close()
        except Exception as e:
            logger.error(f"Error processing XLSX file {file_path}: {e}")
            return ""

    def _extract_xls(self, file_path: str) -> str:
        """Extract text from legacy Excel files."""
        try:
            book = xlrd.open_workbook(file_path, formatting_info=False)
            texts = []
            for sheet in book.sheets():
                for row_idx in range(sheet.nrows):
                    for cell in sheet.row(row_idx):
                        text = _xls_cell_text(cell, book.datemode)
                        if text:
                            texts.append(text)
            return ' '.join(texts)
        except Exception as e:
            logger.error(f"Error processing XLS file {file_path}: {e}")
            return ""

    def _extract_ods(self, file_path: str) -> str:
        """Extract text from OpenDocument Spreadsheets."""
        try:
            doc = load(file_path)
            return '\n'.join(
                teletype.extractText(p)
                for p in doc.getElementsByType(P)
            )
        except Exception as e:
            logger.error(f"Error processing ODS file {file_path}: {e}")
            return ""

    def _extract_dbf(self, file_path: str) -> str:
        """Extract text from DBF database files."""
        try:
            dbf = DBF(
                file_path,
                load=True,
                encoding=None if _dbf_declares_code_page(file_path) else "cp1252",
                ignore_missing_memofile=True,
                char_decode_errors="replace",
            )
            return ' '.join(
                f"{key}: {value}"
                for record in dbf
                for key, value in record.items()
            )
        except Exception as e:
            logger.error(f"Error processing DBF file {file_path}: {e}")
            return ""
