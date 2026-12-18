"""Compact, date-scoped Android agenda using the existing record visibility rules."""

from datetime import date, datetime, time, timedelta
from zoneinfo import ZoneInfo, ZoneInfoNotFoundError

from fastapi import APIRouter, Depends, HTTPException, Query, Response

import graph_projects
import proposed_events
from auth import get_current_user
from db import get_conn
from todos import LEGACY_COMPLETED_STATUSES, TODO_STATUS_COMPLETED

router = APIRouter()


@router.get("/mobile/my-day")
def my_day(
    response: Response,
    day: date,
    timezone: str = Query(max_length=100),
    overdue: bool = False,
    include_other_tasks: bool = False,
    offset: int = Query(0, ge=0),
    user: dict = Depends(get_current_user),
):
    try:
        zone = ZoneInfo(timezone)
    except (ValueError, ZoneInfoNotFoundError):
        raise HTTPException(422, "Unknown timezone")
    if not date(2, 1, 1) <= day <= date(9998, 12, 31):
        raise HTTPException(422, "Unsupported day")
    start = datetime.combine(day, time.min, zone)
    end = start + timedelta(days=1)
    today = datetime.now(zone).date()
    owner = user["email"]
    params = {
        "owner": owner,
        "day": day,
        "civil_day": day.isoformat(),
        "start": start,
        "end": end,
        "today": today,
        "overdue": overdue,
        "include_other_tasks": include_other_tasks,
        "offset": offset,
    }
    with get_conn() as conn, conn.cursor() as cur:
        graph_projects.bind(cur, owner)
        # The review screen fetches the first 100 pending rows of each kind.
        cur.execute(
            f"""
            SELECT (SELECT count(*) FROM (SELECT 1 FROM proposed_events pe WHERE pe.user_email=%(owner)s
                    AND pe.status='pending' AND pe.expires_at>now() {proposed_events.DRAFT_VISIBLE} LIMIT 100) e)
                 + (SELECT count(*) FROM (SELECT 1 FROM contact_enrichment_proposals p
                    JOIN contacts c ON c.contact_id=p.contact_id WHERE p.user_email=%(owner)s
                    AND p.status='pending' AND p.expires_at>now() LIMIT 100) c)
                 + (SELECT count(*) FROM (SELECT 1 FROM intelligence_proposals k CROSS JOIN LATERAL (
                    SELECT 1 FROM {graph_projects.PROPOSALS} p WHERE p.proposal_id=k.proposal_id
                    AND p.user_email=k.user_email OFFSET 0) v
                    WHERE k.user_email=%(owner)s AND k.status='pending' LIMIT 100) i) AS pending
        """,
            params,
        )
        pending = cur.fetchone()["pending"]
        if graph_projects.enabled():
            task_origin = """
                JOIN LATERAL (
                    SELECT o.node_id,s.owner_email FROM graph_node_origins o
                    JOIN graph_nodes n USING(node_id) JOIN graph_scopes s USING(scope_id)
                    WHERE o.relation='todos' AND o.row_key=jsonb_build_array(t.todo_id)
                      AND graph_can_read_nodes(ARRAY[o.node_id])
                    OFFSET 0
                ) r ON true
            """
            task_node = ",r.node_id"
            event_node = ",o.node_id"
            event_origin = """
                LEFT JOIN graph_node_origins o ON o.relation='events' AND o.row_key=jsonb_build_array(e.id)
            """
            memberships = """
                LEFT JOIN LATERAL (
                    SELECT p.project_id,p.title FROM graph_readable_binary edge
                    JOIN graph_node_origins project_origin
                      ON project_origin.node_id=edge.object_id AND project_origin.relation='intelligence_projects'
                    JOIN intelligence_projects p ON p.project_id=project_origin.row_key->>0
                    WHERE edge.subject_id=i.node_id AND edge.predicate='IN_PROJECT'
                      AND p.user_email=%(owner)s AND NOT p.archived
                    OFFSET 0
                ) m ON true
            """
        else:
            task_origin = f"JOIN {graph_projects.RECORDS} r ON r.kind='task' AND r.record_id=t.todo_id"
            task_node = event_node = event_origin = ""
            memberships = f"""
                LEFT JOIN (
                    SELECT m.kind,m.record_id,p.project_id,p.title
                    FROM {graph_projects.MEMBERS} m JOIN intelligence_projects p USING(project_id)
                    WHERE p.user_email=%(owner)s AND NOT p.archived
                ) m ON m.kind=i.kind AND m.record_id=i.id
            """
        open_tasks = f"""
            FROM todos t {task_origin}
            WHERE (r.owner_email IS NULL OR r.owner_email=%(owner)s)
              AND lower(coalesce(t.status, '')) <> ALL(%(closed)s)
        """
        params["closed"] = [TODO_STATUS_COMPLETED, "cancelled", *LEGACY_COMPLETED_STATUSES]
        cur.execute("SELECT count(*) AS total " + open_tasks + " AND t.due_date<%(today)s", params)
        overdue_count = cur.fetchone()["total"]
        cur.execute(
            f"""
            WITH items AS (
                SELECT 'task' AS kind,t.todo_id AS id,t.description AS title,t.due_date,
                       NULL::timestamptz AS starts,false AS all_day{task_node}
            """
            + open_tasks
            + f"""
                AND CASE WHEN %(overdue)s THEN t.due_date<%(today)s
                    ELSE (%(include_other_tasks)s OR t.due_date=%(day)s) END
                UNION ALL
                SELECT 'event',e.id,coalesce(nullif(e.title,''),'Untitled event'),NULL,e.start_date,
                       coalesce(e.raw->>'all_day',e.raw->>'is_all_day',e.raw->>'allDay','false')='true'{event_node}
                FROM events e {event_origin}
                WHERE NOT %(overdue)s AND NOT e.is_cancelled
                AND (%(day)s <> %(today)s OR
                     coalesce(e.raw->>'all_day',e.raw->>'is_all_day',e.raw->>'allDay','false')='true' OR
                     coalesce(e.end_date, e.start_date + interval '10 minutes') > now())
                AND CASE WHEN e.raw->>'calendarStartDay' IS NOT NULL THEN
                    (e.raw->>'calendarStartDay') <= %(civil_day)s AND
                    ((e.raw->>'calendarStartDay') = %(civil_day)s OR
                     (e.raw->>'calendarEndDay') > %(civil_day)s)
                ELSE e.start_date < %(end)s AND (e.start_date >= %(start)s OR e.end_date > %(start)s) END
            )
            SELECT i.kind,i.id,left(i.title,240) AS title,i.due_date,i.starts,i.all_day,
                   m.project_id,left(m.title,120) AS project
            FROM items i {memberships}
            ORDER BY CASE WHEN %(overdue)s OR i.kind='event' OR i.due_date=%(day)s THEN 0 ELSE 1 END,
                     lower(m.title) NULLS LAST,m.project_id,i.kind,i.all_day DESC,i.starts,
                     i.due_date,lower(i.title),i.id
            LIMIT 51 OFFSET %(offset)s
        """,
            params,
        )
        rows = cur.fetchall()
    response.headers["Cache-Control"] = "private, no-store"
    return {
        "items": rows[:50],
        "has_more": len(rows) > 50,
        "pending": pending,
        "overdue": overdue_count,
    }
