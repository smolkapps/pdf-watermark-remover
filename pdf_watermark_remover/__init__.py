"""pdf_watermark_remover -- offline PDF watermark removal via content-stream editing.

Public API:
    remove_text_watermark(in_path, out_path, *, text=None, regex=None, ...)
    remove_annotation_watermarks(in_path, out_path, ...)
    remove_image_watermark(in_path, out_path, ...)
    list_watermark_candidates(in_path, ...)
"""

from .core import (
    RemovalResult,
    list_watermark_candidates,
    remove_annotation_watermarks,
    remove_image_watermark,
    remove_text_watermark,
)

__all__ = [
    "RemovalResult",
    "remove_text_watermark",
    "remove_annotation_watermarks",
    "remove_image_watermark",
    "list_watermark_candidates",
]

__version__ = "0.1.0"
