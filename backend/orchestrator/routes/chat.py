from __future__ import annotations

import asyncio
import json
from contextlib import suppress
from datetime import datetime
from time import perf_counter
from typing import Any, Callable
from uuid import uuid4

from fastapi import APIRouter, BackgroundTasks, Depends, HTTPException, Query, Response
from fastapi.responses import StreamingResponse

import conversations
import llm
from auth import get_current_user
from chat_media import (
    ChatMediaError,
    delete_staged_chat_media_attachments,
    stage_chat_media_attachments,
    summarize_staged_chat_media_attachments,
)
from commands.event import (
    event_pending_key,
    handle_pending_event,
)
from db import get_conn
from llm_helpers import LLMUnavailableError
from llm_policy import LLMRequestRejected
from notifications.chat_replies import send_chat_reply_notification
from observability.logger import get_runtime_logger
from schemas import (
    AskIn,
    AskOut,
    AskRunStatusOut,
    MainSessionOut,
    ThreadCreate,
    ThreadDetailOut,
    ThreadOut,
    ThreadUpdate,
)
from time_context import current_context, snapshot
from ui_dsl import command_result_to_ui_directives
from ui_dsl.enums import CommandResultType
from voice_context import is_voice_request, speech_text

logger = get_runtime_logger(__name__)

ASK_RUNS_TTL_SECONDS = 1800
_ask_runs: dict[str, dict[str, Any]] = {}
_detached_ask_tasks: set[asyncio.Task[Any]] = set()


def _track_detached_ask_task(
    task: asyncio.Task[Any], *, run_id: str, thread_id: str | None
) -> None:
    _detached_ask_tasks.add(task)
    logger.info(
        "[ask/stream] tracking detached producer run=%s thread=%s active_detached=%s",
        run_id,
        thread_id,
        len(_detached_ask_tasks),
    )

    def _discard(done_task: asyncio.Task[Any]) -> None:
        _detached_ask_tasks.discard(done_task)
        if done_task.cancelled():
            _fail_unfinished_ask_run(run_id, cancelled=True)
            logger.info(
                "[ask/stream] detached producer cancelled run=%s thread=%s", run_id, thread_id
            )
            return
        try:
            exc = done_task.exception()
        except asyncio.CancelledError:
            logger.info(
                "[ask/stream] detached producer cancelled run=%s thread=%s", run_id, thread_id
            )
            return
        _fail_unfinished_ask_run(run_id)
        if exc:
            logger.warning(
                "[ask/stream] detached producer failed run=%s thread=%s: %s",
                run_id,
                thread_id,
                exc,
                exc_info=exc,
            )
        else:
            logger.info(
                "[ask/stream] detached producer finished run=%s thread=%s", run_id, thread_id
            )

    task.add_done_callback(_discard)


def _ask_run_wants_completion_notification(run_id: str) -> bool:
    run = _ask_runs.get(run_id) or {}
    return bool(run.get("notify_on_completion"))


def _send_reply_ready_notification(
    *,
    user_email: str,
    thread_id: str,
    bundle: dict[str, Any],
    is_main_session: bool,
) -> None:
    try:
        send_chat_reply_notification(
            user_email=user_email,
            thread_id=thread_id,
            answer=str(bundle.get("answer") or ""),
            is_main_session=is_main_session,
            outcome=bundle.get("outcome") or "completed",
        )
    except Exception as exc:
        logger.warning(
            "[ask/stream] failed to send reply notification user=%s thread=%s: %s",
            user_email,
            thread_id,
            exc,
            exc_info=exc,
        )


def _llm_unavailable_message() -> str:
    return "The LLM service is currently unavailable. Please try again shortly."


def _llm_unavailable_error_payload() -> dict[str, str]:
    return {"code": "llm_unavailable", "message": _llm_unavailable_message()}


def _raise_http_for_llm_unavailable(exc: Exception) -> None:
    raise HTTPException(status_code=503, detail=_llm_unavailable_message()) from exc


def _command_media_payloads(payload: AskIn) -> list[dict[str, Any]]:
    return [
        attachment.model_dump(exclude_none=True, by_alias=True)
        for attachment in (payload.media_attachments or [])
    ]


def _prepare_command_media(
    payload: AskIn,
    user_email: str,
) -> tuple[list[dict[str, Any]], dict[str, Any] | None]:
    raw_attachments = _command_media_payloads(payload)
    if not raw_attachments:
        return [], None

    from commands import parse_command
    from commands.storage import get_pending_event

    requested_thread_id = payload.thread_id or payload.session_id
    has_pending_event = bool(
        payload.pending_event_id
        or get_pending_event(event_pending_key(user_email, requested_thread_id))
    )
    parsed_command = parse_command(payload.question)
    is_event_command = bool(parsed_command and parsed_command.command == "event")
    if not has_pending_event and not is_event_command and parsed_command is not None:
        raise HTTPException(
            status_code=400,
            detail="Media attachments are supported with /event or a regular chat request.",
        )

    try:
        staged = stage_chat_media_attachments(
            raw_attachments,
            user_email=user_email,
            allow_pdf=not has_pending_event and not is_event_command,
        )
    except ChatMediaError as exc:
        raise HTTPException(status_code=400, detail=str(exc)) from exc

    user_metadata = {"media_attachments": summarize_staged_chat_media_attachments(staged)}
    return staged, user_metadata


async def ask(
    payload: AskIn,
    background_tasks: BackgroundTasks,
    user: dict = Depends(get_current_user),
):
    start_time = perf_counter()
    user_email = user.get("account_id")
    if not user_email:
        raise HTTPException(status_code=400, detail="Authenticated account missing")
    staged_media_attachments, command_user_metadata = _prepare_command_media(
        payload, user_email
    )
    if is_voice_request():
        command_user_metadata = {**(command_user_metadata or {}), "input_source": "glasses"}

    try:
        command_payload = handle_pending_event(
            payload.question,
            user_email,
            user,
            payload.thread_id or payload.session_id,
            payload.pending_event_id,
            client_context=payload.client_context.model_dump(exclude_none=True)
            if payload.client_context
            else None,
            media_attachments=staged_media_attachments,
            user_metadata=command_user_metadata,
            command_response_text=_command_response_text,
            command_assistant_metadata=_command_assistant_metadata,
            progress_callback=None,
            response_text_transform=speech_text if is_voice_request() else None,
        )
        if not command_payload:
            command_payload = _handle_command(
                payload.question,
                user_email,
                user,
                payload.thread_id or payload.session_id,
                payload.client_context.model_dump(exclude_none=True)
                if payload.client_context
                else None,
                media_attachments=staged_media_attachments,
                user_metadata=command_user_metadata,
                progress_callback=None,
                response_text_transform=speech_text if is_voice_request() else None,
            )
        if command_payload:
            command_result, command_thread_id, command_ui_directives = command_payload
            from commands.storage import get_pending_event

            pending_event_id = get_pending_event(
                event_pending_key(user_email, command_thread_id)
            )
            return AskOut(
                question=payload.question,
                answer=speech_text(_command_response_text(command_result)) if is_voice_request() else _command_response_text(command_result),
                resolution={},
                search_results=[],
                events_results=[],
                thread_id=command_thread_id,
                session_id=command_thread_id,
                is_new_session=True,
                command_result=command_result,
                ui_directives=command_ui_directives,
                pending_event_id=pending_event_id,
            )
    except LLMUnavailableError as exc:
        _raise_http_for_llm_unavailable(exc)
    except ValueError as exc:
        raise HTTPException(status_code=400, detail=str(exc)) from exc

    from commands.storage import clear_command_thread_by_id

    force_new_session = False
    requested_thread_id = payload.thread_id or payload.session_id
    if requested_thread_id and _should_reset_command_thread(
        user_email,
        requested_thread_id,
        payload.pending_event_id,
    ):
        clear_command_thread_by_id(requested_thread_id)
        new_thread = conversations.ensure_thread(None, user_email)
        payload = payload.copy(update={"thread_id": new_thread["id"], "session_id": None})
    elif not requested_thread_id and payload.pending_event_id is None:
        main_session = conversations.get_main_session(user_email)
        main_thread_id = main_session.get("current_thread_id") if main_session else None
        if main_thread_id and _should_reset_command_thread(user_email, main_thread_id, None):
            clear_command_thread_by_id(main_thread_id)
            force_new_session = True

    ctx = _resolve_session_context(payload, user_email, force_new_session=force_new_session)
    if ctx.is_new_session:
        logger.info(
            "[session] new session started session=%s user=%s", ctx.session_id, user_email
        )

    if ctx.is_reset_only:
        logger.info("[ask] session reset session=%s user=%s", ctx.session_id, user_email)
        delete_staged_chat_media_attachments(staged_media_attachments)
        return AskOut(**_make_reset_bundle(ctx))

    limit = payload.limit or 30
    preview = ctx.question.strip().replace("\n", " ")
    if len(preview) > 120:
        preview = preview[:117] + "..."

    mode = "main_session" if not (payload.thread_id or payload.session_id) else "thread"
    logger.info(
        "[ask] start session=%s user=%s limit=%s mode=%s is_new=%s question=%r",
        ctx.session_id,
        user_email,
        limit,
        mode,
        ctx.is_new_session,
        preview,
    )

    def _schedule_explicit_rules(**kwargs):
        from knowledge_jobs import capture_explicit_rules

        background_tasks.add_task(capture_explicit_rules, **kwargs)

    def _schedule_thread_title(**kwargs):
        background_tasks.add_task(llm.generate_and_update_thread_title, **kwargs)

    client_context = payload.client_context.model_dump(exclude_none=True) if payload.client_context else None
    failure_metadata = {
        **(command_user_metadata or {}),
        "request_time": current_context() or snapshot(client_context),
    }
    try:
        bundle = await llm.answer_question(
            ctx.question,
            search_limit=limit,
            user_id=user_email,
            session_id=ctx.session_id,
            user_email=user_email,
            client_context=client_context,
            ui_submission=payload.ui_submission.model_dump(exclude_none=True)
            if payload.ui_submission
            else None,
            visual_attachments=staged_media_attachments,
            on_exchange_persisted=_schedule_explicit_rules,
            on_thread_title_needed=_schedule_thread_title,
        )
    except Exception as exc:
        error = _ask_exception_payload(exc)
        await _store_failed_chat(ctx, failure_metadata, error)
        if isinstance(exc, (LLMUnavailableError, llm.ChatContextUnavailable)):
            raise HTTPException(status_code=503, detail=error["message"]) from exc
        if error["code"] == "context_length_exceeded":
            raise HTTPException(status_code=422, detail=error["message"]) from exc
        raise
    finally:
        delete_staged_chat_media_attachments(staged_media_attachments)
    bundle["thread_id"] = ctx.session_id
    bundle["session_id"] = ctx.session_id
    bundle["is_new_session"] = ctx.is_new_session

    elapsed = perf_counter() - start_time
    search_results = bundle.get("search_results")
    search_count = len(search_results) if isinstance(search_results, list) else "n/a"
    logger.info(
        "[ask] complete session=%s user=%s elapsed=%.3fs search_results=%s",
        ctx.session_id,
        user_email,
        elapsed,
        search_count,
    )

    from commands.storage import get_pending_event

    bundle["pending_event_id"] = get_pending_event(
        event_pending_key(user_email, ctx.session_id)
    )
    return AskOut(**bundle)


def create_chat_router() -> APIRouter:
    router = APIRouter()

    @router.get("/ask/runs/{run_id}", response_model=AskRunStatusOut)
    @router.get("/mobile/ask/runs/{run_id}", response_model=AskRunStatusOut)
    def get_ask_run_status(run_id: str, user: dict = Depends(get_current_user)):
        user_email = user.get("account_id")
        if not user_email:
            raise HTTPException(status_code=400, detail="Authenticated account missing")

        run = _ask_runs.get(run_id)
        if not run:
            raise HTTPException(status_code=404, detail="Run not found")
        if run.get("user_email") != user_email:
            raise HTTPException(status_code=403, detail="Run does not belong to user")

        return AskRunStatusOut(
            run_id=run_id,
            thread_id=run.get("thread_id"),
            status=str(run.get("status") or "unknown"),
            updated_at=run.get("updated_at") or datetime.utcnow(),
            status_message=run.get("status_message"),
            result=run.get("result"),
            error=run.get("error"),
        )

    @router.post("/ask/runs/{run_id}/notify-on-completion")
    @router.post("/mobile/ask/runs/{run_id}/notify-on-completion")
    def notify_on_ask_run_completion(run_id: str, user: dict = Depends(get_current_user)):
        user_email = user.get("account_id")
        if not user_email:
            raise HTTPException(status_code=400, detail="Authenticated account missing")

        run = _ask_runs.get(run_id)
        if not run:
            raise HTTPException(status_code=404, detail="Run not found")
        if run.get("user_email") != user_email:
            raise HTTPException(status_code=403, detail="Run does not belong to user")

        _touch_ask_run(run_id, notify_on_completion=True)
        logger.info(
            "[ask/stream] completion notification requested run=%s thread=%s user=%s",
            run_id,
            run.get("thread_id"),
            user_email,
        )
        return {"run_id": run_id, "notify_on_completion": True}

    router.add_api_route("/ask", ask, methods=["POST"], response_model=AskOut)
    router.add_api_route("/mobile/ask", ask, methods=["POST"], response_model=AskOut)

    @router.post("/ask/stream")
    @router.post("/mobile/ask/stream")
    async def ask_stream(
        payload: AskIn,
        background_tasks: BackgroundTasks,
        user: dict = Depends(get_current_user),
    ):
        start_time = perf_counter()
        user_email = user.get("account_id")
        if not user_email:
            raise HTTPException(status_code=400, detail="Authenticated account missing")
        staged_media_attachments, command_user_metadata = _prepare_command_media(
            payload, user_email
        )
        run_id = _create_ask_run(user_email, payload.thread_id or payload.session_id)
        is_main_session_request = not (payload.thread_id or payload.session_id)

        from commands import parse_command
        from commands.storage import get_pending_event

        hint_thread_id = payload.thread_id or payload.session_id
        parsed_command_hint = parse_command(payload.question)
        has_command_hint = bool(parsed_command_hint and parsed_command_hint.command != "new")
        has_pending_event_hint = bool(
            payload.pending_event_id
            or get_pending_event(event_pending_key(user_email, hint_thread_id))
        )

        if has_command_hint or has_pending_event_hint:

            async def command_generator():
                heartbeat_seconds = 5.0
                queue: asyncio.Queue[dict[str, Any] | None] = asyncio.Queue()
                loop = asyncio.get_running_loop()
                disconnect_event = asyncio.Event()

                def emit_status(message: str) -> None:
                    _touch_ask_run(run_id, status="running", status_message=message)
                    if disconnect_event.is_set():
                        return
                    loop.call_soon_threadsafe(
                        queue.put_nowait,
                        {"type": "status", "message": message},
                    )

                def execute_command_flow() -> dict[str, Any]:
                    try:
                        emit_status("Understanding request...")
                        command_payload = handle_pending_event(
                            payload.question,
                            user_email,
                            user,
                            payload.thread_id or payload.session_id,
                            payload.pending_event_id,
                            client_context=payload.client_context.model_dump(exclude_none=True)
                            if payload.client_context
                            else None,
                            media_attachments=staged_media_attachments,
                            user_metadata=command_user_metadata,
                            command_response_text=_command_response_text,
                            command_assistant_metadata=_command_assistant_metadata,
                            progress_callback=emit_status,
                        )
                        if not command_payload:
                            command_payload = _handle_command(
                                payload.question,
                                user_email,
                                user,
                                payload.thread_id or payload.session_id,
                                payload.client_context.model_dump(exclude_none=True)
                                if payload.client_context
                                else None,
                                media_attachments=staged_media_attachments,
                                user_metadata=command_user_metadata,
                                progress_callback=emit_status,
                            )
                        if not command_payload:
                            return {
                                "type": "error",
                                "message": "Command processing could not be completed.",
                            }

                        command_result, command_thread_id, command_ui_directives = command_payload
                        _touch_ask_run(run_id, thread_id=command_thread_id)
                        pending_event_id = get_pending_event(
                            event_pending_key(user_email, command_thread_id)
                        )

                        emit_status("Finalizing response...")
                        bundle = {
                            "question": payload.question,
                            "answer": _command_response_text(command_result),
                            "resolution": {},
                            "search_results": [],
                            "events_results": [],
                            "thread_id": command_thread_id,
                            "session_id": command_thread_id,
                            "is_new_session": True,
                            "command_result": command_result,
                            "ui_directives": command_ui_directives,
                            "pending_event_id": pending_event_id,
                        }
                        _touch_ask_run(
                            run_id,
                            status="completed",
                            status_message=None,
                            result=bundle,
                            error=None,
                        )
                        should_notify = (
                            disconnect_event.is_set()
                            or _ask_run_wants_completion_notification(run_id)
                        )
                        logger.info(
                            "[ask/stream] command completion notification check run=%s thread=%s disconnected=%s requested=%s notify=%s",
                            run_id,
                            command_thread_id,
                            disconnect_event.is_set(),
                            _ask_run_wants_completion_notification(run_id),
                            should_notify,
                        )
                        if should_notify:
                            _send_reply_ready_notification(
                                user_email=user_email,
                                thread_id=command_thread_id,
                                bundle=bundle,
                                is_main_session=is_main_session_request,
                            )
                        return {"type": "done", "bundle": bundle}
                    except ValueError as exc:
                        _touch_ask_run(
                            run_id,
                            status="failed",
                            status_message=None,
                            error={"code": "validation_error", "message": str(exc)},
                        )
                        return {"type": "error", "message": str(exc)}
                    except LLMUnavailableError:
                        error_payload = _llm_unavailable_error_payload()
                        _touch_ask_run(
                            run_id,
                            status="failed",
                            status_message=None,
                            error=error_payload,
                        )
                        return {"type": "error", **error_payload}
                    except Exception as exc:
                        logger.exception("[ask/stream] command error user=%s", user_email)
                        _touch_ask_run(
                            run_id,
                            status="failed",
                            status_message=None,
                            error={"code": "execution_error", "message": str(exc)},
                        )
                        return {"type": "error", "message": str(exc)}

                async def _produce() -> None:
                    try:
                        final_event = await asyncio.to_thread(execute_command_flow)
                        if not disconnect_event.is_set():
                            await queue.put(final_event)
                    finally:
                        if not disconnect_event.is_set():
                            await queue.put(None)

                producer_task = asyncio.create_task(_produce())
                try:
                    yield f"data: {json.dumps({'type': 'session_info', 'thread_id': payload.thread_id or payload.session_id, 'is_new_session': False, 'run_id': run_id}, default=str)}\n\n"
                    try:
                        while True:
                            try:
                                event = await asyncio.wait_for(
                                    queue.get(), timeout=heartbeat_seconds
                                )
                            except asyncio.TimeoutError:
                                yield ": keep-alive\n\n"
                                continue

                            if event is None:
                                break

                            yield f"data: {json.dumps(event, default=str)}\n\n"
                            if event.get("type") in {"done", "error"}:
                                break
                    except asyncio.CancelledError:
                        disconnect_event.set()
                        logger.info("[ask/stream] command client disconnected user=%s", user_email)
                        raise
                finally:
                    if disconnect_event.is_set():
                        logger.info(
                            "[ask/stream] command continues after disconnect user=%s",
                            user_email,
                        )
                        _touch_ask_run(run_id, status_message="Disconnected, still processing...")
                        _track_detached_ask_task(
                            producer_task,
                            run_id=run_id,
                            thread_id=payload.thread_id or payload.session_id,
                        )
                    else:
                        with suppress(asyncio.CancelledError):
                            await producer_task

            return StreamingResponse(
                command_generator(),
                media_type="text/event-stream",
                headers={
                    "Cache-Control": "no-cache",
                    "Connection": "keep-alive",
                    "X-Accel-Buffering": "no",
                    "X-Ask-Run-Id": run_id,
                    "X-Ask-Thread-Id": str(payload.thread_id or payload.session_id or ""),
                },
            )

        from commands.storage import clear_command_thread_by_id

        force_new_session = False
        requested_thread_id = payload.thread_id or payload.session_id
        if requested_thread_id and _should_reset_command_thread(
            user_email,
            requested_thread_id,
            payload.pending_event_id,
        ):
            clear_command_thread_by_id(requested_thread_id)
            new_thread = conversations.ensure_thread(None, user_email)
            payload = payload.copy(update={"thread_id": new_thread["id"], "session_id": None})
        elif not requested_thread_id and payload.pending_event_id is None:
            main_session = conversations.get_main_session(user_email)
            main_thread_id = main_session.get("current_thread_id") if main_session else None
            if main_thread_id and _should_reset_command_thread(user_email, main_thread_id, None):
                clear_command_thread_by_id(main_thread_id)
                force_new_session = True

        ctx = _resolve_session_context(payload, user_email, force_new_session=force_new_session)
        if ctx.is_new_session:
            logger.info(
                "[session] new session started session=%s user=%s", ctx.session_id, user_email
            )

        if ctx.is_reset_only:
            _touch_ask_run(run_id, thread_id=ctx.session_id)
            logger.info("[ask/stream] session reset session=%s user=%s", ctx.session_id, user_email)
            delete_staged_chat_media_attachments(staged_media_attachments)
            reset_bundle = _make_reset_bundle(ctx)

            async def reset_generator():
                yield f"data: {json.dumps({'type': 'session_info', 'thread_id': ctx.session_id, 'is_new_session': True, 'run_id': run_id}, default=str)}\n\n"
                yield f"data: {json.dumps({'type': 'token', 'content': _RESET_MESSAGE}, default=str)}\n\n"
                yield f"data: {json.dumps({'type': 'done', 'bundle': reset_bundle}, default=str)}\n\n"

                _touch_ask_run(
                    run_id,
                    status="completed",
                    status_message=None,
                    result=reset_bundle,
                    error=None,
                )

            return StreamingResponse(
                reset_generator(),
                media_type="text/event-stream",
                headers={
                    "Cache-Control": "no-cache",
                    "Connection": "keep-alive",
                    "X-Accel-Buffering": "no",
                    "X-Ask-Run-Id": run_id,
                    "X-Ask-Thread-Id": ctx.session_id,
                },
            )

        limit = payload.limit or 30
        _touch_ask_run(run_id, thread_id=ctx.session_id)
        client_context = payload.client_context.model_dump(exclude_none=True) if payload.client_context else None
        failure_metadata = {
            **(command_user_metadata or {}),
            "request_time": current_context() or snapshot(client_context),
        }

        preview = ctx.question.strip().replace("\n", " ")
        if len(preview) > 120:
            preview = preview[:117] + "..."
        mode = "main_session" if not (payload.thread_id or payload.session_id) else "thread"
        logger.info(
            "[ask/stream] start session=%s user=%s limit=%s mode=%s is_new=%s question=%r",
            ctx.session_id,
            user_email,
            limit,
            mode,
            ctx.is_new_session,
            preview,
        )

        def _schedule_explicit_rules(**kwargs):
            from knowledge_jobs import capture_explicit_rules

            background_tasks.add_task(capture_explicit_rules, **kwargs)

        async def event_generator():
            heartbeat_seconds = 5.0
            disconnect_event = asyncio.Event()

            async def notify_if_requested(bundle: dict[str, Any]) -> None:
                requested = _ask_run_wants_completion_notification(run_id)
                disconnected = disconnect_event.is_set()
                logger.info(
                    "[ask/stream] completion notification check run=%s thread=%s disconnected=%s requested=%s notify=%s",
                    run_id, ctx.session_id, disconnected, requested, disconnected or requested,
                )
                if disconnected or requested:
                    await asyncio.to_thread(
                        _send_reply_ready_notification,
                        user_email=user_email, thread_id=ctx.session_id, bundle=bundle,
                        is_main_session=is_main_session_request,
                    )

            async def _stream_events(queue: asyncio.Queue[dict[str, Any] | None]) -> None:
                terminal_started = False

                async def fail(error: dict[str, str], *, cancelled: bool = False) -> None:
                    nonlocal terminal_started
                    if terminal_started:
                        return
                    terminal_started = True
                    await _store_failed_chat(ctx, failure_metadata, error, run_id=run_id)
                    _touch_ask_run(
                        run_id, status="cancelled" if cancelled else "failed",
                        status_message=None, result=None, error=error,
                    )
                    await notify_if_requested({"outcome": "failed", "answer": error["message"]})
                    if not disconnect_event.is_set():
                        await queue.put({"type": "error", **error})

                stream = llm.answer_question_stream(
                    ctx.question,
                    search_limit=limit,
                    user_id=user_email,
                    session_id=ctx.session_id,
                    user_email=user_email,
                    client_context=client_context,
                    ui_submission=payload.ui_submission.model_dump(exclude_none=True)
                    if payload.ui_submission
                    else None,
                    visual_attachments=staged_media_attachments,
                    on_exchange_persisted=_schedule_explicit_rules,
                )
                try:
                    async for event in stream:
                        if event.get("type") == "done":
                            from commands.storage import get_pending_event

                            bundle = event.get("bundle", {})
                            if not bundle.get("answer"):
                                await fail(_interrupted_chat_error())
                                return
                            terminal_started = True
                            bundle["thread_id"] = ctx.session_id
                            bundle["session_id"] = ctx.session_id
                            bundle["is_new_session"] = ctx.is_new_session
                            # The exchange is already committed. A pending-event
                            # lookup failure must never record a second turn.
                            try:
                                bundle["pending_event_id"] = get_pending_event(
                                    event_pending_key(user_email, ctx.session_id)
                                )
                            except Exception:
                                logger.warning("[ask/stream] Could not load pending event")
                            event["bundle"] = bundle

                        event_type = event.get("type")
                        if event_type == "status":
                            _touch_ask_run(
                                run_id,
                                status="running",
                                status_message=str(event.get("message") or "Working..."),
                            )
                        elif event_type == "tool_call":
                            name = str(event.get("name") or "tool")
                            _touch_ask_run(
                                run_id,
                                status="running",
                                status_message=f"Using {name}...",
                            )
                        elif event_type == "error":
                            await fail(_ask_run_error_payload(event))
                            return
                        elif event_type == "done":
                            bundle = event.get("bundle") or {}
                            outcome = bundle.get("outcome")
                            _touch_ask_run(
                                run_id,
                                status=outcome if outcome in {"failed", "partial"} else "completed",
                                status_message=None,
                                result=bundle,
                                error=None,
                            )
                            await notify_if_requested(bundle)

                        if not disconnect_event.is_set():
                            await queue.put(event)
                        if event_type == "done":
                            return
                except asyncio.CancelledError:
                    if (_ask_runs.get(run_id) or {}).get("status") == "running":
                        await fail(_interrupted_chat_error(cancelled=True), cancelled=True)
                    raise
                except Exception as exc:
                    if not isinstance(exc, (LLMUnavailableError, llm.ChatContextUnavailable, LLMRequestRejected)):
                        logger.exception("[ask/stream] error session=%s", ctx.session_id)
                    await fail(_ask_exception_payload(exc))
                else:
                    await fail(_interrupted_chat_error())
                finally:
                    try:
                        await stream.aclose()
                    finally:
                        try:
                            delete_staged_chat_media_attachments(staged_media_attachments)
                        finally:
                            if not disconnect_event.is_set():
                                await queue.put(None)

            try:
                queue: asyncio.Queue[dict[str, Any] | None] = asyncio.Queue()
                producer_task = asyncio.create_task(_stream_events(queue))
                try:
                    try:
                        yield f"data: {json.dumps({'type': 'session_info', 'thread_id': ctx.session_id, 'is_new_session': ctx.is_new_session, 'run_id': run_id}, default=str)}\n\n"
                        while True:
                            try:
                                event = await asyncio.wait_for(
                                    queue.get(), timeout=heartbeat_seconds
                                )
                            except asyncio.TimeoutError:
                                yield ": keep-alive\n\n"
                                continue

                            if event is None:
                                break

                            yield f"data: {json.dumps(event, default=str)}\n\n"

                            if event.get("type") == "done":
                                elapsed = perf_counter() - start_time
                                logger.info(
                                    "[ask/stream] complete session=%s user=%s elapsed=%.3fs",
                                    ctx.session_id,
                                    user_email,
                                    elapsed,
                                )
                    except (asyncio.CancelledError, GeneratorExit):
                        disconnect_event.set()
                        logger.info(
                            "[ask/stream] client disconnected session=%s user=%s",
                            ctx.session_id,
                            user_email,
                        )
                        if (_ask_runs.get(run_id) or {}).get("status") == "running":
                            _touch_ask_run(run_id, status_message="Disconnected, still processing...")
                        raise
                finally:
                    if disconnect_event.is_set():
                        logger.info(
                            "[ask/stream] execution continues after disconnect session=%s user=%s",
                            ctx.session_id,
                            user_email,
                        )
                        _track_detached_ask_task(
                            producer_task,
                            run_id=run_id,
                            thread_id=ctx.session_id,
                        )
                    else:
                        with suppress(asyncio.CancelledError):
                            await producer_task
            except Exception as exc:
                logger.exception("[ask/stream] error session=%s", ctx.session_id)
                yield f"data: {json.dumps({'type': 'error', 'message': str(exc)}, default=str)}\n\n"

        return StreamingResponse(
            event_generator(),
            media_type="text/event-stream",
            background=background_tasks,
            headers={
                "Cache-Control": "no-cache",
                "Connection": "keep-alive",
                "X-Accel-Buffering": "no",
                "X-Ask-Run-Id": run_id,
                "X-Ask-Thread-Id": ctx.session_id,
            },
        )

    @router.get("/threads", response_model=list[ThreadOut])
    @router.get("/mobile/threads", response_model=list[ThreadOut])
    def list_conversation_threads(
        q: str | None = Query(default=None, max_length=200),
        user: dict = Depends(get_current_user),
    ):
        user_email = user.get("account_id")
        if not user_email:
            raise HTTPException(status_code=400, detail="Authenticated account missing")
        conversations.delete_empty_threads(user_email)
        normalized_query = str(q or "").strip()
        threads = (
            conversations.search_threads(user_email, normalized_query)
            if normalized_query
            else conversations.list_threads(user_email)
        )
        return [ThreadOut(**thread) for thread in threads]

    @router.get("/main-session", response_model=MainSessionOut)
    @router.get("/mobile/main-session", response_model=MainSessionOut)
    def get_main_session_thread(user: dict = Depends(get_current_user)):
        user_email = user.get("account_id")
        if not user_email:
            raise HTTPException(status_code=400, detail="Authenticated account missing")

        conversations.delete_empty_threads(user_email)
        active_session = conversations.get_active_main_session(user_email)
        if not active_session:
            return MainSessionOut(
                thread_id=None,
                thread_title=None,
                is_new_session=False,
                pending_event_id=None,
                messages=[],
            )

        thread_id = str(active_session["thread_id"])
        thread_detail = conversations.get_thread_with_messages(thread_id, user_email) or {}

        from commands.storage import get_pending_event

        pending_event_id = get_pending_event(
            event_pending_key(user_email, thread_id)
        ) or conversations.get_active_command_preview_id(thread_id, user_email)

        return MainSessionOut(
            thread_id=thread_id,
            thread_title=thread_detail.get("title") or active_session.get("thread_title"),
            is_new_session=False,
            pending_event_id=pending_event_id,
            messages=thread_detail.get("messages") or [],
        )

    @router.get("/mobile/chat-state")
    def get_chat_revision(response: Response, thread_id: str | None = Query(default=None, min_length=1, max_length=200),
                          user: dict = Depends(get_current_user)):
        response.headers["Cache-Control"] = "no-store"
        user_email = user.get("account_id")
        if not user_email:
            raise HTTPException(400, "Authenticated account missing")
        return conversations.get_chat_state(user_email, thread_id)

    @router.post("/threads", response_model=ThreadOut)
    @router.post("/mobile/threads", response_model=ThreadOut)
    def create_conversation_thread(payload: ThreadCreate, user: dict = Depends(get_current_user)):
        user_email = user.get("account_id")
        if not user_email:
            raise HTTPException(status_code=400, detail="Authenticated account missing")
        thread = conversations.ensure_thread(None, user_email, title=payload.title)
        return ThreadOut(**thread)

    @router.get("/threads/{thread_id}", response_model=ThreadDetailOut)
    @router.get("/mobile/threads/{thread_id}", response_model=ThreadDetailOut)
    def get_conversation_thread(thread_id: str, user: dict = Depends(get_current_user)):
        user_email = user.get("account_id")
        if not user_email:
            raise HTTPException(status_code=400, detail="Authenticated account missing")
        thread = conversations.get_thread_with_messages(thread_id, user_email)
        if not thread:
            raise HTTPException(status_code=404, detail="Conversation thread not found")
        return ThreadDetailOut(
            **{
                **{k: v for k, v in thread.items() if k != "messages"},
                "messages": thread.get("messages", []),
                "pending_event_id": conversations.get_active_command_preview_id(
                    thread_id,
                    user_email,
                ),
            }
        )

    @router.post("/threads/{thread_id}/regenerate-title", response_model=ThreadOut)
    @router.post("/mobile/threads/{thread_id}/regenerate-title", response_model=ThreadOut)
    def regenerate_conversation_thread_title(
        thread_id: str,
        user: dict = Depends(get_current_user),
    ):
        user_email = user.get("account_id")
        if not user_email:
            raise HTTPException(status_code=400, detail="Authenticated account missing")
        thread = conversations.get_thread_with_messages(thread_id, user_email)
        if not thread:
            raise HTTPException(status_code=404, detail="Conversation thread not found")
        generated_title = llm.generate_thread_title_from_messages(thread.get("messages") or [])
        if not generated_title:
            raise HTTPException(
                status_code=503, detail="Could not generate a thread title right now."
            )
        updated_thread = conversations.update_thread_title(thread_id, user_email, generated_title)
        if not updated_thread:
            raise HTTPException(status_code=404, detail="Conversation thread not found")
        return ThreadOut(**updated_thread)

    @router.put("/threads/{thread_id}", response_model=ThreadOut)
    @router.put("/mobile/threads/{thread_id}", response_model=ThreadOut)
    def update_conversation_thread(
        thread_id: str,
        payload: ThreadUpdate,
        user: dict = Depends(get_current_user),
    ):
        user_email = user.get("account_id")
        if not user_email:
            raise HTTPException(status_code=400, detail="Authenticated account missing")
        conversations.ensure_thread(thread_id, user_email)
        normalized_title = payload.title.strip() if payload.title else None
        updates = ["updated_at = NOW()"]
        params: list[Any] = []

        if payload.title is not None:
            updates.append("title = %s")
            params.append(normalized_title)

        with get_conn() as conn, conn.cursor() as cur:
            query = f"""
                UPDATE conversation_threads
                SET {", ".join(updates)}
                WHERE id = %s AND user_email = %s
                RETURNING id, user_email, title, created_at, updated_at
            """
            params.extend([thread_id, user_email])
            cur.execute(query, params)
            row = cur.fetchone()
            if not row:
                raise HTTPException(status_code=404, detail="Conversation thread not found")
            conn.commit()
        return ThreadOut(**dict(row))

    @router.delete("/threads/{thread_id}", status_code=204)
    @router.delete("/mobile/threads/{thread_id}", status_code=204)
    def delete_conversation_thread(thread_id: str, user: dict = Depends(get_current_user)):
        user_email = user.get("account_id")
        if not user_email:
            raise HTTPException(status_code=400, detail="Authenticated account missing")
        deleted = conversations.delete_thread(thread_id, user_email)
        if not deleted:
            raise HTTPException(status_code=404, detail="Conversation thread not found")
        return Response(status_code=204)

    return router


def _ask_run_error_payload(event: dict[str, Any] | None = None) -> dict[str, str]:
    event = event or {}
    if event.get("code") == "llm_unavailable":
        return _llm_unavailable_error_payload()
    code = "context_length_exceeded" if (
        event.get("code") == "context_length_exceeded"
        or event.get("message") == "context_length_exceeded"
    ) else "execution_error"
    if code == "context_length_exceeded":
        return {"code": code, "message": "I couldn’t review all the information for this request. Try asking about one part at a time."}
    return {"code": code, "message": "I couldn’t finish this request. Please try again."}


def _ask_exception_payload(exc: Exception) -> dict[str, str]:
    if isinstance(exc, LLMUnavailableError):
        return _llm_unavailable_error_payload()
    if isinstance(exc, llm.ChatContextUnavailable):
        return {"code": "chat_context_unavailable", "message": str(exc)}
    return _ask_run_error_payload({"code": exc.code} if isinstance(exc, LLMRequestRejected) else None)


async def _store_failed_chat(
    ctx: _SessionContext,
    user_metadata: dict[str, Any],
    error: dict[str, str],
    *,
    run_id: str | None = None,
) -> None:
    reply_error = {"code": error["code"]}
    if run_id:
        reply_error["run_id"] = run_id
    try:
        await asyncio.to_thread(
            conversations.record_exchange,
            thread_id=ctx.session_id,
            user_email=ctx.user_email,
            user_message=ctx.original_question,
            assistant_message=(
                "I couldn’t reply right now. Please try again shortly."
                if error["code"] == "llm_unavailable" else error["message"]
            ),
            user_metadata=user_metadata,
            reply_error=reply_error,
            defer_title=True,
        )
    except Exception as exc:
        logger.error("[ask] Could not store failed chat turn error=%s", type(exc).__name__)


def _interrupted_chat_error(*, cancelled: bool = False) -> dict[str, str]:
    return {"code": "run_cancelled" if cancelled else "stream_incomplete",
            "message": "This request stopped before finishing. Please try again."}


def _fail_unfinished_ask_run(run_id: str, *, cancelled: bool = False) -> dict[str, str] | None:
    """Producer exit is terminal even if the generator omitted a done/error event."""
    run = _ask_runs.get(run_id)
    if not run or run.get("status") != "running":
        return None
    error = _interrupted_chat_error(cancelled=cancelled)
    _touch_ask_run(run_id, status="cancelled" if cancelled else "failed",
                   status_message=None, result=None, error=error)
    return error


def _touch_ask_run(run_id: str, **updates: Any) -> None:
    existing = _ask_runs.get(run_id)
    if not existing:
        return
    existing.update(updates)
    existing["updated_at"] = datetime.utcnow()


def _create_ask_run(user_email: str, thread_id: str | None) -> str:
    run_id = f"run_{uuid4().hex[:16]}"
    _ask_runs[run_id] = {
        "run_id": run_id,
        "user_email": user_email,
        "thread_id": thread_id,
        "status": "running",
        "updated_at": datetime.utcnow(),
        "notify_on_completion": False,
        "status_message": "Starting request...",
        "result": None,
        "error": None,
    }
    cutoff = datetime.utcnow().timestamp() - ASK_RUNS_TTL_SECONDS
    stale_ids = [
        key
        for key, value in _ask_runs.items()
        if (value.get("updated_at") or datetime.utcnow()).timestamp() < cutoff
    ]
    for stale_id in stale_ids:
        _ask_runs.pop(stale_id, None)
    return run_id


class _SessionContext:
    __slots__ = (
        "is_new_session",
        "is_reset_only",
        "original_question",
        "question",
        "session_id",
        "user_email",
    )

    def __init__(
        self,
        session_id: str,
        question: str,
        is_new_session: bool,
        is_reset_only: bool,
        user_email: str,
        original_question: str,
    ):
        self.session_id = session_id
        self.question = question
        self.is_new_session = is_new_session
        self.is_reset_only = is_reset_only
        self.user_email = user_email
        self.original_question = original_question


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
    from commands.parser import parse_command

    requested_thread_id = payload.thread_id or payload.session_id
    question = payload.question
    is_new_session = False
    parsed_command = parse_command(question)
    reset_requested = bool(parsed_command and parsed_command.command == "new")
    if reset_requested:
        question = parsed_command.args
        force_new_session = True

    if requested_thread_id and not force_new_session:
        try:
            thread = conversations.ensure_thread(requested_thread_id, user_email)
        except LookupError as exc:
            raise HTTPException(status_code=404, detail="Conversation thread not found") from exc
        except PermissionError as exc:
            raise HTTPException(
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


_RESET_MESSAGE = "New session started. How can I help you?"


def _make_reset_bundle(ctx: _SessionContext) -> dict[str, Any]:
    return {
        "question": ctx.original_question,
        "answer": _RESET_MESSAGE,
        "resolution": {},
        "search_results": [],
        "events_results": [],
        "session_id": ctx.session_id,
        "thread_id": ctx.session_id,
        "is_new_session": True,
    }


def _command_response_text(command_result: dict[str, Any]) -> str:
    result_type = CommandResultType.from_value(command_result.get("type"))
    if result_type is CommandResultType.EVENT_CONFIRMATION:
        return command_result.get("message") or "Event proposal ready."
    if result_type is CommandResultType.CONTACT_CONFIRMATION:
        return command_result.get("message") or "Contact proposal ready."
    if result_type is CommandResultType.NEED_USER_INPUT:
        need_user_input = command_result.get("need_user_input")
        if isinstance(need_user_input, dict):
            prompt = str(need_user_input.get("prompt") or "").strip()
            if prompt:
                return prompt
        return "I need a few more details to continue."
    return command_result.get("message") or "Command completed."


def _sanitize_command_metadata(command_result: dict[str, Any]) -> dict[str, Any]:
    try:
        return json.loads(json.dumps(command_result, default=str))
    except Exception:
        return {
            "type": CommandResultType.from_value(command_result.get("type")).value,
        }


def _command_assistant_metadata(
    command_result: dict[str, Any],
) -> tuple[dict[str, Any], dict[str, Any] | None]:
    metadata: dict[str, Any] = {
        "command_result": _sanitize_command_metadata(command_result),
    }
    if is_voice_request():
        metadata["response_modality"] = "speech"
    ui_directives = command_result_to_ui_directives(command_result)
    if ui_directives:
        metadata["ui_directives"] = ui_directives
    return metadata, ui_directives


def _handle_command(
    question: str,
    user_email: str,
    user: dict,
    thread_id: str | None,
    client_context: dict[str, Any] | None = None,
    media_attachments: list[dict[str, Any]] | None = None,
    user_metadata: dict[str, Any] | None = None,
    progress_callback: Callable[[str], None] | None = None,
    response_text_transform: Callable[[str], str] | None = None,
) -> tuple[dict[str, Any], str, dict[str, Any] | None] | None:
    from commands import get_command_registry, parse_command
    from commands.storage import store_command_thread

    parsed_cmd = parse_command(question)
    if not parsed_cmd or parsed_cmd.command == "new":
        return None

    command_thread = conversations.ensure_thread(
        None,
        user_email,
        title=f"Command: /{parsed_cmd.command}",
    )
    command_thread_id = command_thread["id"]
    pending_key = event_pending_key(user_email, command_thread_id)
    store_command_thread(pending_key, command_thread_id)
    if thread_id is None:
        conversations.set_main_session_thread(user_email, command_thread_id)

    registry = get_command_registry()
    context = {
        "user_email": user_email,
        "user": user,
        "thread_id": command_thread_id,
        "event_pending_key": pending_key,
        "client_context": client_context,
        "request_time": current_context() or snapshot(client_context),
        "media_attachments": media_attachments or [],
        "progress_callback": progress_callback,
    }
    command_result = registry.execute(parsed_cmd, context)
    if command_result.get("type") == "error" and media_attachments:
        delete_staged_chat_media_attachments(media_attachments)

    assistant_metadata, ui_directives = _command_assistant_metadata(command_result)
    try:
        conversations.record_exchange(
            command_thread_id,
            user_email,
            question,
            response_text_transform(_command_response_text(command_result))
            if response_text_transform
            else _command_response_text(command_result),
            user_metadata={**(user_metadata or {}), "learning_owner": parsed_cmd.command, "request_time": context["request_time"]},
            assistant_metadata=assistant_metadata,
        )
    except Exception as exc:
        logger.warning("[command_thread] Failed to record exchange: %s", exc, exc_info=exc)

    return command_result, command_thread_id, ui_directives


def _should_reset_command_thread(
    user_email: str,
    thread_id: str | None,
    pending_event_id: str | None,
) -> bool:
    if not user_email or not thread_id or pending_event_id:
        return False

    from commands.storage import is_command_thread

    return is_command_thread(thread_id)
