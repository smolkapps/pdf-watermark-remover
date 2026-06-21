"""Core watermark-removal logic.

The strategy for *text* watermarks is to operate directly on each page's
content stream(s) at the PDF-operator level using pikepdf:

  * Parse the content stream into a list of instructions (operands + operator).
  * Walk it tracking BT/ET text-object boundaries.
  * For every text-showing operator (Tj, TJ, ', "), decode the bytes it draws
    using the *current* font's ToUnicode / simple encoding so we can compare
    against the user's target string/regex.
  * If a text object draws ONLY matching text (and nothing else), drop the whole
    BT..ET block -- this is the common watermark shape (its own text object).
    If a text object mixes matching and non-matching shows (rare), drop just the
    individual matching show operators so body text in the same object survives.
  * Re-serialize and write the stream back.

Font glyph->unicode decoding is best-effort: we read each font's /ToUnicode CMap
when present, else fall back to the raw Latin-1 bytes (correct for the common
WinAnsi/StandardEncoding case used by reportlab and most generators). Matching is
done case-sensitively by default; callers may pass a compiled regex for fuzzy
needs.

Annotation and image-overlay removal are comparatively simple object-graph edits.
"""

from __future__ import annotations

import re
from dataclasses import dataclass, field
from typing import Iterable, Optional, Pattern, Union

import pikepdf
from pikepdf import Name, Object, Pdf

# Operators that draw text. The operand layout differs:
#   Tj : (string) Tj
#   '  : (string) '          (equivalent to T* then Tj)
#   "  : aw ac (string) "    (last operand is the string)
#   TJ : [ (string)/number ... ] TJ
TEXT_SHOW_OPS = {b"Tj", b"TJ", b"'", b'"'}


@dataclass
class RemovalResult:
    """Outcome of a removal operation."""

    matched: int = 0  # number of text shows / annots / images removed
    pages_changed: int = 0  # number of pages actually modified
    candidates: list = field(default_factory=list)  # for --list mode
    warnings: list = field(default_factory=list)
    wrote_output: bool = False

    def __bool__(self) -> bool:  # truthy when something was removed
        return self.matched > 0


# --------------------------------------------------------------------------- #
# Font decoding helpers
# --------------------------------------------------------------------------- #


def _parse_tounicode(cmap_bytes: bytes) -> dict:
    """Parse a ToUnicode CMap into {src_code_int: unicode_str}.

    Handles the two forms reportlab/most tools emit: bfchar and bfrange.
    This is a pragmatic parser, not a full CMap interpreter, but it covers the
    overwhelmingly common 1- and 2-byte single-mapping cases.
    """
    text = cmap_bytes.decode("latin-1", errors="replace")
    mapping: dict = {}

    def _hex_to_unicode(h: str) -> str:
        h = h.strip()
        # UTF-16BE code units, 4 hex digits each.
        try:
            raw = bytes.fromhex(h)
        except ValueError:
            return ""
        try:
            return raw.decode("utf-16-be")
        except Exception:
            return ""

    # bfchar blocks:  <src> <dst>
    for block in re.findall(r"beginbfchar(.*?)endbfchar", text, re.DOTALL):
        for src, dst in re.findall(r"<([0-9A-Fa-f]+)>\s*<([0-9A-Fa-f]+)>", block):
            mapping[int(src, 16)] = _hex_to_unicode(dst)

    # bfrange blocks:  <lo> <hi> <dst>   (dst incremented across the range)
    for block in re.findall(r"beginbfrange(.*?)endbfrange", text, re.DOTALL):
        for lo, hi, dst in re.findall(
            r"<([0-9A-Fa-f]+)>\s*<([0-9A-Fa-f]+)>\s*<([0-9A-Fa-f]+)>", block
        ):
            lo_i, hi_i = int(lo, 16), int(hi, 16)
            base = _hex_to_unicode(dst)
            base_cp = ord(base[0]) if base else 0
            for i, code in enumerate(range(lo_i, hi_i + 1)):
                mapping[code] = chr(base_cp + i)
    return mapping


class _FontDecoder:
    """Decodes the operand of a text-show op into a python str for one font."""

    def __init__(self, font_obj: Optional[Object]):
        self.tounicode: dict = {}
        self.two_byte = False
        if font_obj is None:
            return
        try:
            if "/ToUnicode" in font_obj:
                stream = font_obj.ToUnicode
                self.tounicode = _parse_tounicode(stream.read_bytes())
        except Exception:
            self.tounicode = {}
        # Type0 (composite) fonts use multi-byte codes; assume 2-byte which is
        # what Identity-H (the common case) uses.
        try:
            subtype = str(font_obj.get("/Subtype", ""))
            if subtype == "/Type0":
                self.two_byte = True
        except Exception:
            pass

    def decode(self, raw: bytes) -> str:
        if self.two_byte:
            codes = [(raw[i] << 8) | raw[i + 1] for i in range(0, len(raw) - 1, 2)]
        else:
            codes = list(raw)

        if self.tounicode:
            out = []
            for c in codes:
                out.append(self.tounicode.get(c, ""))
            decoded = "".join(out)
            # If ToUnicode produced nothing useful, fall back below.
            if decoded.strip("\x00").strip():
                return decoded
        # Fallback: simple single-byte Latin-1 (WinAnsi-ish). Good enough for
        # the common generator case where no ToUnicode is present.
        if self.two_byte:
            try:
                return raw.decode("utf-16-be", errors="replace")
            except Exception:
                return ""
        return raw.decode("latin-1", errors="replace")


def _show_text_bytes(operands) -> bytes:
    """Concatenate the literal bytes drawn by a text-show operator's operands.

    For TJ the operand is an array mixing strings and numeric kerning; we join
    only the string parts. For Tj/'/" the relevant operand is the (last) string.
    """
    out = bytearray()
    for op in operands:
        if isinstance(op, pikepdf.String):
            out += bytes(op)
        elif isinstance(op, (list, pikepdf.Array)):
            for el in op:
                if isinstance(el, pikepdf.String):
                    out += bytes(el)
    return bytes(out)


# --------------------------------------------------------------------------- #
# Matching
# --------------------------------------------------------------------------- #


def _make_matcher(
    text: Optional[str],
    regex: Optional[Union[str, Pattern]],
    *,
    ignore_case: bool = False,
):
    """Return a predicate str -> bool for the watermark target."""
    if regex is not None:
        pat = (
            regex
            if hasattr(regex, "search")
            else re.compile(regex, re.IGNORECASE if ignore_case else 0)
        )
        return lambda s: bool(pat.search(s))
    if text is not None:
        if ignore_case:
            needle = text.lower()
            return lambda s: needle in s.lower()
        return lambda s: text in s
    raise ValueError("Either text or regex must be provided")


# --------------------------------------------------------------------------- #
# Page font resolution
# --------------------------------------------------------------------------- #


def _page_fonts(page: Object) -> dict:
    """Return {font_resource_name(str like '/F1'): font_obj}."""
    fonts: dict = {}
    try:
        res = page.Resources
        if "/Font" in res:
            for key, val in res.Font.items():
                fonts[str(key)] = val
    except Exception:
        pass
    return fonts


# --------------------------------------------------------------------------- #
# Content-stream surgery
# --------------------------------------------------------------------------- #


def _filter_content_stream(raw_instructions, fonts: dict, matcher) -> tuple:
    """Return (new_instructions, n_removed).

    Walk instructions tracking BT..ET text objects and the current font (Tf).
    Buffer each text object; when ET is hit, decide whether to keep, drop wholly,
    or drop only matching show-ops inside it.
    """
    out = []
    n_removed = 0

    in_text = False
    buf = []  # instructions inside current BT..ET
    cur_font_name = None

    def current_decoder():
        fo = fonts.get(cur_font_name) if cur_font_name else None
        return _FontDecoder(fo)

    # We must track font across the buffer because Tf can appear before shows.
    for instr in raw_instructions:
        operands = list(instr.operands)
        op = bytes(instr.operator)

        if op == b"BT":
            in_text = True
            buf = [instr]
            continue

        if op == b"ET":
            buf.append(instr)
            kept, removed_here = _resolve_text_object(buf, fonts, matcher)
            out.extend(kept)
            n_removed += removed_here
            in_text = False
            buf = []
            cur_font_name = None
            continue

        if in_text:
            if op == b"Tf" and operands:
                cur_font_name = str(operands[0])
            buf.append(instr)
        else:
            out.append(instr)

    # Unterminated text object (malformed stream): flush as-is.
    if buf:
        out.extend(buf)

    return out, n_removed


def _resolve_text_object(buf, fonts: dict, matcher) -> tuple:
    """Decide the fate of a single BT..ET buffer.

    Returns (instructions_to_emit, n_removed_shows).

    Behaviour:
      * Determine, per show-op, the text it draws (using the font in effect at
        that point, honoring Tf changes within the object).
      * If at least one show matches AND no show is non-matching -> drop the
        whole object (cleanest; removes its graphics-state setup too).
      * If matches are mixed with non-matches -> keep the object but strip only
        the matching show-ops (body text in the same object survives).
      * If nothing matches -> keep object unchanged.
    """
    shows = []  # (index_in_buf, decoded_str)
    cur_font_name = None
    for i, instr in enumerate(buf):
        op = bytes(instr.operator)
        operands = list(instr.operands)
        if op == b"Tf" and operands:
            cur_font_name = str(operands[0])
        elif op in TEXT_SHOW_OPS:
            fo = fonts.get(cur_font_name) if cur_font_name else None
            decoder = _FontDecoder(fo)
            decoded = decoder.decode(_show_text_bytes(operands))
            shows.append((i, decoded))

    if not shows:
        return buf, 0

    matching_idx = {i for (i, s) in shows if matcher(s)}
    if not matching_idx:
        return buf, 0

    non_matching_exist = any(i not in matching_idx for (i, _s) in shows)

    if not non_matching_exist:
        # Whole object is watermark -> drop it entirely.
        return [], len(matching_idx)

    # Mixed: keep object, strip only matching shows.
    kept = [instr for j, instr in enumerate(buf) if j not in matching_idx]
    return kept, len(matching_idx)


# --------------------------------------------------------------------------- #
# Public: text watermark removal
# --------------------------------------------------------------------------- #


def remove_text_watermark(
    in_path: str,
    out_path: str,
    *,
    text: Optional[str] = None,
    regex: Optional[Union[str, Pattern]] = None,
    ignore_case: bool = False,
    pages: Optional[Iterable[int]] = None,
) -> RemovalResult:
    """Remove text-drawn watermarks matching ``text`` or ``regex``.

    Parameters
    ----------
    pages : optional 0-based page indices to limit the operation to.
    """
    matcher = _make_matcher(text, regex, ignore_case=ignore_case)
    result = RemovalResult()

    with Pdf.open(in_path) as pdf:
        target_pages = range(len(pdf.pages)) if pages is None else list(pages)
        target_set = set(target_pages)

        for pidx, page in enumerate(pdf.pages):
            if pidx not in target_set:
                continue
            fonts = _page_fonts(page)
            try:
                instrs = pikepdf.parse_content_stream(page)
            except Exception as exc:  # malformed/encrypted stream
                result.warnings.append(
                    f"page {pidx}: could not parse content stream: {exc}"
                )
                continue

            new_instrs, removed = _filter_content_stream(instrs, fonts, matcher)
            if removed:
                new_data = pikepdf.unparse_content_stream(new_instrs)
                page.Contents = pdf.make_stream(new_data)
                result.matched += removed
                result.pages_changed += 1

        if result.matched:
            pdf.save(out_path)
            result.wrote_output = True
        # else: nothing changed; caller decides whether to still copy.

    return result


# --------------------------------------------------------------------------- #
# Public: annotation watermark removal
# --------------------------------------------------------------------------- #

# Annotation subtypes commonly used to carry watermarks/stamps.
_WATERMARK_ANNOT_SUBTYPES = {"/Watermark", "/Stamp"}


def remove_annotation_watermarks(
    in_path: str,
    out_path: str,
    *,
    subtypes: Optional[Iterable[str]] = None,
    match_text: Optional[str] = None,
) -> RemovalResult:
    """Strip watermark/stamp annotations from every page.

    By default removes annotations whose /Subtype is /Watermark or /Stamp.
    ``subtypes`` overrides that set. If ``match_text`` is given, only annotations
    whose /Contents (or stamp name) contains it are removed.
    """
    wanted = set(subtypes) if subtypes is not None else set(_WATERMARK_ANNOT_SUBTYPES)
    result = RemovalResult()

    with Pdf.open(in_path) as pdf:
        for pidx, page in enumerate(pdf.pages):
            if "/Annots" not in page:
                continue
            annots = page.Annots
            keep = []
            removed_here = 0
            for annot in list(annots):
                try:
                    subtype = str(annot.get("/Subtype", ""))
                except Exception:
                    subtype = ""
                is_target = subtype in wanted
                if is_target and match_text is not None:
                    contents = ""
                    try:
                        if "/Contents" in annot:
                            contents += str(annot.Contents)
                        if "/Name" in annot:
                            contents += str(annot.Name)
                    except Exception:
                        pass
                    is_target = match_text in contents
                if is_target:
                    removed_here += 1
                else:
                    keep.append(annot)
            if removed_here:
                if keep:
                    page.Annots = pdf.make_indirect(pikepdf.Array(keep))
                else:
                    del page.Annots
                result.matched += removed_here
                result.pages_changed += 1

        if result.matched:
            pdf.save(out_path)
            result.wrote_output = True

    return result


# --------------------------------------------------------------------------- #
# Public: image-overlay watermark removal (best effort)
# --------------------------------------------------------------------------- #


def _iter_image_xobjects(page: Object):
    """Yield (name_str, xobj) for image XObjects on the page."""
    try:
        res = page.Resources
        if "/XObject" not in res:
            return
        for name, xobj in res.XObject.items():
            try:
                if str(xobj.get("/Subtype", "")) == "/Image":
                    yield str(name), xobj
            except Exception:
                continue
    except Exception:
        return


def _page_is_image_only(instrs) -> bool:
    """True if the page draws no text shows (likely flattened/scanned)."""
    for instr in instrs:
        if bytes(instr.operator) in TEXT_SHOW_OPS:
            return False
    return True


def remove_image_watermark(
    in_path: str,
    out_path: str,
    *,
    xobject_names: Optional[Iterable[str]] = None,
    min_coverage: float = 0.6,
) -> RemovalResult:
    """Best-effort removal of a full-page image XObject overlay watermark.

    Detection heuristic: an image XObject that, when drawn, is scaled (via the
    preceding ``cm`` matrix) to cover >= ``min_coverage`` of the page is treated
    as a watermark overlay and its draw (``/Name Do``) is removed from the
    content stream; the XObject resource is also detached.

    HONEST LIMITATION: if the watermark is rasterized INTO the page's main image
    (a flattened/scanned page with one big image and no separate overlay), it
    cannot be removed by object surgery -- that needs OCR + inpainting, which is
    out of scope. In that case we detect the situation and emit a clear warning
    instead of silently doing nothing or corrupting the page.
    """
    result = RemovalResult()
    explicit = set(xobject_names) if xobject_names else None

    with Pdf.open(in_path) as pdf:
        for pidx, page in enumerate(pdf.pages):
            try:
                pw, ph = _page_size(page)
            except Exception:
                pw, ph = None, None

            try:
                instrs = pikepdf.parse_content_stream(page)
            except Exception as exc:
                result.warnings.append(
                    f"page {pidx}: could not parse content stream: {exc}"
                )
                continue

            images = dict(_iter_image_xobjects(page))
            if not images:
                continue

            # Flattened/scanned detection: one image, covering page, no text.
            if explicit is None and len(images) == 1 and _page_is_image_only(instrs):
                result.warnings.append(
                    f"page {pidx}: page appears to be a single flattened/"
                    f"rasterized image with no separate overlay. A watermark "
                    f"burned into this raster CANNOT be removed by object "
                    f"surgery; OCR/inpainting is out of scope. Skipping."
                )
                continue

            # Decide which image names to strip.
            to_strip = set()
            coverage = _image_coverage(instrs, pw, ph)
            for name in images:
                if explicit is not None:
                    if name in explicit:
                        to_strip.add(name)
                else:
                    cov = coverage.get(name, 0.0)
                    if cov >= min_coverage:
                        to_strip.add(name)

            if not to_strip:
                continue

            new_instrs, removed = _strip_image_draws(instrs, to_strip)
            if removed:
                page.Contents = pdf.make_stream(
                    pikepdf.unparse_content_stream(new_instrs)
                )
                # Detach resources we removed.
                try:
                    xres = page.Resources.XObject
                    for name in to_strip:
                        key = name
                        if name in xres:
                            del xres[key]
                except Exception:
                    pass
                result.matched += removed
                result.pages_changed += 1

        if result.matched:
            pdf.save(out_path)
            result.wrote_output = True

    return result


def _page_size(page: Object):
    box = page.MediaBox
    x0, y0, x1, y1 = (float(box[0]), float(box[1]), float(box[2]), float(box[3]))
    return (x1 - x0), (y1 - y0)


def _image_coverage(instrs, pw, ph) -> dict:
    """Estimate fractional page coverage for each image draw via the cm matrix.

    PDF draws an image into the unit square then transforms by the CTM. We track
    the most recent ``cm`` operands and, at each ``Name Do``, use |a*d| (scale
    area, ignoring shear/rotation) over the page area as a coverage proxy.
    """
    cov: dict = {}
    if not pw or not ph:
        return cov
    page_area = pw * ph
    # Track CTM scale via a simple stack honoring q/Q.
    a = d = 1.0
    stack = []
    for instr in instrs:
        op = bytes(instr.operator)
        operands = list(instr.operands)
        if op == b"q":
            stack.append((a, d))
        elif op == b"Q":
            if stack:
                a, d = stack.pop()
        elif op == b"cm" and len(operands) == 6:
            try:
                na = float(operands[0])
                nd = float(operands[3])
                a *= na
                d *= nd
            except Exception:
                pass
        elif op == b"Do" and operands:
            name = str(operands[0])
            area = abs(a * d)
            cov[name] = max(cov.get(name, 0.0), area / page_area if page_area else 0.0)
    return cov


def _strip_image_draws(instrs, names_to_strip: set) -> tuple:
    """Remove ``/Name Do`` instructions whose name is in names_to_strip."""
    out = []
    removed = 0
    for instr in instrs:
        op = bytes(instr.operator)
        operands = list(instr.operands)
        if op == b"Do" and operands and str(operands[0]) in names_to_strip:
            removed += 1
            continue
        out.append(instr)
    return out, removed


# --------------------------------------------------------------------------- #
# Public: list candidate watermarks
# --------------------------------------------------------------------------- #


def list_watermark_candidates(
    in_path: str,
    *,
    min_repeat: int = 2,
) -> RemovalResult:
    """Report texts that look like watermarks WITHOUT modifying the file.

    Heuristics for "looks like a watermark":
      * A short text string that is drawn on >= ``min_repeat`` pages (repeated
        across the document -- classic watermark behaviour), OR
      * Any text drawn under a rotation (diagonal text). Rotation can be applied
        EITHER by the text matrix (``Tm`` with non-zero off-diagonal b/c terms)
        OR by the current transformation matrix set with ``cm`` outside the text
        object (this is what reportlab and many tools emit for a slanted stamp:
        ``q`` / ``cm`` rotate / ``BT`` ... ``ET`` / ``Q``). We track the CTM
        across the ``q``/``Q`` stack so a ``cm`` rotation is detected too.

    Returns a RemovalResult whose ``.candidates`` is a list of dicts:
        {"text": str, "pages": [int,...], "diagonal": bool, "count": int}
    """
    result = RemovalResult()
    per_text_pages: dict = {}
    diagonal_texts: set = set()

    with Pdf.open(in_path) as pdf:
        for pidx, page in enumerate(pdf.pages):
            fonts = _page_fonts(page)
            try:
                instrs = pikepdf.parse_content_stream(page)
            except Exception:
                continue

            cur_font_name = None
            tm_rotated = False
            # CTM rotation state, tracked across the q/Q stack. A non-zero off
            # diagonal (b or c) in the accumulated CTM means rotation/shear.
            ctm_b = 0.0
            ctm_c = 0.0
            ctm_stack = []
            for instr in instrs:
                op = bytes(instr.operator)
                operands = list(instr.operands)
                if op == b"q":
                    ctm_stack.append((ctm_b, ctm_c))
                elif op == b"Q":
                    if ctm_stack:
                        ctm_b, ctm_c = ctm_stack.pop()
                elif op == b"cm" and len(operands) == 6:
                    try:
                        # Accumulate off-diagonal magnitude; for detection we
                        # only need "is there any rotation in effect", so OR the
                        # incoming b/c into the running state.
                        nb = float(operands[1])
                        nc = float(operands[2])
                        if abs(nb) > 1e-6:
                            ctm_b = nb
                        if abs(nc) > 1e-6:
                            ctm_c = nc
                    except Exception:
                        pass
                elif op == b"Tf" and operands:
                    cur_font_name = str(operands[0])
                elif op == b"Tm" and len(operands) == 6:
                    try:
                        b = float(operands[1])
                        c = float(operands[2])
                        tm_rotated = abs(b) > 1e-6 or abs(c) > 1e-6
                    except Exception:
                        tm_rotated = False
                elif op == b"BT":
                    # New text object: reset the Tm-rotation flag (Tm only has
                    # meaning within a text object), but keep the CTM state.
                    tm_rotated = False
                elif op in TEXT_SHOW_OPS:
                    fo = fonts.get(cur_font_name) if cur_font_name else None
                    decoded = _FontDecoder(fo).decode(_show_text_bytes(operands))
                    s = decoded.strip()
                    if not s:
                        continue
                    per_text_pages.setdefault(s, set()).add(pidx)
                    ctm_rotated = abs(ctm_b) > 1e-6 or abs(ctm_c) > 1e-6
                    if tm_rotated or ctm_rotated:
                        diagonal_texts.add(s)

    for s, pageset in per_text_pages.items():
        repeated = len(pageset) >= min_repeat
        diagonal = s in diagonal_texts
        if repeated or diagonal:
            result.candidates.append(
                {
                    "text": s,
                    "pages": sorted(pageset),
                    "diagonal": diagonal,
                    "count": len(pageset),
                }
            )

    # Most-suspicious first: diagonal, then most-repeated.
    result.candidates.sort(key=lambda c: (not c["diagonal"], -c["count"], c["text"]))
    result.matched = len(result.candidates)
    return result
