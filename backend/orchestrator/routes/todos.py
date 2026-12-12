from __future__ import annotations

from typing import Annotated

from fastapi import APIRouter, Depends, HTTPException, Query
from psycopg import OperationalError
from psycopg.errors import LockNotAvailable, QueryCanceled

import graph_search
import graph_tasks
import todos as todos_service
from auth import get_current_user
from db import bounded_graph_reads, get_conn
from schemas import TaskReassignmentIn, TodoIn, TodoStatusUpdateIn


def _list_tasks(owner, *, open_only, order, query, offset):
    if query.strip() and graph_search.enabled():
        if offset >= graph_search.MAX_RANKED:
            return {"todos": [], "has_more": False, "truncated": True}
        try:
            result = graph_search.search(owner, graph_search.SearchRequest(
                kind="task", query=query, status="pending" if open_only else None, limit=100, offset=offset
            ))
        except graph_search.SearchUnavailable as exc:
            raise HTTPException(503, str(exc)) from exc
        keys = [row["record_id"] for row in result["results"]]
        rows = todos_service.list_todos(open_only=open_only, user_email=owner, ranked_ids=keys)
        return {"todos": rows, "has_more": result["has_more"], "truncated": result["truncated"]}
    return {"todos": todos_service.list_todos(open_only=open_only, order=order, user_email=owner)}


def create_todos_router() -> APIRouter:
    router = APIRouter()

    @router.post("/ingest/todo")
    @router.post("/mobile/ingest/todo")
    def ingest_todo(todo: TodoIn, user: dict = Depends(get_current_user)):
        try:
            todos_service.ingest_todo(todo, user_email=user["account_id"])
        except graph_tasks.TaskConflict as exc:
            raise HTTPException(exc.status, exc.reason) from exc
        return {"ok": True, "id": todo.todo_id}

    @router.patch("/todos/{todo_id}/assignment")
    @router.patch("/mobile/todos/{todo_id}/assignment")
    def reassign_task(
        todo_id: str, cmd: TaskReassignmentIn, user: dict = Depends(get_current_user)
    ):
        if not graph_tasks.enabled():
            raise HTTPException(404)
        try:
            with get_conn() as conn, conn.cursor() as cur:
                result = graph_tasks.reassign(cur, user["account_id"], todo_id, cmd)
                conn.commit()
                return result
        except graph_tasks.TaskConflict as exc:
            raise HTTPException(exc.status, exc.reason) from exc

    @router.get("/todos")
    def list_todos(
        user: dict = Depends(get_current_user),
        open_only: bool = Query(default=False),
        order: str | None = Query(default=None),
        q: Annotated[str, Query(max_length=400)] = "",
        offset: Annotated[int, Query(ge=0)] = 0,
    ):
        return _list_tasks(user["account_id"], open_only=open_only, order=order, query=q, offset=offset)

    @router.get("/mobile/todos")
    def list_mobile_todos(
        user: dict = Depends(get_current_user),
        order: str | None = Query(default=None),
        q: Annotated[str, Query(max_length=400)] = "",
        offset: Annotated[int, Query(ge=0)] = 0,
    ):
        return _list_tasks(user["account_id"], open_only=True, order=order, query=q, offset=offset)

    @router.get("/todos/{todo_id}")
    @router.get("/mobile/todos/{todo_id}")
    def get_todo(todo_id: str, user: dict = Depends(get_current_user)):
        try:
            with bounded_graph_reads():
                todo = todos_service.get_todo(
                    todo_id, user_email=user.get("account_id")
                )
        except (LockNotAvailable, QueryCanceled, OperationalError):
            raise HTTPException(503, "Task temporarily unavailable. Try again.") from None
        if not todo:
            raise HTTPException(status_code=404, detail="Todo not found")
        return todo

    @router.patch("/todos/{todo_id}/status")
    @router.patch("/mobile/todos/{todo_id}/status")
    def update_todo_status(
        todo_id: str,
        payload: TodoStatusUpdateIn,
        user: dict = Depends(get_current_user),
    ):
        updated = todos_service.update_todo_status(
            todo_id, payload.status, user_email=user["account_id"]
        )
        if not updated:
            raise HTTPException(status_code=404, detail="Todo not found")
        return {"ok": True}

    @router.delete("/todos/{todo_id}")
    def delete_todo(todo_id: str, user: dict = Depends(get_current_user)):
        deleted = todos_service.delete_todo(todo_id, user_email=user["account_id"])
        if not deleted:
            raise HTTPException(status_code=404, detail="Todo not found")
        return {"ok": True}

    return router
