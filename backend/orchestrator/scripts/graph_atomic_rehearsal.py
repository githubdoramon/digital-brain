"""Rehearse the full SQL conversion as a single transaction on a local clone."""

import argparse
import contextlib
import json
import logging
import os
import sys
import traceback
from pathlib import Path
from time import monotonic

import psycopg
from graph_clean_install import install, rebuild
from graph_rehearsal_db import local_rehearsal
from graph_relationship_rehearsal import (
    OTHER,
    OWNER,
    counts,
    exercise,
    exercise_associations,
    exercise_claims,
    exercise_delivery,
    exercise_delivery_recovery,
    exercise_erasure_and_embedded_references,
    exercise_learning_context,
    exercise_merge_history,
    exercise_native_records,
    exercise_private_challenge,
    exercise_read_role,
    exercise_single_owner_contact_erasure,
)

SQL = Path(__file__).resolve().parents[1] / "graph_cutover"


def apply(conn, migration, content):
    from db_migrations import apply_graph_release

    with conn.cursor() as cur:
        apply_graph_release(cur, migration, content=content)


def seed_legacy_workspace(conn):
    from psycopg.types.json import Jsonb

    conn.execute("SET LOCAL search_path=brain,public")
    conn.execute(
        "INSERT INTO brain.conversation_threads(id,user_email) VALUES('legacy-workspace',%s)",
        (OWNER,),
    )
    first = conn.execute("""INSERT INTO brain.conversation_messages(thread_id,role,content)
        VALUES('legacy-workspace','user','legacy synthetic fixture') RETURNING message_id""").fetchone()[
        0
    ]
    conn.execute(
        """UPDATE brain.conversation_threads SET active_workspace=%s WHERE id='legacy-workspace'""",
        (
            Jsonb(
                {
                    "goal_message_id": first,
                    "last_user_message_id": first,
                    "notes": [{"message_id": first, "offset": 0, "length": 5}],
                }
            ),
        ),
    )
    conn.execute(
        "INSERT INTO contacts(contact_id,display_name) VALUES('legacy-draft-contact','fixture')"
    )
    conn.execute(
        "INSERT INTO events(id,start_date,title) VALUES('legacy-draft-target',now(),'fixture')"
    )
    conn.execute(
        """INSERT INTO proposed_events(proposal_id,user_email,local_date,start_at,end_at,duration_minutes,
      confidence,suggested_contact_ids,evidence,expires_at)
      VALUES('legacy-event-draft',%s,current_date,now(),now()+interval '30 minutes',30,'high',
        ARRAY['legacy-draft-contact'],%s,now()+interval '1 day')""",
        (
            OWNER,
            Jsonb(
                {
                    "event_update": {"id": "legacy-draft-target"},
                    "place_candidates": [{"provider_place_id": "fixture-provider-place"}],
                    "llm_enrichment": {"selected_place_candidate_id": "fixture-provider-place"},
                }
            ),
        ),
    )
    conn.commit()
    return first


def verify_legacy_workspace(conn, expected):
    conn.execute("SET LOCAL search_path=brain_graph,brain,pg_catalog")
    conn.execute("SELECT set_config('brain.graph_viewer',%s,true)", (OWNER,))
    original, projected = (
        conn.execute("""SELECT active_workspace,graph_read_workspace(id,active_workspace)
        FROM conversation_threads WHERE id='legacy-workspace'""").fetchone()
    )
    if (
        original["goal_message_id"] is not None
        or projected["goal_message_id"] != expected
        or projected["notes"][0]["message_id"] != expected
    ):
        raise AssertionError("Legacy typed workspace parity")
    counts["legacy_embedded_reference_checks"] = 2
    original, projected, contacts = conn.execute("""SELECT evidence,
       graph_read_event_draft(proposal_id,jsonb_build_object('evidence',evidence))->'evidence',
       graph_event_draft_contacts(proposal_id) FROM proposed_events WHERE proposal_id='legacy-event-draft'""").fetchone()
    if (
        original["event_update"]["id"] is not None
        or projected["event_update"]["id"] != "legacy-draft-target"
        or projected["llm_enrichment"]["selected_place_candidate_id"] != "fixture-provider-place"
        or contacts != ["legacy-draft-contact"]
    ):
        raise AssertionError("Legacy event draft parity")
    counts["legacy_event_draft_checks"] = 3


def exercise_briefing_tasks():
    from datetime import UTC, datetime
    from unittest.mock import patch
    from zoneinfo import ZoneInfo

    from psycopg.types.json import Jsonb

    import db
    import graph_tasks
    import intelligence
    import todos
    from agents.daily_briefing.executor import _build_event_contexts_parallel
    from routes.todos import create_todos_router
    from schemas import TodoIn

    ingest = next(route.endpoint for route in create_todos_router().routes if route.name == "ingest_todo")
    with db.get_conn() as conn:
        for event_id in ("briefing-current", "briefing-related"):
            conn.execute("INSERT INTO events(id,start_date,title) VALUES(%s,now(),'fixture')", (event_id,))
        conn.commit()
    # Exercise both manually created and accepted-proposal task ownership.
    with db.get_conn() as conn, conn.cursor() as cur:
        graph_tasks.bind(cur, OWNER)
        for task, event_id in (
            ("briefing-direct-task", "briefing-current"),
            ("briefing-related-task", "briefing-related"),
            ("briefing-unlinked-task", None),
        ):
            cur.execute(
                "INSERT INTO todos(todo_id,description,analysis_owner) VALUES(%s,'fixture',%s)",
                (task, OWNER),
            )
            if event_id:
                graph_tasks.change_link(cur, task, "TASK_EVENT", event_id, True)
        graph_tasks.bind(cur, OTHER)
        cur.execute("SELECT graph_task_actor()")
        conn.commit()
    ingest(TodoIn(todo_id="briefing-manual-task", description="fixture"), {"email": OWNER})

    def task_ids(items):
        return {item["todo_id"] for item in items}

    with patch("agents.daily_briefing.executor._fetch_similar_events", return_value=[{"id": "briefing-related"}]):
        def read_event(owner):
            return _build_event_contexts_parallel(
                [{"id": "briefing-current"}], ZoneInfo("UTC"), datetime.now(UTC), user_email=owner
            )[0]

        own = read_event(OWNER)
        other = read_event(OTHER)
    assert task_ids(own["todos"]) == {"briefing-direct-task"}
    assert task_ids(own["related_todos"]) == {"briefing-related-task"}
    assert not other["todos"] and not other["related_todos"]
    unlinked = task_ids(todos.list_unlinked_relevant_todos(pending_only=True, user_email=OWNER))
    assert "briefing-unlinked-task" in unlinked
    assert not {"briefing-direct-task", "briefing-related-task"} & unlinked
    assert "briefing-unlinked-task" not in task_ids(todos.list_unlinked_relevant_todos(
        pending_only=True, user_email=OTHER
    ))
    assert "briefing-manual-task" in unlinked
    assert "briefing-manual-task" not in task_ids(todos.list_unlinked_relevant_todos(
        pending_only=True, user_email=OTHER
    ))
    with db.get_conn() as conn, conn.cursor() as cur:
        graph_tasks.bind(cur, OWNER)
        cur.execute("""INSERT INTO todos(todo_id,description,status,analysis_owner)
            VALUES('briefing-completed-task','Fixture completed task','completed',%s)""", (OWNER,))
        cur.execute("""SELECT source_id FROM intelligence_sources
            WHERE kind='event' AND entity_id='briefing-current' LIMIT 1""")
        proof = [{"source_id": cur.fetchone()["source_id"], "quote": "fixture"}]
        cur.execute("SELECT graph_add_task_action('briefing-completed-task','completed',%s)", (Jsonb(proof),))
        conn.commit()
    digest = intelligence.briefing_digest(OWNER)
    assert set(digest) == {"waits", "knowledge", "completed"}
    assert {"description": "Fixture completed task"} in digest["completed"]
    assert {"description": "Fixture completed task"} not in intelligence.briefing_digest(OTHER)["completed"]
    counts["briefing_task_scope_checks"] = 11


def exercise_chat_workspace():
    from conversations import ensure_thread, load_working_context, record_exchange

    thread_id = ensure_thread(None, OWNER)["id"]
    _, initial, _ = load_working_context(thread_id, OWNER)
    goal = record_exchange(
        thread_id,
        OWNER,
        "Prepare the synthetic handover.",
        "I can help.",
        workspace_change={**initial, "relation": "replace", "references": [], "pending": []},
    )
    _, saved, _ = load_working_context(thread_id, OWNER)
    quote = "Use the blue revision."
    turn = record_exchange(
        thread_id,
        OWNER,
        quote,
        "Understood.",
        workspace_change={
            **saved,
            "relation": "continue",
            "note_kind": "correction",
            "note_quote": quote,
        },
    )
    history, reloaded, _ = load_working_context(thread_id, OWNER)
    assert history[-1]["role"] == "assistant" and history[-1]["content"].endswith("Understood.")
    assert reloaded["goal_message_id"] == goal["user_message_id"]
    assert reloaded["notes"][-1]["message_id"] == turn["user_message_id"]
    assert reloaded["notes"][-1]["text"] == quote
    counts["chat_workspace_round_trip_checks"] = 4


def run(empty, restore, followups=False, wal=False, providers=False):
    if wal and not empty:
        raise ValueError("The isolated WAL check requires a clean synthetic database")
    with local_rehearsal(
        "graph_release_fixture_", (OWNER, OTHER), empty=empty, graph_schema="brain_graph"
    ) as (params, target):
        from db_migrations import _MIGRATIONS_DIR, _load_migration_files

        migration = next(m for m in _load_migration_files(_MIGRATIONS_DIR) if m.version == "0102")
        content = migration.path.read_bytes()
        counts.update((install if empty else rebuild)(params, target, convert_now=False))
        with psycopg.connect(**params, dbname=target) as conn:
            if not empty:
                conn.execute(
                    "ALTER SCHEMA graph_identity_rehearsal RENAME TO brain_graph_conversion"
                )
                conn.commit()
            expected_checkpoint = seed_legacy_workspace(conn) if empty else None
            prior = conn.execute("SELECT count(*) FROM brain.project_members").fetchone()[0]
            conn.commit()
            start = monotonic()
            apply(conn, migration, content)
            conn.rollback()
            if conn.execute(
                "SELECT to_regnamespace('brain_graph') IS NOT NULL OR (SELECT count(*) FROM brain.project_members)<>%s",
                (prior,),
            ).fetchone()[0]:
                raise RuntimeError("failed atomic rollback")
            conn.commit()
            counts["atomic_rollback_checks"] = 1
            start = monotonic()
            apply(conn, migration, content)
            conn.commit()
            counts["atomic_conversion_seconds"] = round(monotonic() - start)
            counts["legacy_project_memberships"] = prior
            if expected_checkpoint is not None:
                verify_legacy_workspace(conn, expected_checkpoint)
        import db
        import db_migrations

        try:
            db.verify_graph_release()
        except RuntimeError as exc:
            if str(exc) != "Graph release is fenced":
                raise
            counts["startup_checks"] = 1
        else:
            raise AssertionError("Startup accepted a fenced release")
        with psycopg.connect(**params, dbname=target) as fence:
            from psycopg.errors import ObjectNotInPrerequisiteState

            for contract, admitted in ((True, False), (False, True)):
                if admitted:
                    fence.execute(
                        "UPDATE brain_graph.graph_release_state SET admission='open',opened_at=clock_timestamp() WHERE singleton"
                    )
                    fence.commit()
                try:
                    with fence.transaction():
                        if contract:
                            fence.execute("SET LOCAL brain.writer_contract='brain-graph-v1'")
                        fence.execute("UPDATE brain.todos SET description=description WHERE false")
                except ObjectNotInPrerequisiteState:
                    counts["release_fence_checks"] = counts.get("release_fence_checks", 0) + 1
                else:
                    raise AssertionError("unadmitted writer")
        db.verify_graph_release()
        applied = db_migrations.run_pending_migrations()
        if applied != [
            "0103_graph_search.sql",
            "0104_graph_read_dependencies.sql",
            "0105_graph_packet_manifest_reads.sql",
            "0106_messaging_media.sql",
            "0107_messaging_media_evidence.sql",
            "0108_project_brief_trials.sql",
            "0109_project_brief_startup.sql",
            "0110_retry_project_brief_baselines.sql",
            "0111_project_brief_review_replay.sql",
            "0112_meeting_evidence_revisions.sql",
            "0113_scope_graph_access_and_invalidation.sql",
            "0114_personal_record_ownership.sql",
            "0116_learning_context_indexes.sql",
            "0117_learning_query_paths.sql",
            "0118_unaccent_search_triggers.sql",
            "0119_learning_throughput.sql", "0120_calendar_and_history.sql", "0121_bounded_recovery.sql", "0122_history_and_recovery_turns.sql", "0123_review_and_alias_coverage.sql", "0124_learning_recovery.sql", "0125_history_reconciliation.sql", "0126_proposal_reads.sql", "0127_whatsapp_alternate_address.sql", "0128_brief_span_replay.sql", "0129_whatsapp_history_probe.sql", "0130_document_enhancement_recovery.sql", "0131_graph_context_reads.sql", "0132_review_context.sql", "0133_learning_candidates.sql", "0134_knowledge_waits.sql", "0135_claim_summary_inputs.sql", "0136_graph_dependency_reads.sql", "0137_whatsapp_backfill_pause.sql", "0138_multiple_google_calendar_accounts.sql", "0139_slack_messaging.sql", "0140_slack_workspace_connections.sql", "0141_proposal_reanalysis.sql", "0142_knowledge_clarifications.sql", "0143_instruction_authority.sql", "0144_profile_reads.sql", "0145_identity_review.sql", "0146_identity_context.sql", "0147_identity_controls.sql", "0148_question_admission.sql", "0149_reconcile_learning_receipts.sql", "0150_identity_feedback.sql", "0151_confirmed_identity_review.sql", "0152_confirmed_context.sql", "0153_work_context.sql", "0154_work_feedback.sql", "0155_event_participant_review.sql", "0156_proactive.sql", "0157_proactive_cards.sql", "0158_proactive_recovery.sql", "0159_feedback.sql",
        ]:
            raise AssertionError("Unexpected post-cutover migration")
        if db_migrations.run_pending_migrations():
            raise AssertionError("Migration was reapplied on startup")
        counts["startup_checks"] += 2
        if empty:
            exercise_chat_workspace()
            from graph_proactive_rehearsal import exercise_proactive
            exercise_proactive(OWNER, OTHER)
            from proposed_events import get_owned_proposal

            draft = get_owned_proposal(OWNER, "legacy-event-draft")
            if draft["evidence"]["event_update"]["id"] != "legacy-draft-target" or draft[
                "suggested_contact_ids"
            ] != ["legacy-draft-contact"]:
                raise AssertionError("Event draft API projection")
            try:
                get_owned_proposal(OTHER, "legacy-event-draft")
            except LookupError:
                counts["event_draft_api_checks"] = 2
            else:
                raise AssertionError("Private event draft leaked")
        exercise()
        exercise_associations()
        exercise_native_records()
        exercise_claims()
        exercise_delivery()
        exercise_private_challenge()
        exercise_read_role()
        exercise_merge_history()
        exercise_delivery_recovery()
        exercise_erasure_and_embedded_references()
        if empty:
            exercise_single_owner_contact_erasure()
            exercise_briefing_tasks()
        if providers:
            import graph_messenger_rehearsal as archive

            archive.exercise()
            counts.update({"archive_" + k: v for k, v in archive.counts.items()})
        exercise_learning_context()
        if followups:
            import graph_wait_rehearsal as replay

            cases = json.loads((SQL.parent / "tests/fixtures/graph_followups.json").read_text())
            for index, case in enumerate(cases):
                for order in ("wait_first", "history_first"):
                    replay.run_case(case, order, index)
            counts.update({"followup_" + k: v for k, v in replay.counts.items()})
            counts["followup_cases"] = len(cases)
        if empty:
            with db.get_conn() as conn:
                mismatch = conn.execute("""WITH
                    prior AS MATERIALIZED (SELECT DISTINCT * FROM graph_direct_inputs),
                    scoped AS MATERIALIZED (
                        SELECT DISTINCT n.node_id AS dependent_id,d.input_id
                        FROM graph_nodes n CROSS JOIN LATERAL graph_inputs_for(n.node_id) d
                    )
                    SELECT EXISTS(
                        (TABLE prior EXCEPT TABLE scoped)
                        UNION ALL (TABLE scoped EXCEPT TABLE prior)
                    ) AS mismatch""").fetchone()["mismatch"]
            if mismatch:
                raise AssertionError("Scoped graph traversal changed its dependency set")
            counts["dependency_parity_checks"] = 1
            with db.get_conn() as conn:
                mismatch = conn.execute("""WITH
                    prior AS MATERIALIZED (SELECT DISTINCT * FROM graph_direct_inputs),
                    scoped AS MATERIALIZED (
                        SELECT DISTINCT d.dependent_id,n.node_id AS input_id
                        FROM graph_nodes n CROSS JOIN LATERAL graph_dependents_for(n.node_id) d
                    )
                    SELECT EXISTS(
                        (TABLE prior EXCEPT TABLE scoped)
                        UNION ALL (TABLE scoped EXCEPT TABLE prior)
                    ) AS mismatch""").fetchone()["mismatch"]
                if mismatch:
                    raise AssertionError("Scoped reverse traversal changed its dependency set")
                for owner in (OWNER, OTHER):
                    conn.execute("SELECT set_config('brain.graph_viewer',%s,true)", (owner,))
                    mismatch = conn.execute("""WITH bulk AS MATERIALIZED (
                            SELECT node_id FROM graph_readable_roots(ARRAY(SELECT node_id FROM graph_nodes))
                        )
                        SELECT EXISTS(SELECT FROM graph_nodes n LEFT JOIN bulk b USING(node_id)
                            WHERE graph_can_read_nodes(ARRAY[n.node_id]) <> (b.node_id IS NOT NULL)) AS mismatch"""
                    ).fetchone()["mismatch"]
                    if mismatch:
                        raise AssertionError("Bulk graph visibility disagrees with single-record reads")
                    counts["bulk_visibility_checks"] = counts.get("bulk_visibility_checks", 0) + 1
                    mismatch = conn.execute("""WITH prior AS MATERIALIZED (
                            SELECT node_id FROM graph_messenger_denials UNION
                            SELECT node_id FROM graph_wait_denials
                        )
                        SELECT EXISTS(SELECT FROM graph_nodes n LEFT JOIN prior p USING(node_id)
                            WHERE graph_native_denies(n.node_id) IS DISTINCT FROM (p.node_id IS NOT NULL)) AS mismatch""").fetchone()["mismatch"]
                    if mismatch:
                        raise AssertionError("Scoped native access changed a graph denial")
            counts["reverse_dependency_parity_checks"] = 1
            counts["native_access_parity_checks"] = 2
        if wal:
            from graph_wal_rehearsal import recover

            counts.update(recover(params, target))
        if restore:
            from graph_restore_rehearsal import verify_restore

            counts.update(verify_restore(params, target, OWNER, graph_schema="brain_graph"))


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--clean-install", action="store_true")
    parser.add_argument("--restore", action="store_true")
    parser.add_argument("--followups", action="store_true")
    parser.add_argument("--wal", action="store_true")
    parser.add_argument("--providers", action="store_true")
    options = parser.parse_args()
    logging.disable(logging.CRITICAL)
    try:
        with (
            open(os.devnull, "w") as quiet,
            contextlib.redirect_stdout(quiet),
            contextlib.redirect_stderr(quiet),
        ):
            run(
                options.clean_install,
                options.restore,
                options.followups,
                options.wal,
                options.providers,
            )
    except Exception as exc:
        frames = traceback.extract_tb(exc.__traceback__)
        print(
            type(exc).__name__,
            getattr(exc, "sqlstate", None),
            getattr(exc, "graph_release_section", None),
            [(Path(f.filename).name, f.lineno) for f in frames[-5:]],
            file=sys.stderr,
        )
        raise SystemExit(1) from None
    print(json.dumps(counts, sort_keys=True, indent=2))
