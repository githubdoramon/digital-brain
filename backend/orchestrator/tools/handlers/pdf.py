from __future__ import annotations

from typing import TYPE_CHECKING, Any

import generated_pdfs
from chat_media import ChatMediaError, load_staged_chat_image

if TYPE_CHECKING:
    from agent.state import AgentState


def _resolve_blocks(
    raw: Any, state: AgentState | None, user_email: str | None,
) -> list[generated_pdfs.MarkdownBlock | generated_pdfs.ImageBlock]:
    if not isinstance(raw, list) or not 1 <= len(raw) <= generated_pdfs.MAX_PDF_BLOCKS:
        raise generated_pdfs.PdfGenerationError(
            f"Provide between 1 and {generated_pdfs.MAX_PDF_BLOCKS} PDF blocks."
        )
    attachments = state.visual_attachments if state is not None else []
    blocks = []
    image_cache: dict[str, bytes] = {}
    image_bytes = 0
    for number, item in enumerate(raw, start=1):
        if not isinstance(item, dict) or len(item) != 2:
            raise generated_pdfs.PdfGenerationError(f"PDF block {number} must be Markdown or an attached image.")
        text = item.get("text")
        if item.get("type") == "markdown" and isinstance(text, str):
            blocks.append(generated_pdfs.MarkdownBlock(text))
            continue
        attachment_id = item.get("attachment_id")
        if item.get("type") != "image" or not isinstance(attachment_id, str):
            raise generated_pdfs.PdfGenerationError(f"PDF block {number} must be Markdown or an attached image.")
        if attachment_id not in image_cache:
            matches = [attachment for attachment in attachments if attachment.get("attachment_id") == attachment_id]
            if len(matches) != 1 or not user_email:
                raise generated_pdfs.PdfGenerationError(f"Image in block {number} is unavailable.")
            image_cache[attachment_id] = load_staged_chat_image(matches[0], user_email)
        data = image_cache[attachment_id]
        image_bytes += len(data)
        if image_bytes > generated_pdfs.MAX_IMAGE_BYTES:
            raise generated_pdfs.PdfGenerationError("There is too much image content for one PDF.")
        blocks.append(generated_pdfs.ImageBlock(data))
    return blocks


def handle_create_pdf(
    args: dict[str, Any],
    state: AgentState | None = None,
    user_email: str | None = None,
    **kwargs,
) -> dict[str, Any]:
    _ = kwargs
    try:
        blocks = _resolve_blocks(args["blocks"], state, user_email) if "blocks" in args else None
        title = str(args.get("title") or "")
        title_provided = True
        source_context = None
        if blocks is not None and state is not None:
            from agent.attachment_pdf import requested_pdf_title

            explicit_title = requested_pdf_title(state.goal)
            title = explicit_title or title
            title_provided = bool(explicit_title)
            source_context = state.goal
        artifact = generated_pdfs.create_generated_pdf(
            title=title,
            body_markdown=args.get("body_markdown"),
            blocks=blocks,
            filename=args.get("filename") if isinstance(args.get("filename"), str) else None,
            user_email=user_email,
            thread_id=state.current_thread_id if state is not None else None,
            title_provided=title_provided,
            source_context=source_context,
        )
    except (generated_pdfs.PdfGenerationError, ChatMediaError) as exc:
        return {"success": False, "error": str(exc)}
    except Exception as exc:
        return {"success": False, "error": f"Failed to create PDF: {exc}"}

    result: dict[str, Any] = {
        "success": True,
        "artifact": {
            "artifact_id": artifact.artifact_id,
            "title": artifact.title,
            "filename": artifact.filename,
            "file_mime": artifact.file_mime,
            "file_size": artifact.file_size,
            "download_url": artifact.download_url,
            "web_download_url": artifact.web_download_url,
            "mobile_download_url": artifact.mobile_download_url,
        },
    }

    if state is not None:
        state.add_action(f"Created PDF: {artifact.title}")
    if artifact.source_thread_id:
        result["attachment_pdf_id"] = artifact.artifact_id

    if bool(args.get("ingest_as_document")):
        ingest_args = {
            "artifact_id": artifact.artifact_id,
            "title": args.get("document_title") or artifact.title,
            "tags": args.get("tags") if isinstance(args.get("tags"), list) else [],
            "contact_ids": args.get("contact_ids") if isinstance(args.get("contact_ids"), list) else [],
            "description": args.get("description") if isinstance(args.get("description"), str) else None,
        }
        ingest_result = _ingest_pdf_document(ingest_args, user_email=user_email)
        result["document"] = ingest_result
        if ingest_result.get("success") and state is not None:
            document = ingest_result.get("document") or {}
            state.add_action(f"Ingested generated PDF as document: {document.get('document_id')}")

    return result


def handle_ingest_generated_pdf(
    args: dict[str, Any],
    state: AgentState | None = None,
    user_email: str | None = None,
    **kwargs,
) -> dict[str, Any]:
    _ = kwargs
    result = _ingest_pdf_document(args, user_email=user_email)
    if result.get("success") and state is not None:
        document = result.get("document") or {}
        state.add_action(f"Ingested generated PDF as document: {document.get('document_id')}")
    return result


def _ingest_pdf_document(args: dict[str, Any], *, user_email: str | None) -> dict[str, Any]:
    try:
        document = generated_pdfs.ingest_generated_pdf(
            artifact_id=str(args.get("artifact_id") or ""),
            title=args.get("title") if isinstance(args.get("title"), str) else None,
            tags=args.get("tags") if isinstance(args.get("tags"), list) else [],
            contact_ids=args.get("contact_ids") if isinstance(args.get("contact_ids"), list) else [],
            description=args.get("description") if isinstance(args.get("description"), str) else None,
            user_email=user_email,
        )
    except generated_pdfs.PdfGenerationError as exc:
        return {"success": False, "error": str(exc)}
    except Exception as exc:
        return {"success": False, "error": f"Failed to ingest generated PDF: {exc}"}

    if not document.get("document_id"):
        return {"success": False, "error": "The PDF could not be saved to Documents."}
    return {
        "success": True,
        "document": {
            "document_id": document.get("document_id"),
            "title": document.get("title"),
            "file_name": document.get("file_name"),
            "file_mime": document.get("file_mime"),
            "file_size": document.get("file_size"),
            "download_url": document.get("download_url"),
            "tags": document.get("tags") or [],
            "description": document.get("description"),
        },
    }
