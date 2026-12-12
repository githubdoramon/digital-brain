from __future__ import annotations

import base64
import json
import random
from pathlib import Path
from unittest.mock import AsyncMock

import pytest
from fastapi import FastAPI
from httpx import ASGITransport, AsyncClient

import documents
import generated_pdfs
from agent.attachment_pdf import detect_photo_pdf_request
from agent.state import AgentState
from commands import storage

@pytest.fixture(autouse=True)
def file_account_profiles(monkeypatch):
    monkeypatch.setattr("personal_accounts.account_profile", lambda owner: {"storage_namespace": owner})


pymupdf = pytest.importorskip("pymupdf")

OWNER = "scanner@example.com"
THREAD = "thread:sample-scans"
FIRST_QUESTION = "Can you combine four photos into a single PDF?"
FOLLOW_UP = 'Here they are. Name it "December shop scans", and store in my docs.'


def _synthetic_photos():
    photos = []
    for seed, (width, height) in enumerate(((1100, 750), (750, 1100), (1000, 850), (850, 1000))):
        samples = random.Random(seed).randbytes(width * height * 3)
        image = pymupdf.Pixmap(pymupdf.csRGB, width, height, samples, False)
        photos.append(
            {
                "attachment_id": f"attachment-{seed}",
                "file_name": f"scan-{seed}.png",
                "mime_type": "image/png",
                "content_base64": base64.b64encode(image.tobytes("png")).decode(),
            }
        )
    return photos


@pytest.mark.parametrize("fail_first_save", [False, True])
async def test_two_turn_photo_pdf_is_downloadable_and_saved_once(
    monkeypatch, tmp_path, fail_first_save
):
    from routes import chat
    from routes import generated_pdfs as pdf_routes

    history = []
    assistant_metadata = {}
    rows = {}
    save_attempts = []
    storage_dir = tmp_path / "staged"
    storage_dir.mkdir()
    monkeypatch.setattr("chat_media._ensure_chat_media_dir", lambda: storage_dir)
    monkeypatch.setattr(generated_pdfs, "PDF_STORAGE_DIR", tmp_path / "pdfs")
    monkeypatch.setattr(documents, "DOCUMENT_STORAGE_DIR", tmp_path / "docs")
    monkeypatch.setattr(storage, "get_pending_event", lambda *args: None)
    monkeypatch.setattr("knowledge_jobs.capture_explicit_rules", lambda **kwargs: None)
    monkeypatch.setattr(chat, "_should_reset_command_thread", lambda *args: False)
    monkeypatch.setattr(
        chat,
        "_resolve_session_context",
        lambda payload, email, **_: chat._SessionContext(
            THREAD,
            payload.question,
            False,
            False,
            email,
            payload.question,
        ),
    )

    def working_context(thread_id, email):
        assert thread_id == THREAD and email == OWNER
        workspace = {"version": len(history), "started_at": "2026-01-01T00:00:00+00:00"}
        if history:
            workspace.update(goal=FIRST_QUESTION, goal_message_id=1)
        return list(history), workspace, dict(assistant_metadata)

    def record_exchange(**kwargs):
        history.extend(
            (
                {"role": "user", "content": kwargs["user_message"]},
                {"role": "assistant", "content": kwargs["assistant_message"]},
            )
        )
        assistant_metadata.clear()
        assistant_metadata.update(kwargs["assistant_metadata"])
        return {"previous_title": "December records"}

    def create_document_placeholder(*, document_id, title, stored, **_):
        save_attempts.append(stored.path)
        if fail_first_save and len(save_attempts) == 1:
            raise documents.DocumentProcessingError("Synthetic ingest failure")
        row = {
            "document_id": document_id,
            "title": title,
            "file_name": stored.file_name,
            "file_path": str(stored.path),
        }
        rows[document_id] = row
        return row

    monkeypatch.setattr(chat.llm.conversations, "load_working_context", working_context)
    monkeypatch.setattr(chat.llm.conversations, "record_exchange", record_exchange)
    monkeypatch.setattr(documents, "get_document", rows.get)
    monkeypatch.setattr(documents, "get_document_file", lambda document_id, **_: rows.get(document_id))
    monkeypatch.setattr(documents, "_create_document_placeholder", create_document_placeholder)
    monkeypatch.setattr(documents, "_enqueue_document_enhancement", lambda *args, **kwargs: None)
    controller = chat.llm._get_main_controller()
    unused_router = AsyncMock(
        side_effect=AssertionError("Photo assembly should not require a model")
    )
    monkeypatch.setattr(controller, "_prepare_execution_context", unused_router)

    app = FastAPI()
    app.include_router(chat.create_chat_router())
    app.include_router(pdf_routes.create_generated_pdfs_router())
    app.dependency_overrides[chat.get_current_user] = lambda: {"account_id": OWNER}
    async with AsyncClient(transport=ASGITransport(app=app), base_url="http://test") as client:

        async def send(question, attachments=()):
            response = await client.post(
                "/mobile/ask/stream",
                json={
                    "thread_id": THREAD,
                    "question": question,
                    "media_attachments": list(attachments),
                },
            )
            assert response.status_code == 200
            events = [
                json.loads(line[6:])
                for line in response.text.splitlines()
                if line.startswith("data: ")
            ]
            assert events[-1]["type"] == "done", events
            run = await client.get(f"/mobile/ask/runs/{response.headers['x-ask-run-id']}")
            assert run.status_code == 200
            return events[-1]["bundle"], run.json()

        first, _ = await send(FIRST_QUESTION)
        assert first["answer"].startswith("Attach the photos")

        photos = _synthetic_photos()
        assert sum(len(photo["content_base64"]) for photo in photos) > 10 * 1024 * 1024
        bundle, run = await send(FOLLOW_UP, photos)
        artifact = bundle["generated_files"][0]
        assert artifact["filename"] == "December shop scans.pdf"
        assert not list(storage_dir.iterdir())
        download = await client.get(artifact["mobile_download_url"])
        assert download.status_code == 200
        with pymupdf.open(stream=download.content, filetype="pdf") as pdf:
            assert pdf.page_count == 4
            assert [(page.get_images()[0][2], page.get_images()[0][3]) for page in pdf] == [
                (1100, 750),
                (750, 1100),
                (1000, 850),
                (850, 1000),
            ]

        if fail_first_save:
            assert run["status"] == "partial"
            assert not rows and not save_attempts[0].exists()
            assert run["result"]["generated_files"] == bundle["generated_files"]
            bundle, run = await send("Retry saving")
            assert bundle["generated_files"] == [artifact]
        assert run["status"] == "completed"
        assert bundle["answer"] == "Saved December shop scans.pdf to Documents."
        document_id = bundle["linked_items"][0]["entity_id"]
        assert Path(rows[document_id]["file_path"]).read_bytes() == download.content
        replay, _ = await send(FOLLOW_UP, photos)
        assert replay["linked_items"] == bundle["linked_items"]
        assert len(rows) == 1
        assert len(save_attempts) == (2 if fail_first_save else 1)
        assert len(list((tmp_path / "pdfs").glob("*.pdf"))) == 1

        updates = []

        def update_metadata(selected_id, **fields):
            assert selected_id == document_id
            updates.append(fields)
            row = rows[selected_id]
            if "title" in fields:
                row["title"] = fields["title"]
                row["file_name"] = f"{fields['title']}.pdf"
            if "add_tags" in fields:
                row["tags"] = fields["add_tags"]
            return row

        monkeypatch.setattr(documents, "update_document_metadata", update_metadata)
        renamed, _ = await send('Rename it to "December receipt and warranty".')
        tagged, _ = await send("Tag the PDF with Receipt, Warranty.")
        assert renamed["linked_items"][0]["entity_id"] == tagged["linked_items"][0]["entity_id"] == document_id
        assert updates == [{"title": "December receipt and warranty"}, {"add_tags": ["Receipt", "Warranty"]}]
        unused_router.assert_not_awaited()


@pytest.mark.parametrize(
    "question",
    [
        "Here they are. Who is the vendor?",
        "Find the receipt in my docs.",
        "Don't combine these photos into a PDF.",
        "How do I combine my photos into a PDF?",
    ],
)
def test_unrelated_or_negated_requests_stay_in_normal_chat(question):
    state = AgentState(goal=question, thread_workspace={"goal": FIRST_QUESTION})
    state.visual_attachments = [{}]
    assert detect_photo_pdf_request(state, [], None) is None


def test_contextual_pdf_title_is_provisional():
    state = AgentState(goal="Combine these photos into a PDF for the glasses receipt and warranty.")
    state.visual_attachments = [{}]
    request = detect_photo_pdf_request(state, [], None)
    assert request and request.title == "Glasses receipt and warranty"
    assert not request.title_provided
    assert "warranty" in request.source_context
