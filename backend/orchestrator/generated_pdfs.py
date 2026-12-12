from __future__ import annotations

import fcntl
import hashlib
import json
import os
import re
from collections.abc import Sequence
from contextlib import contextmanager, nullcontext
from dataclasses import asdict, dataclass
from datetime import datetime, timezone
from pathlib import Path
from typing import Any
from uuid import uuid4

from fastapi import UploadFile
from starlette.datastructures import Headers

from observability.logger import get_runtime_logger

logger = get_runtime_logger(__name__)

PDF_STORAGE_DIR = Path(os.getenv("PDF_STORAGE_DIR", "/app/storage/generated-pdfs"))
PDF_MIME_TYPE = "application/pdf"

PAGE_WIDTH = 595.0
PAGE_HEIGHT = 842.0
MARGIN_X = 54.0
MARGIN_Y = 54.0
LINE_HEIGHT_FACTOR = 1.35
MAX_BODY_CHARS = 60000
TABLE_GAP_AFTER = 28.0
MAX_IMAGE_PIXELS = 72_000_000
MAX_IMAGE_BYTES = 30 * 1024 * 1024
MAX_PDF_BLOCKS = 32


class PdfGenerationError(Exception):
    """Raised when a generated PDF cannot be created or ingested."""


@dataclass(frozen=True)
class MarkdownBlock:
    text: str


@dataclass(frozen=True)
class ImageBlock:
    data: bytes


@dataclass
class GeneratedPdfArtifact:
    artifact_id: str
    title: str
    filename: str
    file_path: str
    file_mime: str
    file_size: int
    download_url: str
    web_download_url: str
    mobile_download_url: str
    owner_email: str | None
    created_at: str
    source_thread_id: str | None = None
    title_provided: bool = True
    source_context: str | None = None


def create_generated_pdf(
    *,
    title: str,
    body_markdown: str | None = None,
    blocks: Sequence[MarkdownBlock | ImageBlock] | None = None,
    filename: str | None = None,
    user_email: str | None = None,
    thread_id: str | None = None,
    title_provided: bool = True,
    source_context: str | None = None,
) -> GeneratedPdfArtifact:
    clean_title = _clean_title(title)
    owner = _normalize_email(user_email)
    legacy_markdown = blocks is None
    if blocks is None:
        content = [MarkdownBlock(_clean_body(body_markdown or ""))]
        final_filename = _normalize_pdf_filename(filename or clean_title)
    else:
        if body_markdown is not None:
            raise PdfGenerationError("Provide either PDF blocks or a Markdown body.")
        content = _clean_blocks(blocks)
        final_filename = normalize_block_pdf_filename(filename or clean_title)
    source_thread_id = thread_id if owner and not legacy_markdown else None
    artifact_id = f"pdf:{uuid4().hex}"
    if source_thread_id:
        signature = [
            ("markdown", block.text) if isinstance(block, MarkdownBlock)
            else ("image", hashlib.sha256(block.data).hexdigest())
            for block in content
        ]
        from personal_accounts import account_profile
        namespace = account_profile(owner)["storage_namespace"]
        key = json.dumps([namespace, source_thread_id, clean_title, final_filename, signature]).encode()
        artifact_id = f"pdf:{hashlib.sha256(key).hexdigest()[:32]}"
    with _artifact_lock(artifact_id) if source_thread_id else nullcontext():
        if source_thread_id and (existing := _load_artifact(artifact_id)) and Path(existing.file_path).is_file():
            return existing
        return _store_pdf(
            artifact_id, clean_title, final_filename,
            _render_pdf_bytes(title=clean_title, blocks=content, title_heading=legacy_markdown),
            user_email=owner, source_thread_id=source_thread_id,
            title_provided=title_provided, source_context=source_context,
        )


def _store_pdf(
    artifact_id: str,
    title: str,
    filename: str,
    pdf_bytes: bytes,
    *,
    user_email: str | None,
    source_thread_id: str | None = None,
    title_provided: bool = True,
    source_context: str | None = None,
) -> GeneratedPdfArtifact:
    path = _ensure_pdf_storage_dir() / f"{artifact_id.replace(':', '_')}.pdf"

    artifact = GeneratedPdfArtifact(
        artifact_id=artifact_id,
        title=title,
        filename=filename,
        file_path=str(path),
        file_mime=PDF_MIME_TYPE,
        file_size=len(pdf_bytes),
        download_url=f"/generated-pdfs/{artifact_id}/download",
        web_download_url=f"/api/orchestrator/generated-pdfs/{artifact_id}/download",
        mobile_download_url=f"/mobile/generated-pdfs/{artifact_id}/download",
        owner_email=_normalize_email(user_email),
        created_at=datetime.now(timezone.utc).isoformat(),
        source_thread_id=source_thread_id,
        title_provided=title_provided,
        source_context=source_context[:1000] if source_context else None,
    )
    metadata = _metadata_path(path)
    staged_metadata = metadata.with_suffix(".tmp")
    try:
        path.write_bytes(pdf_bytes)
        staged_metadata.write_text(json.dumps(asdict(artifact), indent=2), encoding="utf-8")
        staged_metadata.replace(metadata)
    except OSError:
        staged_metadata.unlink(missing_ok=True)
        path.unlink(missing_ok=True)
        raise
    return artifact


@contextmanager
def _artifact_lock(artifact_id: str):
    lock_path = _ensure_pdf_storage_dir() / f"{artifact_id.replace(':', '_')}.lock"
    with lock_path.open("a") as lock:
        fcntl.flock(lock, fcntl.LOCK_EX)
        yield


def get_generated_pdf_file(
    artifact_id: str,
    *,
    user_email: str | None,
    prefer_searchable: bool = False,
) -> dict[str, Any] | None:
    artifact = _load_artifact(artifact_id)
    if artifact is None:
        return None
    owner = artifact.owner_email
    requester = _normalize_email(user_email) or ""
    if not _owned_by(owner, requester):
        return None
    if not Path(artifact.file_path).exists():
        return None
    result = asdict(artifact)
    if prefer_searchable and artifact.source_thread_id:
        import documents

        try:
            saved = documents.get_document_file(
                artifact.artifact_id.replace("pdf:", "doc:", 1), prefer_searchable=True,
            )
        except Exception as exc:
            logger.warning("[generated_pdfs] Saved copy lookup failed error_type=%s", type(exc).__name__)
            saved = None
        if saved and saved.get("file_path") and Path(saved["file_path"]).is_file():
            result.update(file_path=saved["file_path"], filename=saved.get("file_name") or artifact.filename)
    return result


def ingest_generated_pdf(
    *,
    artifact_id: str,
    title: str | None = None,
    tags: Sequence[str] | None = None,
    contact_ids: Sequence[str] | None = None,
    description: str | None = None,
    user_email: str | None = None,
) -> dict[str, Any]:
    artifact = _load_artifact(artifact_id)
    if artifact is None:
        raise PdfGenerationError("Generated PDF artifact not found")

    requester = _normalize_email(user_email) or ""
    if not _owned_by(artifact.owner_email, requester):
        raise PdfGenerationError("Generated PDF artifact not found")

    source_path = Path(artifact.file_path)
    if not source_path.exists():
        raise PdfGenerationError("Generated PDF file is unavailable")

    import documents

    document_id = artifact.artifact_id.replace("pdf:", "doc:", 1) if artifact.source_thread_id else None
    with _artifact_lock(artifact.artifact_id) if document_id else nullcontext():
        if document_id and (existing := documents.get_document(document_id)):
            file_info = documents.get_document_file(document_id)
            if not file_info or not Path(file_info["file_path"]).is_file():
                raise PdfGenerationError("The saved document file is unavailable.")
            return existing
        with source_path.open("rb") as file:
            upload = UploadFile(
                file=file, filename=artifact.filename,
                headers=Headers({"content-type": PDF_MIME_TYPE}),
            )
            return documents.ingest_document(
                title=title or (artifact.title if artifact.title_provided else None),
                tags=list(tags or []),
                contact_ids=list(contact_ids or []),
                description=description or (None if artifact.source_thread_id else f"Generated PDF: {artifact.title}"),
                upload=upload,
                document_date=None,
                user_email=requester or None,
                app_generated=True,
                **({
                    "document_id": document_id,
                    "provisional_title": artifact.title if not artifact.title_provided else None,
                    "source_context": artifact.source_context,
                    "generated_pdf": True,
                } if document_id else {}),
            )


def _ensure_pdf_storage_dir() -> Path:
    PDF_STORAGE_DIR.mkdir(parents=True, exist_ok=True)
    return PDF_STORAGE_DIR


def _metadata_path(path: Path) -> Path:
    return path.with_suffix(".json")


def _load_artifact(artifact_id: str) -> GeneratedPdfArtifact | None:
    normalized_id = (artifact_id or "").strip()
    if not re.fullmatch(r"pdf:[a-f0-9]{32}", normalized_id):
        return None
    path = _ensure_pdf_storage_dir() / f"{normalized_id.replace(':', '_')}.json"
    if not path.exists():
        return None
    try:
        data = json.loads(path.read_text(encoding="utf-8"))
        data.setdefault("owner_email", None)
        return GeneratedPdfArtifact(**data)
    except Exception:
        logger.exception("[generated_pdfs] Failed to load artifact metadata id=%s", normalized_id)
        return None


def _clean_title(title: str) -> str:
    clean = " ".join(str(title or "").split())
    if not clean:
        raise PdfGenerationError("title is required")
    return clean[:160]


def _owned_by(owner: str | None, requester: str) -> bool:
    if owner and owner == requester:
        return True
    if not requester:
        return False
    from personal_accounts import account_profile
    if owner:
        return account_profile(requester)["storage_namespace"].lower() == owner
    from db import get_conn
    with get_conn() as conn:
        return bool(conn.execute("SELECT 1 FROM graph_installation_owner WHERE owner_email=%s",
                                 (requester,)).fetchone())


def _normalize_email(value: str | None) -> str | None:
    normalized = (value or "").strip().lower()
    return normalized or None


def _clean_body(body_markdown: str) -> str:
    body = str(body_markdown or "").strip()
    if not body:
        raise PdfGenerationError("body_markdown is required")
    if len(body) > MAX_BODY_CHARS:
        raise PdfGenerationError(f"body_markdown exceeds {MAX_BODY_CHARS} characters")
    return body


def _clean_blocks(blocks: Sequence[MarkdownBlock | ImageBlock]) -> list[MarkdownBlock | ImageBlock]:
    if not 1 <= len(blocks) <= MAX_PDF_BLOCKS:
        raise PdfGenerationError(f"Provide between 1 and {MAX_PDF_BLOCKS} PDF blocks.")
    content = []
    image_bytes = markdown_chars = 0
    for block in blocks:
        if isinstance(block, MarkdownBlock):
            text = _clean_body(block.text)
            markdown_chars += len(text)
            content.append(MarkdownBlock(text))
        elif isinstance(block, ImageBlock) and block.data:
            image_bytes += len(block.data)
            content.append(block)
        else:
            raise PdfGenerationError("PDF blocks must contain Markdown or an image.")
    if markdown_chars > MAX_BODY_CHARS or image_bytes > MAX_IMAGE_BYTES:
        raise PdfGenerationError("There is too much content for one PDF.")
    return content


def _normalize_pdf_filename(filename: str) -> str:
    guessed = Path(filename).stem if filename else "generated-pdf"
    safe_stem = re.sub(r"[^A-Za-z0-9._-]+", "-", guessed).strip(".-_")
    if not safe_stem:
        safe_stem = "generated-pdf"
    return f"{safe_stem[:80]}.pdf"


def normalize_block_pdf_filename(title: str) -> str:
    title = re.sub(r"\.pdf$", "", title, flags=re.I)
    safe_title = re.sub(r'[<>:"/\\|?*\x00-\x1f\x7f]', "-", title).strip(" .")
    return f"{safe_title[:116].rstrip(' .') or 'Combined photos'}.pdf"


def _render_pdf_bytes(
    *,
    title: str,
    blocks: Sequence[MarkdownBlock | ImageBlock],
    title_heading: bool,
) -> bytes:
    try:
        import pymupdf  # type: ignore
    except ImportError:
        try:
            import fitz as pymupdf  # type: ignore
        except ImportError as exc:
            raise PdfGenerationError("PyMuPDF is required to generate PDFs") from exc

    with pymupdf.open() as pdf:
        pdf.set_metadata({"title": title})
        renderer = _PdfRenderer(pymupdf, pdf)
        if title_heading:
            renderer.heading(title, level=1)
        for number, block in enumerate(blocks, start=1):
            if isinstance(block, MarkdownBlock):
                renderer.markdown(block.text)
            else:
                renderer.image(block.data, number=number)
        return pdf.tobytes(garbage=4, deflate=True)


class _PdfRenderer:
    def __init__(self, pymupdf_module: Any, document: Any):
        self.pymupdf = pymupdf_module
        self.doc = document
        self.page = None
        self.y = MARGIN_Y

    def image(self, data: bytes, *, number: int) -> None:
        try:
            # The image document applies EXIF orientation and embeds the source pixels.
            with self.pymupdf.open(stream=data) as image:
                if image.metadata.get("format") != "Image" or image.page_count != 1:
                    raise ValueError("Expected one image")
                size = image[0].rect
                if size.width * size.height > MAX_IMAGE_PIXELS:
                    raise ValueError("Image too large")
                page_bytes = image.convert_to_pdf()
            with self.pymupdf.open(stream=page_bytes, filetype="pdf") as photo:
                for _, _, width, height, *_ in photo[0].get_images():
                    if width * height > MAX_IMAGE_PIXELS:
                        raise ValueError("Image too large")
                self.doc.insert_pdf(photo)
            self.page = None
        except (RuntimeError, ValueError) as exc:
            raise PdfGenerationError(f"Image in block {number} could not be added. Check it and try again.") from exc

    def heading(self, text: str, *, level: int) -> None:
        size = 20 if level == 1 else 15 if level == 2 else 12
        self._write_lines(
            self._wrap(text, size, self.content_width),
            font_size=size,
            spacing_after=10 if level == 1 else 7,
        )

    def markdown(self, markdown: str) -> None:
        blocks = _parse_markdown_blocks(markdown)
        for block in blocks:
            kind = block["kind"]
            if kind == "heading":
                self.heading(block["text"], level=block["level"])
            elif kind == "table":
                self._markdown_table(block["rows"])
            elif kind == "list":
                for item in block["items"]:
                    self.paragraph(f"- {item}", indent=12)
                self.y += 4
            else:
                self.paragraph(block["text"])

    def paragraph(self, text: str, *, indent: float = 0.0) -> None:
        lines = self._wrap(text, 10.5, self.content_width - indent)
        self._write_lines(lines, font_size=10.5, x_offset=indent, spacing_after=8)

    @property
    def content_width(self) -> float:
        return PAGE_WIDTH - (MARGIN_X * 2)

    def _new_page(self) -> None:
        self.page = self.doc.new_page(width=PAGE_WIDTH, height=PAGE_HEIGHT)
        self.y = MARGIN_Y

    def _ensure_space(self, height: float) -> None:
        if self.page is None or self.y + height > PAGE_HEIGHT - MARGIN_Y:
            self._new_page()

    def _write_lines(
        self,
        lines: Sequence[str],
        *,
        font_size: float,
        x_offset: float = 0.0,
        spacing_after: float = 0.0,
    ) -> None:
        line_height = font_size * LINE_HEIGHT_FACTOR
        self._ensure_space(max(line_height, len(lines) * line_height) + spacing_after)
        font_name = "helv"
        for line in lines:
            self._ensure_space(line_height + spacing_after)
            self.page.insert_text(
                (MARGIN_X + x_offset, self.y),
                line,
                fontsize=font_size,
                fontname=font_name,
                color=(0.08, 0.08, 0.08),
            )
            self.y += line_height
        self.y += spacing_after

    def _markdown_table(self, rows: Sequence[Sequence[str]]) -> None:
        self._draw_table(rows)
        self.y += TABLE_GAP_AFTER

    def _draw_table(self, rows: Sequence[Sequence[str]]) -> None:
        if not rows:
            return
        column_count = max(len(row) for row in rows)
        column_width = self.content_width / max(1, column_count)
        font_size = 8.5 if column_count <= 5 else 7.5
        padding = 4.0
        line_height = font_size * LINE_HEIGHT_FACTOR

        for row_index, row in enumerate(rows):
            wrapped_cells = [
                self._wrap(str(row[col]) if col < len(row) else "", font_size, column_width - padding * 2)
                for col in range(column_count)
            ]
            row_height = max(
                line_height + padding * 2,
                max(len(cell) for cell in wrapped_cells) * line_height + padding * 2 + 2,
            )
            self._ensure_space(row_height)
            x = MARGIN_X
            fill = (0.92, 0.94, 0.96) if row_index == 0 else None
            for cell_lines in wrapped_cells:
                rect = self.pymupdf.Rect(x, self.y, x + column_width, self.y + row_height)
                self.page.draw_rect(rect, color=(0.55, 0.58, 0.62), fill=fill, width=0.5)
                text_y = self.y + padding + font_size
                for line in cell_lines:
                    self.page.insert_text(
                        (x + padding, text_y),
                        line,
                        fontsize=font_size,
                        fontname="helv",
                        color=(0.08, 0.08, 0.08),
                    )
                    text_y += line_height
                x += column_width
            self.y += row_height

    def _wrap(self, text: str, font_size: float, max_width: float) -> list[str]:
        words = str(text or "").split()
        if not words:
            return [""]
        lines: list[str] = []
        current = ""
        for word in words:
            candidate = f"{current} {word}".strip()
            if self._text_width(candidate, font_size) <= max_width:
                current = candidate
                continue
            if current:
                lines.append(current)
            if self._text_width(word, font_size) <= max_width:
                current = word
            else:
                chunks = self._break_long_word(word, font_size, max_width)
                lines.extend(chunks[:-1])
                current = chunks[-1] if chunks else ""
        if current:
            lines.append(current)
        return lines or [""]

    def _text_width(self, text: str, font_size: float) -> float:
        try:
            return float(self.pymupdf.get_text_length(text, fontname="helv", fontsize=font_size))
        except Exception:
            return len(text) * font_size * 0.55

    def _break_long_word(self, word: str, font_size: float, max_width: float) -> list[str]:
        chunks: list[str] = []
        current = ""
        for char in word:
            candidate = f"{current}{char}"
            if current and self._text_width(candidate, font_size) > max_width:
                chunks.append(current)
                current = char
            else:
                current = candidate
        if current:
            chunks.append(current)
        return chunks


def _parse_markdown_blocks(markdown: str) -> list[dict[str, Any]]:
    lines = markdown.replace("\r\n", "\n").split("\n")
    blocks: list[dict[str, Any]] = []
    paragraph_lines: list[str] = []
    index = 0

    def flush_paragraph() -> None:
        if paragraph_lines:
            blocks.append({"kind": "paragraph", "text": " ".join(paragraph_lines).strip()})
            paragraph_lines.clear()

    while index < len(lines):
        line = lines[index].strip()
        if not line:
            flush_paragraph()
            index += 1
            continue
        if line.startswith("#"):
            flush_paragraph()
            level = min(3, len(line) - len(line.lstrip("#")))
            blocks.append({"kind": "heading", "level": level, "text": line[level:].strip()})
            index += 1
            continue
        if _is_table_start(lines, index):
            flush_paragraph()
            table_rows, index = _consume_markdown_table(lines, index)
            blocks.append({"kind": "table", "rows": table_rows})
            continue
        if line.startswith(("- ", "* ")):
            flush_paragraph()
            items: list[str] = []
            while index < len(lines):
                item_line = lines[index].strip()
                if not item_line.startswith(("- ", "* ")):
                    break
                items.append(item_line[2:].strip())
                index += 1
            blocks.append({"kind": "list", "items": items})
            continue
        paragraph_lines.append(line)
        index += 1

    flush_paragraph()
    return blocks


def _is_table_start(lines: Sequence[str], index: int) -> bool:
    if index + 1 >= len(lines):
        return False
    current = lines[index].strip()
    separator = lines[index + 1].strip()
    return "|" in current and re.fullmatch(r"\|?\s*:?-{3,}:?\s*(\|\s*:?-{3,}:?\s*)+\|?", separator) is not None


def _consume_markdown_table(lines: Sequence[str], index: int) -> tuple[list[list[str]], int]:
    header = _split_table_row(lines[index])
    index += 2
    rows = [header]
    while index < len(lines):
        line = lines[index].strip()
        if "|" not in line:
            break
        rows.append(_split_table_row(line))
        index += 1
    return rows, index


def _split_table_row(line: str) -> list[str]:
    stripped = line.strip().strip("|")
    return [" ".join(cell.strip().split()) for cell in stripped.split("|")]
