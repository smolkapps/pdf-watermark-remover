"""Thin argparse CLI for pdf_watermark_remover.

Examples
--------
  pdfwm in.pdf -o out.pdf --text "CONFIDENTIAL"
  pdfwm in.pdf -o out.pdf --regex "DRAFT|SAMPLE" -i
  pdfwm in.pdf --list
  pdfwm in.pdf -o out.pdf --annotations
  pdfwm in.pdf -o out.pdf --image-watermark
"""

from __future__ import annotations

import argparse
import sys
from typing import List, Optional

from . import __version__
from .core import (
    list_watermark_candidates,
    remove_annotation_watermarks,
    remove_image_watermark,
    remove_text_watermark,
)


def _build_parser() -> argparse.ArgumentParser:
    p = argparse.ArgumentParser(
        prog="pdfwm",
        description=(
            "Remove text/annotation/image watermarks from a PDF "
            "(offline; no network or API calls)."
        ),
        epilog=(
            "Modes are chosen by flags. --text/--regex do text-operator "
            "removal (primary). --annotations strips watermark/stamp annots. "
            "--image-watermark best-effort removes a full-page image overlay. "
            "--list only reports candidates and never writes output."
        ),
    )
    p.add_argument("input", help="input PDF path")
    p.add_argument(
        "-o",
        "--output",
        help="output PDF path (required unless --list)",
    )

    mode = p.add_argument_group("what to remove")
    mode.add_argument("--text", help="literal watermark text to remove")
    mode.add_argument("--regex", help="regex matching watermark text to remove")
    mode.add_argument(
        "--annotations",
        action="store_true",
        help="remove /Watermark and /Stamp annotations",
    )
    mode.add_argument(
        "--image-watermark",
        action="store_true",
        help="best-effort removal of a full-page image overlay watermark",
    )
    mode.add_argument(
        "--list",
        action="store_true",
        help="report likely-watermark texts and exit (no modification)",
    )

    opts = p.add_argument_group("options")
    opts.add_argument(
        "-i",
        "--ignore-case",
        action="store_true",
        help="case-insensitive text/regex match",
    )
    opts.add_argument(
        "--pages",
        help="comma-separated 0-based page indices to limit text removal to "
        "(e.g. 0,2,5)",
    )
    opts.add_argument(
        "--min-coverage",
        type=float,
        default=0.6,
        help="image-watermark: min fraction of page an image must cover to be "
        "treated as an overlay (default 0.6)",
    )
    opts.add_argument(
        "--annot-subtypes",
        help="comma-separated annotation subtypes to remove "
        "(default '/Watermark,/Stamp')",
    )
    opts.add_argument(
        "--xobject",
        help="image-watermark: comma-separated XObject names to strip "
        "explicitly (e.g. /Im0), bypassing coverage heuristic",
    )
    opts.add_argument(
        "-q",
        "--quiet",
        action="store_true",
        help="suppress informational output",
    )
    opts.add_argument(
        "--version",
        action="version",
        version=f"%(prog)s {__version__}",
    )
    return p


def _parse_pages(spec: Optional[str]) -> Optional[List[int]]:
    if not spec:
        return None
    out = []
    for part in spec.split(","):
        part = part.strip()
        if part == "":
            continue
        out.append(int(part))
    return out


def _info(msg: str, quiet: bool) -> None:
    if not quiet:
        print(msg, file=sys.stderr)


def main(argv: Optional[List[str]] = None) -> int:
    parser = _build_parser()
    args = parser.parse_args(argv)

    # ---- list mode: no output needed ------------------------------------- #
    if args.list:
        try:
            res = list_watermark_candidates(args.input)
        except Exception as exc:
            print(f"error: failed to read {args.input!r}: {exc}", file=sys.stderr)
            return 2
        if not res.candidates:
            print("No watermark-like texts detected.")
            return 0
        print(f"Detected {len(res.candidates)} watermark candidate(s):")
        for c in res.candidates:
            tag = "diagonal" if c["diagonal"] else "repeated"
            pages = ",".join(str(p) for p in c["pages"])
            print(f"  [{tag}] {c['text']!r}  (on {c['count']} page(s): {pages})")
        return 0

    # ---- every other mode writes output ---------------------------------- #
    if not args.output:
        print("error: -o/--output is required unless --list", file=sys.stderr)
        return 2

    # Determine mode. Exactly one of: text/regex, annotations, image.
    do_text = args.text is not None or args.regex is not None
    do_annot = args.annotations
    do_image = args.image_watermark

    selected = sum([do_text, do_annot, do_image])
    if selected == 0:
        print(
            "error: choose what to remove: --text/--regex, --annotations, "
            "or --image-watermark (or use --list)",
            file=sys.stderr,
        )
        return 2
    if selected > 1:
        print(
            "error: pick a single removal mode per run "
            "(--text/--regex vs --annotations vs --image-watermark)",
            file=sys.stderr,
        )
        return 2

    try:
        if do_text:
            res = remove_text_watermark(
                args.input,
                args.output,
                text=args.text,
                regex=args.regex,
                ignore_case=args.ignore_case,
                pages=_parse_pages(args.pages),
            )
            label = "text show(s)"
        elif do_annot:
            subtypes = (
                [s.strip() for s in args.annot_subtypes.split(",")]
                if args.annot_subtypes
                else None
            )
            res = remove_annotation_watermarks(
                args.input,
                args.output,
                subtypes=subtypes,
            )
            label = "annotation(s)"
        else:  # do_image
            xnames = (
                [s.strip() for s in args.xobject.split(",")] if args.xobject else None
            )
            res = remove_image_watermark(
                args.input,
                args.output,
                xobject_names=xnames,
                min_coverage=args.min_coverage,
            )
            label = "image overlay(s)"
    except FileNotFoundError:
        print(f"error: input file not found: {args.input}", file=sys.stderr)
        return 2
    except Exception as exc:
        print(f"error: {exc}", file=sys.stderr)
        return 1

    for w in res.warnings:
        _info(f"warning: {w}", args.quiet)

    if res.matched == 0:
        # Nothing matched. Be explicit and exit non-zero so scripts can react,
        # but still surface any warnings (already printed above).
        print(
            "no matching watermark found; output not written "
            f"({args.output} unchanged/not created)",
            file=sys.stderr,
        )
        return 3

    _info(
        f"removed {res.matched} {label} across {res.pages_changed} page(s); "
        f"wrote {args.output}",
        args.quiet,
    )
    return 0


if __name__ == "__main__":  # pragma: no cover
    raise SystemExit(main())
