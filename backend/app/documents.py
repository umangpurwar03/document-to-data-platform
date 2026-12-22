"""Server-side document parsing for uploaded files.

- PDF            -> text + page count via pypdf, AND the original bytes
                    are sent to Gemini as inline multimodal data so layout,
                    tables and scanned pages are visible to the model.
- PNG/JPG/WebP   -> inline multimodal data for Gemini (no local OCR).
- DOCX           -> paragraphs + tables via python-docx.
- TXT/MD/CSV     -> decoded text (stdlib).

Nothing is written to disk; parsing happens in memory and the bytes are
discarded after the request.
"""
from __future__ import annotations

import csv
import io
import os
from dataclasses import dataclass

# extension -> (file_type, mime_type)
SUPPORTED: dict[str, tuple[str, str]] = {
    ".pdf": ("pdf", "application/pdf"),
    ".docx": (
        "docx",
        "application/vnd.openxmlformats-officedocument.wordprocessingml.document",
    ),
    ".txt": ("txt", "text/plain"),
    ".md": ("md", "text/markdown"),
    ".csv": ("csv", "text/csv"),
    ".png": ("image", "image/png"),
    ".jpg": ("image", "image/jpeg"),
    ".jpeg": ("image", "image/jpeg"),
    ".webp": ("image", "image/webp"),
}

INLINE_TYPES = {"pdf", "image"}  # sent to Gemini as inlineData


class DocumentError(ValueError):
    def __init__(self, message: str, status_code: int = 400):
        super().__init__(message)
        self.status_code = status_code


@dataclass
class ParsedDocument:
    filename: str
    file_type: str
    mime_type: str
    size_bytes: int
    pages: int | None = None
    text: str | None = None
    inline_mime: str | None = None
    inline_data: bytes | None = None

    def metadata(self) -> dict:
        return {
            "filename": self.filename,
            "file_type": self.file_type,
            "mime_type": self.mime_type,
            "size_bytes": self.size_bytes,
            "pages": self.pages,
        }


def _parse_pdf(data: bytes) -> tuple[str | None, int | None]:
    try:
        from pypdf import PdfReader

        reader = PdfReader(io.BytesIO(data))
        pages = len(reader.pages)
        text = "\n\n".join((page.extract_text() or "") for page in reader.pages)
        return (text.strip() or None), pages
    except Exception:
        # Scanned/encrypted PDFs may not yield text; Gemini still gets the
        # raw bytes as inline data, so this is not fatal.
        return None, None


def _parse_docx(data: bytes) -> str:
    try:
        import docx

        document = docx.Document(io.BytesIO(data))
    except Exception as exc:
        raise DocumentError(f"Could not read DOCX file: {exc}") from exc
    lines = [p.text for p in document.paragraphs if p.text.strip()]
    for table in document.tables:
        for row in table.rows:
            cells = [c.text.strip() for c in row.cells]
            if any(cells):
                lines.append(" | ".join(cells))
    return "\n".join(lines)


def _parse_csv(text: str) -> str:
    """Render CSV as readable rows so the model sees headers with values."""
    try:
        rows = list(csv.reader(io.StringIO(text)))
    except csv.Error:
        return text
    if not rows:
        return text
    header = rows[0]
    lines = [" | ".join(header)]
    for row in rows[1:]:
        if len(row) == len(header) and len(header) > 1:
            lines.append(", ".join(f"{h}: {v}" for h, v in zip(header, row)))
        else:
            lines.append(" | ".join(row))
    return "\n".join(lines)


def parse_upload(filename: str, data: bytes) -> ParsedDocument:
    """Parse an uploaded file into text and/or Gemini inline data."""
    if not data:
        raise DocumentError("Uploaded file is empty.")
    ext = os.path.splitext(filename or "")[1].lower()
    if ext not in SUPPORTED:
        raise DocumentError(
            f"Unsupported file type '{ext or filename}'. Supported: "
            "PDF, DOCX, TXT, MD, CSV, PNG, JPG, WebP.",
            status_code=415,
        )
    file_type, mime_type = SUPPORTED[ext]
    doc = ParsedDocument(
        filename=os.path.basename(filename) or f"document{ext}",
        file_type=file_type,
        mime_type=mime_type,
        size_bytes=len(data),
    )

    if file_type == "pdf":
        doc.text, doc.pages = _parse_pdf(data)
        doc.inline_mime, doc.inline_data = mime_type, data
    elif file_type == "image":
        doc.inline_mime, doc.inline_data = mime_type, data
    elif file_type == "docx":
        doc.text = _parse_docx(data)
    else:  # txt / md / csv
        text = data.decode("utf-8", errors="replace")
        doc.text = _parse_csv(text) if file_type == "csv" else text

    if not doc.text and doc.inline_data is None:
        raise DocumentError("No readable content found in the uploaded file.")
    return doc
