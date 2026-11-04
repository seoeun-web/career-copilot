#!/usr/bin/env python3
"""Thin wrapper around pdfminer.six for fetch-page's step-4 PDF fallback
(연간 일정/시행계획 notices that are a plain-text PDF, not a scanned image).

Imported lazily by server.py, inside a try/except — if the fetch-page venv
doesn't have pdfminer.six installed, step 4 is simply skipped rather than
the whole server failing to start.
"""

from __future__ import annotations

import io

from pdfminer.high_level import extract_text as _pdfminer_extract_text

# A scanned (image-only) PDF yields little to no text per page — below
# this many non-whitespace characters per page, on average, treat it as
# "no usable text" and skip rather than return a near-empty string.
MIN_CHARS_PER_PAGE = 20


def extract_text(pdf_bytes: bytes) -> str | None:
    """Returns the PDF's text, or None if it looks like a scanned/image
    PDF (too little text to be worth scanning for dates) or isn't a valid
    PDF at all. Never raises — any parse failure is treated as "no text"."""
    try:
        text = _pdfminer_extract_text(io.BytesIO(pdf_bytes))
    except Exception:
        return None
    if not text:
        return None
    page_count = max(1, text.count("\x0c") + 1)  # pdfminer separates pages with form-feed
    non_ws_chars = len("".join(text.split()))
    if non_ws_chars < MIN_CHARS_PER_PAGE * page_count:
        return None
    return text
