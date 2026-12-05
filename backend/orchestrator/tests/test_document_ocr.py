from __future__ import annotations

from datetime import datetime, timezone
from pathlib import Path

import pytest

import documents
import generated_pdfs
from document_processing import parsers

pymupdf = pytest.importorskip("pymupdf")


def test_mixed_pdf_ocr_targets_scanned_pages_and_produces_searchable_copy(tmp_path, monkeypatch):
    monkeypatch.setattr(generated_pdfs, "PDF_STORAGE_DIR", tmp_path)
    with pymupdf.open() as image:
        page = image.new_page(width=120, height=60)
        page.insert_text((8, 24), "Receipt")
        scan = page.get_pixmap(matrix=pymupdf.Matrix(3, 3)).tobytes("png")
    artifact = generated_pdfs.create_generated_pdf(
        title="Mixed packet",
        blocks=[
            generated_pdfs.MarkdownBlock("Original digitally authored text. " * 20),
            generated_pdfs.ImageBlock(scan),
            generated_pdfs.MarkdownBlock("Original final section. " * 20),
        ],
    )
    original = Path(artifact.file_path)
    searchable = tmp_path / "searchable.pdf"
    def parse_layout(path, *, use_ocr=True):
        assert path != original
        assert use_ocr is False
        return parsers._parse_pdf_pymupdf_blocks(path)

    monkeypatch.setattr(parsers, "_parse_pdf_layout", parse_layout)
    monkeypatch.setattr(parsers.shutil, "which", lambda binary: binary)

    def run_ocr(command, *, check, capture_output, timeout):
        assert check and capture_output and timeout > 0
        assert "--skip-text" in command
        assert "--force-ocr" not in command
        assert command[command.index("--pages") + 1] == "2"
        with pymupdf.open(command[-2]) as output:
            output[1].insert_text((8, 24), "Receipt warranty", render_mode=3)
            output.save(command[-1])

    monkeypatch.setattr(parsers.subprocess, "run", run_ocr)
    result = parsers.parse_document(original, "application/pdf", searchable_pdf=searchable)
    assert result.metadata["ocr_status"] == "complete"
    assert result.metadata["scan_pages"] == result.metadata["ocr_pages_with_text"] == [2]
    with pymupdf.open(original) as before, pymupdf.open(searchable) as after:
        assert after.page_count == 3
        assert not before[1].get_text().strip()
        assert "Receipt warranty" in after[1].get_text()
        assert before[0].get_text() == after[0].get_text()
        assert before[2].get_text() == after[2].get_text()
        assert before[1].get_pixmap().samples == after[1].get_pixmap().samples


def test_native_markdown_keeps_empty_page_positions(tmp_path, monkeypatch):
    source = tmp_path / "packet.pdf"
    with pymupdf.open() as pdf:
        pdf.new_page()
        pdf.new_page().insert_text((24, 24), "Receipt")
        pdf.save(source)

    def to_markdown(doc, *, page_chunks, use_ocr, ocr_language):
        assert page_chunks and use_ocr
        assert ocr_language == parsers.PDF_OCR_LANGUAGES
        return [{"text": page.get_text()} for page in doc]

    monkeypatch.setattr(pymupdf.Document, "to_markdown", to_markdown, raising=False)
    result = parsers.parse_document(source, "application/pdf")
    assert result.parser_used == "pdf_layout_pymupdf_markdown"
    assert result.pages == ["", "Receipt"]
    assert result.metadata["page_count"] == 2
    assert result.metadata["ocr_status"] == "not_needed"


def test_pdf_uses_layout_ocr_when_searchable_copy_cannot_be_created(tmp_path, monkeypatch):
    source = tmp_path / "scan.pdf"
    searchable = tmp_path / "searchable.pdf"
    with pymupdf.open() as pdf:
        page = pdf.new_page(width=120, height=60)
        page.insert_text((8, 24), "Receipt")
        scan = page.get_pixmap().tobytes("png")
        page = pdf.new_page(width=120, height=60)
        page.insert_image(page.rect, stream=scan)
        pdf.delete_page(0)
        pdf.save(source)

    def to_markdown(doc, *, use_ocr, **kwargs):
        assert use_ocr
        assert doc.page_count == 1
        return [{"text": "Recovered receipt"}]

    monkeypatch.setattr(pymupdf.Document, "to_markdown", to_markdown, raising=False)
    monkeypatch.setattr(parsers, "_run_pdf_ocr", lambda *args: False)
    result = parsers.parse_document(source, "application/pdf", searchable_pdf=searchable)
    assert result.metadata["ocr_status"] == "complete"
    assert result.pages == ["Recovered receipt"]
    assert not searchable.exists()


@pytest.mark.parametrize("has_text", [False, True])
@pytest.mark.parametrize("user_title", [False, True])
def test_enhancement_distinguishes_ocr_evidence_from_placeholders(
    monkeypatch, tmp_path, has_text, user_title,
):
    source = tmp_path / "doc:test.pdf"
    source.write_bytes(b"synthetic untouched original")
    title = "My chosen filename" if user_title else "Combined photos"
    name = f"{title}.pdf"
    revision = datetime.now(timezone.utc)
    monkeypatch.setattr(documents, "_load_document_row", lambda _id: {
        "document_id": "doc:test",
        "title": title,
        "description": "Generated PDF: Combined photos",
        "content": "Generated PDF: Combined photos doc:test",
        "file_name": name,
        "file_path": str(source),
        "file_mime": "application/pdf",
        "tags": ["My Tag", "Personal"],
        "updated_at": revision,
        "raw_metadata": {
            "evidence_origin": "app_generated",
            **({"title_source": "user"} if user_title else {}),
            "title_provided": True,
            "description_provided": not user_title,
            "parser_warnings": ["pdf_layout_parser_no_text"],
            "suggested_tags": ["Personal"],
            "document_context": "The user said these are the glasses receipt and warranty.",
        },
    })
    signals = []

    def extract(path, mime, *, searchable_pdf):
        assert path == source and mime == "application/pdf"
        if has_text:
            searchable_pdf.write_bytes(b"synthetic searchable copy")
        return {
            "normalized_content": "Optical receipt. Warranty lasts a year." if has_text else "",
            "_metadata_excerpt": "Receipt number 102. Optical warranty." if has_text else "",
            "raw_extracted_text": "Receipt number 102. Optical warranty." if has_text else "",
            "parser_warnings": [],
            "normalization_metadata": {"ocr_status": "complete" if has_text else "failed"},
        }

    def suggest_tags(evidence, tags):
        signals.append(evidence)
        assert tags == ["My Tag"]
        return ["Receipt", "Warranty", "Eyewear"]

    monkeypatch.setattr(documents, "_extract_and_normalize_document", extract)
    monkeypatch.setattr(documents, "prepare_document_content_for_storage",
                        lambda text, **kwargs: (text, kwargs["raw_metadata"]))
    monkeypatch.setattr(documents, "_suggest_additional_tags", suggest_tags)
    monkeypatch.setattr(documents, "_suggest_title", lambda evidence, **_: (
        signals.append(evidence) or "Optical Receipt and Warranty"
    ))
    monkeypatch.setattr(documents, "_summarize_description", lambda content: content[:50])
    monkeypatch.setattr(documents, "_suggest_document_date", lambda *args, **kwargs: None)
    monkeypatch.setattr(documents, "_generate_document_embeddings", lambda *args, **kwargs: ([], []))
    monkeypatch.setattr(documents, "_infer_document_contact_ids", lambda **kwargs: [])
    captured = {}

    def upsert(**kwargs):
        captured.update(kwargs)
        candidate = kwargs["searchable_pdf"]
        assert bool(candidate and candidate.is_file()) is has_text
        return {
            **kwargs,
            "file_name": kwargs["stored"].file_name,
            "file_mime": kwargs["stored"].mime_type,
        }

    monkeypatch.setattr(documents, "_upsert_document", upsert)
    result = documents.enhance_document("doc:test", user_email="owner@example.com")
    assert captured["expected_updated_at"] == revision
    assert source.read_bytes() == b"synthetic untouched original"
    assert result["raw_metadata"]["text_extracted"] is has_text
    assert result["title"] == ("Optical Receipt and Warranty" if has_text and not user_title else title)
    assert result["tags"] == (["My Tag", "Receipt", "Warranty", "Eyewear"] if has_text else ["My Tag"])
    assert result["file_name"] == f"{result['title']}.pdf"
    assert bool(result["content"]) is has_text
    if has_text:
        assert all("Optical warranty" in signal and "glasses receipt and warranty" in signal for signal in signals)
    else:
        assert signals == []
