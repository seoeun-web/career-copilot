"""Attachment text extraction for fetch-page: PDF, HWP (v5, OLE) and HWPX.

extract_document(body) -> (kind, text, image_only)
  kind: "pdf" | "hwp" | "hwpx" | None (not a supported document)
  text: extracted body text, or None
  image_only: True for a real PDF with (almost) no text layer — a scanned
              image; the caller reports "이미지로만 제공".

Only the document body is read — never PDF metadata (title/author/
creation date), so a file's creation date can't turn into an "event".
HWP needs pyhwp's `hwp5txt` (in this tool's venv); without it HWP is
skipped. HWPX is a zip of XML and needs nothing extra. Never raises.
"""

from __future__ import annotations

import io
import os
import re
import shutil
import subprocess
import sys
import tempfile
import zipfile

try:
    import pdf_extract as _pdf
except Exception:  # pragma: no cover
    _pdf = None

OLE_MAGIC = b"\xd0\xcf\x11\xe0\xa1\xb1\x1a\xe1"
HWP5TXT = os.path.join(os.path.dirname(sys.executable), "hwp5txt")
if not os.path.exists(HWP5TXT):
    HWP5TXT = shutil.which("hwp5txt") or ""
HWP_TIMEOUT_S = 15
MAX_HWPX_XML_BYTES = 20 * 1024 * 1024

ATTACHMENT_EXT_RE = re.compile(r"\.(pdf|hwp|hwpx)(?:$|[?#])", re.IGNORECASE)


def sniff_kind(body: bytes) -> str | None:
    if body.startswith(b"%PDF"):
        return "pdf"
    if body.startswith(OLE_MAGIC):
        return "hwp"
    if body.startswith(b"PK"):
        try:
            with zipfile.ZipFile(io.BytesIO(body)) as z:
                if any(n.startswith("Contents/section") for n in z.namelist()):
                    return "hwpx"
        except zipfile.BadZipFile:
            return None
    return None


def _hwp_text(body: bytes) -> str | None:
    if not HWP5TXT:
        return None
    with tempfile.TemporaryDirectory() as tmp:
        path = os.path.join(tmp, "doc.hwp")
        with open(path, "wb") as f:
            f.write(body)
        try:
            out = subprocess.run(
                # 이 파이썬으로 돌린다: venv를 옮기면 스크립트 첫 줄(#!)의 옛 경로가 깨져 HWP가 전부 '읽지 못함'이 됐다
                [sys.executable, HWP5TXT, path], capture_output=True, timeout=HWP_TIMEOUT_S, check=False,
            )
        except (subprocess.TimeoutExpired, OSError):
            return None
        text = out.stdout.decode("utf-8", errors="replace")
        return text if text.strip() else None


def _hwpx_text(body: bytes) -> str | None:
    try:
        with zipfile.ZipFile(io.BytesIO(body)) as z:
            names = sorted(n for n in z.namelist() if re.match(r"Contents/section\d+\.xml$", n))
            parts = []
            total = 0
            for n in names:
                xml = z.read(n)
                total += len(xml)
                if total > MAX_HWPX_XML_BYTES:
                    break
                s = xml.decode("utf-8", errors="replace")
                s = re.sub(r"</hp:p>|<hp:lineBreak\s*/>|</hp:tc>", "\n", s)
                s = re.sub(r"<[^>]+>", "", s)
                parts.append(s)
    except (zipfile.BadZipFile, KeyError):
        return None
    text = "\n".join(parts)
    return text if text.strip() else None


def extract_document(body: bytes) -> tuple[str | None, str | None, bool]:
    kind = sniff_kind(body)
    try:
        if kind == "pdf":
            if _pdf is None:
                return kind, None, False
            text = _pdf.extract_text(body)
            return kind, text, text is None
        if kind == "hwp":
            return kind, _hwp_text(body), False
        if kind == "hwpx":
            return kind, _hwpx_text(body), False
    except Exception:
        return kind, None, False
    return None, None, False
