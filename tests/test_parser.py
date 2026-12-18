"""Tests for TextExtractor."""
import logging
import os
import re
import shutil
import subprocess
import tempfile
from pathlib import Path
from unittest.mock import MagicMock, patch

import pytest
from pypdf import PdfWriter

from goblintools import TextExtractor
from goblintools.file_handling import FileValidator
from goblintools.extraction_report import ExtractionReport, PageExtraction, RECOVERED
from goblintools.parser import (
    _SUBST_CIPHER_MIDCAP_HARD,
    _is_cipher_token,
    _letter_ratio,
    _looks_like_encoded_glyphs,
    _looks_like_glued_words,
    _looks_like_substitution_cipher,
    _looks_like_whitespace_fragmented,
    _normalize_for_detection,
    _recovery_is_improvement,
    _substitution_cipher_score,
    _text_layer_looks_broken,
    _two_char_dict_rate,
    _two_char_token_ratio,
    _whitespace_fragment_score,
)

_FIX = Path(__file__).parent / "fixtures" / "text_layer"


def test_extract_from_file_txt(sample_txt_file):
    """Test extraction from TXT file."""
    extractor = TextExtractor()
    result = extractor.extract_from_file(sample_txt_file)
    assert "file_path_pwd:" in result
    assert "Hello world" in result or "test file" in result


def test_extract_from_file_csv(sample_csv_file):
    """Test extraction from CSV file."""
    extractor = TextExtractor()
    result = extractor.extract_from_file(sample_csv_file)
    assert "file_path_pwd:" in result
    assert "col1" in result or "val1" in result


def test_extract_from_file_not_found():
    """Test extraction from non-existent file."""
    extractor = TextExtractor()
    result = extractor.extract_from_file("/nonexistent/file.txt")
    assert result == ""


def test_extract_from_file_unsupported_format():
    """Test extraction from unsupported format returns empty."""
    with tempfile.NamedTemporaryFile(suffix='.xyz', delete=False) as f:
        path = f.name
    try:
        extractor = TextExtractor()
        result = extractor.extract_from_file(path)
        assert result == ""
    finally:
        os.unlink(path)


def test_add_parser():
    """Test custom parser registration."""
    extractor = TextExtractor()

    def custom_parser(path):
        return "custom content"

    extractor.add_parser('.custom', custom_parser)

    with tempfile.NamedTemporaryFile(suffix='.custom', delete=False) as f:
        path = f.name
    try:
        result = extractor.extract_from_file(path)
        assert "custom content" in result
        assert "file_path_pwd:" in result
    finally:
        os.unlink(path)


def test_extract_from_file_no_file_path_when_whitespace_only():
    """Corrupt/blank docs may yield only whitespace; do not emit file_path_pwd without real text."""
    extractor = TextExtractor()

    def whitespace_parser(path):
        return "   \n\t  "

    extractor.add_parser('.ws', whitespace_parser)
    with tempfile.NamedTemporaryFile(suffix='.ws', delete=False) as f:
        path = f.name
    try:
        assert extractor.extract_from_file(path) == ""
    finally:
        os.unlink(path)


def test_extract_from_file_no_file_path_when_only_zero_width_and_format_chars():
    """PyPDF on damaged PDFs can return ZWSP/format chars that str.strip() does not remove."""
    extractor = TextExtractor()

    def invisible_parser(path):
        return "\u200b\u200c\u2060\ufeff"

    extractor.add_parser('.inv', invisible_parser)
    with tempfile.NamedTemporaryFile(suffix='.inv', delete=False) as f:
        path = f.name
    try:
        assert extractor.extract_from_file(path) == ""
    finally:
        os.unlink(path)


def test_extract_from_file_extensionless_pdf(caplog):
    """PDF without extension: magic bytes route to PDF parser (not 'no parser' warning)."""
    fd, path = tempfile.mkstemp(suffix="")
    os.close(fd)
    try:
        writer = PdfWriter()
        writer.add_blank_page(width=72, height=72)
        with open(path, "wb") as f:
            writer.write(f)
        assert FileValidator.detect_extension_from_magic(path) == ".pdf"
        extractor = TextExtractor()
        with caplog.at_level(logging.WARNING):
            result = extractor.extract_from_file(path)
        assert "No parser available" not in caplog.text
        # Blank page yields no extractable text — no file_path_pwd without content
        assert result == ""
    finally:
        os.unlink(path)


def test_extract_from_folder_uses_relative_path():
    """Test that file_path_pwd uses path relative to folder (as inside zip)."""
    with tempfile.TemporaryDirectory() as tmpdir:
        edital_dir = os.path.join(tmpdir, "edital")
        os.makedirs(edital_dir)
        arquivo_path = os.path.join(edital_dir, "arquivo.txt")
        with open(arquivo_path, "w") as f:
            f.write("content from edital/arquivo")
        extractor = TextExtractor()
        result = extractor.extract_from_folder(tmpdir)
        assert 'file_path_pwd:"edital/arquivo.txt"' in result
        assert "content from edital/arquivo" in result


def test_pypdf_workarounds_idempotent():
    from goblintools.pypdf_workarounds import apply_pypdf_extraction_workarounds

    apply_pypdf_extraction_workarounds()
    apply_pypdf_extraction_workarounds()


def test_pypdf_workarounds_tolerates_int_cmap_and_bad_encoding():
    """On legacy pypdf, patched get_display_str must accept int cmap values."""
    from goblintools.pypdf_workarounds import (
        apply_pypdf_extraction_workarounds,
        _uses_legacy_rtl_api,
    )
    import pypdf._text_extraction as te
    import pytest

    apply_pypdf_extraction_workarounds(force=True)
    if not _uses_legacy_rtl_api():
        pytest.skip("legacy get_display_str patch not applied on modern pypdf")

    class BadFont:
        character_map = {"A": 65, "B": "B"}
        space_width = 250
        encoding = object()
        def text_width(self, x):
            return 10 * len(x)

    text, rtl, widths = te.get_display_str(
        "",
        [1, 0, 0, 1, 0, 0],
        [1, 0, 0, 1, 0, 0],
        None,
        BadFont(),
        "AB",
        12,
        False,
        None,
    )
    assert "A" in text and "B" in text
    assert widths > 0

    out, is_str = te.get_text_operands(
        [b"AB"],
        [1, 0, 0, 1, 0, 0],
        [1, 0, 0, 1, 0, 0],
        BadFont(),
        (0, 90, 180, 270),
    )
    assert is_str is False
    assert isinstance(out, str)


def test_pypdf_workarounds_modern_keeps_stock_display_str():
    """On pypdf 6.15+, workarounds must not break stock extraction with str RTL consts."""
    from goblintools.pypdf_workarounds import (
        apply_pypdf_extraction_workarounds,
        _uses_legacy_rtl_api,
    )
    import pypdf._text_extraction as te
    import pytest

    apply_pypdf_extraction_workarounds(force=True)
    if _uses_legacy_rtl_api():
        pytest.skip("modern path not used on this pypdf")

    assert isinstance(te.CUSTOM_RTL_MIN, str)
    # Stock function still present and callable with a minimal fake font
    class Font:
        character_map = {}
        space_width = 250
        space_char = " "
        def get_text_width(self, text):
            return 10 * len(text)

    text, rtl, last = te.get_display_str(
        "",
        [1, 0, 0, 1, 0, 0],
        [1, 0, 0, 1, 0, 0],
        None,
        Font(),
        "AB",
        12,
        False,
        None,
    )
    assert text == "AB"
    # pypdf 6.15-6.19 returns the text width; 6.20+ returns the runs completed
    # by a direction change (none here).
    if isinstance(last, str):
        assert last == ""
    else:
        assert last > 0


def test_pypdf_workarounds_modern_patches_font_width():
    """On pypdf 6.15+, Font.get_text_width is wrapped wherever pypdf keeps Font."""
    from goblintools.pypdf_workarounds import (
        apply_pypdf_extraction_workarounds,
        _uses_legacy_rtl_api,
    )
    import pytest

    apply_pypdf_extraction_workarounds(force=True)
    if _uses_legacy_rtl_api():
        pytest.skip("modern path not used on this pypdf")

    try:
        from pypdf.generic._font import Font
    except ImportError:
        from pypdf._font import Font

    assert Font.get_text_width.__module__ == "goblintools.pypdf_workarounds"


def _array_stream_cap():
    from pypdf import get_configuration

    return get_configuration().array_based_stream_maximum_output_length


def test_pypdf_workarounds_leave_legacy_stream_cap_untouched_on_configuration_api():
    """pypdf 7 raises on every PdfReader if the legacy MAX_ARRAY_BASED_STREAM_OUTPUT_LENGTH changed."""
    import pypdf.filters as pypdf_filters
    from goblintools.pypdf_workarounds import (
        _configuration_api,
        apply_pypdf_extraction_workarounds,
    )

    if _configuration_api() is None:
        pytest.skip("pypdf without the Configuration API")
    legacy_default = getattr(pypdf_filters, "MAX_ARRAY_BASED_STREAM_OUTPUT_LENGTH", None)

    apply_pypdf_extraction_workarounds(force=True)

    assert getattr(pypdf_filters, "MAX_ARRAY_BASED_STREAM_OUTPUT_LENGTH", None) == legacy_default


def test_relaxed_pypdf_limits_raise_the_array_stream_cap_only_inside_the_block():
    """relaxed_pypdf_limits lifts the array-based stream cap and restores it on exit."""
    from goblintools.pypdf_workarounds import (
        STREAM_OUTPUT_CAP,
        _configuration_api,
        relaxed_pypdf_limits,
    )

    if _configuration_api() is None:
        pytest.skip("pypdf without the Configuration API")
    before = _array_stream_cap()

    with relaxed_pypdf_limits():
        inside = _array_stream_cap()

    assert inside == max(before, STREAM_OUTPUT_CAP)
    assert _array_stream_cap() == before


def test_pdf_extraction_uses_relaxed_limits_in_a_fresh_worker_thread(tmp_path):
    """Worker threads start with pypdf's default context, so the limits must be applied per call."""
    import threading

    from goblintools import parser as parser_module
    from goblintools.pypdf_workarounds import STREAM_OUTPUT_CAP, _configuration_api

    if _configuration_api() is None:
        pytest.skip("pypdf without the Configuration API")
    pdf_path = tmp_path / "edital.pdf"
    writer = PdfWriter()
    writer.add_blank_page(width=200, height=200)
    with open(pdf_path, "wb") as fh:
        writer.write(fh)
    seen_caps = []
    real_reader = parser_module.PdfReader

    def recording_reader(*args, **kwargs):
        seen_caps.append(_array_stream_cap())
        return real_reader(*args, **kwargs)

    with patch.object(parser_module, "PdfReader", side_effect=recording_reader):
        worker = threading.Thread(
            target=TextExtractor(ocr_handler=False).extract_from_file, args=(str(pdf_path),)
        )
        worker.start()
        worker.join()

    assert seen_caps
    assert all(cap >= STREAM_OUTPUT_CAP for cap in seen_caps)


def test_pypdf_workarounds_patch_legacy_stream_cap_without_configuration_api(monkeypatch):
    """Older pypdf (no Configuration API) still gets the cap through the legacy constant."""
    import pypdf.filters as pypdf_filters
    from goblintools import pypdf_workarounds

    monkeypatch.setattr(pypdf_workarounds, "_configuration_api", lambda: None)
    monkeypatch.setattr(pypdf_filters, "MAX_ARRAY_BASED_STREAM_OUTPUT_LENGTH", 75_000_000, raising=False)

    pypdf_workarounds.apply_pypdf_extraction_workarounds(force=True)
    with pypdf_workarounds.relaxed_pypdf_limits():
        patched = pypdf_filters.MAX_ARRAY_BASED_STREAM_OUTPUT_LENGTH

    assert patched == pypdf_workarounds.STREAM_OUTPUT_CAP


def test_merge_page_texts_prefers_primary_then_secondary():
    """_merge_page_texts keeps primary when present and fills blanks from secondary."""
    extractor = TextExtractor()
    merged, still_empty = extractor._merge_page_texts(["a", "", "c"], ["x", "b", ""])
    assert merged == ["a", "b", "c"]
    assert still_empty == set()


def test_validate_installation():
    """Test validate_installation returns dict with tesseract key."""
    extractor = TextExtractor()
    result = extractor.validate_installation()
    assert isinstance(result, dict)
    assert 'tesseract' in result
    assert result['tesseract'] in (True, False)


def test_looks_like_encoded_glyphs_detects_glyph_name_tokens():
    """pypdf's raw glyph-name fallback (e.g. "/143 /j0") is flagged as garbage.

    Seen in production: a font /Differences array with non-standard glyph names
    and no /ToUnicode CMap makes pypdf emit the raw PDF name object per character
    instead of the real text (bidding 19286810's edital1787272733.pdf).
    """
    garbage = " ".join(f"/{i}" for i in range(20))
    assert _looks_like_encoded_glyphs(garbage) is True


def test_looks_like_encoded_glyphs_detects_cid_markers():
    """pdfminer/pdfplumber's "(cid:143)" fallback notation is flagged as garbage
    (same root cause as the /name tokens, different library's raw-code notation)."""
    garbage = "".join(f"(cid:{i})" for i in range(20))
    assert _looks_like_encoded_glyphs(garbage) is True


def test_looks_like_encoded_glyphs_detects_low_letter_ratio():
    """Byte-substitution garbage (glyph codes mapped into punctuation/digit ASCII
    ranges) is flagged via overall letter density even without any /name or
    (cid:) token — some pdfminer fallback paths produce this instead of raising."""
    garbage = "#$%&'()*+,-./0123456789:;<=>?@" * 3
    assert _looks_like_encoded_glyphs(garbage) is True


def test_looks_like_encoded_glyphs_false_for_real_text():
    """Ordinary prose is never flagged, even with digits/punctuation mixed in."""
    real = (
        "AVISO DE DISPENSA ELETRONICA DE LICITACAO. PROCESSO ADMINISTRATIVO "
        "no 102/2026, objeto: aquisicao de material de escritorio para a "
        "prefeitura municipal, valor estimado R$ 12.345,67, prazo de entrega "
        "de 30 dias uteis contados da assinatura do contrato."
    )
    assert _looks_like_encoded_glyphs(real) is False


def test_looks_like_encoded_glyphs_false_for_short_text():
    """Below the minimum length/token thresholds, don't flag — ratios are too
    noisy on short strings to be a reliable signal."""
    assert _looks_like_encoded_glyphs("/1 /2 /3") is False
    assert _looks_like_encoded_glyphs("") is False


def test_letter_ratio_all_letters():
    assert _letter_ratio("abcde") == 1.0


def test_letter_ratio_no_letters():
    assert _letter_ratio("12345") == 0.0


def test_letter_ratio_empty_text():
    assert _letter_ratio("") == 0.0


def test_recover_glyph_garbage_pages_uses_pdfplumber_when_it_recovers_real_text():
    """When pdfplumber's own extraction of a garbage page is real text, prefer it
    over pypdf's glyph-name output and skip OCR entirely (cheaper than OCR, and
    pdfplumber is already a goblintools dependency)."""
    extractor = TextExtractor()
    garbage_page = " ".join(f"/{i}" for i in range(20))
    with patch.object(
        extractor,
        "_pdfplumber_page_text",
        return_value={0: "Texto real recuperado do pdfplumber."},
    ):
        result = extractor._recover_glyph_garbage_pages("fake.pdf", [garbage_page], set())
    assert result[0] == "Texto real recuperado do pdfplumber."


def test_recover_glyph_garbage_pages_falls_back_to_ocr_when_pdfplumber_also_garbled():
    """When pdfplumber's output is itself garbled (e.g. (cid:N) markers, the same
    /ToUnicode-less font defeating a second library), fall through to the
    configured OCR handler for that specific page."""
    extractor = TextExtractor()
    extractor.ocr_handler = MagicMock()
    extractor.ocr_handler.extract_text_from_pdf_page_indices.return_value = {
        0: "Texto real vindo do OCR."
    }
    garbage_page = " ".join(f"/{i}" for i in range(20))
    plumber_garbage = "".join(f"(cid:{i})" for i in range(20))
    with patch.object(extractor, "_pdfplumber_page_text", return_value={0: plumber_garbage}), \
         patch.object(extractor, "_poppler_page_text", return_value={0: plumber_garbage}):
        result = extractor._recover_glyph_garbage_pages("fake.pdf", [garbage_page], set())
    assert result[0] == "Texto real vindo do OCR."
    extractor.ocr_handler.extract_text_from_pdf_page_indices.assert_called_once_with(
        "fake.pdf", [0]
    )


def test_recover_glyph_garbage_pages_tries_poppler_between_plumber_and_ocr():
    """poppler pdftotext is a third independent engine tried before OCR."""
    extractor = TextExtractor()
    extractor.ocr_handler = MagicMock()
    garbage = " ".join(f"/{i}" for i in range(20))
    with patch.object(extractor, "_pdfplumber_page_text", return_value={0: garbage}), \
         patch.object(
             extractor,
             "_poppler_page_text",
             return_value={0: "Texto real recuperado pelo poppler nesta pagina."},
         ):
        result = extractor._recover_glyph_garbage_pages("fake.pdf", [garbage], set())
    assert result[0].startswith("Texto real recuperado pelo poppler")
    extractor.ocr_handler.extract_text_from_pdf_page_indices.assert_not_called()


def test_recover_glyph_garbage_pages_noop_when_no_garbage():
    """Pages with real text are left untouched; pdfplumber/OCR are never invoked."""
    extractor = TextExtractor()
    extractor.ocr_handler = MagicMock()
    page_texts = ["Texto normal de um edital de licitacao publica."]
    with patch.object(extractor, "_pdfplumber_page_text") as mock_plumber:
        result = extractor._recover_glyph_garbage_pages("fake.pdf", page_texts, set())
    mock_plumber.assert_not_called()
    extractor.ocr_handler.extract_text_from_pdf_page_indices.assert_not_called()
    assert result == page_texts


def test_recover_glyph_garbage_pages_skips_already_failed_indices():
    """Pages already recorded as pypdf read-failures (skip_indices) are left to
    the earlier OCR-on-failure path and not re-checked here."""
    extractor = TextExtractor()
    garbage_page = " ".join(f"/{i}" for i in range(20))
    with patch.object(extractor, "_pdfplumber_page_text") as mock_plumber:
        result = extractor._recover_glyph_garbage_pages("fake.pdf", [garbage_page], {0})
    mock_plumber.assert_not_called()
    assert result == [garbage_page]


# --- per-glyph substitution cipher detection ---------------------------------


def test_is_cipher_token():
    assert _is_cipher_token("soQdaJHP")
    assert _is_cipher_token("LICITAgAO")
    assert _is_cipher_token("automáƟca")        # ti -> Ɵ (U+019F) substitution
    assert not _is_cipher_token("PREGÃO")
    assert not _is_cipher_token("edital")
    assert not _is_cipher_token("CNPJ")
    assert not _is_cipher_token("kW")           # too short
    assert not _is_cipher_token("unRolo")       # unit glued to a real word (layout)
    assert not _is_cipher_token("kgChapa")


def test_is_cipher_token_excludes_alloy_codes():
    """AWS/ASME welding filler-metal codes (common in engineering tenders) are
    CamelCase but not corruption."""
    for code in ("ENiCrFe", "ERNiCrMo", "ENiCrCoMo", "ERNiCrCoMo", "ENiCu"):
        assert not _is_cipher_token(code)


def test_normalize_for_detection_folds_ligatures_and_strips_urls():
    """The cipher detector inspects NFKC-folded, URL-free text."""
    assert _normalize_for_detection("classiﬁcado") == "classificado"
    assert _normalize_for_detection("2º item") == "2o item"
    out = _normalize_for_detection("veja https://x.com/AbCdEf e www.y.com/Zz aqui")
    assert "http" not in out and "www." not in out
    assert out.split() == ["veja", "e", "aqui"]


def test_looks_like_glued_words_true_for_no_space_extraction():
    """A no-space PDF extraction concatenates real words into one CamelCase token."""
    for glued in (
        "TenhamcontrariadoaLegislaçãoetermosdopresente",
        "InstruçõesNormativas",
        "ModelodeProposta",
        "NotadaPropostaFinanceira",
        "MinutadoTermodeRegistrodePreços",
        "JacquelinedeSouzaMonteiro",
        "bateriasparareceptorGNSS",
    ):
        assert _looks_like_glued_words(glued) is True


def test_looks_like_glued_words_false_for_cipher_tokens():
    """A per-glyph cipher deforms a single word; it must not read as glued words —
    including substitutions that produce a capital accented vowel (``tempeÍatura``)."""
    for tok in (
        "contrataÉo", "coMPoslçAo", "rttumrcrpAL", "manHdo", "parHcipação",
        "tempeÍatura", "refeÍência", "EÍesentadas", "couvocnrónto",
        "idenHﬁcada", "santanadoaçaraU", "soQdaJHP", "LICITAgAO",
    ):
        assert _looks_like_glued_words(tok) is False


def test_substitution_cipher_ignores_no_space_extraction():
    """A table-of-contents / signature block extracted without spaces is not a cipher."""
    text = (
        "AnexoI ModelodeProposta AnexoII MinutadoTermodeRegistrodePreços "
        "AnexoIII ModelodePedidodeCompra AnexoIV ModelodoTermodeAdesão "
        "AnexoV JacquelinedeSouzaMonteiro SecretariaMunicipaldeMeioAmbiente "
        "NotadaPropostaFinanceira NotadaPropostaTécnica "
        "SerádesclassificadooProjetoquenãoatenderàsexigênciasdoTermo "
    ) * 12
    assert _looks_like_substitution_cipher(text) is False
    assert _substitution_cipher_score(text) < 0.035


def test_substitution_cipher_strips_price_research_url_tokens():
    """A Banco de Preços receipt: the noise tokens live inside a URL query string
    (bidding 19332500) and must be stripped before scoring."""
    text = (
        "Extrato de fontes utilizadas neste relatório de pesquisa de preços "
        "para composição do valor estimado da contratação conforme a "
        "Instrução Normativa aplicável ao presente processo administrativo. "
        "http://www.bancodeprecos.com.br/CertificadoAutenticidade?"
        "token=v6iHJuY%252f2NgclBvPbBa6v6i5phDA2CXDD1IfOl17n%252f8qHU8nPtm6WA "
    ) * 20
    assert _looks_like_substitution_cipher(text) is False


def test_substitution_cipher_ignores_repeated_jargon():
    """A window whose 'cipher-shaped' tokens are one identifier repeated verbatim
    (a per-glyph cipher never repeats a token) is not flagged."""
    text = ("Tabela de Referencia Categoria Codigo Descricao Item Quantidade "
            "Unidade Observacao AltoQi " * 30)
    assert _looks_like_substitution_cipher(text) is False
    assert _substitution_cipher_score(text) == 0.0


def test_substitution_cipher_engineering_welding_spec_not_flagged():
    """Real Petrobras welding spec: alloy codes + English process names, no cipher."""
    text = (
        "A soldagem de revestimento pelo processo FCAW com protecao gasosa e "
        "permitida somente com aprovacao previa. Os consumiveis ENiCrFe ERNiCrMo "
        "ENiCrCoMo ERNiFeCr e ENiMo devem atender a norma aplicavel. O gas de "
        "protecao no processo GMAW deve ser argonio puro ou argonio com CO2. "
    ) * 12
    assert _looks_like_substitution_cipher(text) is False


def test_substitution_cipher_flags_corrupted_edital():
    """anexo_1 of bidding 19317659: a 40-page edital whose font /Differences map is
    broken with no /ToUnicode. Text keeps word shape so the old detector missed it."""
    text = (_FIX / "cipher_edital.txt").read_text(encoding="utf-8")
    assert _substitution_cipher_score(text) >= _SUBST_CIPHER_MIDCAP_HARD
    assert _looks_like_substitution_cipher(text) is True
    assert _text_layer_looks_broken(text) is True


def test_substitution_cipher_flags_corrupted_gazette():
    """anexo_2 of the same bidding: a Diário Oficial page with the same failure mode."""
    text = (_FIX / "cipher_gazette.txt").read_text(encoding="utf-8")
    assert _looks_like_substitution_cipher(text) is True


@pytest.mark.parametrize(
    "name", ["clean_edital_1.txt", "clean_edital_2.txt", "clean_edital_3.txt"]
)
def test_substitution_cipher_false_for_clean_editais(name):
    """Real editais indexed from production must never be flagged."""
    text = (_FIX / name).read_text(encoding="utf-8")
    assert _substitution_cipher_score(text) < 0.02
    assert _looks_like_substitution_cipher(text) is False
    assert _text_layer_looks_broken(text) is False


def test_substitution_cipher_false_for_short_text():
    assert _looks_like_substitution_cipher("Contratação de empresa. Valor R$ 10,00.") is False


def test_substitution_cipher_never_raises_on_exotic_input():
    for junk in ("", "🙂🙂🙂", "\x00\x01\x02", "日本語のテキスト " * 50):
        assert _looks_like_substitution_cipher(junk) is False
        assert _substitution_cipher_score(junk) == 0.0


# --- poppler pdftotext recovery step ----------------------------------------


def test_poppler_page_text_missing_binary(monkeypatch, caplog):
    import goblintools.parser as p

    monkeypatch.setattr(p.shutil, "which", lambda _: None)
    extractor = TextExtractor()
    with caplog.at_level(logging.WARNING):
        out = extractor._poppler_page_text("x.pdf", [0, 1])
    assert out == {}
    assert "pdftotext" in caplog.text


def test_poppler_page_text_parses_stdout(monkeypatch):
    import goblintools.parser as p

    monkeypatch.setattr(p.shutil, "which", lambda _: "/usr/bin/pdftotext")

    class FakeProc:
        returncode = 0
        stdout = "Texto da página recuperado pelo poppler.".encode("utf-8")

    calls = []

    def fake_run(cmd, **kw):
        calls.append(cmd)
        return FakeProc()

    monkeypatch.setattr(p.subprocess, "run", fake_run)
    out = TextExtractor()._poppler_page_text("edital.pdf", [2])
    assert out == {2: "Texto da página recuperado pelo poppler."}
    assert calls[0][0] == "/usr/bin/pdftotext"
    assert "--" in calls[0] and calls[0][calls[0].index("--") + 1] == "edital.pdf"
    assert "3" in calls[0]  # 0-based idx 2 -> page 3


def test_poppler_page_text_handles_subprocess_failure(monkeypatch, caplog):
    import goblintools.parser as p

    monkeypatch.setattr(p.shutil, "which", lambda _: "/usr/bin/pdftotext")

    def boom(cmd, **kw):
        raise p.subprocess.TimeoutExpired(cmd, 60)

    monkeypatch.setattr(p.subprocess, "run", boom)
    with caplog.at_level(logging.WARNING):
        out = TextExtractor()._poppler_page_text("x.pdf", [0])
    assert out == {}


_OLE2_HEADER = b"\xd0\xcf\x11\xe0\xa1\xb1\x1a\xe1"
_DOC_FIXTURE = Path(__file__).parent / "fixtures" / "doc" / "edital.doc"


class _AntiwordProc:
    def __init__(self, returncode=0, stdout=b""):
        self.returncode = returncode
        self.stdout = stdout


def _write_bytes(tmp_path, name, data):
    path = tmp_path / name
    path.write_bytes(data)
    return str(path)


def _ole2_doc(tmp_path):
    return _write_bytes(tmp_path, "edital.doc", _OLE2_HEADER + b"\x00" * 504)


def _fake_antiword(monkeypatch, proc=None, exc=None, which="/usr/bin/antiword"):
    import goblintools.parser as p

    calls = []
    monkeypatch.setattr(p.shutil, "which", lambda name: which if name == "antiword" else None)

    def fake_run(cmd, **kw):
        calls.append((cmd, kw))
        if exc is not None:
            raise exc
        return proc or _AntiwordProc()

    monkeypatch.setattr(p.subprocess, "run", fake_run)
    return calls


def _antiword_messages(caplog):
    return [r.getMessage() for r in caplog.records if "antiword" in r.getMessage()]


def test_doc_extension_has_parser():
    assert ".doc" in TextExtractor().parsers


def test_extract_doc_ole2_runs_antiword_with_utf8_mapping(tmp_path, monkeypatch):
    path = _ole2_doc(tmp_path)
    calls = _fake_antiword(monkeypatch, _AntiwordProc(0, "Licitação pública".encode("utf-8")))
    assert TextExtractor()._extract_doc(path) == "Licitação pública"
    cmd, kw = calls[0]
    assert cmd == ["/usr/bin/antiword", "-m", "UTF-8.txt", "--", path]
    assert kw["timeout"] == 60
    assert kw["capture_output"] is True
    assert kw["check"] is False
    assert not kw.get("shell")


def test_extract_from_file_doc_returns_tagged_text(tmp_path, monkeypatch):
    path = _ole2_doc(tmp_path)
    body = "EDITAL DE LICITAÇÃO pregão eletrônico para aquisição de material de expediente"
    _fake_antiword(monkeypatch, _AntiwordProc(0, body.encode("utf-8")))
    out = TextExtractor().extract_from_file(path)
    assert out.startswith(f'file_path_pwd:"{path}"')
    assert body in out


def test_extract_doc_routes_rtf_content_to_rtf_extractor(tmp_path, monkeypatch):
    path = _write_bytes(tmp_path, "edital.doc", rb"{\rtf1\ansi Edital de licitacao publica}")
    calls = _fake_antiword(monkeypatch)
    assert "Edital de licitacao publica" in TextExtractor()._extract_doc(path)
    assert calls == []


def test_extract_doc_routes_ooxml_content_to_docx_extractor(tmp_path, monkeypatch):
    import docx

    document = docx.Document()
    document.add_paragraph("Termo de referência do pregão")
    path = str(tmp_path / "edital.doc")
    document.save(path)
    calls = _fake_antiword(monkeypatch)
    assert "Termo de referência do pregão" in TextExtractor()._extract_doc(path)
    assert calls == []


def test_extract_doc_unknown_content_returns_empty_with_warning(tmp_path, monkeypatch, caplog):
    path = _write_bytes(tmp_path, "edital.doc", b"plain bytes that are not a word file")
    calls = _fake_antiword(monkeypatch)
    with caplog.at_level(logging.WARNING):
        assert TextExtractor()._extract_doc(path) == ""
    assert calls == []
    assert "edital.doc" in caplog.text


def test_extract_doc_unreadable_file_returns_empty(tmp_path, monkeypatch, caplog):
    calls = _fake_antiword(monkeypatch)
    with caplog.at_level(logging.WARNING):
        assert TextExtractor()._extract_doc(str(tmp_path / "missing.doc")) == ""
    assert calls == []


def test_extract_doc_without_antiword_warns_once(tmp_path, monkeypatch, caplog):
    path = _ole2_doc(tmp_path)
    calls = _fake_antiword(monkeypatch, which=None)
    extractor = TextExtractor()
    with caplog.at_level(logging.WARNING):
        assert extractor._extract_doc(path) == ""
        assert extractor._extract_doc(path) == ""
    assert calls == []
    assert len(_antiword_messages(caplog)) == 1


@pytest.mark.parametrize(
    "exc",
    [
        subprocess.TimeoutExpired(["antiword"], 60),
        OSError("exec format error"),
    ],
)
def test_extract_doc_antiword_failure_returns_empty(tmp_path, monkeypatch, caplog, exc):
    path = _ole2_doc(tmp_path)
    _fake_antiword(monkeypatch, exc=exc)
    with caplog.at_level(logging.WARNING):
        assert TextExtractor()._extract_doc(path) == ""
    assert _antiword_messages(caplog)


def test_extract_doc_antiword_nonzero_exit_returns_empty(tmp_path, monkeypatch, caplog):
    path = _ole2_doc(tmp_path)
    _fake_antiword(monkeypatch, _AntiwordProc(1, b"partial"))
    with caplog.at_level(logging.WARNING):
        assert TextExtractor()._extract_doc(path) == ""
    assert any("exited 1" in m for m in _antiword_messages(caplog))


def test_extract_doc_antiword_output_over_limit_is_discarded(tmp_path, monkeypatch, caplog):
    import goblintools.parser as p

    path = _ole2_doc(tmp_path)
    monkeypatch.setattr(p, "_ANTIWORD_MAX_BYTES", 10)
    _fake_antiword(monkeypatch, _AntiwordProc(0, b"x" * 11))
    with caplog.at_level(logging.WARNING):
        assert TextExtractor()._extract_doc(path) == ""
    assert any("exceeds" in m for m in _antiword_messages(caplog))


def test_extract_doc_invalid_utf8_is_replaced(tmp_path, monkeypatch):
    path = _ole2_doc(tmp_path)
    _fake_antiword(monkeypatch, _AntiwordProc(0, b"Edital \xff final"))
    assert TextExtractor()._extract_doc(path) == "Edital � final"



@pytest.mark.skipif(
    shutil.which("antiword") is None or not _DOC_FIXTURE.exists(),
    reason="antiword binary or tests/fixtures/doc/edital.doc not available",
)
def test_extract_doc_real_word_file_keeps_portuguese_accents():
    text = TextExtractor()._extract_doc(str(_DOC_FIXTURE))
    assert len(text.split()) > 50
    assert re.search(r"[áâãàéêíóôõúçÁÂÃÀÉÊÍÓÔÕÚÇ]", text)
    assert "�" not in text



# --- ExtractionReport wiring -----------------------------------------------


def test_last_extraction_report_none_before_first_call():
    assert TextExtractor().last_extraction_report is None


def test_last_extraction_report_none_for_non_pdf(sample_txt_file):
    ex = TextExtractor()
    ex.extract_from_file(sample_txt_file)
    assert ex.last_extraction_report is None


def _write_pdf_lines(path, text):
    from reportlab.lib.pagesizes import letter
    from reportlab.pdfgen import canvas

    c = canvas.Canvas(path, pagesize=letter)
    y = 750
    for line in text.splitlines():
        c.drawString(40, y, line[:110])
        y -= 11
        if y < 40:
            c.showPage()
            y = 750
    c.save()


def test_report_clean_for_plain_pdf():
    pytest.importorskip("reportlab")
    with tempfile.NamedTemporaryFile(suffix=".pdf", delete=False) as f:
        path = f.name
    try:
        _write_pdf_lines(
            path,
            "Contratacao de empresa para fornecimento de material de consumo. "
            "Valor total estimado R$ 10.000,00. Pregao eletronico do tipo menor preco "
            "regido pela Lei Federal numero 14.133 de 2021. A sessao publica sera "
            "conduzida pelo pregoeiro designado pela administracao municipal.",
        )
        ex = TextExtractor()
        ex.extract_from_file(path)
        assert ex.last_extraction_report is not None
        assert ex.last_extraction_report.overall_status == "clean"
        assert ex.last_extraction_report.is_clean
    finally:
        os.unlink(path)


def test_report_flags_corrupt_pdf_without_ocr(caplog):
    """A substitution-cipher PDF with no ocr_handler: text is still returned, but the
    report says the text layer is not trustworthy and a warning is logged."""
    pytest.importorskip("reportlab")
    cipher = (_FIX / "cipher_edital.txt").read_text(encoding="utf-8")
    with tempfile.NamedTemporaryFile(suffix=".pdf", delete=False) as f:
        path = f.name
    try:
        _write_pdf_lines(path, cipher)
        ex = TextExtractor()  # no ocr_handler
        with caplog.at_level(logging.WARNING), \
             patch.object(ex, "_pdfplumber_page_text", return_value={}), \
             patch.object(ex, "_poppler_page_text", return_value={}):
            out = ex.extract_from_file(path)
        assert out != ""  # best-available text still returned (no breaking change)
        assert ex.last_extraction_report.overall_status in (
            "corrupt_unrecoverable",
            "partially_recovered",
        )
        assert "text-layer confidence" in caplog.text
    finally:
        os.unlink(path)


def test_recovery_is_improvement_rejects_cosmetic_swap():
    """A page flagged only by the cipher heuristic (not /143 garbage) must NOT be
    swapped for another engine's text of similar Portuguese density — that would
    corrupt a false-positive page. It is reported corrupt instead."""
    import goblintools.parser as p
    from goblintools.extraction_report import ExtractionReport, PageExtraction

    ex = TextExtractor()  # no ocr_handler
    original = "algum texto de qualidade duvidosa mas nao glyph garbage " * 8
    cosmetic = "outro texto de qualidade parecida sem ganho real de dicionario " * 8
    report = ExtractionReport(path="x.pdf", pages=[PageExtraction(index=0)])
    with patch.object(p, "_looks_like_substitution_cipher", lambda *a, **k: True), \
         patch.object(ex, "_pdfplumber_page_text", return_value={0: cosmetic}), \
         patch.object(ex, "_poppler_page_text", return_value={0: cosmetic}):
        out = ex._recover_glyph_garbage_pages("x.pdf", [original], set(), report)
    assert out[0] == original            # not swapped
    assert report.pages[0].status == "corrupt_unrecoverable"


def test_strong_gate_skips_ocr_for_mild_cipher_flag():
    """A page whose cipher score is below the STRONG bar and that pdfplumber/poppler
    cannot fix is reported corrupt WITHOUT spending OCR (OCR of a table is worse)."""
    import goblintools.parser as p
    from goblintools.extraction_report import ExtractionReport, PageExtraction

    ex = TextExtractor()
    ex.ocr_handler = MagicMock()
    mild = "planilha orcamentaria com termos tecnicos e unidades diversas " * 8
    report = ExtractionReport(path="x.pdf", pages=[PageExtraction(index=0)])
    with patch.object(p, "_looks_like_substitution_cipher", lambda *a, **k: True), \
         patch.object(p, "_substitution_cipher_score", lambda *a, **k: 0.07), \
         patch.object(ex, "_pdfplumber_page_text", return_value={}), \
         patch.object(ex, "_poppler_page_text", return_value={}):
        ex._recover_glyph_garbage_pages("x.pdf", [mild], set(), report)
    ex.ocr_handler.extract_text_from_pdf_page_indices.assert_not_called()
    assert report.pages[0].status == "corrupt_unrecoverable"


def test_extract_pdf_whole_doc_ocr_recovery(monkeypatch):
    """Whole-document substitution cipher past the STRONG bar with an ocr_handler:
    full-doc OCR runs, every page is marked recovered, used_ocr is set. Because
    every page was re-read end to end by OCR and none stayed corrupt, the report is
    demoted back to ``clean`` (see demote_to_clean_if_fully_ocr_recovered)."""
    pytest.importorskip("reportlab")
    import goblintools.parser as p

    with tempfile.NamedTemporaryFile(suffix=".pdf", delete=False) as f:
        path = f.name
    try:
        _write_pdf_lines(
            path,
            "Contratacao de empresa para fornecimento de material de consumo conforme "
            "termo de referencia. Valor total estimado dez mil reais. Pregao eletronico.",
        )
        monkeypatch.setattr(p, "_substitution_cipher_score", lambda *a, **k: 0.25)
        ex = TextExtractor()
        ex.ocr_handler = MagicMock()
        ex.ocr_handler.extract_text_from_pdf.return_value = (
            "TEXTO LIMPO RECUPERADO VIA OCR: valor total estimado R$ 10.000,00."
        )
        out = ex.extract_from_file(path)
        assert ex.ocr_handler.extract_text_from_pdf.return_value in out
        assert "file_path_pwd:" in out
        ex.ocr_handler.extract_text_from_pdf.assert_called_once()
        rep = ex.last_extraction_report
        assert rep.used_ocr is True
        assert rep.overall_status == "clean"
        assert all(pg.engine == "ocr" for pg in rep.pages)
    finally:
        os.unlink(path)


def test_extract_from_folder_collects_per_file_reports():
    """extract_from_folder keeps a per-file report dict keyed by relative path;
    last_extraction_report alone would only reflect the last file."""
    pytest.importorskip("reportlab")
    with tempfile.TemporaryDirectory() as tmp:
        pdf_path = os.path.join(tmp, "edital.pdf")
        _write_pdf_lines(
            pdf_path,
            "Pregao eletronico para contratacao de servico de limpeza. "
            "Valor estimado cinquenta mil reais. Termo de referencia anexo.",
        )
        with open(os.path.join(tmp, "aviso.txt"), "w", encoding="utf-8") as fh:
            fh.write("aviso de licitacao publica")
        ex = TextExtractor()
        ex.extract_from_folder(tmp)
        assert "edital.pdf" in ex.last_extraction_reports
        assert ex.last_extraction_reports["edital.pdf"].overall_status == "clean"
        assert "aviso.txt" not in ex.last_extraction_reports  # non-PDF: no report


def test_recover_glyph_garbage_pages_fills_report_with_engine():
    """When poppler recovers a broken page, the report records status=recovered and
    the engine that fixed it; OCR is not consulted."""
    from goblintools.extraction_report import ExtractionReport, PageExtraction

    ex = TextExtractor()
    ex.ocr_handler = MagicMock()
    garbage = " ".join(f"/{i}" for i in range(20))
    clean = (
        "A prefeitura municipal torna publico o edital de pregao eletronico para "
        "contratacao de empresa especializada no fornecimento de material de consumo."
    )
    report = ExtractionReport(path="x.pdf", pages=[PageExtraction(index=0)])
    with patch.object(ex, "_pdfplumber_page_text", return_value={}), \
         patch.object(ex, "_poppler_page_text", return_value={0: clean}):
        ex._recover_glyph_garbage_pages("x.pdf", [garbage], set(), report)
    assert report.pages[0].status == "recovered"
    assert report.pages[0].engine == "poppler"
    assert report.pages[0].broken_before is True
    ex.ocr_handler.extract_text_from_pdf_page_indices.assert_not_called()


# --- whitespace-fragmented text layer -------------------------------------------

_FRAGMENTED_TXT = (_FIX / "fragmented_edital.txt").read_text(encoding="utf-8")
_CLEAN_TXT = (_FIX / "clean_edital_1.txt").read_text(encoding="utf-8")


def test_two_char_token_ratio_counts_exactly_two_char_tokens():
    """Ratio is 2-char tokens over all word-tokens; 1-char tokens never appear."""
    assert _two_char_token_ratio(["de", "casa", "os", "xy"]) == 0.75
    assert _two_char_token_ratio([]) == 0.0


def test_two_char_dict_rate_only_looks_at_two_char_tokens():
    """Real PT-BR 2-char words hit; invented ones miss; long tokens are ignored."""
    assert _two_char_dict_rate(["de", "os", "zz", "casa"]) == pytest.approx(2 / 3)
    assert _two_char_dict_rate(["casa"]) == 0.0


def test_looks_like_whitespace_fragmented_detects_fragmented_prose():
    """Captured pages of CE_15_26.pdf whose pypdf text layer is whitespace-fragmented
    (licitação 19210312 / bidding-information-ai)."""
    assert _looks_like_whitespace_fragmented(_FRAGMENTED_TXT) is True
    assert _text_layer_looks_broken(_FRAGMENTED_TXT) is True


@pytest.mark.parametrize(
    "name", ["clean_edital_1.txt", "clean_edital_2.txt", "clean_edital_3.txt"]
)
def test_looks_like_whitespace_fragmented_false_for_clean_editais(name):
    """Real clean editais must never be flagged as fragmented."""
    text = (_FIX / name).read_text(encoding="utf-8")
    assert _looks_like_whitespace_fragmented(text) is False


def test_looks_like_whitespace_fragmented_false_for_cipher_fixtures():
    """The substitution-cipher fixtures have correct word segmentation — not this class."""
    for name in ("cipher_edital.txt", "cipher_gazette.txt"):
        text = (_FIX / name).read_text(encoding="utf-8")
        assert _looks_like_whitespace_fragmented(text) is False


def test_looks_like_whitespace_fragmented_false_for_short_text():
    assert _looks_like_whitespace_fragmented("de a e o da do") is False


def test_looks_like_whitespace_fragmented_false_for_unit_heavy_table():
    """Dense unit column (un/m2/kg) has a high 2-char ratio but those tokens miss the
    wordlist, so the corroborator floor excludes it."""
    rows = ("un m2 kg m3 cj vb pc ml " * 3 + "escavacao manual de vala em solo ") * 25
    assert _looks_like_whitespace_fragmented(rows) is False


def test_looks_like_whitespace_fragmented_never_raises_on_exotic_input():
    for junk in ("", "🙂🙂🙂", "\x00\x01\x02", "日本語 " * 80):
        assert _looks_like_whitespace_fragmented(junk) is False
        assert _whitespace_fragment_score(junk) == 0.0


def test_whitespace_fragment_score_orders_fragmented_above_clean():
    assert _whitespace_fragment_score(_FRAGMENTED_TXT) >= 0.65
    assert _whitespace_fragment_score(_CLEAN_TXT) < 0.5


def test_recovery_is_improvement_accepts_defragmentation():
    """Fragmented original -> clean candidate: whole-text dict-gain is tiny (~0.06) but
    token count collapses and the 2-char ratio drops, so the de-fragmentation branch
    accepts where the plain dict-gain test (>= 0.15) would reject."""
    assert _recovery_is_improvement(_FRAGMENTED_TXT, _CLEAN_TXT) is True


def test_recovery_is_improvement_rejects_when_candidate_not_smaller():
    """A wrongly-flagged clean page whose candidate has a similar/larger token count
    is not accepted as de-fragmentation, and fails the dict-gain test too."""
    assert _recovery_is_improvement(_CLEAN_TXT, _CLEAN_TXT + _CLEAN_TXT) is False


def test_poppler_whole_doc_text_splits_on_formfeed():
    te = TextExtractor()
    fake = MagicMock(returncode=0, stdout=b"page one\x0cpage two\x0c")
    with patch("goblintools.parser.shutil.which", return_value="/usr/bin/pdftotext"), \
         patch("goblintools.parser.subprocess.run", return_value=fake):
        out = te._poppler_whole_doc_text("x.pdf", 2)
    assert out == ["page one", "page two"]


def test_poppler_whole_doc_text_returns_none_on_page_count_mismatch():
    te = TextExtractor()
    fake = MagicMock(returncode=0, stdout=b"only one page\x0c")
    with patch("goblintools.parser.shutil.which", return_value="/usr/bin/pdftotext"), \
         patch("goblintools.parser.subprocess.run", return_value=fake):
        assert te._poppler_whole_doc_text("x.pdf", 5) is None


def test_poppler_whole_doc_text_returns_none_when_pdftotext_missing():
    te = TextExtractor()
    with patch("goblintools.parser.shutil.which", return_value=None):
        assert te._poppler_whole_doc_text("x.pdf", 3) is None


def test_recover_glyph_garbage_pages_uses_whole_doc_poppler_for_fragmentation():
    """Document-wide fragmentation: one whole-doc pdftotext call de-fragments the pages
    and the report marks them recovered via poppler (not one subprocess per page)."""
    te = TextExtractor()
    pages = [_FRAGMENTED_TXT, _FRAGMENTED_TXT, _FRAGMENTED_TXT]
    report = ExtractionReport(path="x.pdf")
    report.pages = [PageExtraction(index=i, engine="pypdf") for i in range(3)]
    with patch.object(
        te, "_poppler_whole_doc_text", return_value=[_CLEAN_TXT, _CLEAN_TXT, _CLEAN_TXT]
    ) as whole, patch.object(
        te, "_pdfplumber_page_text", return_value={}
    ), patch.object(te, "_poppler_page_text", return_value={}):
        out = te._recover_glyph_garbage_pages("x.pdf", list(pages), set(), report)
    whole.assert_called_once()
    assert all(not _looks_like_whitespace_fragmented(p) for p in out)
    assert all(pe.status == RECOVERED and pe.engine == "poppler" for pe in report.pages)


_CE_15_26 = Path("/home/gsnl/Downloads/edital/EDITAL_CE_15_26 _/CE_15_26.pdf")


@pytest.mark.skipif(not _CE_15_26.is_file(), reason="repro PDF not present")
def test_ce_15_26_whitespace_fragmentation_recovered():
    """Regression: bidding doc whose pypdf text layer is whitespace-fragmented is
    recovered via poppler; the '120 (cento e vinte) dias' clause survives and the
    report no longer says 'clean'. (licitação 19210312 / bidding-information-ai)"""
    te = TextExtractor()
    txt = te.extract_from_file(str(_CE_15_26))
    assert "cento e vinte" in txt
    assert te.last_extraction_report.overall_status != "clean"
    assert any(
        pe.engine == "poppler" and pe.status == "recovered"
        for pe in te.last_extraction_report.pages
    )


@pytest.mark.skipif(not _CE_15_26.is_file(), reason="repro PDF not present")
def test_ce_15_26_short_token_ratio_exposed_on_report():
    """The 2-char-token ratio is recorded per page even after recovery."""
    te = TextExtractor()
    te.extract_from_file(str(_CE_15_26))
    assert max(pe.short_token_ratio for pe in te.last_extraction_report.pages) > 0.0


def test_text_extractor_forwards_default_credentials_option():
    """TextExtractor kwargs reach OCRConfig so a role-only deployment can use Textract."""
    extractor = TextExtractor(ocr_handler=True, use_aws=True, use_default_aws_credentials=True)
    assert extractor.config.ocr.use_default_aws_credentials is True
    assert extractor.ocr_handler.use_aws is True


def test_text_extractor_forwards_session_token():
    """The session token given to TextExtractor ends up in OCRConfig."""
    extractor = TextExtractor(use_aws=True, aws_access_key="k", aws_secret_key="s", aws_session_token="t")
    assert extractor.config.ocr.aws_session_token == "t"


# --- Standalone image OCR (0.12.0) -------------------------------------------

from PIL import Image


def _write_image(path, fmt="PNG", frames=1):
    images = [Image.new("RGB", (40, 20), color=(255, 255, 255)) for _ in range(frames)]
    if frames > 1:
        images[0].save(path, format=fmt, save_all=True, append_images=images[1:])
    else:
        images[0].save(path, format=fmt)
    return str(path)


def _extractor_with_ocr(texts, **kwargs):
    extractor = TextExtractor(ocr_images=True, **kwargs)
    extractor.ocr_handler = MagicMock()
    extractor.ocr_handler.extract_text_from_image.side_effect = list(texts)
    return extractor


def test_png_is_ocrd_when_image_ocr_enabled(tmp_path):
    """A standalone PNG goes through OCR and gets a clean single-page report."""
    path = _write_image(tmp_path / "certidao.png")
    extractor = _extractor_with_ocr(["CERTIDÃO NEGATIVA"])

    text = extractor.extract_from_file(path)

    assert "CERTIDÃO NEGATIVA" in text
    report = extractor.last_extraction_report
    assert report.overall_status == "clean"
    assert [p.engine for p in report.pages] == ["ocr"]
    assert report.used_ocr is True


def test_multipage_tiff_ocrs_every_frame(tmp_path):
    """Each TIFF frame is OCR'd and reported as its own page."""
    path = _write_image(tmp_path / "atestado.tif", fmt="TIFF", frames=2)
    extractor = _extractor_with_ocr(["PAGINA UM", "PAGINA DOIS"])

    text = extractor.extract_from_file(path)

    assert "PAGINA UM" in text and "PAGINA DOIS" in text
    assert len(extractor.last_extraction_report.pages) == 2


def test_image_frame_without_text_is_reported_corrupt(tmp_path):
    """OCR that reads nothing leaves the page marked corrupt_unrecoverable."""
    path = _write_image(tmp_path / "branco.jpg", fmt="JPEG")
    extractor = _extractor_with_ocr([""])

    assert extractor.extract_from_file(path) == ""
    assert extractor.last_extraction_report.overall_status == "corrupt_unrecoverable"


def test_image_ocr_is_opt_in_even_with_an_ocr_handler(tmp_path):
    """ocr_handler=True alone keeps images empty, so existing callers do not start paying for OCR."""
    path = _write_image(tmp_path / "foto.png")
    extractor = TextExtractor(ocr_handler=True)
    extractor.ocr_handler = MagicMock()

    assert extractor.extract_from_file(path) == ""
    extractor.ocr_handler.extract_text_from_image.assert_not_called()
    assert extractor.last_extraction_report.overall_status == "corrupt_unrecoverable"


def test_image_ocr_without_handler_returns_empty(tmp_path):
    """ocr_images without an OCR handler has nothing to read and returns empty."""
    path = _write_image(tmp_path / "foto.png")
    extractor = TextExtractor(ocr_images=True)

    assert extractor.extract_from_file(path) == ""


def test_extensionless_jpeg_is_detected_and_ocrd(tmp_path):
    """A JPEG saved without extension is recognised by its magic bytes."""
    path = tmp_path / "anexo"
    Image.new("RGB", (40, 20), color=(255, 255, 255)).save(path, format="JPEG")
    extractor = _extractor_with_ocr(["DECLARAÇÃO"])

    assert "DECLARAÇÃO" in extractor.extract_from_file(str(path))


def test_image_frames_are_capped(tmp_path, monkeypatch):
    """A TIFF with more frames than the cap only OCRs up to the cap."""
    import goblintools.parser as parser_module

    monkeypatch.setattr(parser_module, "_IMAGE_MAX_FRAMES", 2)
    path = _write_image(tmp_path / "muitas.tif", fmt="TIFF", frames=3)
    extractor = _extractor_with_ocr(["A", "B", "C"])

    extractor.extract_from_file(path)

    assert extractor.ocr_handler.extract_text_from_image.call_count == 2


def test_extract_from_folder_reads_files_in_stable_alphabetical_order(tmp_path):
    """Folder text is deterministic: files and subfolders in sorted order."""
    (tmp_path / "sub").mkdir()
    for rel, content in [("b.txt", "BETA"), ("a.txt", "ALFA"), ("sub/c.txt", "GAMA")]:
        (tmp_path / rel).write_text(content)

    text = TextExtractor().extract_from_folder(str(tmp_path))

    assert text.index("ALFA") < text.index("BETA") < text.index("GAMA")


_SCANNED_TEXT = (
    "Contratacao de empresa para fornecimento de material de consumo conforme "
    "termo de referencia. Valor total estimado dez mil reais. Pregao eletronico."
)


def test_whole_document_ocr_failure_is_reported_on_the_page(monkeypatch):
    pytest.importorskip("reportlab")
    import goblintools.parser as p

    with tempfile.NamedTemporaryFile(suffix=".pdf", delete=False) as f:
        path = f.name
    try:
        _write_pdf_lines(path, _SCANNED_TEXT)
        monkeypatch.setattr(p, "_substitution_cipher_score", lambda *a, **k: 0.25)
        ex = TextExtractor()
        ex.ocr_handler = MagicMock()
        ex.ocr_handler.extract_text_from_pdf.return_value = ""
        ex.ocr_handler.last_failed_pages = {0: "throttled"}

        ex.extract_from_file(path)

        rep = ex.last_extraction_report
        assert rep.pages[0].status == "corrupt_unrecoverable"
        assert rep.pages[0].engine == ""
        assert rep.pages[0].ocr_error == "throttled"
        assert rep.failed_ocr_pages == [0]
        assert rep.overall_status != "clean"
    finally:
        os.unlink(path)


def test_pypdf_failed_page_with_ocr_failure_is_reported():
    pytest.importorskip("reportlab")
    with tempfile.NamedTemporaryFile(suffix=".pdf", delete=False) as f:
        path = f.name
    try:
        _write_pdf_lines(path, _SCANNED_TEXT)
        ex = TextExtractor()
        ex.ocr_handler = MagicMock()
        ex.ocr_handler.extract_text_from_pdf_page_indices.return_value = {}
        ex.ocr_handler.last_failed_pages = {1: "throttled"}
        with patch.object(ex, "_pypdf_extract_pages", return_value=([_SCANNED_TEXT, ""], {1}, False)):
            ex.extract_from_file(path)

        rep = ex.last_extraction_report
        assert rep.failed_ocr_pages == [1]
        assert rep.pages[1].ocr_error == "throttled"
        assert rep.pages[0].ocr_error == ""
    finally:
        os.unlink(path)


def test_text_layer_recovery_records_the_ocr_failure():
    extractor = TextExtractor()
    extractor.ocr_handler = MagicMock()
    extractor.ocr_handler.extract_text_from_pdf_page_indices.return_value = {}
    extractor.ocr_handler.last_failed_pages = {0: "rasterize"}
    report = ExtractionReport(path="fake.pdf")
    report.pages = [PageExtraction(index=0)]
    garbage_page = " ".join(f"/{i}" for i in range(20))
    plumber_garbage = "".join(f"(cid:{i})" for i in range(20))
    with patch.object(extractor, "_pdfplumber_page_text", return_value={0: plumber_garbage}), \
         patch.object(extractor, "_poppler_page_text", return_value={0: plumber_garbage}):
        extractor._recover_glyph_garbage_pages("fake.pdf", [garbage_page], set(), report)

    assert report.pages[0].status == "corrupt_unrecoverable"
    assert report.pages[0].ocr_error == "rasterize"


def test_mark_ocr_failures_flags_only_known_pages():
    report = ExtractionReport(path="x.pdf")
    report.pages = [PageExtraction(index=i, status="recovered", engine="ocr") for i in range(2)]

    TextExtractor._mark_ocr_failures(report, {1: "rasterize", 5: "throttled"})
    TextExtractor._mark_ocr_failures(None, {0: "throttled"})

    assert (report.pages[0].status, report.pages[0].engine, report.pages[0].ocr_error) == ("recovered", "ocr", "")
    assert (report.pages[1].status, report.pages[1].engine, report.pages[1].ocr_error) == ("corrupt_unrecoverable", "", "rasterize")


def test_image_ocr_failure_is_reported_on_the_page(tmp_path):
    path = _write_image(tmp_path / "certidao.png")
    extractor = _extractor_with_ocr([""])
    extractor.ocr_handler.last_failed_pages = {0: "throttled"}

    extractor.extract_from_file(path)

    report = extractor.last_extraction_report
    assert report.pages[0].ocr_error == "throttled"
    assert report.failed_ocr_pages == [0]


def test_page_recovered_by_whole_document_ocr_drops_the_earlier_ocr_error(monkeypatch):
    pytest.importorskip("reportlab")
    import goblintools.parser as p

    with tempfile.NamedTemporaryFile(suffix=".pdf", delete=False) as f:
        path = f.name
    try:
        _write_pdf_lines(path, _SCANNED_TEXT)
        monkeypatch.setattr(p, "_substitution_cipher_score", lambda *a, **k: 0.25)
        ex = TextExtractor()
        handler = MagicMock()

        def page_indices(path, indices):
            handler.last_failed_pages = {1: "throttled"}
            return {}

        def whole_document(path):
            handler.last_failed_pages = {}
            return "TEXTO RECUPERADO VIA OCR"

        handler.extract_text_from_pdf_page_indices.side_effect = page_indices
        handler.extract_text_from_pdf.side_effect = whole_document
        ex.ocr_handler = handler
        with patch.object(ex, "_pypdf_extract_pages", return_value=([_SCANNED_TEXT, ""], {1}, False)):
            ex.extract_from_file(path)

        rep = ex.last_extraction_report
        assert rep.failed_ocr_pages == []
        assert all(pg.status == "recovered" and pg.engine == "ocr" for pg in rep.pages)
    finally:
        os.unlink(path)


def test_extraction_reports_are_isolated_per_thread(tmp_path):
    import threading

    folders = {}
    for name in ("a", "b"):
        folder = tmp_path / name
        folder.mkdir()
        _write_image(folder / f"{name}.png")
        folders[name] = str(folder)
    barrier = threading.Barrier(2, timeout=5)
    extractor = TextExtractor(ocr_images=True)
    extractor.ocr_handler = MagicMock()

    def ocr(image):
        barrier.wait()
        return "TEXTO"

    extractor.ocr_handler.extract_text_from_image.side_effect = ocr
    seen = {}

    done = threading.Barrier(2, timeout=5)

    def worker(name):
        extractor.extract_from_folder(folders[name])
        done.wait()
        seen[name] = (sorted(extractor.last_extraction_reports), extractor.last_extraction_report.path)

    threads = [threading.Thread(target=worker, args=(n,)) for n in ("a", "b")]
    for thread in threads:
        thread.start()
    for thread in threads:
        thread.join()

    assert seen["a"] == (["a.png"], os.path.join(folders["a"], "a.png"))
    assert seen["b"] == (["b.png"], os.path.join(folders["b"], "b.png"))
    assert extractor.last_extraction_report is None
    assert extractor.last_extraction_reports == {}


def test_text_extractor_survives_pickle_without_its_thread_state(sample_txt_file):
    import pickle

    extractor = TextExtractor(ocr_handler=True)
    extractor.last_extraction_reports = {"x.pdf": ExtractionReport(path="x.pdf")}

    restored = pickle.loads(pickle.dumps(extractor))

    assert restored.last_extraction_reports == {}
    assert restored.last_extraction_report is None
    assert "file_path_pwd" in restored.extract_from_file(sample_txt_file)


def test_partial_ocr_fallback_logs_pages_sent_to_ocr(caplog):
    good = (
        "Contratacao de empresa especializada para fornecimento de material de consumo "
        "conforme termo de referencia e condicoes estabelecidas neste edital de licitacao."
    )
    with tempfile.NamedTemporaryFile(suffix=".pdf", delete=False) as f:
        path = f.name
    try:
        writer = PdfWriter()
        for _ in range(3):
            writer.add_blank_page(width=200, height=200)
        with open(path, "wb") as fh:
            writer.write(fh)
        ex = TextExtractor()
        ex.ocr_handler = MagicMock()
        ex.ocr_handler.extract_text_from_pdf_page_indices.return_value = {
            1: "TEXTO RECUPERADO VIA OCR para a pagina do meio do edital de licitacao."
        }
        ex.ocr_handler.last_failed_pages = {}
        with patch.object(
            ex, "_pypdf_extract_pages", return_value=([good, "", good], {1}, False)
        ), caplog.at_level(logging.INFO, logger="goblintools.parser"):
            ex.extract_from_file(path)
        assert "OCR recovered 1 of 3 page(s)" in caplog.text
        assert "re-read end to end" not in caplog.text
        assert ex.last_extraction_report.overall_status == "clean"
    finally:
        os.unlink(path)


def test_whole_document_ocr_logs_re_read_end_to_end_with_total_pages(monkeypatch, caplog):
    pytest.importorskip("reportlab")
    import goblintools.parser as p

    with tempfile.NamedTemporaryFile(suffix=".pdf", delete=False) as f:
        path = f.name
    try:
        _write_pdf_lines(
            path,
            "Contratacao de empresa para fornecimento de material de consumo conforme "
            "termo de referencia. Valor total estimado dez mil reais. Pregao eletronico.",
        )
        monkeypatch.setattr(p, "_substitution_cipher_score", lambda *a, **k: 0.25)
        ex = TextExtractor()
        ex.ocr_handler = MagicMock()
        ex.ocr_handler.extract_text_from_pdf.return_value = "TEXTO LIMPO RECUPERADO VIA OCR."
        with caplog.at_level(logging.INFO, logger="goblintools.parser"):
            ex.extract_from_file(path)
        total = len(ex.last_extraction_report.pages)
        assert f"re-read end to end via OCR ({total} page(s))" in caplog.text
        assert "OCR recovered" not in caplog.text
    finally:
        os.unlink(path)


class _FakePlumberPage:
    def __init__(self, text=None, error=None):
        self.text = text
        self.error = error
        self.closed = 0

    def extract_text(self):
        if self.error:
            raise self.error
        return self.text

    def close(self):
        self.closed += 1


class _FakePlumberPdf:
    def __init__(self, pages):
        self.pages = pages

    def __enter__(self):
        return self

    def __exit__(self, *exc):
        return False


def test_pdfplumber_page_text_closes_every_page_it_read():
    pages = [_FakePlumberPage("zero"), _FakePlumberPage("um"), _FakePlumberPage("dois")]
    with patch("pdfplumber.open", return_value=_FakePlumberPdf(pages)):
        result = TextExtractor()._pdfplumber_page_text("fake.pdf", [0, 2, 7, -1])
    assert result == {0: "zero", 2: "dois"}
    assert [p.closed for p in pages] == [1, 0, 1]


def test_pdfplumber_page_text_closes_page_when_extract_text_raises():
    pages = [_FakePlumberPage(error=RuntimeError("boom")), _FakePlumberPage("um")]
    with patch("pdfplumber.open", return_value=_FakePlumberPdf(pages)):
        result = TextExtractor()._pdfplumber_page_text("fake.pdf", [0, 1])
    assert result == {1: "um"}
    assert [p.closed for p in pages] == [1, 1]


class _FakeLimitPage:
    def __init__(self, error):
        self.error = error
        self.calls = []

    def extract_text(self, *args, **kwargs):
        self.calls.append(kwargs.get("extraction_mode"))
        raise self.error


def test_pypdf_try_extract_text_propagates_limit_reached_after_one_call():
    from pypdf.errors import LimitReachedError

    page = _FakeLimitPage(LimitReachedError("token limit"))
    with pytest.raises(LimitReachedError):
        TextExtractor()._pypdf_try_extract_text(page)
    assert page.calls == ["plain"]


def test_pypdf_try_extract_text_keeps_trying_other_modes_for_other_errors():
    page = _FakeLimitPage(ValueError("boom"))
    with pytest.raises(ValueError):
        TextExtractor()._pypdf_try_extract_text(page)
    assert page.calls == ["plain", "layout", None]


class _FakeReader:
    def __init__(self, pages):
        self.pages = pages


def _extract_pdf_with_failing_pages(errors, caplog):
    pages = [_FakeLimitPage(error) for error in errors]
    extractor = TextExtractor()
    with patch("goblintools.parser.PdfReader", return_value=_FakeReader(pages)), \
            patch.object(extractor, "_resave_pdf", side_effect=RuntimeError("resave")) as resave, \
            caplog.at_level(logging.INFO, logger="goblintools.parser"):
        extractor._extract_pdf("edital.pdf")
    return resave


def test_extract_pdf_skips_resave_when_every_failed_page_hit_the_token_limit(caplog):
    from pypdf.errors import LimitReachedError

    resave = _extract_pdf_with_failing_pages(
        [LimitReachedError("a"), LimitReachedError("b")], caplog
    )
    resave.assert_not_called()
    assert "PyPDF resave skipped for edital.pdf: 2 page(s) hit a pypdf limit (LimitReachedError)" in caplog.text


def test_extract_pdf_resaves_when_a_failed_page_failed_for_another_reason(caplog):
    from pypdf.errors import LimitReachedError

    resave = _extract_pdf_with_failing_pages(
        [LimitReachedError("a"), ValueError("b")], caplog
    )
    resave.assert_called_once()
    assert "PyPDF resave skipped" not in caplog.text


def test_extract_pdf_does_not_reuse_limit_failures_from_a_previous_file(caplog):
    from pypdf.errors import LimitReachedError

    extractor = TextExtractor()
    first = _FakeReader([_FakeLimitPage(LimitReachedError("a"))])
    second = _FakeReader([_FakeLimitPage(ValueError("b"))])
    with patch("goblintools.parser.PdfReader", side_effect=[first, second]), \
            patch.object(extractor, "_resave_pdf", side_effect=RuntimeError("resave")) as resave, \
            caplog.at_level(logging.INFO, logger="goblintools.parser"):
        extractor._extract_pdf("first.pdf")
        resave.assert_not_called()
        extractor._extract_pdf("second.pdf")
    resave.assert_called_once()


class _PlumberPageWithoutClose:
    def extract_text(self):
        return "texto"


def test_pdfplumber_page_text_reads_pages_without_close_method():
    pdf = _FakePlumberPdf([_PlumberPageWithoutClose(), _PlumberPageWithoutClose()])
    with patch("pdfplumber.open", return_value=pdf):
        out = TextExtractor()._pdfplumber_page_text("x.pdf", [0, 1])
    assert out == {0: "texto", 1: "texto"}


def test_whole_document_ocr_reuses_pages_already_read_by_the_page_fallback(monkeypatch, caplog):
    pytest.importorskip("reportlab")
    import goblintools.parser as p

    with tempfile.NamedTemporaryFile(suffix=".pdf", delete=False) as f:
        path = f.name
    try:
        _write_pdf_lines(path, _SCANNED_TEXT)
        monkeypatch.setattr(p, "_substitution_cipher_score", lambda *a, **k: 0.25)
        ex = TextExtractor()
        handler = MagicMock()
        handler.last_failed_pages = {}
        handler.extract_text_from_pdf_page_indices.return_value = {1: "PAGINA DO FALLBACK"}
        handler.extract_text_from_pdf.return_value = "TEXTO RECUPERADO VIA OCR"
        ex.ocr_handler = handler
        with caplog.at_level(logging.INFO, logger="goblintools.parser"):
            with patch.object(ex, "_pypdf_extract_pages", return_value=([_SCANNED_TEXT, ""], {1}, False)):
                ex.extract_from_file(path)

        handler.extract_text_from_pdf.assert_called_once_with(path, known={1: "PAGINA DO FALLBACK"})
        assert "reusing 1 page(s) already read by OCR" in caplog.text
    finally:
        os.unlink(path)


def test_whole_document_ocr_without_earlier_ocr_keeps_the_plain_call(monkeypatch):
    pytest.importorskip("reportlab")
    import goblintools.parser as p

    with tempfile.NamedTemporaryFile(suffix=".pdf", delete=False) as f:
        path = f.name
    try:
        _write_pdf_lines(path, _SCANNED_TEXT)
        monkeypatch.setattr(p, "_substitution_cipher_score", lambda *a, **k: 0.25)
        ex = TextExtractor()
        ex.ocr_handler = MagicMock()
        ex.ocr_handler.extract_text_from_pdf.return_value = "TEXTO RECUPERADO VIA OCR"
        ex.extract_from_file(path)

        ex.ocr_handler.extract_text_from_pdf.assert_called_once_with(path)
    finally:
        os.unlink(path)


def test_identical_files_in_a_folder_are_extracted_once(tmp_path, caplog):
    for name in ("anexo_10.txt", "anexo_11.txt", "anexo_12.txt"):
        (tmp_path / name).write_text("texto do anexo repetido no edital")
    (tmp_path / "anexo_2.txt").write_text("outro anexo com texto proprio")
    ex = TextExtractor()
    calls = []
    original = ex.extract_from_file

    def counting(file_path, display_path=None):
        calls.append(display_path)
        return original(file_path, display_path=display_path)

    ex.extract_from_file = counting
    with caplog.at_level(logging.INFO, logger="goblintools.parser"):
        text = ex.extract_from_folder(str(tmp_path))

    assert calls == ["anexo_10.txt", "anexo_2.txt"]
    for name in ("anexo_10.txt", "anexo_11.txt", "anexo_12.txt"):
        assert f'file_path_pwd:"{name}"\ntexto do anexo repetido no edital' in text
    assert text.count("texto do anexo repetido no edital") == 3
    assert "anexo_11.txt: same content as anexo_10.txt; text reused" in caplog.text


def test_identical_files_keep_the_folder_text_unchanged(tmp_path):
    for name in ("a.txt", "b.txt"):
        (tmp_path / name).write_text("conteudo identico nos dois arquivos")
    ex = TextExtractor()
    expected = "\n\n".join(
        ex.extract_from_file(str(tmp_path / name), display_path=name) for name in ("a.txt", "b.txt")
    )

    assert TextExtractor().extract_from_folder(str(tmp_path)) == expected


def test_identical_pdfs_share_the_extraction_report(tmp_path):
    pytest.importorskip("reportlab")
    _write_pdf_lines(
        str(tmp_path / "anexo_10.pdf"),
        "Pregao eletronico para contratacao de servico de limpeza. Valor estimado cinquenta mil reais.",
    )
    (tmp_path / "anexo_11.pdf").write_bytes((tmp_path / "anexo_10.pdf").read_bytes())
    ex = TextExtractor()
    ex.extract_from_folder(str(tmp_path))

    assert set(ex.last_extraction_reports) == {"anexo_10.pdf", "anexo_11.pdf"}
    assert ex.last_extraction_reports["anexo_11.pdf"] is ex.last_extraction_reports["anexo_10.pdf"]


_FP_DIR = _FIX / "false_positive"
_TP_DIR = _FIX / "true_positive"
_FALSE_POSITIVES = sorted(p.stem for p in _FP_DIR.glob("*.txt"))
_TRUE_POSITIVES = sorted(p.stem for p in _TP_DIR.glob("*.txt"))


def _ocr_worthy(text):
    return (
        _looks_like_encoded_glyphs(text)
        or _substitution_cipher_score(text) >= 0.10
        or _looks_like_whitespace_fragmented(text)
    )


@pytest.mark.parametrize("name", _FALSE_POSITIVES)
def test_legitimate_production_pages_are_not_sent_to_ocr(name):
    text = (_FP_DIR / f"{name}.txt").read_text(encoding="utf-8")
    assert not _ocr_worthy(text)


@pytest.mark.parametrize("name", _TRUE_POSITIVES)
def test_broken_production_pages_are_still_sent_to_ocr(name):
    text = (_TP_DIR / f"{name}.txt").read_text(encoding="utf-8")
    assert _ocr_worthy(text)


def test_a_whitespace_only_page_still_counts_as_garbage():
    assert _looks_like_encoded_glyphs(" " * 60 + "\n" * 5) is True


def test_numbers_and_leaders_alone_are_not_garbage():
    table = "\n".join(f"{i:03d} 10/09/2026 08:42:{i % 60:02d} 33.065.699/0001-27 R$ 747.{i:03d},83 ......" for i in range(40))
    assert _looks_like_encoded_glyphs(table) is False


def test_punctuation_garbage_between_numbers_is_still_garbage():
    prose = (_FIX / "clean_edital_1.txt").read_text(encoding="utf-8")[:2500]
    symbols = "!#$%&()*+<=>?@[]^{|}~;'"
    table = {c: symbols[i % len(symbols)] for i, c in enumerate("abcdefghijklmnopqrstuvwxyzáàâãéêíóôõúç")}
    garbage = "".join(table.get(c.lower(), c) for c in prose)
    garbage += " 12/03/2026 R$ 4.500,00 " * 10
    assert _looks_like_encoded_glyphs(garbage) is True


def test_caps_words_with_lowercase_accents_are_not_cipher_tokens():
    from goblintools.parser import _is_cipher_token
    for token in ("DEFORMAçõES", "SEGURANçA", "HIGIENIZAçãO", "SUPERFíCIE"):
        assert _is_cipher_token(token) is False
    assert _is_cipher_token("LICITAgAO") is True


def test_base64_runs_and_schemeless_urls_are_ignored_by_the_cipher_score():
    import base64
    import hashlib
    blob = " ".join(
        base64.b64encode(hashlib.sha256(str(i).encode()).digest()).decode() for i in range(60)
    )
    prose = "O contratante deverá apresentar a proposta conforme o edital. " * 20
    url = " ".join(
        f"loja.exemplo.com.br/item?IdSku={i}&idLojista=" + base64.b64encode(bytes([i, 7, 9])).decode()
        + hashlib.md5(str(i).encode()).hexdigest()[:4].upper() + "xQ" for i in range(60)
    )
    assert _substitution_cipher_score(prose + blob) < 0.035
    assert _substitution_cipher_score(prose + url) < 0.035


def test_whole_document_net_ignores_pages_recovered_one_by_one(monkeypatch):
    pytest.importorskip("reportlab")
    with tempfile.NamedTemporaryFile(suffix=".pdf", delete=False) as f:
        path = f.name
    try:
        _write_pdf_lines(path, _SCANNED_TEXT)
        garbage = (_TP_DIR / "shifted_font_cipher.txt").read_text(encoding="utf-8")
        clean = (_FIX / "clean_edital_1.txt").read_text(encoding="utf-8")[:3000]
        ex = TextExtractor()
        handler = MagicMock()
        handler.last_failed_pages = {}
        handler.extract_text_from_pdf_page_indices.side_effect = lambda path, idx: {i: garbage for i in idx}
        ex.ocr_handler = handler
        pages = [clean, garbage, garbage, garbage]
        with patch.object(ex, "_pypdf_extract_pages", return_value=(pages, set(), False)), \
                patch.object(ex, "_pdfplumber_page_text", return_value={}), \
                patch.object(ex, "_poppler_page_text", return_value={}):
            ex.extract_from_file(path)

        handler.extract_text_from_pdf.assert_not_called()
    finally:
        os.unlink(path)


def test_blank_page_without_images_is_not_sent_to_ocr(tmp_path):
    pytest.importorskip("reportlab")
    from reportlab.pdfgen import canvas
    path = tmp_path / "branco.pdf"
    c = canvas.Canvas(str(path))
    c.drawString(72, 720, _SCANNED_TEXT)
    c.showPage()
    c.showPage()
    c.save()
    ex = TextExtractor()

    assert ex._blank_pages_without_images(str(path), {1}, [_SCANNED_TEXT, "   "]) == {1}


def test_blank_page_with_an_image_still_goes_to_ocr(tmp_path):
    pytest.importorskip("reportlab")
    from reportlab.pdfgen import canvas
    from reportlab.lib.utils import ImageReader
    from PIL import Image as PILImage
    img = tmp_path / "scan.png"
    PILImage.new("RGB", (40, 40), "white").save(img)
    path = tmp_path / "escaneado.pdf"
    c = canvas.Canvas(str(path))
    c.drawString(72, 720, _SCANNED_TEXT)
    c.showPage()
    c.drawImage(ImageReader(str(img)), 72, 72, 400, 600)
    c.showPage()
    c.save()
    ex = TextExtractor()

    assert ex._blank_pages_without_images(str(path), {1}, [_SCANNED_TEXT, "   "]) == set()


def test_symbol_font_private_use_text_is_decoded_without_ocr():
    from goblintools.parser import _decode_symbol_font_text
    text = (_TP_DIR / "symbol_font_private_use.txt").read_text(encoding="utf-8")
    decoded = _decode_symbol_font_text(text)

    assert decoded is not None
    assert "Extensão" in decoded and "SUBSTITUIÇÃO" in decoded
    assert not _ocr_worthy(decoded)


def test_ordinary_text_is_not_touched_by_the_symbol_font_decoder():
    from goblintools.parser import _decode_symbol_font_text
    assert _decode_symbol_font_text((_FIX / "clean_edital_1.txt").read_text(encoding="utf-8")) is None
