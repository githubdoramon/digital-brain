"""Exercise exact and hybrid graph search with synthetic records on local memdb."""

import contextlib
import json
import logging
import os
import sys
import traceback
from pathlib import Path
from unittest.mock import patch

from graph_clean_install import install
from graph_rehearsal_db import local_rehearsal

OWNER = "graph-search-fixture@example.invalid"
OTHER = "graph-search-outsider@example.invalid"
COUNTS = {}


def check(group, passed):
    if not passed:
        raise AssertionError(group)
    COUNTS[group] = COUNTS.get(group, 0) + 1


def exercise():
    import db
    import graph_contacts
    import graph_projects
    import graph_search_jobs
    import projects
    from routes.projects import create_projects_router
    from routes.todos import create_todos_router
    from schemas import TodoIn
    from tools.handlers import HANDLERS
    from tools.registry import get_registry

    action = HANDLERS["search_graph"]
    check("tool_registration_checks", get_registry().has_tool("search_graph"))
    check("tool_registration_checks", not get_registry().has_tool("search_projects"))
    routes = {route.name: route.endpoint for route in create_todos_router().routes}

    def task(key, body, actor=OWNER):
        value = TodoIn(todo_id=key, description=body)
        routes["ingest_todo"](value, {"email": actor})
        return value.todo_id

    with db.get_conn() as conn, conn.cursor() as cur:
        graph_projects.bind(cur, OWNER)
        for key in ("mother", "child-one", "child-two", "parent-unknown", "other-mother", "father"):
            cur.execute("INSERT INTO contacts(contact_id,display_name) VALUES(%s,%s)", (key, key))
        graph_contacts.write(cur, "mom-one", "mother", "child-one", "mother", "daughter")
        graph_contacts.write(cur, "mom-two", "mother", "child-two", "mother", "son")
        graph_contacts.write(cur, "generic", "parent-unknown", "child-one", "parent", "child")
        graph_contacts.write(cur, "dad", "father", "child-two", "father", "son")
        graph_contacts.write(cur, "mom-three", "other-mother", "child-two", "mother", "daughter")
        # A second contact with a mother relationship is denied entirely.
        cur.execute("""DELETE FROM graph_read_grants WHERE node_id=(
            SELECT node_id FROM graph_node_origins WHERE relation='contacts' AND row_key='["other-mother"]')""")
        import graph_associations

        cur.execute(
            "INSERT INTO events(id,start_date,title) VALUES('search-event',now(),'fixture')"
        )
        graph_associations.change(cur, "EVENT_CONTACT", "search-event", "mother")
        projects.create_project(
            cur,
            OWNER,
            "graph-dogs-project",
            "Dog shelter",
            "Support canine fostering",
            "Find foster homes",
            "ongoing",
        )
        projects.create_project(
            cur,
            OWNER,
            "graph-topic-project",
            "Luna care",
            "Schedule vaccinations",
            "Plan the veterinary visit",
            "ongoing",
        )
        graph_projects.bind(cur, OTHER)
        projects.create_project(
            cur, OTHER, "graph-private-dog", "Dogs private", "internal only", "Private", "ongoing"
        )
        conn.commit()

    mothers = {
        "kind": "contact",
        "predicate": "PARENT_OF",
        "side": "subject",
        "role": "mother",
        "limit": 1,
    }
    with patch(
        "conversation_search.query_embedding",
        side_effect=AssertionError("exact search requested an embedding"),
    ):
        result = action(mothers, user_email=OWNER)
        check("mothers_checks", [row["record_id"] for row in result["results"]] == ["mother"])
        check("mothers_checks", result["results"][0]["relationship"]["relationship_count"] == 2)
        check("mothers_checks", result["results"][0]["relationship"]["basis_version"] == 1)
        check("mothers_checks", not result["has_more"])
        father = action({**mothers, "role": "father"}, user_email=OWNER)
        check("mothers_checks", [row["record_id"] for row in father["results"]] == ["father"])
        daughters = action({**mothers, "role": "daughter", "side": "object"}, user_email=OWNER)
        check("mothers_checks", [row["record_id"] for row in daughters["results"]] == ["child-one"])
        node = result["results"][0]["node_id"]
        events = action(
            {
                "kind": "event",
                "predicate": "EVENT_CONTACT",
                "side": "subject",
                "connected_to": node,
            },
            user_email=OWNER,
        )
        check("mothers_checks", [row["record_id"] for row in events["results"]] == ["search-event"])
        children = action(
            {
                "kind": "contact",
                "predicate": "PARENT_OF",
                "side": "object",
                "connected_to": node,
                "limit": 1,
            },
            user_email=OWNER,
        )
        children_page_two = action(
            {
                "kind": "contact",
                "predicate": "PARENT_OF",
                "side": "object",
                "connected_to": node,
                "limit": 1,
                "offset": 1,
            },
            user_email=OWNER,
        )
        check("mothers_checks", children["has_more"] and not children_page_two["has_more"])
        check(
            "mothers_checks",
            {children["results"][0]["record_id"], children_page_two["results"][0]["record_id"]}
            == {"child-one", "child-two"},
        )

    task("task-dog-keyword", "Buy dog treats")
    task("task-dog-semantic", "Book a veterinary visit for Luna")
    task("task-dog-linked", "Call the Saturday volunteers")
    task("task-unrelated", "File the plumbing receipt")
    other_task = task("task-dog-private", "Dogs emergency instructions", OTHER)
    with db.get_conn() as conn, conn.cursor() as cur:
        graph_projects.bind(cur, OWNER)
        projects.set_link(cur, OWNER, "graph-dogs-project", "task", "task-dog-linked", add=True)
        cur.execute(
            "SELECT graph_task_link(%s,%s,%s,true)", ("task-dog-linked", "TASK_CONTACT", "mother")
        )
        projects.set_link(cur, OWNER, "graph-dogs-project", "contact", "mother", add=True)
        cur.execute("UPDATE todos SET due_date='2099-01-15' WHERE todo_id='task-dog-keyword'")
        graph_projects.bind(cur, OTHER)
        projects.set_link(cur, OTHER, "graph-private-dog", "task", other_task, add=True)
        cur.execute("""DELETE FROM graph_read_grants WHERE node_id=(
           SELECT node_id FROM graph_node_origins WHERE relation='todos' AND row_key=jsonb_build_array(%s::text))""", (other_task,))
        conn.commit()

    dog_vector = [1.0] + [0.0] * 767
    orthogonal = [0.0, 1.0] + [0.0] * 766

    def fake_embedding(text, **_kwargs):
        return dog_vector if "veterinary" in text.lower() else orthogonal

    with patch("embeddings.embed_text", side_effect=fake_embedding):
        processed = 0
        while graph_search_jobs.process_due_once():
            processed += 1
            if processed > 40:
                raise AssertionError("Embedding worker did not drain")
        check("index_checks", processed > 0)
        status = graph_search_jobs.get_worker_status()
        check("index_checks", {row["kind"] for row in status["entities"]} == {"task", "project"})

    memory = HANDLERS["search_memories"]
    source_contract = get_registry().get_contract("search_memories")

    def recall(**kwargs):
        return memory({"query": "dogs", **kwargs}, user_email=OWNER)["results"]

    with patch("conversation_search.query_embedding", return_value=dog_vector):
        graph_contract = get_registry().get_contract("search_graph")
        topical = {"kind": "task", "query": "dogs", "status": "pending"}
        check("dogs_checks", not graph_contract.validate_params(topical)[0])
        check("dogs_checks", "error" in action(topical, user_email=OWNER))
        hits = {row["id"]: row for row in recall(sources=["task"])}
        check(
            "dogs_checks", set(hits) == {"task-dog-keyword", "task-dog-semantic", "task-dog-linked"}
        )
        check("dogs_checks", hits["task-dog-keyword"]["matches"] == ["keywords"])
        check("dogs_checks", hits["task-dog-semantic"]["matches"] == ["embedding"])
        check(
            "dogs_checks",
            hits["task-dog-linked"]["linked_projects"][0]["predicate"] == "IN_PROJECT",
        )
        list_projects = next(
            route.endpoint
            for route in create_projects_router().routes
            if route.name == "list_projects"
        )
        project_page = list_projects(q="dogs", offset=0, user={"email": OWNER})
        check(
            "project_search_checks",
            {p["project_id"] for p in project_page["projects"]}
            == {"graph-dogs-project", "graph-topic-project"},
        )
        task_page = routes["list_todos"](
            user={"email": OWNER}, q="dogs", open_only=False, order=None, offset=0
        )
        check("dogs_checks", {row["todo_id"] for row in task_page["todos"]} == set(hits))
        project_matches = recall(sources=["project"])
        check(
            "project_search_checks",
            {tuple(p["matches"]) for p in project_matches} == {("keywords",), ("embedding",)},
        )
        check(
            "memory_checks",
            source_contract.validate_params(
                {
                    "query": "dogs",
                    "sources": ["task"],
                    "status": "completed",
                    "time_end": "2099-01-31",
                }
            )[0],
        )
        linked = hits["task-dog-linked"]
        check(
            "memory_checks",
            linked["linked_projects"][0]["basis_version"] == 1 and linked["status"] == "pending",
        )
        with (
            patch(
                "retrieval.search_memories",
                return_value={
                    "results": [{"kind": "event", "id": "canine-event", "title": "Pet show"}]
                },
            ),
            patch("conversation_search.search_messages", return_value=[]),
            patch("messaging_archive.search", return_value=[]),
            patch("knowledge.list_items", return_value=[]),
        ):
            mixed = recall()
            check("memory_checks", {row["kind"] for row in mixed} == {"event", "task", "project"})
            check("memory_checks", len(mixed) == 1 + len(hits) + len(project_matches))
        scoped = recall(sources=["task", "project"], contact_ids=["mother"])
        check(
            "memory_checks", {r["id"] for r in scoped} == {"task-dog-linked", "graph-dogs-project"}
        )
        check(
            "memory_checks", not recall(sources=["task", "project"], contact_ids=["other-mother"])
        )
        check("memory_checks", not recall(sources=["task", "project"], tags=["family"]))
        future = recall(sources=["task", "project"], time_start="2099-01-01", time_end="2099-01-31")
        check("memory_checks", [r["id"] for r in future] == ["task-dog-keyword"])
        check(
            "memory_checks",
            recall(sources=["task", "project"], sort_order="newest", limit=1)[0]["id"]
            == "task-dog-keyword",
        )
        from agent.read_synthesis import _source_excerpt

        check(
            "memory_checks",
            _source_excerpt(linked)["linked_projects"][0]["project_id"] == "graph-dogs-project",
        )

        project_node = next(
            p["node_id"] for p in project_matches if p["id"] == "graph-dogs-project"
        )
        combined = action(
            {
                "kind": "task",
                "query": "dogs",
                "predicate": "IN_PROJECT",
                "connected_to": project_node,
            },
            user_email=OWNER,
        )
        check(
            "dogs_checks",
            combined["mode"] == "combined"
            and [i["record_id"] for i in combined["results"]] == ["task-dog-linked"],
        )

    with patch("conversation_search.query_embedding", return_value=None):
        check(
            "dogs_checks",
            {row["id"] for row in recall(sources=["task"])}
            == {"task-dog-keyword", "task-dog-linked"},
        )

    with db.get_conn() as conn, conn.cursor() as cur:
        graph_projects.bind(cur, OWNER)
        cur.execute("UPDATE todos SET status='completed' WHERE todo_id='task-dog-keyword'")
        cur.execute(
            "UPDATE intelligence_projects SET archived=true WHERE project_id='graph-dogs-project'"
        )
        conn.commit()
    with patch("conversation_search.query_embedding", return_value=None):
        rows = recall(sources=["task", "project"])
        check(
            "memory_checks",
            any(r["id"] == "task-dog-keyword" and r["status"] == "completed" for r in rows),
        )
        check("memory_checks", any(r["id"] == "graph-dogs-project" and r["archived"] for r in rows))
        check("memory_checks", all("embedding" not in r["matches"] for r in rows))

        complete = recall(
            status="completed",
            time_start="2099-01-15T00:00:00-05:00",
            time_end="2099-01-15T23:59:59-05:00",
        )
        check("dogs_checks", [row["id"] for row in complete] == ["task-dog-keyword"])
        check(
            "dogs_checks",
            [r["id"] for r in recall(sources=["task"], status="pending")] == ["task-dog-linked"],
        )
        check(
            "memory_checks",
            [r["id"] for r in recall(status="ongoing", archived=True)] == ["graph-dogs-project"],
        )
        check(
            "memory_checks",
            "error"
            in memory(
                {"query": "dogs", "status": "pending", "sources": ["project"]}, user_email=OWNER
            ),
        )

    task("task-dog-semantic", "Book the dentist")
    with patch("conversation_search.query_embedding", return_value=dog_vector):
        check(
            "index_checks",
            "task-dog-semantic" not in {row["id"] for row in recall(sources=["task"])},
        )

    # Replacing a record while its embedding is in flight must reject the old vector.
    def edit_during_embed(_text, **_kwargs):
        task("task-dog-semantic", "Call the dentist")
        return dog_vector

    with patch("embeddings.embed_text", side_effect=edit_during_embed):
        check("index_checks", graph_search_jobs.process_due_once())
    with db.get_conn() as conn:
        row = conn.execute("""SELECT title,embedding IS NULL AS clear FROM graph_search_documents
          WHERE record_id='task-dog-semantic'""").fetchone()
        check("index_checks", row["title"] == "Call the dentist" and row["clear"])
    with db.get_conn() as conn:
        conn.execute("DELETE FROM todos WHERE todo_id='task-dog-keyword'")
        check(
            "index_checks",
            conn.execute(
                "SELECT count(*) AS n FROM graph_search_documents WHERE record_id='task-dog-keyword'"
            ).fetchone()["n"]
            == 0,
        )
        conn.commit()

    task("aurora-in-dogs", "Record dog animations")
    task("aurora-in-other", "Fix shader cache")
    task("aurora-out-dogs", "Buy dog food")
    with db.get_conn() as conn, conn.cursor() as cur:
        graph_projects.bind(cur, OWNER)
        projects.create_project(
            cur, OWNER, "graph-aurora", "Aurora", "Build the game", "", "ongoing"
        )
        for task_id in ("aurora-in-dogs", "aurora-in-other"):
            projects.set_link(cur, OWNER, "graph-aurora", "task", task_id, add=True)
        for ident, owner in (("current-chat", OWNER), ("other-chat", OTHER)):
            graph_projects.bind(cur, owner)
            cur.execute(
                "INSERT INTO conversation_threads(id,user_email,title) VALUES(%s,%s,%s)",
                (ident, owner, ident),
            )
        projects.set_link(cur, OWNER, "graph-aurora", "thread", "current-chat", add=True)
        cur.execute("UPDATE todos SET due_date='2099-01-15' WHERE todo_id='aurora-in-dogs'")
        conn.commit()

    with patch("conversation_search.query_embedding", return_value=None):
        project = recall(query="Aurora", sources=["project"])[0]
        check("aurora_checks", project["project_id"] == "graph-aurora")
        graph_args = {"kind": "task", "predicate": "IN_PROJECT", "connected_to": project["node_id"]}
        membership = action(graph_args, user_email=OWNER)
        check(
            "aurora_checks",
            {r["id"] for r in membership["results"]} == {"aurora-in-dogs", "aurora-in-other"},
        )
        for options in (
            {"time_start": "2099-01-15", "time_end": "2099-01-15"},
            {"query": "dogs", "status": "pending", "time_start": "2099-01-15"},
        ):
            filtered = action({**graph_args, **options}, user_email=OWNER)
            check("aurora_checks", [r["id"] for r in filtered["results"]] == ["aurora-in-dogs"])
            check(
                "aurora_checks", filtered["results"][0]["relationship"]["predicate"] == "IN_PROJECT"
            )
        check(
            "aurora_checks",
            {"aurora-out-dogs", "aurora-in-dogs"}
            <= {r["id"] for r in recall(sources=["task"], status="pending")},
        )

    from agent.controller import AgentController
    from agent.state import AgentState

    state = AgentState(goal="What is still open here?", current_thread_id="current-chat")
    browse = {"sources": ["project"], "current_thread_only": True}
    with patch("agent.controller.get_smart_model", return_value="fixture-main-chat"):
        controller = AgentController()
    normal, early_result = controller._prepare_memory_search_arguments(
        browse, state, state.goal, OWNER, None
    )
    check("project_browse_checks", normal == browse and early_result is None)
    signature = controller._memory_search_signature
    check("project_browse_checks", signature(browse) != signature({"sources": ["project"]}))
    check("project_browse_checks", signature(browse) != signature({**browse, "archived": None}))
    check("project_browse_checks", signature(browse) != signature({**browse, "offset": 1}))

    with patch(
        "conversation_search.query_embedding",
        side_effect=AssertionError("Listing embedded a query"),
    ):
        page = memory({"sources": ["project"], "limit": 1}, user_email=OWNER)
        check("project_browse_checks", page["has_more"] and page["next_offset"] == 1)
        next_page = memory(
            {"sources": ["project"], "limit": 1, "offset": page["next_offset"]}, user_email=OWNER
        )
        check("project_browse_checks", next_page["results"][0]["id"] != page["results"][0]["id"])
        scoped = memory(normal, state, question=state.goal, user_email=OWNER)
        check("project_browse_checks", [row["id"] for row in scoped["results"]] == ["graph-aurora"])
        check("project_browse_checks", scoped["results"][0]["node_id"] == project["node_id"])
        check("project_browse_checks", not memory(browse, state, user_email=OTHER)["results"])
        check("project_browse_checks", not memory(browse, user_email=OWNER)["results"])
        check(
            "project_browse_checks",
            not memory(
                browse, AgentState(goal="", current_thread_id="other-chat"), user_email=OWNER
            )["results"],
        )
        active = memory({"sources": ["project"]}, user_email=OWNER)["results"]
        both = memory({"sources": ["project"], "archived": None}, user_email=OWNER)["results"]
        check(
            "project_browse_checks",
            all(not r["archived"] for r in active) and any(r["archived"] for r in both),
        )
        check(
            "project_browse_checks",
            memory({"sources": ["task"], "current_thread_only": True}, user_email=OWNER).get(
                "error"
            ),
        )

    with patch("conversation_search.query_embedding", return_value=None):
        scoped = memory({**browse, "query": "Aur"}, state, user_email=OWNER)
        check("project_browse_checks", [row["id"] for row in scoped["results"]] == ["graph-aurora"])
        check(
            "project_browse_checks",
            not memory({**browse, "query": "dogs"}, state, user_email=OWNER)["results"],
        )


def exercise_search_deadlines():
    import db
    import graph_search
    from tools.handlers import HANDLERS

    exact = {"kind": "contact", "predicate": "PARENT_OF", "role": "mother"}
    topic = {"query": "dogs", "sources": ["task"]}
    graph_tool = HANDLERS["search_graph"]
    memory_tool = HANDLERS["search_memories"]
    expected_error = {"error": str(graph_search.SearchUnavailable())}

    with (
        patch.object(graph_search, "SEARCH_LOCK_TIMEOUT_MS", 50),
        patch("conversation_search.query_embedding", return_value=None),
        db.get_conn() as writer,
    ):
        writer.execute("LOCK TABLE graph_assertion_versions, graph_search_documents IN ACCESS EXCLUSIVE MODE")
        check("search_deadline_checks", graph_tool(exact, user_email=OWNER) == expected_error)
        check("search_deadline_checks", memory_tool(topic, user_email=OWNER) == expected_error)
        writer.rollback()
        check("search_deadline_checks", bool(graph_tool(exact, user_email=OWNER)["results"]))
        check("search_deadline_checks", bool(memory_tool(topic, user_email=OWNER)["results"]))

    def slow_exact_lookup(cur, _request):
        cur.execute("SELECT pg_sleep(1)")

    with (
        patch.object(graph_search, "SEARCH_STATEMENT_TIMEOUT_MS", 50),
        patch.object(graph_search, "exact_matches", slow_exact_lookup),
    ):
        check("search_deadline_checks", graph_tool(exact, user_email=OWNER) == expected_error)


def run():
    with local_rehearsal(
        "graph_release_fixture_", (OWNER, OTHER), empty=True, graph_schema="brain_graph"
    ) as (params, target):
        from db_migrations import run_pending_migrations

        install(params, target, convert_now=False)
        applied = run_pending_migrations(graph_startup=lambda _conn, _migration: None)
        check("migration_checks", applied == ["0102_graph_authority.sql", "0103_graph_search.sql",
              "0104_graph_read_dependencies.sql", "0105_graph_packet_manifest_reads.sql",
              "0106_messaging_media.sql", "0107_messaging_media_evidence.sql",
              "0108_project_brief_trials.sql", "0109_project_brief_startup.sql",
              "0110_retry_project_brief_baselines.sql", "0111_project_brief_review_replay.sql",
              "0112_meeting_evidence_revisions.sql", "0113_scope_graph_access_and_invalidation.sql",
              "0114_personal_record_ownership.sql",
              "0116_learning_context_indexes.sql", "0117_learning_query_paths.sql",
              "0118_unaccent_search_triggers.sql", "0119_learning_throughput.sql", "0120_calendar_and_history.sql", "0121_bounded_recovery.sql", "0122_history_and_recovery_turns.sql", "0123_review_and_alias_coverage.sql", "0124_learning_recovery.sql", "0125_history_reconciliation.sql", "0126_proposal_reads.sql", "0127_whatsapp_alternate_address.sql", "0128_brief_span_replay.sql", "0129_whatsapp_history_probe.sql", "0130_document_enhancement_recovery.sql", "0131_graph_context_reads.sql", "0132_review_context.sql", "0133_learning_candidates.sql", "0134_knowledge_waits.sql", "0135_claim_summary_inputs.sql", "0136_graph_dependency_reads.sql", "0137_whatsapp_backfill_pause.sql", "0138_multiple_google_calendar_accounts.sql", "0139_slack_messaging.sql", "0140_slack_workspace_connections.sql", "0141_proposal_reanalysis.sql", "0142_knowledge_clarifications.sql", "0143_instruction_authority.sql", "0144_profile_reads.sql", "0145_identity_review.sql", "0146_identity_context.sql", "0147_identity_controls.sql", "0148_question_admission.sql", "0149_reconcile_learning_receipts.sql", "0150_identity_feedback.sql", "0151_confirmed_identity_review.sql", "0152_confirmed_context.sql", "0153_work_context.sql", "0154_work_feedback.sql", "0155_event_participant_review.sql", "0156_proactive.sql", "0157_proactive_cards.sql", "0158_proactive_recovery.sql", "0159_feedback.sql"])
        exercise()
        exercise_search_deadlines()


if __name__ == "__main__":
    logging.disable(logging.CRITICAL)
    try:
        with (
            open(os.devnull, "w") as quiet,
            contextlib.redirect_stdout(quiet),
            contextlib.redirect_stderr(quiet),
        ):
            run()
    except Exception as exc:
        frames = traceback.extract_tb(exc.__traceback__)
        print(
            type(exc).__name__,
            getattr(exc, "sqlstate", None),
            [(Path(f.filename).name, f.lineno) for f in frames[-6:]],
            file=sys.stderr,
        )
        raise SystemExit(1) from None
    print(json.dumps(COUNTS, sort_keys=True))
