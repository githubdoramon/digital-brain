"""Handle explicit photo assembly using the current turn's staged attachments."""

import re
from dataclasses import asdict, dataclass
from typing import Any

import generated_pdfs
from chat_media import ChatMediaError, load_staged_chat_image
from conversation_workspace import explicit_relation
from observability.logger import get_runtime_logger

from .evidence_requirements import message_body
from .state import AgentState, ToolCallRecord

logger = get_runtime_logger(__name__)

_QUOTED = re.compile(r'"[^"\n]*"|“[^”\n]*”|(?<!\w)\'[^\'\n]*\'(?!\w)')
_TITLE = re.compile(
    r"\b(?:name|call|title)\s+(?:(?:it|the pdf|the file)\s+)?"
    r'(?:"([^"\n]+)"|“([^”\n]+)”|\'([^\'\n]+)\'|(.+?)(?=\s+and\s+(?:save|store|file|add)\b|[,;.!?]|$))',
    re.I,
)
_SAVE = re.compile(
    r"\b(?:save|store|file|add|put)\s+(?:(?:it|this|the (?:pdf|file|document))\s+)?"
    r"(?:in(?:to)?|to|under)\s+(?:my|the)\s+(?:docs|documents)\b",
    re.I,
)
_NEGATION_OR_OTHER_TASK = re.compile(
    r"\b(?:don['’]t|do not|never|instead|without|delete|replace|overwrite|send|email|upload|summari[sz]e|"
    r"extract|compare|describ\w*|inspect|transcri\w*|ocr)\b|\b(?:how (?:to|do i|can i)|what if)\b",
    re.I,
)
_ASSEMBLE = re.compile(
    r"\b(?:combin\w*|merg\w*|consolidat\w*|assembl\w*|join\w*|convert\w*|turn|put|make|create)\b",
    re.I,
)
_PHOTOS = re.compile(r"\b(?:photos?|pictures?|images?|scans?|jpe?gs?|pngs?)\b", re.I)
_THIS_UPLOAD = re.compile(r"\b(?:these|them|attachments?)\b", re.I)
_CONTINUATION = re.compile(
    r"^\s*(?:here (?:they are|you go|are (?:the|my) (?:images|photos|pictures|scans))|"
    r"(?:the (?:images|photos|pictures|scans) are )?attached|use these|these are (?:the|my) "
    r"(?:images|photos|pictures|scans)|(?:yes|okay|ok),? (?:please )?(?:go ahead|do it)|"
    r"(?:please )?(?:name|call|title) (?:it|the pdf|the file))\b",
    re.I,
)
_RETRY_SAVE = re.compile(
    r"\s*(?:please\s+)?(?:retry (?:the save|saving(?: it)?)|try saving (?:it )?again)[.!\s]*", re.I
)
_COMPOSITION = re.compile(
    r"\b(?:markdown|captions?|cover page|introduction|footnotes?|headings?|summary|"
    r"annotat\w*|text (?:from|of|in)|page numbers?|paragraphs?)\b",
    re.I,
)
_SUBJECT = re.compile(
    r"\b(?:pdf\s+(?:for|about|with|containing)|(?:photos?|images?|pictures?|scans?)\s+of)\s+"
    r"(.+?)(?=\s+into\s|\s+and\s+(?:save|store|file|add|name|call)\b|[.,;?!]|$)",
    re.I,
)
_PDF_REFERENCE = r'(?:it|(?:this|that|the)\s+(?:pdf|document|file)|["“]Combined photos(?:\.pdf)?["”])'
_RENAME_SAVED = re.compile(
    rf"\s*(?:please\s+)?(?:rename {_PDF_REFERENCE}\s+to|(?:name|call) {_PDF_REFERENCE})\s+(.+?)\s*[.!?]*",
    re.I,
)
_TAG_SAVED = re.compile(
    rf"\s*(?:please\s+)?(?:tag {_PDF_REFERENCE}\s+(?:with|as)\s+(.+?)|"
    rf"add (?:the )?tags?\s+(.+?)\s+to {_PDF_REFERENCE})\s*[.!?]*",
    re.I,
)


@dataclass(frozen=True)
class PhotoPdfRequest:
    title: str
    save: bool
    continues_goal: bool = False
    artifact_id: str | None = None
    title_provided: bool = False
    source_context: str | None = None


@dataclass
class PhotoPdfReply:
    answer: str
    outcome: str = "completed"
    artifact_id: str | None = None
    document: dict[str, Any] | None = None


def respond_to_saved_pdf_metadata(
    question: str, *, artifact_id: str | None, user_email: str, thread_id: str,
) -> PhotoPdfReply | None:
    if not artifact_id or artifact_id != artifact_id.strip():
        return None
    rename = _RENAME_SAVED.fullmatch(question)
    tag = _TAG_SAVED.fullmatch(question)
    inspect = (
        (
            re.search(r"\b(?:what|why|which|show|terrible|bad)\b.*\b(?:name|filename|title|tags?)\b", question, re.I)
            and re.search(rf"\b{_PDF_REFERENCE}\b|\bCombined photos(?:\.pdf)?\b", question, re.I)
        )
        or re.fullmatch(r"\s*(?:that(?:'s| is) a )?(?:terrible|bad) name[.!?\s]*", question, re.I)
    )
    if not rename and not tag and not inspect:
        return None
    if explicit_relation(question) in {"side", "replace"}:
        return None

    artifact = generated_pdfs.get_generated_pdf_file(artifact_id, user_email=user_email)
    if not artifact or artifact.get("source_thread_id") != thread_id:
        return None
    import documents

    document_id = artifact_id.replace("pdf:", "doc:", 1)
    document = documents.get_document(document_id)
    if not document:
        return None
    if rename or tag:
        proposed = rename[1] if rename else next(value for value in tag.groups() if value)
        if re.search(r"\b(?:and|then)\s+(?:delete|send|email|replace|upload|rename|tag|add)\b", _QUOTED.sub(" ", proposed), re.I):
            return None
        try:
            if rename:
                title = re.sub(r"\.pdf$", "", proposed.strip().strip('\"“”'), flags=re.I).strip()
                if not 1 <= len(title) <= 160:
                    return PhotoPdfReply("Choose a shorter name for the PDF.", "failed", artifact_id, document)
                updated = documents.update_document_metadata(document_id, title=title)
                if updated:
                    return PhotoPdfReply(f"Renamed the PDF to {updated['title']}.", artifact_id=artifact_id, document=updated)
            else:
                additions = [value.strip(' \"“”') for value in re.split(r"\s*,\s*|\s+and\s+", proposed)]
                if not additions or any(not 1 <= len(value) <= 60 for value in additions):
                    return PhotoPdfReply("Give me the tags to add, separated by commas.", "failed", artifact_id, document)
                updated = documents.update_document_metadata(document_id, add_tags=additions)
                if updated:
                    return PhotoPdfReply(
                        f"Tags for {updated['title']}: {', '.join(updated['tags'])}.",
                        artifact_id=artifact_id, document=updated,
                    )
        except documents.DocumentProcessingError:
            pass
        return PhotoPdfReply("I couldn’t update the document. Please try again.", "failed", artifact_id, document)

    answer = f"The PDF is saved as {document['title']}."
    if document.get("tags"):
        answer += f" Its tags are {', '.join(document['tags'])}."
    else:
        answer += " It has no tags yet."
    if document.get("enhancement_status") in {"pending", "processing"}:
        answer += " I’m still reading its pages."
    elif document.get("enhancement_status") == "failed":
        answer += " Some pages couldn’t be read. You can try reading them again from Documents."
    return PhotoPdfReply(answer, artifact_id=artifact_id, document=document)


def _is_assembly(text: str, *, has_attachments: bool = False) -> bool:
    return bool(
        re.search(r"\bpdf\b", text, re.I)
        and _ASSEMBLE.search(text)
        and (_PHOTOS.search(text) or (has_attachments and _THIS_UPLOAD.search(text)))
        and not _NEGATION_OR_OTHER_TASK.search(text)
    )


def _is_followup(text: str) -> bool:
    remainder = _SAVE.sub("", _TITLE.sub("", text))
    had_instructions = remainder != text
    opener = _CONTINUATION.match(remainder)
    if opener:
        remainder = remainder[opener.end() :]
        subject = _SUBJECT.search(text)
        if subject and re.fullmatch(r"\s+of\s+[^.!?;]+[.!?\s]*", remainder):
            return True
    return bool(
        (opener or had_instructions)
        and re.fullmatch(r"(?:[\s.,;!?-]|\b(?:and|a d|please|thanks)\b)*", remainder, re.I)
    )


def _previous_assembly(state: AgentState, history: list[dict[str, str]] | None) -> str:
    workspace_goal = str((state.thread_workspace or {}).get("goal") or "")
    last_request = next(
        (
            message_body(item["content"])
            for item in reversed(history or [])
            if item.get("role") == "user"
        ),
        "",
    )
    return next(
        (text for text in (workspace_goal, last_request) if _is_assembly(_QUOTED.sub(" ", text))),
        "",
    )


def requested_pdf_title(text: str) -> str:
    match = _TITLE.search(text)
    if not match:
        return ""
    title = next((part.strip() for part in match.groups() if part), "")
    return re.sub(r"\.pdf$", "", title, flags=re.I).strip()


def _contextual_title(current: str, prior: str) -> str:
    for text in (current, prior):
        if match := _SUBJECT.search(text):
            candidate = re.sub(r"^(?:an?|the)\s+", "", match[1].strip(), flags=re.I)
            if re.fullmatch(r"[\w'’&/\- ]{4,110}", candidate) and not re.fullmatch(
                r"(?:these|those|all|some|my|the|four|the attached|attached|two|three|all the)"
                r"(?:\s+(?:photos?|images?|pictures?|scans?|files?))*|photos?|images?|scans?",
                candidate,
                re.I,
            ):
                return candidate[0].upper() + candidate[1:]
    return "Combined photos"


def composition_relation(state: AgentState, history: list[dict[str, str]] | None) -> str | None:
    instructions = _QUOTED.sub(" ", state.goal)
    if not state.visual_attachments or not _COMPOSITION.search(instructions):
        return None
    if _is_assembly(instructions, has_attachments=True):
        return "replace"
    if _CONTINUATION.match(instructions) and _previous_assembly(state, history):
        return "continue"
    return None


def detect_photo_pdf_request(
    state: AgentState,
    history: list[dict[str, str]] | None,
    previous_artifact: str | None,
) -> PhotoPdfRequest | None:
    current = state.goal
    instructions = _QUOTED.sub(" ", current)
    if (
        _NEGATION_OR_OTHER_TASK.search(instructions)
        or _COMPOSITION.search(instructions)
        or explicit_relation(instructions) == "side"
    ):
        return None

    wants_save = bool(_SAVE.search(instructions))
    if (
        not state.visual_attachments
        and previous_artifact
        and (
            _RETRY_SAVE.fullmatch(instructions)
            or _SAVE.fullmatch(
                instructions.strip().strip(".!").removeprefix("Please ").removeprefix("please ")
            )
        )
    ):
        return PhotoPdfRequest("Combined photos", save=True, artifact_id=previous_artifact)

    prior = _previous_assembly(state, history)
    explicit = _is_assembly(instructions, has_attachments=bool(state.visual_attachments))
    continuation = bool(
        prior
        and state.visual_attachments
        and explicit_relation(instructions) != "replace"
        and _is_followup(current)
    )
    if not explicit and not continuation:
        return None

    title = requested_pdf_title(current) or (requested_pdf_title(prior) if continuation else "")
    source_context = "\n".join(dict.fromkeys(text.strip() for text in (prior, current) if text.strip()))
    return PhotoPdfRequest(
        title or _contextual_title(current, prior),
        save=wants_save or bool(continuation and _SAVE.search(_QUOTED.sub(" ", prior))),
        continues_goal=continuation
        or bool(prior and state.visual_attachments and _THIS_UPLOAD.search(instructions)),
        title_provided=bool(title),
        source_context=source_context,
    )


def execute_photo_pdf(
    request: PhotoPdfRequest, state: AgentState, user_email: str
) -> PhotoPdfReply:
    if not request.artifact_id and not state.visual_attachments:
        answer = "Attach the photos in the order you want them in the PDF."
        state.add_question(answer)
        return PhotoPdfReply(answer)

    try:
        if request.artifact_id:
            artifact = generated_pdfs.get_generated_pdf_file(
                request.artifact_id, user_email=user_email
            )
            if not artifact or artifact.get("source_thread_id") != state.current_thread_id:
                return PhotoPdfReply(
                    "That PDF is no longer available. Attach the photos to make it again.", "failed"
                )
        else:
            blocks = []
            for index, attachment in enumerate(state.visual_attachments, start=1):
                try:
                    blocks.append(
                        generated_pdfs.ImageBlock(load_staged_chat_image(attachment, user_email))
                    )
                except ChatMediaError:
                    return PhotoPdfReply(
                        f"Attachment {index} must be a photo. Try attaching it again.", "failed"
                    )
            artifact = asdict(
                generated_pdfs.create_generated_pdf(
                    title=request.title,
                    blocks=blocks,
                    user_email=user_email,
                    thread_id=state.current_thread_id,
                    title_provided=request.title_provided,
                    source_context=request.source_context,
                )
            )
    except generated_pdfs.PdfGenerationError as exc:
        return PhotoPdfReply(str(exc), "failed")
    except OSError as exc:
        logger.warning("[attachment_pdf] Unable to create PDF (%s)", type(exc).__name__)
        return PhotoPdfReply("I couldn’t create the PDF. Try attaching the photos again.", "failed")

    artifact_id = artifact["artifact_id"]
    filename = artifact["filename"]
    public_artifact = {
        key: artifact[key]
        for key in (
            "artifact_id",
            "title",
            "filename",
            "file_mime",
            "file_size",
            "download_url",
            "web_download_url",
            "mobile_download_url",
        )
    }
    state.record_tool_call(
        ToolCallRecord("create_pdf", {}, {"artifact": public_artifact}, duration_ms=0, success=True)
    )
    if not request.save:
        state.goal_achieved = True
        return PhotoPdfReply(f"Created {filename}.", artifact_id=artifact_id)

    try:
        document = generated_pdfs.ingest_generated_pdf(
            artifact_id=artifact_id, user_email=user_email
        )
        if document.get("document_id"):
            state.goal_achieved = True
            return PhotoPdfReply(
                f"Saved {filename} to Documents.", artifact_id=artifact_id, document=document
            )
    except Exception as exc:
        logger.warning("[attachment_pdf] Unable to save PDF to Documents (%s)", type(exc).__name__)
    return PhotoPdfReply(
        f"{filename} is ready to download. Saving to Documents failed. Ask me to retry saving.",
        "partial",
        artifact_id=artifact_id,
    )
