"""Rehearse graph task commands in a disposable database inside local memdb."""

import contextlib
import json
import logging
import os
import sys
import traceback
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path
from threading import Barrier

import psycopg
from psycopg.types.json import Jsonb

BACKEND = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(BACKEND))
SCHEMA = "graph_core_rehearsal"
A = "task-fixture-a@example.invalid"
B = "task-fixture-b@example.invalid"


def exercise(counts):
    from fastapi import HTTPException

    import db
    import graph_tasks
    import intelligence
    import todos
    from routes.todos import create_todos_router
    from schemas import TaskAssigneeIn, TaskReassignmentIn, TodoIn

    routes = {route.name: route.endpoint for route in create_todos_router().routes}

    def check(group, ok):
        if not ok:
            raise AssertionError(group)
        counts[group] = counts.get(group, 0) + 1

    def write(actor, task, description="synthetic", **kw):
        return routes["ingest_todo"](
            TodoIn(todo_id=task, description=description, **kw), {"email": actor}
        )

    def read(actor, task):
        return todos.get_todo(task, user_email=actor)

    def rejected(call, status):
        try:
            call()
        except HTTPException as e:
            return e.status_code == status
        return False

    def command(row, key, kind="contact", ref="fixture-contact"):
        return TaskReassignmentIn(
            operation_id=key,
            expected_assignment_id=row["assignment_id"],
            expected_version=row["assignment_version"],
            assignee=TaskAssigneeIn(kind=kind, ref=ref),
        )

    def patch(actor, cmd):
        return routes["reassign_task"]("fixture-task", cmd, {"email": actor})

    with db.get_conn() as conn, conn.cursor() as cur:
        cur.execute("""SELECT count(*) AS tasks,count(*) FILTER(WHERE slots=1) AS one_slot
            FROM todos t LEFT JOIN graph_node_origins o ON o.relation='todos'
            AND o.row_key=jsonb_build_array(t.todo_id)
            CROSS JOIN LATERAL (SELECT count(*) AS slots FROM graph_assertion_versions v
            WHERE v.subject_id=o.node_id AND predicate='ASSIGNED_TO' AND replaced_at IS NULL
            AND NOT archived_snapshot AND status='accepted' AND valid_during @> statement_timestamp()) v""")
        parity = cur.fetchone()
        counts["migrated_tasks_checked"] = parity["tasks"]
        check("migration_checks", parity["tasks"] == parity["one_slot"] and parity["tasks"] > 0)
        for actor in (A, B):
            graph_tasks.bind(cur, actor)
            cur.execute("SELECT graph_task_actor() AS id")
            scope = cur.fetchone()["id"]
            cur.execute(
                "INSERT INTO messaging_accounts(account_id,user_email,provider) VALUES(%s,%s,'whatsapp')",
                (actor, actor),
            )
            cur.execute(
                "INSERT INTO messaging_identities(identity_id,account_id,external_id) VALUES(%s,%s,'fixture')",
                (actor, actor),
            )

        cur.execute(
            "INSERT INTO contacts(contact_id,display_name,comments) VALUES('fixture-contact','Synthetic','synthetic evidence')"
        )

        cur.execute(
            """INSERT INTO intelligence_sources(kind,entity_id,owner_email,fingerprint,payload)
            VALUES('contact_note','fixture-contact',%s,'fixture','{"text":"synthetic evidence"}') RETURNING source_id""",
            (A,),
        )
        source = cur.fetchone()["source_id"]
        cur.execute(
            """INSERT INTO graph_node_origins SELECT 'intelligence_sources',jsonb_build_array(%s::text),
            graph_new_node('source_revision',scope_id) FROM graph_scopes WHERE owner_email=%s""",
            (str(source), A),
        )
        conn.commit()

    # Exercise a migrated assignment, then roll back both native and graph effects.
    with db.get_conn() as conn, conn.cursor() as cur:
        cur.execute("""SELECT o.row_key->>0 AS task_key,v.assertion_id AS assignment_id,v.version AS assignment_version,s.owner_email
              FROM graph_assertion_versions v JOIN graph_node_origins o ON o.node_id=v.subject_id AND o.relation='todos'
              JOIN graph_scopes s ON s.scope_id=v.scope_id WHERE v.predicate='ASSIGNED_TO'
              AND v.qualifiers->>'origin'='owner_review' AND v.replaced_at IS NULL AND s.owner_email IS NOT NULL LIMIT 1""")
        existing = cur.fetchone()
        updated = graph_tasks.reassign(
            cur,
            existing["owner_email"],
            existing["task_key"],
            command(existing, "migrated-reassign"),
        )
        observed = graph_tasks.assignment_reads(
            cur, existing["owner_email"], [existing["task_key"]]
        )
        check(
            "migration_checks",
            observed[existing["task_key"]]["assignment_id"] == updated["assignment_id"],
        )
        conn.rollback()
    write(A, "fixture-task", create_only=True, operation_id="create")
    original = read(A, "fixture-task")
    check(
        "manual_checks",
        original["assignee_kind"] == "user" and original["assignment_version"] == 1,
    )
    check("permission_checks", read(B, "fixture-task")["assignment_id"] is None)
    write(B, "fixture-task", "edited")
    write(A, "fixture-task", create_only=True, operation_id="create")
    check("retry_checks", read(A, "fixture-task")["description"] == "edited")
    check(
        "manual_checks",
        read(A, "fixture-task")["assignment_id"] == original["assignment_id"],
    )
    check(
        "retry_checks",
        rejected(
            lambda: write(A, "fixture-task", "changed", create_only=True, operation_id="create"),
            409,
        ),
    )
    check("permission_checks", rejected(lambda: patch(B, command(original, "steal")), 403))
    check(
        "permission_checks",
        rejected(lambda: patch(A, command(original, "wrong-account", "identity", B)), 404),
    )
    check(
        "manual_checks",
        rejected(
            lambda: write(A, "fixture-bad", assignee={"kind": "contact", "ref": "missing"}),
            404,
        )
        and read(A, "fixture-bad") is None,
    )
    write(
        A,
        "fixture-explicit",
        assignee={"kind": "contact", "ref": "fixture-contact"},
        create_only=True,
    )
    check("manual_checks", read(A, "fixture-explicit")["assignee_kind"] == "contact")

    duplicate_barrier = Barrier(2)

    def duplicate_create(_):
        duplicate_barrier.wait(15)
        return write(A, "fixture-duplicate", operation_id="same-create", create_only=True)

    with ThreadPoolExecutor(max_workers=2) as pool:
        duplicates = list(pool.map(duplicate_create, range(2)))
    check("concurrency_checks", duplicates[0] == duplicates[1])
    with db.get_conn() as conn, conn.cursor() as cur:
        cur.execute(
            "SELECT count(*) AS n FROM graph_changes WHERE subject_id=%s",
            (graph_tasks.native_node(cur, "todos", "fixture-duplicate"),),
        )
        check("retry_checks", cur.fetchone()["n"] == 1)
    legacy_before = read(A, "fixture-duplicate")
    write(A, "fixture-duplicate")
    check(
        "retry_checks",
        read(A, "fixture-duplicate")["updated_at"] == legacy_before["updated_at"],
    )

    # Two independent connections compete using the same previous episode.
    barrier = Barrier(2)
    commands = [command(original, "race1"), command(original, "race2", "identity", A)]

    def compete(cmd):
        barrier.wait(15)
        try:
            return patch(A, cmd)
        except HTTPException as e:
            return e.status_code

    with ThreadPoolExecutor(max_workers=2) as pool:
        results = list(pool.map(compete, commands))
    check(
        "concurrency_checks",
        sum(isinstance(r, dict) for r in results) == 1 and results.count(409) == 1,
    )
    winner = next(i for i, r in enumerate(results) if isinstance(r, dict))
    check("retry_checks", patch(A, commands[winner]) == results[winner])
    check(
        "concurrency_checks",
        read(A, "fixture-task")["assignment_id"] == results[winner]["assignment_id"],
    )
    with db.get_conn() as conn, conn.cursor() as cur:
        cur.execute(
            """SELECT count(*) AS n,count(*) FILTER(WHERE upper(valid_during) IS NOT NULL AND replaced_at IS NULL) AS ended
                FROM graph_assertion_versions WHERE assertion_id=%s""",
            (original["assignment_id"],),
        )
        h = cur.fetchone()
        check("history_checks", h["n"] == 2 and h["ended"] == 1)
        cur.execute(
            "SELECT count(*) AS n FROM graph_changes WHERE subject_id=%s",
            (graph_tasks.native_node(cur, "todos", "fixture-task"),),
        )
        check("retry_checks", cur.fetchone()["n"] == 2)
        cur.execute("SELECT intelligence_manual_at FROM todos WHERE todo_id='fixture-task'")
        check("manual_checks", cur.fetchone()["intelligence_manual_at"] is not None)

    evidence = [
        {
            "source_id": source,
            "part": 0,
            "kind": "contact_note",
            "quote": "synthetic evidence",
        }
    ]

    def propose(key, kind, ref, basis, **changes):
        f = {
            "assignee_kind": kind,
            "assignee_ref": ref,
            "statement": "synthetic",
            "work_basis": basis,
            "review_evidence": evidence,
            **changes,
        }
        with db.get_conn() as conn, conn.cursor() as cur:
            cur.execute("SELECT set_config('brain.graph_viewer',%s,true)", (A,))
            cur.execute(
                """INSERT INTO graph_proposals(proposal_id,user_email,kind,dedupe_key,payload,evidence,reason,work_reviewed_at)
                        VALUES(%s,%s,'task',%s,%s,%s,'fixture',now())""",
                (key, A, key, Jsonb(f), Jsonb(evidence)),
            )
            conn.commit()
        return intelligence.resolve_proposal(A, key, accept=True)

    for i, (kind, ref, basis) in enumerate(
        [
            ("user", None, "owner_task"),
            ("contact", "fixture-contact", "tracked_dependency"),
            ("identity", A, "tracked_dependency"),
        ]
    ):
        key = "fixture-proposal-" + str(i)
        result = propose(key, kind, ref, basis)
        check(
            "proposal_checks",
            result["accepted"] and read(A, result["id"])["assignee_kind"] == kind,
        )
        check("permission_checks", read(B, result["id"]) is None)
        check(
            "retry_checks",
            intelligence.resolve_proposal(A, key, accept=True)["id"] == result["id"],
        )
    personal_task = intelligence.resolve_proposal(A, "fixture-proposal-0", accept=True)["id"]
    check("permission_checks", rejected(lambda: write(B, personal_task), 404))
    # Task-change proposals use the exact native revision as their precondition.
    old = read(A, personal_task)

    def proposed_edit(key, stamp):
        payload = {
            "existing_id": personal_task,
            "target_updated_at": stamp,
            "target_status": "pending",
            "statement": "revised task",
            "assignee_kind": "contact",
            "assignee_ref": "fixture-contact",
            "work_basis": "tracked_dependency",
            "review_evidence": evidence,
        }
        with db.get_conn() as conn, conn.cursor() as cur:
            cur.execute("SELECT set_config('brain.graph_viewer',%s,true)", (A,))
            cur.execute(
                """INSERT INTO graph_proposals(proposal_id,user_email,kind,dedupe_key,payload,evidence,reason,work_reviewed_at)
                        VALUES(%s,%s,'task_change',%s,%s,%s,'fixture',now())""",
                (key, A, key, Jsonb(payload), Jsonb(evidence)),
            )
            conn.commit()
        return intelligence.resolve_proposal(A, key, accept=True)

    check("proposal_checks", proposed_edit("fixture-edit", old["updated_at"])["accepted"])
    check("proposal_checks", read(A, personal_task)["assignee_kind"] == "contact")
    check(
        "proposal_checks",
        proposed_edit("fixture-stale-edit", old["updated_at"])["reason"] == "task_changed",
    )
    check("history_checks", len(read(A, personal_task)["analysis_evidence"]) == 2)
    for k, kind, ref, basis in [
        ("unknown", "unknown", None, "owner_task"),
        ("wrongbasis", "user", None, "tracked_dependency"),
        ("missing", "contact", "absent", "tracked_dependency"),
        ("unowned", "identity", B, "tracked_dependency"),
    ]:
        result = propose("fixture-" + k, kind, ref, basis)
        check("proposal_checks", result["accepted"] is False)
        with db.get_conn() as conn, conn.cursor() as cur:
            cur.execute("SELECT set_config('brain.graph_viewer',%s,true)", (A,))
            cur.execute(
                "SELECT status,accepted_id FROM graph_proposals WHERE proposal_id=%s",
                ("fixture-" + k,),
            )
            row = cur.fetchone()
            check(
                "atomicity_checks",
                row["status"] == "pending" and row["accepted_id"] is None,
            )
    with db.get_conn() as conn, conn.cursor() as cur:
        cur.execute("UPDATE contacts SET comments='corrected' WHERE contact_id='fixture-contact'")
        conn.commit()
    check(
        "proposal_checks",
        propose("fixture-stale", "user", None, "owner_task")["reason"] == "source_changed",
    )
    with db.get_conn() as conn, conn.cursor() as cur:
        cur.execute(
            "UPDATE contacts SET comments='synthetic evidence' WHERE contact_id='fixture-contact'"
        )
        conn.commit()
        check("permission_checks", bool(read(A, personal_task)["analysis_evidence"]))
        cur.execute(
            """DELETE FROM graph_read_grants WHERE node_id=%s""",
            (graph_tasks.native_node(cur, "intelligence_sources", str(source)),),
        )
        conn.commit()
    check("permission_checks", read(A, personal_task)["assignment_id"] is None)
    check("permission_checks", read(A, personal_task)["analysis_evidence"] == [])
    with db.get_conn() as conn, conn.cursor() as cur:
        visible = graph_tasks.assignment_reads(cur, B, ["fixture-task", personal_task])
        check(
            "permission_checks",
            list(visible) == ["fixture-task"] and visible["fixture-task"]["assignee_ref"] is None,
        )
    check(
        "permission_checks",
        intelligence.resolve_proposal(B, "fixture-proposal-0", accept=True) is None,
    )
    check(
        "permission_checks",
        intelligence.resolve_proposal(A, "fixture-proposal-0", accept=True)["accepted"] is False,
    )
    check(
        "permission_checks", not todos.update_todo_status(personal_task, "completed", user_email=B)
    )
    check("permission_checks", not todos.delete_todo(personal_task, user_email=B))
    with db.get_conn() as conn, conn.cursor() as cur:
        cur.execute("""SELECT has_table_privilege('pg_read_all_settings','graph_write_receipts','SELECT')
            OR has_function_privilege('pg_read_all_settings','graph_assign_task(bigint,bigint,bigint,integer,boolean,text,jsonb)','EXECUTE') AS bypass""")
        check("permission_checks", not cur.fetchone()["bypass"])
    # Force a native FK error after the graph insert, then check every write rolled back.
    with db.get_conn() as conn, conn.cursor() as cur:
        cur.execute(
            "SELECT (SELECT count(*) FROM graph_changes) AS c,(SELECT count(*) FROM graph_write_receipts) AS r"
        )
        before = cur.fetchone()
    check(
        "atomicity_checks",
        rejected(
            lambda: write(A, "fixture-rollback", contact_ids=["fixture-missing-contact"]), 404
        ),
    )
    with db.get_conn() as conn, conn.cursor() as cur:
        cur.execute(
            "SELECT (SELECT count(*) FROM graph_changes) AS c,(SELECT count(*) FROM graph_write_receipts) AS r"
        )
        check(
            "atomicity_checks",
            cur.fetchone() == before
            and graph_tasks.native_node(cur, "todos", "fixture-rollback") is None,
        )
        cur.execute("SELECT count(*) AS n FROM todos WHERE todo_id='fixture-rollback'")
        check("atomicity_checks", cur.fetchone()["n"] == 0)
        cur.execute(
            """SELECT count(*) AS n FROM graph_citations c JOIN graph_changes g ON g.assertion_id=c.assertion_id"""
        )
        counts["retained_assignment_citations"] = cur.fetchone()["n"]
        cur.execute("SELECT count(*) AS n FROM graph_changes")
        counts["committed_assignment_changes"] = cur.fetchone()["n"]
        cur.execute("SELECT count(*) AS n FROM graph_write_receipts")
        counts["committed_command_receipts"] = cur.fetchone()["n"]
    return counts


def local_run():
    from graph_rehearsal_db import local_rehearsal

    with local_rehearsal("graph_task_fixture_", (A, B)) as (params, target):
        with psycopg.connect(**params, dbname=target) as conn:
            conn.execute("SET LOCAL search_path=graph_core_rehearsal,brain,pg_catalog")
            conn.execute((BACKEND / "graph_cutover/graph_edges.sql").read_text())
            conn.execute((BACKEND / "graph_cutover/graph_task_writes.sql").read_text())
            conn.execute((BACKEND / "graph_cutover/graph_project_membership.sql").read_text())
            conn.execute((BACKEND / "graph_cutover/graph_task_links.sql").read_text())
            conn.execute((BACKEND / "graph_cutover/graph_task_actions.sql").read_text())
            from graph_foundation import contact_role_schema

            conn.execute(contact_role_schema())
            conn.execute((BACKEND / "graph_cutover/graph_contacts.sql").read_text())
            conn.execute((BACKEND / "graph_cutover/graph_associations.sql").read_text())
            conn.execute((BACKEND / "graph_cutover/graph_event_places.sql").read_text())
            conn.execute((BACKEND / "graph_cutover/graph_photos.sql").read_text())
            conn.execute((BACKEND / "graph_cutover/graph_archive_links.sql").read_text())
            conn.execute((BACKEND / "graph_cutover/graph_project_evidence.sql").read_text())
            conn.execute((BACKEND / "graph_cutover/graph_concepts.sql").read_text())
            conn.execute((BACKEND / "graph_cutover/graph_claims.sql").read_text())
            conn.execute((BACKEND / "graph_cutover/graph_summaries.sql").read_text())
            conn.execute((BACKEND / "graph_cutover/graph_embedded_references.sql").read_text())
            conn.execute((BACKEND / "graph_cutover/graph_proposals.sql").read_text())
            conn.execute((BACKEND / "graph_cutover/retire_project_storage.sql").read_text())
            conn.execute((BACKEND / "graph_cutover/retire_knowledge.sql").read_text())
            conn.execute((BACKEND / "graph_cutover/retire_proposal_evidence.sql").read_text())
        return exercise({})


if __name__ == "__main__":
    logging.disable(logging.CRITICAL)
    try:
        with (
            open(os.devnull, "w") as quiet,
            contextlib.redirect_stdout(quiet),
            contextlib.redirect_stderr(quiet),
        ):
            counts = local_run()
    except Exception as exc:
        # Never echo DB exception detail, statement parameters, payloads or rows.
        frames = traceback.extract_tb(exc.__traceback__)
        print(
            "Rehearsal failed:",
            type(exc).__name__,
            getattr(exc, "sqlstate", None),
            [(Path(f.filename).name, f.lineno) for f in frames[-5:]],
            file=sys.stderr,
        )
        raise SystemExit(1) from None
    print(json.dumps(counts, sort_keys=True, indent=2))
