"""End-to-end tests for pdf_watermark_remover.

Assertions follow the definition of done:
  * after removing a text watermark, the watermark string is ABSENT from the
    extracted text AND the known body text REMAINS present;
  * --list detects the watermark string;
  * annotation mode removes the annotation.
"""

from __future__ import annotations

import os

import pikepdf
import pypdf
import pytest

from pdf_watermark_remover import (
    list_watermark_candidates,
    remove_annotation_watermarks,
    remove_text_watermark,
)
from pdf_watermark_remover.cli import main as cli_main
from tests.make_fixtures import (
    BODY_A,
    BODY_B_TEMPLATE,
    WATERMARK_ANNOT_TEXT,
    WATERMARK_CONFIDENTIAL,
    WATERMARK_DRAFT,
)


# --------------------------------------------------------------------------- #
# Text extraction helpers (two independent extractors for cross-check)
# --------------------------------------------------------------------------- #


def extract_text_pypdf(path: str) -> str:
    reader = pypdf.PdfReader(path)
    return "\n".join((page.extract_text() or "") for page in reader.pages)


def extract_text_pikepdf(path: str) -> str:
    parts = []
    with pikepdf.open(path) as pdf:
        for page in pdf.pages:
            try:
                parts.append(page.extract_text())
            except Exception:
                # Older pikepdf may lack extract_text; fall back to raw stream.
                parts.append(
                    b"".join(
                        s.read_bytes() if hasattr(s, "read_bytes") else b""
                        for s in (
                            page.Contents
                            if isinstance(page.Contents, pikepdf.Array)
                            else [page.Contents]
                        )
                    ).decode("latin-1", "replace")
                )
    return "\n".join(parts)


# --------------------------------------------------------------------------- #
# (a) diagonal CONFIDENTIAL watermark
# --------------------------------------------------------------------------- #


def test_remove_diagonal_text_watermark(text_diagonal_pdf, tmp_path):
    out = str(tmp_path / "out_a.pdf")

    # Sanity: the watermark IS present before removal.
    before = extract_text_pypdf(text_diagonal_pdf)
    assert WATERMARK_CONFIDENTIAL in before
    assert BODY_A in before

    res = remove_text_watermark(text_diagonal_pdf, out, text=WATERMARK_CONFIDENTIAL)
    assert res.matched >= 1
    assert res.wrote_output
    assert os.path.exists(out)

    after_pypdf = extract_text_pypdf(out)
    after_pike = extract_text_pikepdf(out)

    # Watermark gone (per both extractors), body survives.
    assert WATERMARK_CONFIDENTIAL not in after_pypdf
    assert WATERMARK_CONFIDENTIAL not in after_pike
    assert BODY_A in after_pypdf


# --------------------------------------------------------------------------- #
# (b) multipage repeated DRAFT watermark
# --------------------------------------------------------------------------- #


def test_remove_multipage_draft_watermark(multipage_draft_pdf, tmp_path):
    out = str(tmp_path / "out_b.pdf")

    before = extract_text_pypdf(multipage_draft_pdf)
    assert before.count(WATERMARK_DRAFT) >= 3

    res = remove_text_watermark(multipage_draft_pdf, out, text=WATERMARK_DRAFT)
    assert res.matched >= 3
    assert res.pages_changed == 3

    after = extract_text_pypdf(out)
    assert WATERMARK_DRAFT not in after
    # Every page's distinctive body line survives.
    for n in (1, 2, 3):
        assert BODY_B_TEMPLATE.format(n=n) in after


def test_regex_and_ignore_case(multipage_draft_pdf, tmp_path):
    out = str(tmp_path / "out_b_regex.pdf")
    # Lowercase regex with ignore_case must still match uppercase DRAFT.
    res = remove_text_watermark(
        multipage_draft_pdf, out, regex="draft", ignore_case=True
    )
    assert res.matched >= 3
    after = extract_text_pypdf(out)
    assert WATERMARK_DRAFT not in after


# --------------------------------------------------------------------------- #
# (c) annotation watermark
# --------------------------------------------------------------------------- #


def test_remove_annotation_watermark(annotation_wm_pdf, tmp_path):
    out = str(tmp_path / "out_c.pdf")

    # Confirm the annotation exists before removal.
    with pikepdf.open(annotation_wm_pdf) as pdf:
        subtypes_before = [
            str(a.get("/Subtype", ""))
            for page in pdf.pages
            if "/Annots" in page
            for a in page.Annots
        ]
    assert "/Watermark" in subtypes_before

    res = remove_annotation_watermarks(annotation_wm_pdf, out)
    assert res.matched >= 1
    assert os.path.exists(out)

    with pikepdf.open(out) as pdf:
        subtypes_after = [
            str(a.get("/Subtype", ""))
            for page in pdf.pages
            if "/Annots" in page
            for a in page.Annots
        ]
    assert "/Watermark" not in subtypes_after

    # Body text must survive annotation removal.
    assert BODY_A in extract_text_pypdf(out)


# --------------------------------------------------------------------------- #
# --list detection
# --------------------------------------------------------------------------- #


def test_list_detects_diagonal_watermark(text_diagonal_pdf):
    res = list_watermark_candidates(text_diagonal_pdf)
    texts = [c["text"] for c in res.candidates]
    assert WATERMARK_CONFIDENTIAL in texts
    # It must be flagged as diagonal.
    conf = next(c for c in res.candidates if c["text"] == WATERMARK_CONFIDENTIAL)
    assert conf["diagonal"] is True


def test_list_detects_repeated_watermark(multipage_draft_pdf):
    res = list_watermark_candidates(multipage_draft_pdf)
    conf = next((c for c in res.candidates if c["text"] == WATERMARK_DRAFT), None)
    assert conf is not None
    assert conf["count"] >= 3


# --------------------------------------------------------------------------- #
# CLI smoke tests (exercise the real argparse path)
# --------------------------------------------------------------------------- #


def test_cli_text_removal(text_diagonal_pdf, tmp_path):
    out = str(tmp_path / "cli_out.pdf")
    rc = cli_main([text_diagonal_pdf, "-o", out, "--text", WATERMARK_CONFIDENTIAL])
    assert rc == 0
    assert os.path.exists(out)
    assert WATERMARK_CONFIDENTIAL not in extract_text_pypdf(out)
    assert BODY_A in extract_text_pypdf(out)


def test_cli_list(text_diagonal_pdf, capsys):
    rc = cli_main([text_diagonal_pdf, "--list"])
    assert rc == 0
    captured = capsys.readouterr()
    assert WATERMARK_CONFIDENTIAL in captured.out


def test_cli_no_match_exit_code(text_diagonal_pdf, tmp_path):
    out = str(tmp_path / "nomatch.pdf")
    rc = cli_main([text_diagonal_pdf, "-o", out, "--text", "NOSUCHWATERMARKZZZ"])
    assert rc == 3
    assert not os.path.exists(out)


def test_cli_missing_output_errors(text_diagonal_pdf):
    rc = cli_main([text_diagonal_pdf, "--text", WATERMARK_CONFIDENTIAL])
    assert rc == 2


def test_cli_annotation_mode(annotation_wm_pdf, tmp_path):
    out = str(tmp_path / "cli_annot.pdf")
    rc = cli_main([annotation_wm_pdf, "-o", out, "--annotations"])
    assert rc == 0
    with pikepdf.open(out) as pdf:
        subtypes = [
            str(a.get("/Subtype", ""))
            for page in pdf.pages
            if "/Annots" in page
            for a in page.Annots
        ]
    assert "/Watermark" not in subtypes
