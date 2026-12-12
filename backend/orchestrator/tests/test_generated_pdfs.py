from __future__ import annotations

import json
import struct
import sys
from types import SimpleNamespace

import pytest

import generated_pdfs
from agent.controller import AgentController
from agent.state import AgentState, ToolCallRecord
from tools.handlers.pdf import handle_create_pdf

pymupdf = pytest.importorskip("pymupdf")


@pytest.fixture(autouse=True)
def file_account_profiles(monkeypatch):
    monkeypatch.setattr("personal_accounts.account_profile", lambda owner: {"storage_namespace": owner})


def test_create_generated_pdf_stores_owner_scoped_downloadable_artifact(tmp_path, monkeypatch):
    monkeypatch.setattr(generated_pdfs, "PDF_STORAGE_DIR", tmp_path)

    artifact = generated_pdfs.create_generated_pdf(
        title="Quarterly Inventory",
        body_markdown=(
            "## Stock\n\n"
            "| Item | Count |\n"
            "| --- | --- |\n"
            "| Widget A | 12 |\n"
            "| Widget B | 8 |\n"
        ),
        filename="inventory report.pdf",
        user_email="user@example.com",
    )

    assert artifact.artifact_id.startswith("pdf:")
    assert artifact.filename == "inventory-report.pdf"
    assert artifact.download_url.endswith(f"/{artifact.artifact_id}/download")
    assert artifact.web_download_url.endswith(f"/{artifact.artifact_id}/download")
    assert artifact.mobile_download_url.endswith(f"/{artifact.artifact_id}/download")
    assert artifact.file_size > 0
    assert (tmp_path / artifact.file_path.split("/")[-1]).read_bytes().startswith(b"%PDF")

    owner_file = generated_pdfs.get_generated_pdf_file(
        artifact.artifact_id,
        user_email="user@example.com",
    )
    other_user_file = generated_pdfs.get_generated_pdf_file(
        artifact.artifact_id,
        user_email="other@example.com",
    )

    assert owner_file is not None
    assert owner_file["filename"] == "inventory-report.pdf"
    assert other_user_file is None


def test_create_pdf_merges_ordered_markdown_and_image_blocks(tmp_path, monkeypatch):
    monkeypatch.setattr(generated_pdfs, "PDF_STORAGE_DIR", tmp_path / "pdfs")
    with pymupdf.open() as image:
        page = image.new_page(width=160, height=80)
        page.draw_rect(pymupdf.Rect(0, 0, 80, 80), fill=(1, 0, 0), color=None)
        jpg = page.get_pixmap().tobytes("jpeg")
    # EXIF orientation 6 rotates this landscape source to portrait.
    exif = b"Exif\0\0II" + struct.pack("<HIHHHI", 42, 8, 1, 274, 3, 1) + struct.pack("<HI", 6, 0) + b"\0\0"
    jpg = jpg[:2] + b"\xff\xe1" + struct.pack(">H", len(exif) + 2) + exif + jpg[2:]
    staged = tmp_path / "scan.jpg"
    staged.write_bytes(jpg)
    state = AgentState(goal="Make a PDF from these blocks", current_thread_id="thread:mixed")
    state.visual_attachments = [{
        "attachment_id": "sample-scan", "storage_path": str(staged),
        "user_email": "user@example.com", "mime_type": "image/jpeg",
    }]
    args = {
        "title": "Mixed PDF",
        "blocks": [
            {"type": "markdown", "text": "## Introduction\n\nBefore the scan."},
            {"type": "image", "attachment_id": "sample-scan"},
            {"type": "markdown", "text": "After the scan."},
        ],
    }
    result = handle_create_pdf(args, state=state, user_email="user@example.com")
    assert result["success"], result
    artifact_id = result["artifact"]["artifact_id"]
    info = generated_pdfs.get_generated_pdf_file(artifact_id, user_email="user@example.com")
    with pymupdf.open(info["file_path"]) as pdf:
        assert pdf.metadata["title"] == "Mixed PDF"
        assert pdf.page_count == 3
        assert "Before the scan." in pdf[0].get_text()
        assert pdf[1].rect.height > pdf[1].rect.width
        assert pdf[1].get_images()[0][2:4] == (160, 80)
        assert "After the scan." in pdf[2].get_text()
    assert handle_create_pdf(args, state=state, user_email="other@example.com")["success"] is False
    assert handle_create_pdf({**args, "body_markdown": "Other source"}, state=state, user_email="user@example.com")["success"] is False


@pytest.mark.parametrize("fail_final_model_step", [False, True])
async def test_mixed_pdf_chat_route_exposes_the_block_tool(monkeypatch, tmp_path, fail_final_model_step):
    from agent.limits import AgentConfig
    from agents.main.agent import build_main_conversational_agent
    from llm_helpers import LLMUnavailableError

    monkeypatch.setattr(generated_pdfs, "PDF_STORAGE_DIR", tmp_path / "pdfs")
    image_path = tmp_path / "sample.png"
    with pymupdf.open() as image:
        image.new_page(width=120, height=60).get_pixmap().save(image_path)
    config = AgentConfig()
    controller = AgentController(
        config=config,
        conversational_agent=build_main_conversational_agent(
            max_steps=config.max_steps, max_tool_calls=config.max_tool_calls, timeout_seconds=120,
        ),
    )
    model_steps = 0

    async def stream(messages, tools):
        nonlocal model_steps
        model_steps += 1
        if model_steps == 1:
            assert "create_pdf" in {tool["function"]["name"] for tool in tools}
            assert any("PDF that includes the attached images" in message["content"] for message in messages)
            yield {"done": True, "message": {"tool_calls": [{
                "id": "test-call", "type": "function",
                "function": {"name": "create_pdf", "arguments": json.dumps({
                    "title": "Scan with introduction",
                    "blocks": [
                        {"type": "markdown", "text": "## Introduction\n\nThis is the original scan."},
                        {"type": "image", "attachment_id": "sample-scan"},
                    ],
                })},
            }]}}
        elif fail_final_model_step:
            raise LLMUnavailableError("Synthetic provider outage after PDF creation")
        else:
            yield {"done": True, "message": {"content": "Created the PDF with an introduction and the scan."}}

    monkeypatch.setattr(controller, "_stream_llm", stream)
    events = [event async for event in controller.run_stream(
        "Create a PDF from these photos with an introduction.",
        session_id="thread:mixed", user_email="user@example.com",
        visual_attachments=[{
            "attachment_id": "sample-scan", "storage_path": str(image_path),
            "user_email": "user@example.com", "mime_type": "image/png",
        }],
    )]
    assert events[-1]["type"] == "done", events
    bundle = events[-1]["bundle"]
    assert bundle["generated_files"][0]["filename"] == "Scan with introduction.pdf"
    assert bundle.get("outcome", "completed") == ("partial" if fail_final_model_step else "completed")
    assert model_steps == 2


def test_ingest_generated_pdf_uses_regular_document_ingest_flow(tmp_path, monkeypatch):
    monkeypatch.setattr(generated_pdfs, "PDF_STORAGE_DIR", tmp_path)
    artifact = generated_pdfs.create_generated_pdf(
        title="Travel Checklist",
        body_markdown="- Passport\n- Boarding pass",
        user_email="user@example.com",
    )
    captured = {}

    def fake_ingest_document(**kwargs):
        upload = kwargs["upload"]
        captured["title"] = kwargs["title"]
        captured["tags"] = kwargs["tags"]
        captured["user_email"] = kwargs["user_email"]
        captured["app_generated"] = kwargs["app_generated"]
        captured["filename"] = upload.filename
        captured["content_type"] = upload.content_type
        captured["bytes"] = upload.file.read(4)
        return {
            "document_id": "doc:generated",
            "title": kwargs["title"],
            "file_name": upload.filename,
            "file_mime": upload.content_type,
            "file_size": 123,
            "download_url": "/documents/doc:generated/download",
            "tags": kwargs["tags"],
            "description": kwargs["description"],
        }

    monkeypatch.setitem(sys.modules, "documents", SimpleNamespace(ingest_document=fake_ingest_document))

    document = generated_pdfs.ingest_generated_pdf(
        artifact_id=artifact.artifact_id,
        title="Checklist PDF",
        tags=["Travel"],
        user_email="user@example.com",
    )

    assert document["document_id"] == "doc:generated"
    assert captured == {
        "title": "Checklist PDF",
        "tags": ["Travel"],
        "user_email": "user@example.com",
        "app_generated": True,
        "filename": "Travel-Checklist.pdf",
        "content_type": "application/pdf",
        "bytes": b"%PDF",
    }


def test_ingest_generated_pdf_rejects_other_owner(tmp_path, monkeypatch):
    monkeypatch.setattr(generated_pdfs, "PDF_STORAGE_DIR", tmp_path)
    artifact = generated_pdfs.create_generated_pdf(
        title="Private Summary",
        body_markdown="Private content",
        user_email="user@example.com",
    )

    with pytest.raises(generated_pdfs.PdfGenerationError, match="not found"):
        generated_pdfs.ingest_generated_pdf(
            artifact_id=artifact.artifact_id,
            user_email="other@example.com",
        )


def test_controller_derives_generated_file_metadata_from_create_pdf_tool():
    state = AgentState(goal="Create a PDF")
    state.record_tool_call(
        ToolCallRecord(
            tool_name="create_pdf",
            arguments={"title": "Summary", "body_markdown": "Content"},
            result={
                "success": True,
                "artifact": {
                    "artifact_id": "pdf:11111111111111111111111111111111",
                    "title": "Summary",
                    "filename": "Summary.pdf",
                    "file_mime": "application/pdf",
                    "file_size": 42,
                    "download_url": "/generated-pdfs/pdf:11111111111111111111111111111111/download",
                    "web_download_url": "/api/orchestrator/generated-pdfs/pdf:11111111111111111111111111111111/download",
                    "mobile_download_url": "/mobile/generated-pdfs/pdf:11111111111111111111111111111111/download",
                },
            },
            duration_ms=5,
            success=True,
        )
    )

    files = AgentController._build_generated_files(AgentController.__new__(AgentController), state)

    assert files == [
        {
            "kind": "generated_pdf",
            "artifact_id": "pdf:11111111111111111111111111111111",
            "title": "Summary",
            "filename": "Summary.pdf",
            "file_mime": "application/pdf",
            "file_size": 42,
            "download_url": "/generated-pdfs/pdf:11111111111111111111111111111111/download",
            "web_download_url": "/api/orchestrator/generated-pdfs/pdf:11111111111111111111111111111111/download",
            "mobile_download_url": "/mobile/generated-pdfs/pdf:11111111111111111111111111111111/download",
        }
    ]
