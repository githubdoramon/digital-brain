from __future__ import annotations

import asyncio
import os
from contextlib import asynccontextmanager, suppress
from dataclasses import dataclass

import fastapi
from fastapi import FastAPI
from fastapi.middleware.cors import CORSMiddleware

import contact_enrichment_jobs
import contact_tag_jobs
import conversation_index_jobs
import conversations
import daily_briefing_jobs
import database_backup_jobs
import document_enhancement_jobs
import document_tag_jobs
import emergency_stock_jobs
import event_tag_jobs
import feedback_capture
import google_calendar_sync_jobs
import graph_search_jobs
import intelligence_jobs
import knowledge_jobs
import meeting_transcript_jobs
import messaging_media_worker
import microsoft_calendar_sync_jobs
import project_brief_trials
import proposed_event_jobs
import slack_sync
import teams_media
import teams_sync
import whatsapp_runtime
from db_migrations import run_pending_migrations
from graph_request_context import GraphRequestContext
from llm_helpers import warm_configured_chat_models
from observability.log_stream import configure_logging, install_stdout_logger
from observability.logger import get_runtime_logger
from routes.automation import create_automation_router
from routes.chat import create_chat_router
from routes.contacts import create_contacts_router
from routes.daily_briefing import create_daily_briefing_router
from routes.documents import create_documents_router
from routes.evals import create_evals_router
from routes.events import create_events_router
from routes.feedback import router as feedback_router
from routes.feedback import submit as submit_feedback
from routes.generated_pdfs import create_generated_pdfs_router
from routes.glasses_chat import create_glasses_chat_router
from routes.glasses_commands import create_glasses_commands_router
from routes.glasses_media import create_glasses_media_router
from routes.glasses_speech_eval import create_glasses_speech_eval_router
from routes.google_calendar import create_google_calendar_router
from routes.intelligence import create_intelligence_router
from routes.knowledge import create_knowledge_router
from routes.llm_proxy import create_llm_proxy_router
from routes.messaging import create_messaging_router
from routes.microsoft_calendar import create_microsoft_calendar_router
from routes.my_day import router as my_day_router
from routes.news import create_news_router
from routes.places import create_places_router
from routes.proactive import router as proactive_router
from routes.project_brief_trials import router as project_brief_trial_router
from routes.proposals import create_proposals_router
from routes.proposed_events import create_proposed_events_router
from routes.rules import create_rules_router
from routes.slack import router as slack_router
from routes.speech import create_speech_router
from routes.system import create_system_router
from routes.todos import create_todos_router
from routes.user import create_user_router
from schemas import AskIn

logger = get_runtime_logger(__name__)


@dataclass
class _SessionContext:
    session_id: str
    question: str
    is_new_session: bool
    is_reset_only: bool
    user_email: str
    original_question: str


def _strip_command_prefix(message: str) -> str:
    from commands.parser import parse_command

    text = (message or "").strip()
    parsed = parse_command(text)
    if not parsed:
        return text
    return parsed.args


def _resolve_session_context(
    payload: AskIn,
    user_email: str,
    *,
    force_new_session: bool = False,
) -> _SessionContext:
    """Compatibility helper kept for command stripping regressions."""
    from commands.parser import parse_command

    requested_thread_id = payload.thread_id or payload.session_id
    question = payload.question
    is_new_session = False
    parsed_command = parse_command(question)
    reset_requested = parsed_command is not None and parsed_command.command == "new"
    if parsed_command is not None and reset_requested:
        question = parsed_command.args or ""
        force_new_session = True

    if requested_thread_id and not force_new_session:
        try:
            thread = conversations.ensure_thread(requested_thread_id, user_email)
        except LookupError as exc:
            raise fastapi.HTTPException(
                status_code=404, detail="Conversation thread not found"
            ) from exc
        except PermissionError as exc:
            raise fastapi.HTTPException(
                status_code=403,
                detail="Conversation thread does not belong to user",
            ) from exc
    elif requested_thread_id and force_new_session:
        thread = conversations.ensure_thread(None, user_email)
        is_new_session = True
    else:
        if force_new_session:
            question = f"/new {question}".strip()
        thread, is_new_session, question = conversations.resolve_main_session(user_email, question)

    question = _strip_command_prefix(question)
    session_id = thread["id"]
    is_reset_only = is_new_session and not question.strip()

    return _SessionContext(
        session_id=session_id,
        question=question,
        is_new_session=is_new_session,
        is_reset_only=is_reset_only,
        user_email=user_email,
        original_question=payload.question,
    )


async def _warm_chat_models_in_background():
    try:
        warmed_models = await warm_configured_chat_models()
        logger.info("Warmed configured chat models: %s", ", ".join(warmed_models) or "none")
    except Exception as exc:
        logger.warning("Chat-model warmup failed reason=%s", type(exc).__name__)


@asynccontextmanager
async def lifespan(_app: FastAPI):
    configure_logging()
    install_stdout_logger()
    try:
        run_pending_migrations()
    except Exception:
        if os.getenv("DB_AUTO_MIGRATE_FAIL_FAST", "true").strip().lower() in {
            "1",
            "true",
            "yes",
            "on",
        }:
            raise
        logger.exception("Database migration failed; continuing startup")

    from db import verify_graph_release
    verify_graph_release()

    meeting_transcript_jobs.start_worker()
    event_tag_jobs.start_worker()
    document_tag_jobs.start_worker()
    document_enhancement_jobs.start_worker()
    conversation_index_jobs.start_worker()
    graph_search_jobs.start_worker()
    contact_tag_jobs.start_worker()
    contact_enrichment_jobs.start_worker()
    daily_briefing_jobs.start_worker()
    emergency_stock_jobs.start_worker()
    database_backup_jobs.start_worker()
    proposed_event_jobs.start_worker()
    google_calendar_sync_jobs.start_worker()
    microsoft_calendar_sync_jobs.start_worker()
    whatsapp_runtime.start_worker()
    teams_sync.start_worker()
    slack_sync.start_worker()
    messaging_media_worker.start_worker()
    teams_media.start_worker()
    intelligence_jobs.start_worker()
    project_brief_trials.start_worker()
    feedback_capture.start_worker()
    knowledge_jobs.start_worker()
    # Optional model readiness must never hold ASGI startup or other workers.
    warmup_task = asyncio.create_task(_warm_chat_models_in_background(), name="chat-model-warmup")
    logger.info("Chat-model warmup scheduled in background")
    try:
        yield
    finally:
        warmup_task.cancel()
        with suppress(asyncio.CancelledError):
            await warmup_task
        knowledge_jobs.stop_worker()
        feedback_capture.stop_worker()
        project_brief_trials.stop_worker()
        intelligence_jobs.stop_worker()
        teams_sync.stop_worker()
        slack_sync.stop_worker()
        messaging_media_worker.stop_worker()
        teams_media.stop_worker()
        whatsapp_runtime.stop_worker()
        google_calendar_sync_jobs.stop_worker()
        microsoft_calendar_sync_jobs.stop_worker()
        proposed_event_jobs.stop_worker()
        database_backup_jobs.stop_worker()
        emergency_stock_jobs.stop_worker()
        daily_briefing_jobs.stop_worker()
        contact_tag_jobs.stop_worker()
        contact_enrichment_jobs.stop_worker()
        document_tag_jobs.stop_worker()
        document_enhancement_jobs.stop_worker()
        graph_search_jobs.stop_worker()
        conversation_index_jobs.stop_worker()
        event_tag_jobs.stop_worker()
        meeting_transcript_jobs.stop_worker()


api = FastAPI(title="Personal Memory Orchestrator", version="0.3.1", lifespan=lifespan)

api.add_middleware(GraphRequestContext)
api.include_router(create_daily_briefing_router())
api.include_router(create_news_router())
api.include_router(create_chat_router())
api.include_router(create_llm_proxy_router())
api.include_router(create_contacts_router())
api.include_router(create_messaging_router())
api.include_router(slack_router)
api.include_router(create_intelligence_router())
api.include_router(project_brief_trial_router)
api.include_router(proactive_router)
api.include_router(feedback_router)
api.add_api_route("/mobile/feedback", submit_feedback, methods=["POST"])
api.include_router(create_knowledge_router())
api.include_router(create_rules_router())
api.include_router(create_places_router())
api.include_router(create_proposed_events_router())
api.include_router(create_proposals_router())
api.include_router(create_todos_router())
api.include_router(my_day_router)
api.include_router(create_events_router())
api.include_router(create_google_calendar_router())
api.include_router(create_microsoft_calendar_router())
api.include_router(create_documents_router())
api.include_router(create_glasses_media_router())
api.include_router(create_glasses_commands_router())
api.include_router(create_glasses_chat_router())
api.include_router(create_glasses_speech_eval_router())
api.include_router(create_speech_router())
api.include_router(create_generated_pdfs_router())
api.include_router(create_evals_router())
api.include_router(create_system_router())
api.include_router(create_user_router())
api.include_router(create_automation_router())

api.add_middleware(
    CORSMiddleware,
    allow_origins=["http://localhost:3000"],
    allow_credentials=True,
    allow_methods=["*"],
    allow_headers=["*"],
)
