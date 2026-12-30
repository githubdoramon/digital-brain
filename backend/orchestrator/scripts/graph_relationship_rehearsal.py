"""Exercise project cutover using only aggregate output from a disposable local clone."""

import argparse
import contextlib
import json
import logging
import os
import sys
import traceback
from datetime import date
from pathlib import Path

import psycopg
from graph_messenger_rehearsal import BACKEND, setup
from graph_rehearsal_db import local_rehearsal

OWNER = "project-fixture@example.invalid"
OTHER = "project-outsider@example.invalid"
counts = {}


def check(name, passed):
    if not passed:
        raise AssertionError(name)
    counts[name] = counts.get(name, 0) + 1


def exercise():
    from fastapi import HTTPException, Response

    import db
    import graph_projects
    import intelligence_graph
    import projects
    import todos
    from routes.my_day import my_day
    from routes.todos import create_todos_router
    from schemas import TodoIn
    from tools.handlers.projects import handle_get_project

    todo = "release-project-task"
    first, second = "release-project-first", "release-project-second"
    routes = {route.name: route.endpoint for route in create_todos_router().routes}
    with db.get_conn() as conn:
        for actor in (OWNER, OTHER):
            with conn.cursor() as cur:
                graph_projects.bind(cur, actor)
                cur.execute("SELECT graph_task_actor()")
        graph_projects.bind(conn, OWNER)
        for p in (first, second):
            conn.execute(
                "INSERT INTO intelligence_projects(project_id,user_email,title,description) VALUES(%s,%s,%s,'synthetic')",
                (p, OWNER, p),
            )
        conn.commit()
    day = date(2080, 3, 5)
    routes["ingest_todo"](
        TodoIn(todo_id=todo, description="synthetic", due_date=day), {"email": OWNER}
    )

    def change(pid, add, key, pin=(None, None), actor=OWNER):
        with db.get_conn() as conn, conn.cursor() as cur:
            projects.set_link(
                cur,
                actor,
                pid,
                "task",
                todo,
                add=add,
                operation_id=key,
                expected_id=pin[0],
                expected_version=pin[1],
            )
            conn.commit()

    def pin(pid):
        with db.get_conn() as conn, conn.cursor() as cur:
            rows = projects.records(cur, OWNER, pid, kind="task")["records"]
            row = next(r for r in rows if r["record_id"] == todo)
            return row["membership_id"], row["membership_version"]

    def denied(fn, code):
        try:
            fn()
        except HTTPException as exc:
            return exc.status_code == code
        return False

    change(first, True, "one")
    p1 = pin(first)
    change(first, True, "one")
    check("retry_checks", pin(first) == p1)
    change(second, True, "two")
    check("multi_project_read_checks", len(todos.get_todo(todo, user_email=OWNER)["projects"]) == 2)
    with db.get_conn() as conn, conn.cursor() as cur:
        candidates = projects.records(cur, OWNER, first, kind="task", candidates=True)["records"]
        check("project_candidate_checks", not any(row["record_id"] == todo for row in candidates))
    items = my_day(Response(), day, "UTC", False, False, 0, {"email": OWNER})["items"]
    check("agenda_checks", {r["project_id"] for r in items if r["id"] == todo} == {first, second})
    summary = handle_get_project({"project_id": first, "section": "overview"}, user_email=OWNER)
    check("project_context_checks", summary["member_counts"] == {"task": 1})
    with db.get_conn() as conn, conn.cursor() as cur:
        tasks, _, _ = intelligence_graph.project_context(
            cur, OWNER, [{"project_id": first}, {"project_id": second}], "synthetic",
        )
    check("project_context_checks", [row["todo_id"] for row in tasks] == [todo])
    check("permission_checks", denied(lambda: change(first, True, "alien", actor=OTHER), 404))
    from graph_traversal import walk

    with db.get_conn() as conn:
        proj = conn.execute(
            "SELECT node_id FROM graph_node_origins WHERE relation='intelligence_projects' AND row_key=jsonb_build_array(%s::text)",
            (first,),
        ).fetchone()["node_id"]
    paths = walk(OWNER, "project", proj, ("IN_PROJECT", "ASSIGNED_TO"))["paths"]
    check(
        "traversal_checks",
        any(
            len(p) == 2
            and p[0]["direction"] == "reverse"
            and p[1]["predicate"] == "ASSIGNED_TO"
            and p[1]["basis_version"]
            for p in paths
        ),
    )
    check("traversal_checks", not walk(OTHER, "project", proj)["paths"])
    with db.get_conn() as conn, conn.cursor() as cur:
        graph_projects.bind(cur, OWNER)
        cur.execute("SELECT clock_timestamp() AS stamp")
        before_unlink = cur.fetchone()["stamp"]
    change(first, False, "unlink", p1)
    change(first, True, "rejoin")
    p2 = pin(first)
    with db.get_conn() as conn, conn.cursor() as cur:
        graph_projects.bind(cur, OWNER)
        cur.execute(
            "SELECT basis_id,basis_version FROM graph_edges_at(%s,%s,%s) WHERE basis_id=%s",
            (proj, before_unlink, before_unlink, p1[0]),
        )
        check("temporal_checks", tuple(cur.fetchone().values()) == p1)
        cur.execute(
            "SELECT basis_version FROM graph_edges_at(%s,%s,clock_timestamp()) WHERE basis_id=%s",
            (proj, before_unlink, p1[0]),
        )
        check("temporal_checks", cur.fetchone()["basis_version"] == p1[1] + 1)
        cur.execute("SELECT status FROM graph_explain(%s,%s)", p1)
        check("history_checks", cur.fetchone()["status"] == "accepted")
        graph_projects.bind(cur, OTHER)
        cur.execute("SELECT status FROM graph_explain(%s,%s)", p1)
        check("history_checks", cur.fetchone() is None)
    check("episode_checks", p1 != p2)
    change(first, False, "unlink", p1)
    check("retry_checks", pin(first) == p2)
    check("episode_checks", denied(lambda: change(first, False, "stale", p1), 409))
    check("multi_project_read_checks", len(todos.get_todo(todo, user_email=OWNER)["projects"]) == 2)


def exercise_learning_context():
    from datetime import datetime, timedelta, timezone
    from unittest.mock import patch

    import db
    import graph_projects
    import intelligence
    import intelligence_followup
    import intelligence_graph
    import intelligence_jobs
    import intelligence_pending
    import knowledge_jobs
    import messaging_archive

    reader = "scheduled-context-fixture@example.invalid"
    first = "release-project-learning-context"
    with db.get_conn() as conn:
        conn.execute("""INSERT INTO intelligence_projects(project_id,user_email,title,description)
                       VALUES(%s,%s,'Synthetic pilot','')""", (first, reader))
        conn.commit()
    account = messaging_archive.set_connection(reader, True)
    records = []
    for offset in range(1, 6):
        stamp = (datetime.now(timezone.utc) - timedelta(minutes=offset)).isoformat()
        records.append({
            "kind": "message", "origin": "live", "chat": "99991@g.us", "sender": "15555550199@s.whatsapp.net",
            "id": f"context-{offset}", "sent_at": stamp, "effective_at": stamp, "outgoing": False,
            "name": "", "title": "Synthetic group", "self_jid": "15555550198@s.whatsapp.net",
            "body": "Synthetic message", "attachments": [], "reply_id": None,
        })
    messaging_archive.stage_records(account["account_id"], account["generation"], records)
    messaging_archive.drain_once(account["account_id"])
    with db.get_conn() as conn, conn.cursor() as cur:
        graph_projects.bind(cur, reader)
        cur.execute("INSERT INTO events(id,start_date,title) VALUES('project-context-event',now(),'Synthetic meeting')")
        cur.execute("INSERT INTO conversation_threads(id,user_email,title) VALUES('project-context-thread',%s,'Synthetic chat')",
                    (reader,))
        cur.execute("""INSERT INTO conversation_messages(thread_id,role,content,created_at)
                    SELECT 'project-context-thread','user','Synthetic message',now()-n*interval '1 minute'
                    FROM generate_series(1,5) n RETURNING message_id""")
        messages = [str(row["message_id"]) for row in cur.fetchall()]
        cur.execute("INSERT INTO conversation_messages(thread_id,role,content) VALUES('project-context-thread','assistant','Synthetic reply')")
        for kind, record in (("event", "project-context-event"), ("thread", "project-context-thread")):
            graph_projects.change(cur, reader, first, kind, record, True)
        cur.execute("""SELECT conversation_id,message_id,sender_identity_id FROM messaging_messages
                       WHERE account_id=%s ORDER BY sent_at DESC""", (account["account_id"],))
        latest, *previous = cur.fetchall()
        graph_projects.change(cur, reader, first, "conversation", latest["conversation_id"], True)
        cur.execute("UPDATE messaging_messages SET head_conflict=true WHERE message_id=%s", (latest["message_id"],))
        _, _, evidence = intelligence_graph.project_context(cur, reader, [{"project_id": first}], "synthetic")
        check("project_context_checks", {row["id"] for row in evidence} == {
            "project-context-event", *messages[:3], *(row["message_id"] for row in previous[:3]),
        })
        _, _, hidden = intelligence_graph.project_context(cur, OTHER, [{"project_id": first}], "synthetic")
        check("project_context_checks", not hidden)
        conn.commit()

    knowledge_jobs.initialize_owner(reader)
    with db.get_conn() as conn, conn.cursor() as cur:
        graph_projects.bind(cur, reader)
        cur.execute("""SELECT source_id FROM intelligence_sources
                       WHERE kind='message' AND entity_id=%s AND owner_email=%s ORDER BY source_id DESC LIMIT 1""",
                    (previous[0]["message_id"], reader))
        deferred = cur.fetchone()["source_id"]
        cur.execute("""UPDATE knowledge_learning SET status='deferred',attempts=2,next_attempt_at=clock_timestamp()
                       WHERE user_email=%s AND source_id=%s""", (reader, deferred))
        cur.execute("INSERT INTO contacts(contact_id,display_name) VALUES('context-messenger-contact','Synthetic contact')")
        cur.execute("SELECT graph_link_identity(%s,'context-messenger-contact','manual')", (previous[0]["sender_identity_id"],))
        conn.commit()
    knowledge_jobs.initialize_owner(reader)
    with db.get_conn() as conn:
        row = conn.execute("SELECT status,attempts FROM knowledge_learning WHERE user_email=%s AND source_id=%s",
                           (reader, deferred)).fetchone()
        check("deferred_revisit_checks", row == {"status": "pending", "attempts": 0})
        source = conn.execute("SELECT * FROM intelligence_sources WHERE source_id=%s", (deferred,)).fetchone()
    mention = "@15555550199"
    source.update(ref=f"{deferred}:0", text=f"Synthetic follow-up for {mention}")
    context = intelligence.context_for(reader, [source])
    check("mention_context_checks", any(
        p["contact_id"] == "context-messenger-contact" and p["mention_tokens"] == [mention] for p in context["people"]
    ))
    outsider = intelligence.context_for(OTHER, [source])
    check("mention_context_checks", all(mention not in p["mention_tokens"] for p in outsider["people"]))

    intelligence.initialize(reader)
    with db.get_conn() as conn, conn.cursor() as cur:
        graph_projects.bind(cur, reader)
        cur.execute("""INSERT INTO events(id,start_date,title,summary) VALUES
                       ('proposal-context-event',now(),'Pilot follow-up','Send the pilot checklist')""")
        graph_projects.change(cur, reader, first, "event", "proposal-context-event", True)
        conn.commit()

    def analyze(owner, batch, **_kwargs):
        context = intelligence.context_for(owner, batch, work_graph=True)
        source = next(row for row in batch if row["entity_id"] == "proposal-context-event")
        evidence = [{"source_id": source["source_id"], "part": source["part"], "quote": "Send the pilot checklist"}]
        return context, [{
            "kind": "task", "statement": "Send the pilot checklist", "subject_ref": "self",
            "assignee_kind": "user", "project_id": first, "work_basis": "owner_task",
            "evidence": evidence, "review_evidence": evidence,
        }]

    intelligence_jobs.enqueue_due(reader, now=intelligence.utcnow() + timedelta(days=1))
    with patch.object(intelligence_jobs.intelligence_model, "analyze", analyze):
        check("scheduled_proposal_checks", intelligence_jobs.process_once({reader}))
    check("scheduled_proposal_checks", any(
        p["suggested_value"] == "Send the pilot checklist" for p in intelligence.list_proposals(reader)
    ))
    check("scheduled_proposal_checks", not any(
        p["suggested_value"] == "Send the pilot checklist" for p in intelligence.list_proposals(OTHER)
    ))
    with db.get_conn() as conn, conn.cursor() as cur:
        graph_projects.bind(cur, OTHER)
        check("work_context_checks", not cur.execute(
            "SELECT FROM intelligence_work_watch WHERE user_email=%s", (reader,)
        ).fetchone())
        graph_projects.bind(cur, reader)
        cur.execute("""INSERT INTO documents(document_id,title,content,document_date,file_path,file_name)
                       VALUES ('pilot-work-proof','New pilot checklist','Pilot checklist draft',now(),
                               'fixture/pilot.txt','pilot.txt')""")
        conn.commit()
    # Import alone has no connection to this task. A later project link supplies one.
    intelligence_followup.dispatch(reader)
    with db.get_conn() as conn, conn.cursor() as cur:
        graph_projects.bind(cur, reader)
        check("work_context_checks", not cur.execute(
            "SELECT FROM intelligence_work_watch WHERE ready_at IS NOT NULL"
        ).fetchone())
        graph_projects.change(cur, reader, first, "document", "pilot-work-proof", True)
        conn.commit()
    check("work_context_checks", intelligence_followup.dispatch(reader))
    with db.get_conn() as conn, conn.cursor() as cur:
        graph_projects.bind(cur, reader)
        cur.execute("UPDATE intelligence_work_watch SET ready_at=now() WHERE ready_at IS NOT NULL")
        check("work_context_checks", cur.rowcount == 1)
        conn.commit()
    job = intelligence_followup.claim({reader})
    check("work_context_checks", job is not None)
    with patch.object(intelligence_pending.intelligence_work, "review", return_value=("uncertain", {})):
        check("work_context_checks", intelligence_pending.review_next(job, targeted=True))
    with db.get_conn() as conn, conn.cursor() as cur:
        graph_projects.bind(cur, reader)
        check("work_context_checks", cur.execute(
            "SELECT outcome FROM intelligence_work_watch WHERE proposal_id=%s", (job["proposal_id"],)
        ).fetchone()["outcome"] == "uncertain")
    # A proposal can match exclusively through a graph-projected field or its
    # current conversation evidence. Both paths still require a readable proposal.
    from psycopg.types.json import Jsonb
    with db.get_conn() as conn, conn.cursor() as cur:
        graph_projects.bind(cur, reader)
        proof = [{"source_id": deferred, "quote": "fixtureonlyreview"}]
        cur.execute("""INSERT INTO graph_proposals(proposal_id,user_email,kind,dedupe_key,payload,evidence,reason)
                    VALUES('context-search-check',%s,'task','context-search-check',%s,%s,'fixture')""",
                    (reader, Jsonb({"statement": "fixtureonlybody", "project_id": first, "review_evidence": proof}), Jsonb(proof)))
        for term, conversations in (("fixtureonlybody", []), ("fixtureonlyreview", []),
                                    (first.split("-")[0], []), ("unmatched", [latest["conversation_id"]])):
            found = intelligence_graph.related_proposals(cur, reader, term, conversations)
            check("proposal_context_checks", any(p["proposal_id"] == "context-search-check" for p in found))
        graph_projects.bind(cur, OTHER)
        check("proposal_context_checks", not intelligence_graph.related_proposals(cur, OTHER, "fixtureonlybody", []))



def exercise_associations():
    from fastapi import HTTPException
    from psycopg.types.json import Jsonb

    import contacts
    import db
    import graph_associations as associations
    import graph_contacts
    import graph_projects
    import graph_tasks
    from graph_request_context import as_viewer
    from routes.todos import create_todos_router
    from schemas import TaskReassignmentIn

    parent, child = "release-parent", "release-child"
    group, event, place, task = (
        "release-group",
        "release-event",
        "release-place",
        "release-project-task",
    )
    with db.get_conn() as conn, conn.cursor() as cur:
        graph_projects.bind(cur, OWNER)
        cur.execute(
            "INSERT INTO contacts(contact_id,display_name,emails) VALUES(%s,'Parent',ARRAY[%s]),(%s,'Child','{}')",
            (parent, OWNER, child),
        )
        cur.execute(
            "INSERT INTO contact_groups(group_id,owner_contact_id,name) VALUES(%s,%s,'synthetic')",
            (group, parent),
        )
        cur.execute(
            "INSERT INTO events(id,start_date,title) VALUES(%s,now(),'synthetic')", (event,)
        )
        cur.execute("INSERT INTO places(place_id,name) VALUES(%s,'synthetic')", (place,))
        graph_contacts.write(cur, "fixture-family", child, parent, "daughter", "mother")
        cur.execute(
            "SELECT subject_role,object_role FROM graph_edges WHERE predicate='PARENT_OF' AND basis_id=(SELECT basis_id FROM graph_contact_relationships WHERE relationship_id='fixture-family')"
        )
        edge = cur.fetchone()
        check(
            "contact_role_checks",
            edge["subject_role"] == "mother" and edge["object_role"] == "daughter",
        )
        graph_contacts.write(cur, "fixture-family", child, parent, "daughter", "mother")
        cur.execute(
            "SELECT count(*) AS n FROM graph_contact_relationships WHERE relationship_id='fixture-family'"
        )
        check("contact_role_checks", cur.fetchone()["n"] == 1)
        graph_contacts.write(cur, "fixture-colleagues", child, parent, "coworker", "coworker")
        cur.execute(
            "SELECT is_symmetric FROM graph_edges WHERE predicate='COWORKER_OF' AND basis_id=(SELECT basis_id FROM graph_contact_relationships WHERE relationship_id='fixture-colleagues')"
        )
        check("contact_role_checks", cur.fetchone()["is_symmetric"])
        check("contact_role_checks", graph_contacts.remove(cur, "fixture-colleagues", parent))
        check("contact_role_checks", not graph_contacts.remove(cur, "fixture-colleagues", parent))
        associations.replace(cur, "EVENT_CONTACT", event, [child])
        associations.replace(
            cur,
            "MEMBER_OF_GROUP",
            group,
            [child],
            {"added_via": "manual", "confidence": 1.0},
            reverse=True,
        )
        associations.change(
            cur, "ASSOCIATED_PLACE", parent, place, True, {"role": "former", "source": "manual"}
        )
        associations.change(cur, "ASSOCIATED_PLACE", parent, place, True, {"role": "current"})
        cur.execute(
            "SELECT role,source FROM graph_contact_places WHERE contact_id=%s AND place_id=%s",
            (parent, place),
        )
        check("association_checks", tuple(cur.fetchone().values()) == ("current", "manual"))
        graph_tasks.replace_links(cur, task, [parent], [event], [place])
        assigned = graph_tasks.assignment_reads(cur, OWNER, [task])[task]
        graph_tasks.reassign(cur, OWNER, task, TaskReassignmentIn(
            operation_id="linked-task-assignee",
            expected_assignment_id=assigned["assignment_id"],
            expected_version=assigned["assignment_version"],
            assignee={"kind": "contact", "ref": parent},
        ))
        cur.execute(
            "SELECT source_id FROM intelligence_sources WHERE kind='event' AND entity_id=%s",
            (event,),
        )
        proof = [{"source_id": cur.fetchone()["source_id"], "quote": "synthetic"}]
        cur.execute("SELECT graph_add_task_action(%s,'completed',%s)", (task, Jsonb(proof)))
        graph_projects.bind(cur, OTHER)
        cur.execute(
            "SELECT count(*) AS n FROM graph_contact_group_members WHERE group_id=%s", (group,)
        )
        check("group_scope_checks", cur.fetchone()["n"] == 0)
        graph_projects.bind(cur, OWNER)
        cur.execute(
            "SELECT contact_id FROM graph_contact_group_members WHERE group_id=%s", (group,)
        )
        check("group_scope_checks", cur.fetchone()["contact_id"] == child)
        conn.commit()
    with as_viewer(OWNER):
        parents = contacts.get_contact(child)["relationships"]
        children = contacts.get_contact(parent)["relationships"]
        check("contact_detail_checks", [row["contact_name"] for row in parents] == ["Parent"])
        check("contact_detail_checks", [row["contact_name"] for row in children] == ["Child"])
        check("contact_detail_checks", not any(row["relationships"] for row in contacts.list_contacts(include_relationships=False)))
    detail_route = next(route.endpoint for route in create_todos_router().routes if route.name == "get_todo")
    detail = detail_route(task, {"email": OWNER})
    check(
        "association_checks",
        len(detail["contacts"]) == len(detail["events"]) == len(detail["places"]) == 1,
    )
    check("task_detail_checks", detail["assignee_kind"] == "contact" and detail["assignee_name"] == "Parent")
    check("task_detail_checks", detail["analysis_evidence"][0]["evidence"] == proof)
    try:
        outsider = detail_route(task, {"email": OTHER})
    except HTTPException as exc:
        check("task_detail_checks", exc.status_code == 404)
    else:
        check("task_detail_checks", not outsider["analysis_evidence"])
    with db.get_conn() as conn, conn.cursor() as cur:
        graph_projects.bind(cur, OWNER)
        graph_tasks.replace_links(cur, task, [], [], [])
        associations.replace(cur, "EVENT_CONTACT", event, [])
        associations.replace(cur, "MEMBER_OF_GROUP", group, [], reverse=True)
        cur.execute("SELECT count(*) AS n FROM graph_task_links WHERE todo_id=%s", (task,))
        check("association_checks", cur.fetchone()["n"] == 0)
        conn.commit()


def exercise_native_records():
    from fastapi import FastAPI
    from fastapi.testclient import TestClient

    import db
    import graph_projects
    from auth import get_current_user
    from routes.events import create_events_router

    with db.get_conn() as conn, conn.cursor() as cur:
        graph_projects.bind(cur, OWNER)
        cur.execute(
            "INSERT INTO conversation_threads(id,user_email) VALUES('release-thread',%s)", (OWNER,)
        )
        cur.execute(
            "INSERT INTO conversation_messages(thread_id,role,content) VALUES('release-thread','assistant','fixture'),('release-thread','user','fixture')"
        )

        def count_edges(predicate, table, key):
            cur.execute(
                """SELECT count(*) AS n FROM graph_edges e JOIN graph_node_origins o ON o.node_id=e.object_id
               WHERE e.predicate=%s AND o.relation=%s AND o.row_key=jsonb_build_array(%s::text)""",
                (predicate, table, key),
            )
            return cur.fetchone()["n"]

        check(
            "native_chat_checks",
            count_edges("IN_THREAD", "conversation_threads", "release-thread") == 1,
        )
        graph_projects.bind(cur, OTHER)
        check(
            "native_chat_checks",
            count_edges("IN_THREAD", "conversation_threads", "release-thread") == 0,
        )
        graph_projects.bind(cur, OWNER)
        cur.execute(
            """INSERT INTO daily_briefing_news_items(briefing_item_id,briefing_id,user_email,briefing_date,timezone,cluster_id,title,source,section,rank,score)
            VALUES('release-item','release-brief',%s,'2080-03-05','UTC','release-story','fixture','fixture','general',1,1)""",
            (OWNER,),
        )
        cur.execute(
            """INSERT INTO daily_briefings(briefing_id,user_email,briefing_date,timezone,markdown,summary)
            VALUES('release-brief',%s,'2080-03-05','UTC','fixture','fixture')""",
            (OWNER,),
        )
        cur.execute("""INSERT INTO news_story_clusters(cluster_id,story_fingerprint,canonical_title)
            VALUES('release-story','release-story','fixture'),('release-other-story','release-other-story','fixture')""")
        cur.execute("""INSERT INTO news_story_mentions(mention_id,cluster_id,provider,source,title)
            VALUES('release-mention','release-story','fixture','fixture','fixture')""")
        check(
            "news_delivery_checks",
            count_edges("DELIVERED_IN", "daily_briefings", "release-brief") == 1,
        )
        check(
            "news_delivery_checks",
            count_edges("DELIVERED_STORY", "news_story_clusters", "release-story") == 1,
        )
        cur.execute(
            "UPDATE news_story_mentions SET cluster_id='release-other-story' WHERE mention_id='release-mention'"
        )
        check(
            "news_delivery_checks",
            count_edges("STORY_MENTION", "news_story_clusters", "release-story") == 0,
        )
        check(
            "news_delivery_checks",
            count_edges("STORY_MENTION", "news_story_clusters", "release-other-story") == 1,
        )
        graph_projects.bind(cur, OTHER)
        check(
            "news_delivery_checks",
            count_edges("DELIVERED_STORY", "news_story_clusters", "release-story") == 0,
        )
        graph_projects.bind(cur, OWNER)
        cur.execute(
            "INSERT INTO events(id,start_date,title) VALUES('release-other-event',now(),'fixture')"
        )
        cur.execute("INSERT INTO places(place_id,name) VALUES('release-other-place','fixture')")
        for place in ("release-place", "release-other-place"):
            cur.execute("SELECT graph_set_venue('release-event',%s)", (place,))
            cur.execute("SELECT place_id FROM graph_event_records WHERE id='release-event'")
            check("venue_checks", cur.fetchone()["place_id"] == place)
        cur.execute("SELECT graph_set_venue('release-event',NULL)")
        cur.execute("SELECT place_id FROM graph_event_records WHERE id='release-event'")
        check("venue_checks", cur.fetchone()["place_id"] is None)
        for event in ("release-event", "release-other-event"):
            cur.execute(
                "SELECT graph_event_photo(%s,'release-asset','{}',ARRAY['release-child'],true)",
                (event,),
            )
        cur.execute(
            "SELECT graph_event_photo('release-event','release-asset','{}','{}',false) AS removed"
        )
        check("photo_checks", cur.fetchone()["removed"])
        cur.execute(
            "SELECT event_id FROM graph_event_photo_contacts WHERE immich_asset_id='release-asset'"
        )
        check("photo_checks", [r["event_id"] for r in cur.fetchall()] == ["release-other-event"])
        cur.execute("SELECT graph_set_venue('release-other-event','release-other-place')")
        cur.execute("SELECT graph_change_association('EVENT_CONTACT','release-other-event','release-child',true,'{}')")
        cur.execute("""UPDATE events SET raw='{"transcript":"synthetic transcript","action_items":[{"task":"Review the notes"}]}'
            WHERE id='release-other-event'""")
        conn.commit()
    app = FastAPI()
    app.include_router(create_events_router())
    app.dependency_overrides[get_current_user] = lambda: {"email": OWNER}
    client = TestClient(app)
    response = client.get("/mobile/events/release-other-event")
    check("event_detail_checks", response.status_code == 200)
    detail = response.json()
    check("event_detail_checks", detail["place"]["place_id"] == "release-other-place")
    check("event_detail_checks", detail["people"] == [{"contact_id": "release-child", "display_name": "Child"}])
    check("event_detail_checks", detail["photos"][0]["tagged_contacts"] == detail["people"])
    check("event_detail_checks", detail["raw"]["transcript"] == "synthetic transcript" and
          detail["action_items"][0]["task"] == "Review the notes")
    check("event_detail_checks", client.get("/mobile/events/missing-fixture-event").status_code == 404)


def exercise_claims():
    from unittest.mock import patch
    from uuid import uuid4

    from psycopg.errors import CheckViolation

    import db
    import graph_knowledge as claims
    import graph_projects
    import intelligence
    import knowledge
    from messaging_archive import set_connection
    from messaging_normalization import Provider
    from prompts.context import get_knowledge_context

    account = set_connection(OWNER, True, Provider.TELEGRAM)
    with db.get_conn() as conn, conn.cursor() as cur:
        graph_projects.bind(cur, OWNER)
        cur.execute("""SELECT source_id FROM intelligence_sources WHERE kind='event' AND entity_id='release-event'
                       ORDER BY source_id DESC LIMIT 1""")
        evidence = [{"source_id": cur.fetchone()["source_id"], "quote": "fixture"}]
        concept = "entity:release-engine"
        fact = {
            "subject_ref": concept,
            "predicate": "engine",
            "status": "current",
            "statement": "Fixture engine",
            "related_subjects": ["project:release-project-first"],
            "evidence": evidence,
            "entity_records": [
                {"entity_ref": concept, "kind": "software", "label": "Fixture engine"}
            ],
        }
        check("claim_checks", intelligence._save_knowledge(cur, OWNER, fact) == "facts_created")
        check("claim_checks", intelligence._save_knowledge(cur, OWNER, fact) == "facts_supported")
        second = {**fact, "predicate": "render", "statement": "Fixture renderer"}
        intelligence._save_knowledge(cur, OWNER, second)

        def pin(pred):
            cur.execute(
                "SELECT assertion_id,graph_version FROM graph_knowledge_items WHERE predicate=%s AND user_email=%s",
                (pred, OWNER),
            )
            return tuple(cur.fetchone().values())

        first, derived = pin("engine"), pin("render")
        cur.execute(
            "SELECT count(*) AS n FROM graph_knowledge_subjects WHERE knowledge_id=%s",
            (intelligence.key(OWNER, concept, "engine"),),
        )
        check("claim_checks", cur.fetchone()["n"] == 2)
        cur.execute(
            "INSERT INTO graph_version_inputs VALUES(%s,%s,%s,%s,'premise')", (*derived, *first)
        )
        try:
            with conn.transaction():
                cur.execute(
                    "INSERT INTO graph_version_inputs VALUES(%s,%s,%s,%s,'premise')",
                    (*first, *derived),
                )
        except CheckViolation:
            check("premise_checks", True)
        else:
            raise AssertionError("cycle accepted")
        fields = {**fact, "statement": "Corrected fixture engine"}
        check("claim_checks", intelligence._save_knowledge(cur, OWNER, fields) == "facts_updated")
        cur.execute(
            "SELECT count(*) AS n FROM graph_knowledge_items WHERE assertion_id=%s", (derived[0],)
        )
        check("premise_checks", cur.fetchone()["n"] == 0)
        cur.execute("SELECT premises,citations FROM graph_explain(%s,%s)", derived)
        why = cur.fetchone()
        check(
            "premise_checks",
            why["premises"][0]["version"] == first[1]
            and why["citations"][0]["passage"]["quote"] == "fixture",
        )
        graph_projects.bind(cur, OTHER)
        cur.execute("SELECT graph_resolve_subject(%s) AS id", (concept,))
        check("concept_scope_checks", cur.fetchone()["id"] is None)
        claims.label(cur, OTHER, concept, "software", "Different fixture label")
        cur.execute(
            "SELECT count(*) AS n FROM graph_knowledge_items WHERE assertion_id=%s", (first[0],)
        )
        check("concept_scope_checks", cur.fetchone()["n"] == 0)
        claims.label(cur, OWNER, concept, "software", "Violet", rename=True)
        current_id, current_version = pin("engine")
        cur.execute(
            "UPDATE graph_claim_keys SET embedding=ARRAY[1.0,0.0],embedding_version=%s WHERE assertion_id=%s",
            (current_version, current_id),
        )
        check("contact_knowledge_search_checks", intelligence._save_knowledge(cur, OWNER, {
            **fact,
            "subject_ref": "contact:release-child",
            "predicate": "occupation",
            "statement": "Fixture ceramicist",
            "related_subjects": [],
            "entity_records": [],
        }) == "facts_created")
        cur.execute("""UPDATE graph_claim_keys k SET embedding=ARRAY[0.0,1.0],embedding_version=v.graph_version
            FROM graph_claim_rows v WHERE k.knowledge_id=v.knowledge_id
              AND v.user_email=%s AND v.subject_ref='contact:release-child' AND v.predicate='occupation'""",
            (OWNER,),
        )
        cur.execute("""INSERT INTO messaging_identities(identity_id,account_id,external_id)
            VALUES('release-lookup-identity',%s,'fixture')""", (account["account_id"],))
        cur.execute("SELECT graph_link_identity('release-lookup-identity','release-child','manual')")
        check("contact_knowledge_search_checks", intelligence._save_knowledge(cur, OWNER, {
            **fact,
            "subject_ref": "identity:release-lookup-identity",
            "predicate": "occupation",
            "statement": "Fixture silversmith",
            "related_subjects": [],
            "entity_records": [],
        }) == "facts_created")
        conn.commit()

        check("concept_scope_checks", any(
            row["entity_ref"] == concept and row["label"] == "Violet"
            for row in knowledge.entities_for(OWNER, query="Violet")
        ))
        check("concept_scope_checks", not any(
            row["entity_ref"] == concept for row in knowledge.entities_for(OTHER, query="Violet")
        ))

        # A summary can still depend on a superseded premise via its rendered pin.
        graph_projects.bind(cur, OWNER)
        contact = "contact:release-child"
        cur.execute("""UPDATE knowledge_summaries SET rendered_version=version,summary='fixture'
            WHERE user_email=%s AND subject_ref IN (%s,%s)""", (OWNER, concept, contact))
        cur.execute("""INSERT INTO graph_summary_pins
            SELECT user_email,subject_node,version,%s,%s FROM knowledge_summaries
            WHERE user_email=%s AND subject_ref=%s""", (*derived, OWNER, concept))
        cur.execute("""INSERT INTO graph_summary_pins
            SELECT q.user_email,q.subject_node,q.version,k.assertion_id,k.graph_version
            FROM knowledge_summaries q JOIN graph_claim_rows k USING(user_email,subject_ref)
            WHERE q.user_email=%s AND q.subject_ref=%s AND k.predicate='occupation'""", (OWNER, contact))
        # Replaying a committed delivery after a fresh read must not dirty
        # that publication. A claim about the same entity is also insufficient
        # if the pinned claim does not depend on it.
        cur.execute("SAVEPOINT replay_checks")
        cur.execute("""UPDATE knowledge_summaries SET basis_snapshot=pg_current_snapshot()
                       WHERE user_email=%s AND subject_ref=%s""", (OWNER, concept))
        for claim in (first[0], derived[0]):
            if claim == derived[0]:
                cur.execute("""UPDATE graph_summary_pins p SET assertion_id=%s,version=%s
                               WHERE assertion_id=%s AND user_email=%s""", (current_id, current_version, derived[0], OWNER))
                cur.execute("""UPDATE knowledge_summaries SET basis_snapshot=NULL
                               WHERE user_email=%s AND subject_ref=%s""", (OWNER, concept))
            replay_token = uuid4()
            cur.execute("""UPDATE graph_change_deliveries SET lease_token=%s,lease_until=now()+interval '30 seconds'
                           WHERE consumer='summary_invalidation' AND change_id=(
                             SELECT max(change_id) FROM graph_changes WHERE assertion_id=%s AND change_kind='claim_changed')
                           RETURNING change_id""", (replay_token, claim))
            replay = cur.fetchone()["change_id"]
            cur.execute("SELECT graph_apply_summary_change(%s,%s) AS affected", (replay, replay_token))
            check("summary_invalidation_checks", cur.fetchone()["affected"] == 0)
        cur.execute("ROLLBACK TO SAVEPOINT replay_checks")
        # A newer correction must still invalidate a dependent's summary.
        cur.execute("SAVEPOINT correction_check")
        token = uuid4()
        cur.execute("""UPDATE graph_change_deliveries SET lease_token=%s,lease_until=now()+interval '30 seconds'
                       WHERE consumer='summary_invalidation' AND change_id=(
                         SELECT max(change_id) FROM graph_changes WHERE assertion_id=%s AND change_kind='claim_changed')
                       RETURNING change_id""", (token, first[0]))
        delivery = cur.fetchone()["change_id"]
        cur.execute("SELECT graph_apply_summary_change(%s,%s) AS affected", (delivery, token))
        check("summary_invalidation_checks", cur.fetchone()["affected"] == 1)
        cur.execute("ROLLBACK TO SAVEPOINT correction_check")
        cur.execute("""INSERT INTO graph_changes(actor_scope,subject_id,change_kind,changed_at)
            SELECT scope_id,node_id,'access_changed',now() FROM graph_nodes WHERE node_id=%s
            RETURNING change_id""", (first[0],))
        delivery = cur.fetchone()["change_id"]
        token = uuid4()
        cur.execute("""UPDATE graph_change_deliveries SET lease_token=%s,lease_until=now()+interval '30 seconds'
            WHERE consumer='summary_invalidation' AND change_id=%s""", (token, delivery))
        cur.execute("SELECT graph_invalidate_summaries(%s,%s) AS applied", (delivery, uuid4()))
        check("summary_invalidation_checks", not cur.fetchone()["applied"])
        cur.execute("SELECT graph_invalidate_summaries(%s,%s) AS applied", (delivery, token))
        check("summary_invalidation_checks", cur.fetchone()["applied"])
        cur.execute("""SELECT subject_ref,summary FROM knowledge_summaries
            WHERE user_email=%s AND subject_ref IN (%s,%s)""", (OWNER, concept, contact))
        check("summary_invalidation_checks", {row["subject_ref"]: row["summary"] for row in cur} == {
            concept: None, contact: "fixture",
        })
        cur.execute("SELECT graph_invalidate_summaries(%s,%s) AS applied", (delivery, token))
        check("summary_invalidation_checks", not cur.fetchone()["applied"])
        conn.rollback()

    with patch.object(knowledge, "vector_for", return_value=None):
        lexical = knowledge.list_items(OWNER, query="corrected", subject=concept)
        matching_label = knowledge.list_items(OWNER, query="violet")
        denied = knowledge.list_items(OTHER, query="corrected")
        check("claim_search_checks", [row["assertion_id"] for row in lexical] == [first[0]])
        check("claim_search_checks", [row["assertion_id"] for row in matching_label] == [first[0]])
        check("claim_search_checks", not denied)
        with db.bounded_graph_reads():
            excerpts = get_knowledge_context(OWNER, "What do I know about Violet?", limit=1)
            check("claim_search_checks", "Corrected fixture engine" in (excerpts or ""))
            check("claim_search_checks", not get_knowledge_context(OTHER, "Violet", limit=1))
    with patch.object(knowledge, "vector_for", return_value=(1.0, 0.0)):
        semantic = knowledge.list_items(OWNER, query="ultramarine")
        check("claim_search_checks", [row["assertion_id"] for row in semantic] == [first[0]])
        check(
            "contact_knowledge_search_checks",
            list(knowledge.contact_matches(OWNER, "ceramicist", limit=1)) == ["release-child"],
        )
        check(
            "contact_knowledge_search_checks",
            list(knowledge.contact_matches(OWNER, "silversmith", limit=1)) == ["release-child"],
        )
    with patch.object(knowledge, "vector_for", return_value=(0.0, 1.0)):
        check(
            "contact_knowledge_search_checks",
            list(knowledge.contact_matches(OWNER, "pottery specialist", limit=1)) == ["release-child"],
        )
        check("contact_knowledge_search_checks", not knowledge.contact_matches(OTHER, "pottery specialist"))
    check("briefing_knowledge_checks", any(
        row["statement"] == "Corrected fixture engine" and row["project_title"] == "release-project-first"
        for row in intelligence.briefing_digest(OWNER)["knowledge"]
    ))
    check("briefing_knowledge_checks", not intelligence.briefing_digest(OTHER)["knowledge"])


def exercise_delivery():
    import db
    import graph_projects

    # Hold the lower sequence uncommitted while a later transaction is consumed.
    # This catches workers that skip a late commit after advancing a high-water mark.
    from messaging_archive import set_connection
    from messaging_normalization import Provider

    account = set_connection(OWNER, True, Provider.WHATSAPP)
    with db.get_conn() as conn:
        for ident in ("lower", "higher"):
            conn.execute(
                """INSERT INTO messaging_conversations(conversation_id,account_id,external_id,kind)
                VALUES(%s,%s,%s,'direct')""",
                ("release-order-" + ident, account["account_id"], ident),
            )
        conn.commit()

    def emit(conn, suffix):
        conn.execute("SET LOCAL lock_timeout='3s'")
        return (
            conn.execute(
                """UPDATE messaging_conversations SET analysis_excluded=NOT analysis_excluded
            WHERE conversation_id=%s RETURNING conversation_id""",
                ("release-order-" + suffix,),
            ).fetchone()
            and conn.execute(
                """SELECT max(change_id) AS id FROM graph_changes WHERE transaction_id=pg_current_xact_id() AND change_kind='message_access'"""
            ).fetchone()["id"]
        )

    def consume(conn, actor):
        with conn.cursor() as cur:
            graph_projects.bind(cur, actor)
            cur.execute("SELECT graph_dispatch_wait_changes(100) AS n")
            return cur.fetchone()["n"]

    with db.get_conn() as earlier, db.get_conn() as later, db.get_conn() as worker:
        low = emit(earlier, "lower")
        high = emit(later, "higher")
        later.commit()
        check("delivery_checks", high > low and consume(worker, OTHER) == 0)
        check("delivery_checks", consume(worker, OWNER) == 1)
        worker.rollback()
        check("delivery_checks", consume(worker, OWNER) == 1)
        worker.commit()
        earlier.commit()
        check("delivery_checks", consume(worker, OWNER) == 1)
        worker.commit()
        check("delivery_checks", consume(worker, OWNER) == 0)
        emit(later, "higher")
        later.rollback()
        check("delivery_checks", consume(worker, OWNER) == 0)


def exercise_private_challenge():
    import db
    import graph_projects

    with db.get_conn() as conn, conn.cursor() as cur:
        graph_projects.bind(cur, OWNER)
        cur.execute("""SELECT basis_id,basis_version FROM graph_readable_binary WHERE predicate='PARENT_OF'
            AND basis_id=(SELECT basis_id FROM graph_contact_relationships WHERE relationship_id='fixture-family')""")
        base = tuple(cur.fetchone().values())
        cur.execute(
            "SELECT assertion_id,graph_version FROM graph_knowledge_items WHERE predicate='engine'"
        )
        challenge = tuple(cur.fetchone().values())
        cur.execute("SELECT graph_packet_manifest(ARRAY[%s]::bigint[]) AS proof", (base[0],))
        old = cur.fetchone()["proof"]
        from psycopg.types.json import Jsonb

        cur.execute(
            "INSERT INTO graph_version_inputs VALUES(%s,%s,%s,%s,'contradicts')",
            (*challenge, *base),
        )

        def visible():
            cur.execute(
                "SELECT EXISTS(SELECT FROM graph_readable_binary WHERE basis_id=%s) AS yes",
                (base[0],),
            )
            return cur.fetchone()["yes"]

        check("scoped_conflict_checks", not visible())
        cur.execute(
            "SELECT graph_validate_packet(ARRAY[%s]::bigint[],%s) AS ok", (base[0], Jsonb(old))
        )
        check("scoped_conflict_checks", not cur.fetchone()["ok"])
        cur.execute("SELECT status FROM graph_explain(%s,%s)", base)
        check("scoped_conflict_checks", cur.fetchone()["status"] == "accepted")
        graph_projects.bind(cur, OTHER)
        check("scoped_conflict_checks", not visible())
        cur.execute("SELECT status FROM graph_explain(%s,%s)", challenge)
        check("scoped_conflict_checks", cur.fetchone() is None)
        conn.rollback()


def exercise_erasure_and_embedded_references():
    from fastapi import HTTPException
    from psycopg.types.json import Jsonb

    import db
    import graph_projects
    import intelligence
    from daily_briefings import get_daily_briefing
    from routes.knowledge import create_knowledge_router

    erase = next(
        route.endpoint for route in create_knowledge_router().routes if route.name == "erase"
    )
    marker = "synthetic erasure rehearsal"
    with db.get_conn() as conn, conn.cursor() as cur:
        graph_projects.bind(cur, OWNER)
        cur.execute(
            "INSERT INTO conversation_threads(id,user_email) VALUES('erase-thread',%s)", (OWNER,)
        )
        cur.execute(
            """INSERT INTO conversation_messages(thread_id,role,content) VALUES
          ('erase-thread','user',%s),('erase-thread','assistant',%s),('erase-thread','user','independent')
          RETURNING message_id""",
            (marker, marker),
        )
        question, answer, unrelated = [row["message_id"] for row in cur.fetchall()]
        workspace = {
            "goal_message_id": question,
            "last_user_message_id": unrelated,
            "notes": [{"message_id": question, "offset": 0, "length": 10}],
            "pending": [marker],
            "references": [{"entity_type": "project", "entity_id": "release-project-first"}],
        }
        cur.execute("SELECT graph_write_workspace('erase-thread',%s)", (Jsonb(workspace),))
        cur.execute("""SELECT active_workspace,graph_read_workspace(id,active_workspace) AS rendered
          FROM conversation_threads WHERE id='erase-thread'""")
        row = cur.fetchone()
        check(
            "embedded_reference_checks",
            row["active_workspace"]["goal_message_id"] is None and row["rendered"] == workspace,
        )
        graph_projects.bind(cur, OTHER)
        cur.execute("SELECT graph_read_workspace('erase-thread','{}') AS rendered")
        check("embedded_reference_checks", cur.fetchone()["rendered"] == {})
        graph_projects.bind(cur, OWNER)
        cur.execute(
            """SELECT n.node_id,s.source_id FROM graph_node_origins o JOIN graph_nodes n USING(node_id)
          JOIN intelligence_sources s ON s.entity_id=o.row_key->>0 AND s.kind='chat' AND s.owner_email=%s
          WHERE o.relation='conversation_messages' AND o.row_key=jsonb_build_array(%s::text)""",
            (OWNER, str(question)),
        )
        pinned = cur.fetchone()
        cur.execute(
            """INSERT INTO daily_briefings(briefing_id,user_email,briefing_date,timezone,markdown,summary)
          VALUES('erase-brief',%s,'2080-08-03','UTC',%s,%s)""",
            (OWNER, marker, marker),
        )
        fact = {
            "subject_ref": "general",
            "predicate": "erase-fixture",
            "statement": marker,
            "status": "current",
            "evidence": [{"source_id": pinned["source_id"], "quote": marker}],
        }
        cur.execute(
            """SELECT count(*) AS n FROM graph_node_origins o JOIN graph_nodes n USING(node_id)
             WHERE o.relation='intelligence_sources' AND o.row_key=jsonb_build_array(%s::text)
             AND n.current_eligible AND graph_can_read_nodes(ARRAY[n.node_id])""",
            (str(pinned["source_id"]),),
        )
        check("erasure_seed_read_checks", cur.fetchone()["n"] == 1)
        check(
            "erasure_rehearsal_checks",
            intelligence._save_knowledge(cur, OWNER, fact) == "facts_created",
        )
        cur.execute("""SELECT assertion_id,graph_version FROM graph_knowledge_items
          WHERE predicate='erase-fixture'""")
        original = tuple(cur.fetchone().values())
        cur.execute(
            """INSERT INTO graph_proposals(proposal_id,user_email,kind,dedupe_key,payload,reason,evidence)
            VALUES('erase-proposal',%s,'task', 'erase-fixture',%s,%s,%s)""",
            (
                OWNER,
                Jsonb({"project_id": "release-project-first", "statement": marker}),
                marker,
                Jsonb(fact["evidence"]),
            ),
        )
        cur.execute("""SELECT p.payload AS stored,g.payload AS projected FROM intelligence_proposals p
          JOIN graph_proposals g USING(proposal_id) WHERE p.proposal_id='erase-proposal'""")
        proposal = cur.fetchone()
        check(
            "embedded_reference_checks",
            proposal["stored"]["project_id"] is None
            and proposal["projected"]["project_id"] == "release-project-first",
        )
        conn.commit()
    try:
        erase(pinned["node_id"], {"email": OTHER})
    except HTTPException as error:
        check("erasure_permission_checks", error.status_code == 404)
    else:
        raise AssertionError("Another owner erased the message")
    result = erase(pinned["node_id"], {"email": OWNER})
    check("erasure_rehearsal_checks", result == {"status": "held_for_review", "held_outputs": 3})
    check(
        "erasure_rehearsal_checks",
        erase(pinned["node_id"], {"email": OWNER})["status"] == "already_erased",
    )
    check(
        "erasure_rehearsal_checks",
        get_daily_briefing(user_email=OWNER, briefing_date=date(2080, 8, 3), timezone="UTC")
        is None,
    )
    with db.get_conn() as conn, conn.cursor() as cur:
        graph_projects.bind(cur, OWNER)
        cur.execute(
            "SELECT message_id FROM graph_conversation_messages WHERE message_id=ANY(%s)",
            ([question, answer, unrelated],),
        )
        check("erasure_rehearsal_checks", [r["message_id"] for r in cur.fetchall()] == [unrelated])
        cur.execute(
            "SELECT 1 FROM intelligence_sources WHERE kind='chat' AND entity_id=%s",
            (str(question),),
        )
        check("erasure_rehearsal_checks", cur.fetchone() is None)
        cur.execute("SELECT * FROM graph_explain(%s,%s)", original)
        check("erasure_rehearsal_checks", cur.fetchone() is None)
        cur.execute(
            "SELECT passage FROM graph_citations WHERE (assertion_id,version)=(%s,%s)", original
        )
        check("erasure_rehearsal_checks", cur.fetchone()["passage"] == {})
        cur.execute("SELECT 1 FROM graph_proposals WHERE proposal_id='erase-proposal'")
        check("erasure_rehearsal_checks", cur.fetchone() is None)
        cur.execute("""SELECT active_workspace,graph_read_workspace(id,active_workspace) AS rendered
           FROM conversation_threads WHERE id='erase-thread'""")
        workspace_now = cur.fetchone()
        check(
            "erasure_rehearsal_checks",
            workspace_now["rendered"] == {}
            and workspace_now["active_workspace"]["pending"] == [marker],
        )
        check(
            "erasure_rehearsal_checks",
            intelligence._save_knowledge(cur, OWNER, fact) == "facts_protected",
        )
        cur.execute(
            """SELECT graph_review_output_hold(o.node_id,%s,'discard') AS reviewed FROM graph_node_origins o
          WHERE o.relation='conversation_threads' AND o.row_key='["erase-thread"]'""",
            (pinned["node_id"],),
        )
        check("erasure_review_checks", cur.fetchone()["reviewed"])
        cur.execute("SELECT active_workspace FROM conversation_threads WHERE id='erase-thread'")
        check("erasure_review_checks", cur.fetchone()["active_workspace"] == {})
        cur.execute(
            "SELECT content FROM graph_conversation_messages WHERE message_id=%s", (unrelated,)
        )
        check("erasure_review_checks", cur.fetchone()["content"] == "independent")
        conn.commit()


def exercise_single_owner_contact_erasure():
    from psycopg.errors import InsufficientPrivilege, ObjectNotInPrerequisiteState
    from psycopg.types.json import Jsonb

    import db
    import graph_contacts
    import graph_projects
    import intelligence

    marker = "synthetic erased contact"
    with db.get_conn() as conn, conn.cursor() as cur:
        graph_projects.bind(cur, OWNER)
        cur.execute(
            """INSERT INTO contacts(contact_id,display_name,comments,external_id)
            VALUES('erase-shared-contact','fixture',%s,'erasure-fixture-provider')""",
            (marker,),
        )
        graph_contacts.write(
            cur,
            "affected-colleague",
            "erase-shared-contact",
            "release-child",
            "coworker",
            "coworker",
        )
        cur.execute("""SELECT node_id FROM graph_node_origins WHERE relation='contacts'
          AND row_key='["erase-shared-contact"]'""")
        node = cur.fetchone()["node_id"]
        cur.execute("""SELECT source_id FROM intelligence_sources
          WHERE kind='contact_note' AND entity_id='erase-shared-contact' ORDER BY source_id DESC LIMIT 1""")
        source = cur.fetchone()["source_id"]
        fact = {
            "subject_ref": "contact:erase-shared-contact",
            "predicate": "erase-contact-note",
            "statement": marker,
            "status": "current",
            "evidence": [{"source_id": source, "quote": marker}],
        }
        check(
            "contact_erasure_checks",
            intelligence._save_knowledge(cur, OWNER, fact) == "facts_created",
        )
        cur.execute(
            "SELECT assertion_id,graph_version FROM graph_knowledge_items WHERE predicate='erase-contact-note'"
        )
        pin = tuple(cur.fetchone().values())
        cur.execute("SELECT graph_packet_manifest(ARRAY[%s]::bigint[]) AS proof", (pin[0],))
        proof = cur.fetchone()["proof"]
        try:
            with conn.transaction():
                cur.execute("SELECT graph_explicit_erase(%s)", (node,))
        except InsufficientPrivilege:
            check("contact_erasure_permission_checks", True)
        else:
            raise AssertionError("Owner-scoped endpoint accepted the operator-only action")
        cur.execute("RESET ROLE")
        try:
            with conn.transaction():
                cur.execute("SELECT graph_operator_erase_contact(%s,%s)", (node, OTHER))
        except InsufficientPrivilege:
            check("contact_erasure_permission_checks", True)
        else:
            raise AssertionError("Operator command crossed an owner boundary")
        try:
            with conn.transaction():
                cur.execute(
                    "INSERT INTO todos(todo_id,description,analysis_owner) VALUES('erase-assigned-task','fixture',%s)",
                    (OWNER,),
                )
                cur.execute(
                    """SELECT graph_assign_task(o.node_id,%s,NULL,NULL,true,'fixture','[]')
                   FROM graph_node_origins o WHERE o.relation='todos' AND o.row_key='["erase-assigned-task"]'""",
                    (node,),
                )
                cur.execute("SELECT graph_operator_erase_contact(%s,%s)", (node, OWNER))
        except ObjectNotInPrerequisiteState:
            check("contact_task_preservation_checks", True)
        else:
            raise AssertionError("Erasure removed a live task assignment")
        cur.execute("SELECT graph_operator_erase_contact(%s,%s) AS receipt", (node, OWNER))
        check(
            "contact_erasure_checks",
            cur.fetchone()["receipt"]["status"] in ("erased", "held_for_review"),
        )
        cur.execute("SELECT count(*) AS n FROM contacts WHERE contact_id='erase-shared-contact'")
        check("contact_erasure_checks", cur.fetchone()["n"] == 0)
        cur.execute(
            "SELECT count(*) AS n FROM intelligence_sources WHERE kind='contact_note' AND entity_id='erase-shared-contact'"
        )
        check("contact_erasure_checks", cur.fetchone()["n"] == 0)
        cur.execute(
            "SELECT graph_validate_packet(ARRAY[%s]::bigint[],%s) AS allowed",
            (pin[0], Jsonb(proof)),
        )
        check("contact_erasure_checks", not cur.fetchone()["allowed"])
        cur.execute("SELECT * FROM graph_explain(%s,%s)", pin)
        check("contact_erasure_checks", cur.fetchone() is None)
        cur.execute("""SELECT relationship_id FROM graph_contact_relationships
          WHERE relationship_id IN ('fixture-family','affected-colleague')""")
        check(
            "contact_erasure_checks",
            [r["relationship_id"] for r in cur.fetchall()] == ["fixture-family"],
        )
        cur.execute("SELECT graph_operator_erase_contact(%s,%s) AS receipt", (node, OWNER))
        check("contact_erasure_checks", cur.fetchone()["receipt"]["status"] == "already_erased")
        for native_id, provider_id in (
            ("erase-shared-contact", "different-fixture-provider"),
            ("different-fixture-contact", "erasure-fixture-provider"),
        ):
            try:
                with conn.transaction():
                    cur.execute(
                        "INSERT INTO contacts(contact_id,display_name,external_id) VALUES(%s,'fixture',%s)",
                        (native_id, provider_id),
                    )
            except ObjectNotInPrerequisiteState:
                check("contact_reimport_checks", True)
            else:
                raise AssertionError("Erased contact was reimported")
        conn.commit()


def exercise_delivery_recovery():
    """An abandoned lease and an obsolete acknowledgment cannot lose an effect."""
    from uuid import uuid4

    import db

    with db.get_conn() as conn:
        with conn.cursor() as cur:
            cur.execute(
                "INSERT INTO graph_change_consumers VALUES('fixture_recovery',ARRAY['message_access'])"
            )
            cur.execute("""INSERT INTO graph_change_deliveries(consumer,change_id)
                SELECT 'fixture_recovery',max(change_id) FROM graph_changes WHERE change_kind='message_access'
                RETURNING change_id""")
            delivery = cur.fetchone()["change_id"]
            first, next_token = uuid4(), uuid4()

            def claim(token):
                cur.execute(
                    "SELECT change_id FROM graph_claim_deliveries('fixture_recovery',1,%s,30)",
                    (token,),
                )
                return [r["change_id"] for r in cur.fetchall()]

            def ack(token):
                cur.execute(
                    "SELECT graph_finish_delivery('fixture_recovery',%s,%s,true) AS ok",
                    (delivery, token),
                )
                return cur.fetchone()["ok"]

            check("lease_checks", claim(first) == [delivery] and claim(next_token) == [])
            conn.commit()
            cur.execute(
                "UPDATE graph_change_deliveries SET lease_until=now()-interval '1 second' WHERE consumer='fixture_recovery'"
            )
            check("lease_checks", claim(next_token) == [delivery] and not ack(first))
            check("lease_checks", ack(next_token))
            conn.rollback()
            cur.execute(
                "UPDATE graph_change_deliveries SET lease_until=now()-interval '1 second' WHERE consumer='fixture_recovery'"
            )
            check("lease_checks", claim(next_token) == [delivery] and ack(next_token))
            conn.commit()
            check("lease_checks", claim(first) == [] and not ack(next_token))


def exercise_merge_history():
    import db
    import graph_contacts
    import graph_projects

    with db.get_conn() as conn, conn.cursor() as cur:
        graph_projects.bind(cur, OWNER)
        for key in ("ancestor", "middle", "survivor", "relative"):
            cur.execute(
                "INSERT INTO contacts(contact_id,display_name) VALUES(%s,'fixture')",
                ("merge-" + key,),
            )
        graph_contacts.write(
            cur, "merge-episode", "merge-ancestor", "merge-relative", "coworker", "coworker"
        )
        cur.execute(
            "SELECT basis_id FROM graph_contact_relationships WHERE relationship_id='merge-episode'"
        )
        basis = cur.fetchone()["basis_id"]
        cur.execute("SELECT clock_timestamp() AS stamp")
        before = cur.fetchone()["stamp"]
        for prior, successor in (("ancestor", "middle"), ("middle", "survivor")):
            cur.execute(
                "SELECT graph_record_contact_merge(%s,%s)", ("merge-" + prior, "merge-" + successor)
            )

        def matches(origin, known):
            cur.execute(
                """SELECT count(*) AS n FROM graph_edges_at(
                (SELECT node_id FROM graph_node_origins WHERE relation='contacts' AND row_key=jsonb_build_array(%s::text)),%s,
                coalesce(%s,clock_timestamp())) WHERE basis_id=%s""",
                ("merge-" + origin, before, known, basis),
            )
            return cur.fetchone()["n"]

        check(
            "merge_history_checks",
            matches("survivor", before) == 0 and matches("ancestor", before) == 1,
        )
        check(
            "merge_history_checks",
            matches("survivor", None) == 1 and matches("ancestor", None) == 1,
        )
        cur.execute("""UPDATE graph_nodes SET erased_at=clock_timestamp() WHERE node_id=(
             SELECT node_id FROM graph_node_origins WHERE relation='contacts' AND row_key='["merge-middle"]')""")
        check("merge_history_checks", matches("survivor", None) == 0)
        conn.rollback()


def exercise_read_role():
    """Run the actual entrypoints as an internal role without raw table or writer rights."""
    from uuid import uuid4

    from psycopg import sql
    from psycopg.errors import InsufficientPrivilege

    import db

    role = sql.Identifier("fixture_graph_reader_" + uuid4().hex)
    namespace = sql.Identifier(db.GRAPH_TASK_SCHEMA)
    with db.get_conn() as conn, conn.cursor() as cur:
        cur.execute(
            "SELECT node_id FROM graph_node_origins WHERE relation='intelligence_projects' AND row_key='[\"release-project-first\"]'"
        )
        node = cur.fetchone()["node_id"]
        cur.execute(sql.SQL("CREATE ROLE {} NOLOGIN").format(role))
        cur.execute(sql.SQL("GRANT USAGE ON SCHEMA {} TO {}").format(namespace, role))
        for signature in (
            "graph_read_node(text,bigint)",
            "graph_neighbors(bigint,bigint[],text[],integer)",
        ):
            cur.execute(
                sql.SQL("GRANT EXECUTE ON FUNCTION {}.{} TO {}").format(
                    namespace, sql.SQL(signature), role
                )
            )
        cur.execute(sql.SQL("SET LOCAL ROLE {}").format(role))
        cur.execute("SELECT set_config('brain.graph_viewer',%s,true)", (OWNER,))
        cur.execute("SELECT graph_read_node('project',%s) AS id", (node,))
        check("reader_role_checks", cur.fetchone()["id"] == node)
        cur.execute(
            "SELECT count(*) AS n FROM graph_neighbors(%s,ARRAY[%s]::bigint[],ARRAY['IN_PROJECT'],4)",
            (node, node),
        )
        check("reader_role_checks", cur.fetchone()["n"] > 0)
        cur.execute("SELECT set_config('brain.graph_viewer',%s,true)", (OTHER,))
        cur.execute("SELECT graph_read_node('project',%s) AS id", (node,))
        check("reader_role_checks", cur.fetchone()["id"] is None)
        for query in ("SELECT node_id FROM graph_nodes LIMIT 0", "SELECT graph_task_actor()"):
            try:
                with conn.transaction():
                    cur.execute(query)
            except InsufficientPrivilege:
                check("reader_role_checks", True)
            else:
                raise AssertionError("excess read role privileges")
        conn.rollback()


def run(recover, empty=False, rebuild=False):
    with local_rehearsal("graph_release_fixture_", (OWNER, OTHER), empty=empty) as (params, target):
        if empty:
            from graph_clean_install import install

            counts.update(install(params, target))
        elif rebuild:
            from graph_clean_install import rebuild as rebuild_baseline

            counts.update(rebuild_baseline(params, target))
        setup(params, target)
        with psycopg.connect(**params, dbname=target) as conn:
            conn.execute("SET LOCAL search_path=graph_core_rehearsal,brain,pg_catalog")
            counts["legacy_project_memberships"] = conn.execute(
                "SELECT count(*) FROM project_members"
            ).fetchone()[0]
            conn.execute((BACKEND / "graph_cutover/graph_saved_waits.sql").read_text())
            conn.execute((BACKEND / "graph_cutover/graph_delivery.sql").read_text())
            conn.execute("SAVEPOINT old_schema")
            conn.execute((BACKEND / "graph_cutover/retire_project_storage.sql").read_text())
            conn.execute((BACKEND / "graph_cutover/retire_knowledge.sql").read_text())
            conn.execute((BACKEND / "graph_cutover/retire_proposal_evidence.sql").read_text())
            conn.execute("ROLLBACK TO old_schema")
            check(
                "pre_open_rollback_checks",
                conn.execute("SELECT count(*) FROM project_members").fetchone()[0]
                == counts["legacy_project_memberships"],
            )
            conn.execute((BACKEND / "graph_cutover/retire_project_storage.sql").read_text())
            conn.execute((BACKEND / "graph_cutover/retire_knowledge.sql").read_text())
            conn.execute((BACKEND / "graph_cutover/retire_proposal_evidence.sql").read_text())
            check(
                "legacy_storage_checks",
                conn.execute(
                    "SELECT to_regclass('events_with_places') IS NULL AND to_regclass('project_members') IS NULL AND to_regclass('project_record_catalog') IS NULL AND to_regclass('project_record_links') IS NULL AND NOT EXISTS(SELECT FROM pg_attribute WHERE attrelid='todos'::regclass AND attname IN ('project_id','assignee_kind','assignee_ref') AND NOT attisdropped)"
                ).fetchone()[0],
            )
        exercise()
        exercise_associations()
        exercise_native_records()
        exercise_claims()
        exercise_delivery()
        if recover:
            from graph_restore_rehearsal import verify_restore

            counts.update(verify_restore(params, target, OWNER))


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--restore", action="store_true")
    baseline = parser.add_mutually_exclusive_group()
    baseline.add_argument("--clean-install", action="store_true")
    baseline.add_argument("--rebuild", action="store_true")
    options = parser.parse_args()
    logging.disable(logging.CRITICAL)
    try:
        with (
            open(os.devnull, "w") as quiet,
            contextlib.redirect_stdout(quiet),
            contextlib.redirect_stderr(quiet),
        ):
            run(options.restore, options.clean_install, options.rebuild)
    except Exception as exc:
        frames = traceback.extract_tb(exc.__traceback__)
        print(
            type(exc).__name__,
            getattr(exc, "sqlstate", None),
            [(Path(f.filename).name, f.lineno) for f in frames[-6:]],
            file=sys.stderr,
        )
        raise SystemExit(1) from None
    print(json.dumps(counts, indent=2, sort_keys=True))
