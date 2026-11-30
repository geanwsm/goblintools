import re
import unicodedata
import zipfile
from typing import Iterable, List, Optional, Set

from lxml import etree

OFFICE_COVERAGE_WARN_THRESHOLD = 0.95

_W = "{http://schemas.openxmlformats.org/wordprocessingml/2006/main}"
_A = "{http://schemas.openxmlformats.org/drawingml/2006/main}"
_TEXT = "{urn:oasis:names:tc:opendocument:xmlns:text:1.0}"
_OFFICE = "{urn:oasis:names:tc:opendocument:xmlns:office:1.0}"

_MIN_WORD_LENGTH = 4
_MAX_PART_BYTES = 64_000_000
_DOCX_PARTS = re.compile(r"^word/(document|header\d*|footer\d*|footnotes|endnotes)\.xml$")
_PPTX_PARTS = re.compile(r"^ppt/slides/slide\d+\.xml$")
_ODT_MIMETYPE = b"application/vnd.oasis.opendocument.text"

_DOCX_SPACE_TAGS = frozenset({_W + "br", _W + "cr", _W + "tab", _W + "ptab"})
_DOCX_HIDDEN_ANCESTORS = frozenset({_W + "del", _W + "moveFrom"})
_PPTX_SPACE_TAGS = frozenset({_A + "br"})
_ODT_SPACE_TAGS = frozenset({_TEXT + "line-break", _TEXT + "tab", _TEXT + "s"})
_ODT_BLOCK_TAGS = frozenset({_TEXT + "p", _TEXT + "h"})
_ODT_SKIPPED_TAGS = frozenset({_TEXT + "tracked-changes"})

_PARSER = etree.XMLParser(resolve_entities=False, no_network=True, huge_tree=False)


def words(text: str) -> Set[str]:
    folded = unicodedata.normalize("NFKD", text).encode("ascii", "ignore").decode().lower()
    return {word for word in re.findall(r"[a-z0-9]+", folded) if len(word) >= _MIN_WORD_LENGTH}


def text_coverage(file_path: str, extracted_text: str) -> Optional[float]:
    reference = reference_words(file_path)
    if not reference:
        return None
    return round(len(reference & words(extracted_text)) / len(reference), 4)


def reference_words(file_path: str) -> Optional[Set[str]]:
    if not zipfile.is_zipfile(file_path):
        return None
    with zipfile.ZipFile(file_path) as archive:
        names = archive.namelist()
        if "word/document.xml" in names:
            return _collect(archive, sorted(n for n in names if _DOCX_PARTS.match(n)), _docx_text)
        slides = sorted(n for n in names if _PPTX_PARTS.match(n))
        if slides:
            return _collect(archive, slides, _pptx_text)
        if "content.xml" in names and "mimetype" in names and _read(archive, "mimetype").startswith(_ODT_MIMETYPE):
            return _collect(archive, ["content.xml"], _odt_text)
    return None


def _collect(archive: zipfile.ZipFile, parts: Iterable[str], to_text) -> Set[str]:
    found: Set[str] = set()
    for part in parts:
        found |= words(to_text(etree.fromstring(_read(archive, part), _PARSER)))
    return found


def _read(archive: zipfile.ZipFile, name: str) -> bytes:
    if archive.getinfo(name).file_size > _MAX_PART_BYTES:
        raise ValueError(f"Office part {name} exceeds {_MAX_PART_BYTES} bytes")
    return archive.read(name)


def _docx_text(root) -> str:
    chunks: List[str] = []
    for element in root.iter(_W + "p", _W + "t", *_DOCX_SPACE_TAGS):
        if element.tag == _W + "t":
            if not _docx_hidden(element):
                chunks.append(element.text or "")
        else:
            chunks.append(" ")
    return "".join(chunks)


def _docx_hidden(text_element) -> bool:
    if any(ancestor.tag in _DOCX_HIDDEN_ANCESTORS for ancestor in text_element.iterancestors()):
        return True
    run = text_element.getparent()
    vanish = run.find(f"{_W}rPr/{_W}vanish") if run is not None else None
    return vanish is not None and vanish.get(_W + "val") not in ("0", "false", "off")


def _pptx_text(root) -> str:
    chunks: List[str] = []
    for element in root.iter(_A + "p", _A + "t", *_PPTX_SPACE_TAGS):
        chunks.append(element.text or "" if element.tag == _A + "t" else " ")
    return "".join(chunks)


def _odt_text(root) -> str:
    body = root.find(_OFFICE + "body")
    if body is None:
        return ""
    chunks: List[str] = []
    skipped = 0
    for event, element in etree.iterwalk(body, events=("start", "end")):
        if not isinstance(element.tag, str):
            continue
        if element.tag in _ODT_SKIPPED_TAGS:
            skipped += 1 if event == "start" else -1
            if event == "end" and not skipped:
                chunks.append(element.tail or "")
            continue
        if skipped:
            continue
        if event == "start":
            if element.tag in _ODT_SPACE_TAGS or element.tag in _ODT_BLOCK_TAGS:
                chunks.append(" ")
            if element.tag not in _ODT_SPACE_TAGS:
                chunks.append(element.text or "")
        else:
            chunks.append(element.tail or "")
    return "".join(chunks)
