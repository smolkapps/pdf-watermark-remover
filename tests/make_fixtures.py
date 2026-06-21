"""Generate synthetic watermarked PDFs for tests using reportlab.

Run directly to (re)generate the committed fixtures:

    python tests/make_fixtures.py

Produces, next to this file under ``fixtures/``:
  (a) text_diagonal.pdf   -- one page: a known body paragraph + a diagonal
                             "CONFIDENTIAL" text watermark.
  (b) multipage_draft.pdf -- three pages: each has body text + a repeated
                             "DRAFT" watermark.
  (c) annotation_wm.pdf   -- one page with body text + a watermark carried as a
                             PDF /Watermark annotation (added via pikepdf, since
                             reportlab has no direct annotation-watermark API).

Body text strings are deliberately distinctive so tests can assert they survive.
"""

from __future__ import annotations

import os

import pikepdf
from reportlab.lib.pagesizes import letter
from reportlab.pdfgen import canvas

HERE = os.path.dirname(os.path.abspath(__file__))
FIXDIR = os.path.join(HERE, "fixtures")

# Distinctive body sentences used across fixtures (asserted to survive).
BODY_A = "The quick brown fox jumps over the lazy dog near the riverbank."
BODY_B_TEMPLATE = "Important contract clause number {n} for the agreement record."

WATERMARK_CONFIDENTIAL = "CONFIDENTIAL"
WATERMARK_DRAFT = "DRAFT"
WATERMARK_ANNOT_TEXT = "ANNOTSAMPLE"


def _draw_body(c: canvas.Canvas, text: str, y: int = 720) -> None:
    c.setFont("Helvetica", 12)
    c.drawString(72, y, text)


def _draw_diagonal_watermark(c: canvas.Canvas, text: str) -> None:
    """Draw a large, rotated, semi-faded watermark across the page center."""
    c.saveState()
    width, height = letter
    c.translate(width / 2.0, height / 2.0)
    c.rotate(45)
    c.setFont("Helvetica-Bold", 60)
    # Light gray so it reads as a watermark; color is irrelevant to removal.
    c.setFillGray(0.80)
    c.drawCentredString(0, 0, text)
    c.restoreState()


def make_text_diagonal(path: str) -> None:
    c = canvas.Canvas(path, pagesize=letter)
    _draw_body(c, BODY_A, y=720)
    _draw_diagonal_watermark(c, WATERMARK_CONFIDENTIAL)
    c.showPage()
    c.save()


def make_multipage_draft(path: str, pages: int = 3) -> None:
    c = canvas.Canvas(path, pagesize=letter)
    for n in range(1, pages + 1):
        _draw_body(c, BODY_B_TEMPLATE.format(n=n), y=720)
        _draw_diagonal_watermark(c, WATERMARK_DRAFT)
        c.showPage()
    c.save()


def make_annotation_wm(path: str) -> None:
    """Body text via reportlab, then a /Watermark annotation via pikepdf."""
    # 1) base page with body text.
    tmp = path + ".base.pdf"
    c = canvas.Canvas(tmp, pagesize=letter)
    _draw_body(c, BODY_A, y=720)
    c.showPage()
    c.save()

    # 2) add a watermark annotation.
    with pikepdf.open(tmp) as pdf:
        page = pdf.pages[0]
        annot = pikepdf.Dictionary(
            {
                "/Type": pikepdf.Name("/Annot"),
                "/Subtype": pikepdf.Name("/Watermark"),
                "/Rect": pikepdf.Array([100, 400, 500, 460]),
                "/Contents": pikepdf.String(WATERMARK_ANNOT_TEXT),
                "/F": 4,  # Print flag
            }
        )
        annot_ref = pdf.make_indirect(annot)
        if "/Annots" in page:
            page.Annots.append(annot_ref)
        else:
            page.Annots = pdf.make_indirect(pikepdf.Array([annot_ref]))
        pdf.save(path)

    try:
        os.remove(tmp)
    except OSError:
        pass


def main() -> None:
    os.makedirs(FIXDIR, exist_ok=True)
    make_text_diagonal(os.path.join(FIXDIR, "text_diagonal.pdf"))
    make_multipage_draft(os.path.join(FIXDIR, "multipage_draft.pdf"))
    make_annotation_wm(os.path.join(FIXDIR, "annotation_wm.pdf"))
    print(f"wrote fixtures to {FIXDIR}")


if __name__ == "__main__":
    main()
