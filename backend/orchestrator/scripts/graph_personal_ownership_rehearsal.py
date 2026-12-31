"""Rehearse legacy adoption and two-account isolation in disposable PostgreSQL."""

import json
from pathlib import Path
from unittest.mock import patch

from graph_clean_install import install
from graph_rehearsal_db import local_rehearsal
from psycopg.errors import InsufficientPrivilege

OWNER = "personal-owner@example.invalid"
OTHER = "personal-other@example.invalid"


def check_part_projection(conn):
    """Cover migration, overlapping chunks, late receipts and replay eligibility."""
    def assert_parity():
        assert not conn.execute("""SELECT EXISTS(
            (TABLE intelligence_part_projection EXCEPT TABLE intelligence_source_parts)
            UNION ALL (TABLE intelligence_source_parts EXCEPT TABLE intelligence_part_projection)
        ) AS mismatch""").fetchone()["mismatch"]

    assert_parity()
    conn.execute("INSERT INTO intelligence_state(user_email) VALUES (%s) ON CONFLICT DO NOTHING", (OWNER,))
    source = conn.execute("""INSERT INTO intelligence_sources(kind,entity_id,owner_email,fingerprint,payload)
        VALUES ('message','chunk-test',%s,'v1',jsonb_build_object('text',repeat('x',5001)))
        RETURNING source_id""", (OWNER,)).fetchone()["source_id"]
    assert conn.execute("SELECT array_agg(part ORDER BY part) AS parts FROM intelligence_source_parts WHERE source_id=%s",
                        (source,)).fetchone()["parts"] == [0, 1]
    conn.execute("INSERT INTO intelligence_processed(user_email,source_id,part) VALUES (%s,%s,1)", (OWNER,source))
    conn.execute("INSERT INTO knowledge_learning(user_email,source_id,part) VALUES (%s,%s,1) ON CONFLICT DO NOTHING", (OWNER,source))
    assert_parity()
    conn.execute("DELETE FROM intelligence_processed WHERE source_id=%s", (source,))
    conn.execute("DELETE FROM knowledge_learning WHERE source_id=%s", (source,))
    assert_parity()
    conn.execute("""UPDATE intelligence_sources SET historical=true,payload=jsonb_build_object('text','short')
                    WHERE source_id=%s""", (source,))
    assert_parity()
    conn.execute("DELETE FROM intelligence_sources WHERE source_id=%s", (source,))
    assert_parity()


def check_event_questions(conn):
    """Recheck open questions on upgrade and when the same event's roster changes."""
    import graph_associations
    import knowledge_naming

    with conn.cursor() as cur:
        cur.execute("""SELECT source_id FROM intelligence_sources
            WHERE kind='event' AND entity_id='legacy-event' ORDER BY source_id DESC LIMIT 1""")
        sid = cur.fetchone()["source_id"]
        cur.execute("""INSERT INTO knowledge_learning(user_email,source_id,part,status)
            VALUES (%s,%s,0,'deferred') ON CONFLICT (user_email,source_id,part)
            DO UPDATE SET status='deferred'""", (OWNER, sid))
        assert cur.rowcount == 1
        cur.execute("""INSERT INTO knowledge_waits
            (user_email,source_id,part,claim_key,claim,contacts,question_state,review_until)
            SELECT %s,%s,0,k,'{"reason":"ambiguous_person"}','{}',state,now()+age_days*interval '1 day'
            FROM (VALUES ('open','optional',1),('restored','restored',1),('archived','optional',-1))
            AS cases(k,state,age_days)""", (OWNER, sid))

        def states():
            cur.execute("SELECT claim_key,question_state FROM knowledge_waits WHERE source_id=%s", (sid,))
            return {r["claim_key"]: r["question_state"] for r in cur.fetchall()}

        migration = Path(__file__).resolve().parents[1] / "db_migrations/0155_event_participant_review.sql"
        cur.execute(migration.read_text())
        pending = {"open": "pending", "restored": "restored", "archived": "optional"}
        assert states() == pending
        cur.execute("""UPDATE knowledge_waits SET question_state='quiet',question_reason='linked'
            WHERE source_id=%s AND claim_key='open'""", (sid,))
        args = (cur, "EVENT_CONTACT", "legacy-event", "legacy-contact")
        assert not graph_associations.change(*args)
        assert states()["open"] == "quiet"
        assert graph_associations.change(*args, False)
        assert states() == pending
        row = {"entity_id": "legacy-event", "kind": "event"}
        assert not knowledge_naming.event_people(cur, OWNER, row)
        cur.execute("""UPDATE knowledge_waits SET question_state='action'
            WHERE source_id=%s AND claim_key='open'""", (sid,))
        assert graph_associations.change(*args)
        assert states() == pending
        assert len(knowledge_naming.event_people(cur, OWNER, row)) == 1
        conn.rollback()


def check_contact_ranking(conn):
    """Denied newer associations must not consume the eight visible slots."""
    import intelligence
    import intelligence_graph

    with conn.cursor() as cur:
        for index in range(10):
            event = f"rank-{index}"
            cur.execute("""INSERT INTO events(id,start_date,title,summary)
                VALUES(%s,now()+(%s+1)*interval '1 day','Fixture','Synthetic agenda')""", (event, index))
            cur.execute("SELECT graph_change_association('EVENT_CONTACT',%s,'legacy-contact',true,'{}')", (event,))
        cur.execute("""DELETE FROM graph_read_grants WHERE node_id=(
            SELECT node_id FROM graph_node_origins WHERE relation='events' AND row_key='["rank-9"]')""")
        assert cur.rowcount == 1
        source = {"kind": "contact_note", "payload": {"contact_id": "legacy-contact"}}
        _, _, related, _, _ = intelligence_graph.expand(
            cur, OWNER, [source], "fixture", [], [], [], [], [], [], intelligence._current, intelligence.CHUNK_SIZE
        )
        assert [row["id"] for row in related] == [f"rank-{n}" for n in range(8, 0, -1)]


def check_review_coverage():
    """Only successfully reviewed parts may cover another open run."""
    from datetime import timedelta

    import db
    import intelligence

    with db.get_conn() as conn:
        ids = [row["source_id"] for row in conn.execute("""
            INSERT INTO intelligence_sources(kind,entity_id,owner_email,fingerprint,payload)
            SELECT 'message','review-'||i,%s,'v1','{"text":"Example"}'
            FROM generate_series(1,3) i RETURNING source_id""", (OWNER,))]
        first, retry, late = ids
        conn.execute("""INSERT INTO intelligence_processed(user_email,source_id)
            SELECT %s,unnest(%s::bigint[])""", (OWNER, ids))
        cutoff = conn.execute("SELECT clock_timestamp() AS t").fetchone()["t"]
        run = conn.execute("""INSERT INTO intelligence_runs(run_id,user_email,slot,cutoff,lease_token,lease_until)
            VALUES ('newer',%s,'newer',%s,'token',now()+interval '1 minute') RETURNING *""",
            (OWNER, cutoff+timedelta(hours=1))).fetchone()
        conn.execute("""INSERT INTO intelligence_runs(run_id,user_email,slot,cutoff,review_cursor)
            VALUES ('older',%s,'older',%s,%s)""", (OWNER, cutoff, first-1))
        conn.commit()

    def remaining():
        with db.get_conn() as conn, conn.cursor() as cur:
            backlog = intelligence.review_backlog(cur, OWNER)
            return next(row["remaining"] for row in backlog if row["slot"] == "older")

    def fresh():
        return intelligence.next_batch(OWNER, cutoff, review=True, fresh_only=True, after_source=first-1)

    assert remaining() == 3
    batch = fresh()
    assert [r["source_id"] for r in batch] == ids
    intelligence.apply_batch(OWNER, run, batch[:2], {}, [], review=True, advance_review=True)
    assert remaining() == 1
    assert [r["source_id"] for r in fresh()] == [late]
    with db.get_conn() as conn:
        conn.execute("""INSERT INTO intelligence_failures
            (user_email,source_id,part,review,knowledge_only,error_code,next_attempt_at)
            VALUES (%s,%s,0,true,false,'invalid_request',now())""", (OWNER,retry))
        conn.commit()
    assert retry in [r["source_id"] for r in intelligence.next_batch(OWNER, cutoff, review=True, retry_only=True)]
    assert first in [r["source_id"] for r in intelligence.next_batch(
        OWNER, cutoff+timedelta(hours=2), review=True, fresh_only=True, after_source=first-1)]


def check_late_seed():
    import db
    import knowledge_jobs

    knowledge_jobs.initialize_owner(OWNER)
    with db.get_conn() as conn:
        ids = conn.execute("""INSERT INTO intelligence_sources(kind,entity_id,owner_email,fingerprint,payload)
            SELECT 'message','seed-'||i,%s,'v1',jsonb_build_object('text','Seed example',
                'sent_at',now()-i*interval '1 day') FROM generate_series(0,1) i RETURNING source_id""",
            (OWNER,)).fetchall()
        conn.commit()
    knowledge_jobs.initialize_owner(OWNER)
    with db.get_conn() as conn:
        queued = conn.execute("SELECT source_id FROM knowledge_learning WHERE source_id=ANY(%s)",
                              ([r["source_id"] for r in ids],)).fetchall()
        assert queued == ids[1:], queued


def run():
    from graph_request_context import as_viewer

    with local_rehearsal("graph_release_fixture_", (OWNER, OTHER), empty=True, graph_schema="brain_graph") as (params, target):
        import contacts
        import db
        import events
        import google_place_cache
        from db_migrations import run_pending_migrations
        from places import ingest_place
        from schemas import ContactIn, PlaceIn, TodoIn
        from todos import ingest_todo

        install(params, target, convert_now=False)
        run_pending_migrations(through="0113", graph_startup=lambda *_: None)
        with db.get_conn() as conn:
            conn.execute("INSERT INTO contacts(contact_id,display_name,comments) VALUES('legacy-contact','Fixture contact','Fixture note')")
            conn.execute("INSERT INTO events(id,start_date,title) VALUES('legacy-event',now(),'Legacy meeting')")
            conn.execute("INSERT INTO todos(todo_id,description,analysis_owner) VALUES('explicit-task','Fixture task',%s)", (OTHER,))
            conn.execute("INSERT INTO documents(document_id,title,file_path,file_name) VALUES('legacy-document','Fixture document','fixture-file','fixture.txt')")
            conn.execute("SELECT set_config('brain.graph_viewer',%s,true)", (OWNER,))
            conn.execute("SELECT graph_change_association('EVENT_CONTACT','legacy-event','legacy-contact',true,'{}')")
            conn.commit()

        assert run_pending_migrations(through="0119") == [
            "0114_personal_record_ownership.sql", "0116_learning_context_indexes.sql",
            "0117_learning_query_paths.sql", "0118_unaccent_search_triggers.sql", "0119_learning_throughput.sql",
        ]
        with as_viewer(OWNER), db.get_conn() as conn:
            conn.execute("INSERT INTO intelligence_state(user_email) VALUES(%s) ON CONFLICT DO NOTHING", (OWNER,))
            replay = conn.execute("""INSERT INTO intelligence_sources(kind,entity_id,owner_email,fingerprint,payload)
                VALUES ('message','wait-test',%s,'v1','{"text":"An unresolved claim","conversation_id":"trial"}')
                RETURNING source_id""", (OWNER,)).fetchone()["source_id"]
            conn.execute("""INSERT INTO knowledge_learning(user_email,source_id,status,attempts)
                VALUES (%s,%s,'deferred',2)""", (OWNER, replay))
            conn.execute("UPDATE events SET start_date=now()+interval '1 day', summary=repeat('a',5100)")
            conn.execute("UPDATE events SET summary='Changed agenda'")
            conn.execute("INSERT INTO messaging_accounts(account_id,user_email,provider) VALUES('fixture',%s,'whatsapp')", (OWNER,))
            conn.execute("""INSERT INTO whatsapp_history_cursors
                (account_id,external_chat_id,oldest_message_id,oldest_from_me,oldest_timestamp_ms,state,attempts,reason)
                VALUES ('fixture','a','anchor',false,1700000000000,'waiting',2,'empty_response'),
                       ('fixture','b','anchor',false,1700000000000,'stalled',3,'source_unavailable'),
                       ('fixture','c','anchor',false,1700000000000,'complete',1,'source_exhausted')""")
            conn.commit()
        assert run_pending_migrations() == ["0120_calendar_and_history.sql", "0121_bounded_recovery.sql", "0122_history_and_recovery_turns.sql", "0123_review_and_alias_coverage.sql", "0124_learning_recovery.sql", "0125_history_reconciliation.sql", "0126_proposal_reads.sql", "0127_whatsapp_alternate_address.sql", "0128_brief_span_replay.sql", "0129_whatsapp_history_probe.sql", "0130_document_enhancement_recovery.sql", "0131_graph_context_reads.sql", "0132_review_context.sql", "0133_learning_candidates.sql", "0134_knowledge_waits.sql", "0135_claim_summary_inputs.sql", "0136_graph_dependency_reads.sql", "0137_whatsapp_backfill_pause.sql", "0138_multiple_google_calendar_accounts.sql", "0139_slack_messaging.sql", "0140_slack_workspace_connections.sql", "0141_proposal_reanalysis.sql", "0142_knowledge_clarifications.sql", "0143_instruction_authority.sql", "0144_profile_reads.sql", "0145_identity_review.sql", "0146_identity_context.sql", "0147_identity_controls.sql", "0148_question_admission.sql", "0149_reconcile_learning_receipts.sql", "0150_identity_feedback.sql", "0151_confirmed_identity_review.sql", "0152_confirmed_context.sql", "0153_work_context.sql", "0154_work_feedback.sql", "0155_event_participant_review.sql", "0156_proactive.sql", "0157_proactive_cards.sql", "0158_proactive_recovery.sql", "0159_feedback.sql"]
        with as_viewer(OWNER), db.get_conn() as conn:
            import intelligence

            assert conn.execute("SELECT status,attempts FROM knowledge_learning WHERE source_id=%s",
                                (replay,)).fetchone() == {"status": "pending", "attempts": 0}
            conn.execute("""INSERT INTO knowledge_waits(user_email,source_id,part,claim_key,claim,contacts)
                VALUES (%s,%s,0,'test','{}','{}')""", (OWNER, replay))
            conn.commit()
            with as_viewer(OTHER), db.get_conn() as other:
                assert not other.execute("SELECT 1 FROM knowledge_waits").fetchall()
            import knowledge_waits

            conn.execute("UPDATE knowledge_learning SET status='deferred' WHERE source_id=%s", (replay,))
            followup = conn.execute("""INSERT INTO intelligence_sources(kind,entity_id,owner_email,fingerprint,payload)
                VALUES ('message','wait-reply',%s,'v2','{"text":"An answer","conversation_id":"trial"}')
                RETURNING source_id""", (OWNER,)).fetchone()["source_id"]
            assert knowledge_waits.revisit(conn.cursor(), OWNER) == 1
            assert conn.execute("SELECT wake FROM knowledge_waits").fetchone()["wake"] == {f"{followup}:0":"conversation"}
            conn.execute("""INSERT INTO messaging_identities(identity_id,account_id,external_id)
                VALUES ('wait-author','fixture','wait-author')""")
            conn.execute("SELECT graph_link_identity('wait-author','legacy-contact','manual')")
            conn.execute("UPDATE knowledge_waits SET wake=NULL,contacts=ARRAY['contact:legacy-contact']")
            knowledge_waits.signal(conn.cursor(), OWNER, ["identity:wait-author"],
                                   [{"source_id": followup, "part": 0}])
            assert conn.execute("SELECT wake FROM knowledge_waits").fetchone()["wake"] == {
                f"{followup}:0": "contact_evidence"
            }
            # A linked author must dirty both subjects after the participant lookup change.
            with conn.transaction(force_rollback=True):
                conn.execute("DELETE FROM knowledge_summaries WHERE user_email=%s", (OWNER,))
                event = conn.execute("""SELECT source_id FROM intelligence_sources
                    WHERE kind='event' AND entity_id='legacy-event' ORDER BY source_id DESC LIMIT 1""").fetchone()
                intelligence._save_knowledge(conn.cursor(), OWNER, {
                    "subject_ref": "identity:wait-author", "predicate": "fixture",
                    "status": "current", "statement": "Changed agenda",
                    "evidence": [{"source_id": event["source_id"], "part": 0, "quote": "Changed agenda"}],
                })
                subjects = conn.execute("SELECT subject_ref FROM knowledge_summaries WHERE user_email=%s", (OWNER,))
                assert {r["subject_ref"] for r in subjects} == {"identity:wait-author","contact:legacy-contact"}
            conn.execute("DELETE FROM intelligence_sources WHERE source_id IN (%s,%s)", (replay,followup))
            assert not conn.execute("SELECT 1 FROM knowledge_waits").fetchall()
            cursor = conn.execute("""SELECT state,attempts,oldest_timestamp_ms FROM whatsapp_history_cursors
                                     WHERE account_id='fixture' ORDER BY external_chat_id""").fetchall()
            assert [(r["state"], r["attempts"]) for r in cursor] == [("ready",0),("stalled",3),("complete",1)]
            assert all(r["oldest_timestamp_ms"] == 1700000000000 for r in cursor)
            with conn.cursor() as cur:
                now = cur.execute("SELECT now() AS stamp").fetchone()["stamp"]
                report = intelligence.progress_with_cursor(cur, OWNER, now)
                assert report["calendar_skips"] == {"superseded": 2}, report
                assert report["calendar_backlog"][0]["occurrences"] == 1
                cur.execute("UPDATE events SET is_cancelled=true")
                cur.execute("UPDATE events SET is_cancelled=true")
                cur.execute("UPDATE events SET is_cancelled=false")
                report = intelligence.progress_with_cursor(cur, OWNER, now)
                assert report["calendar_skips"] == {"superseded": 3, "cancelled": 1}, report
                assert report["remaining_by_kind"]["event"] == 1
                cur.execute("""INSERT INTO intelligence_failures
                    (user_email,source_id,part,review,knowledge_only,error_code,next_attempt_at)
                    SELECT user_email,source_id,part,true,false,'invalid_request',now()
                    FROM intelligence_processed WHERE skip_reason IS NOT NULL""")
                assert intelligence.progress_with_cursor(cur, OWNER, now)["review_retrying"] == 0
            conn.commit()
        # Exercise the mobile reader under the real personal role, including
        # the identity name projection and the alternate account boundary.
        from routes.proposal_reads import read_proposals

        with as_viewer(OWNER), db.get_conn() as conn:
            conn.execute("""INSERT INTO messaging_identities(identity_id,account_id,external_id,display_name)
                         VALUES ('fixture-identity','fixture','123@lid','Test assignee')""")
            conn.execute("""SELECT graph_archive_node('messaging_identities',jsonb_build_array('fixture-identity'),
                         'identity',graph_task_actor())""")
            conn.execute("""INSERT INTO graph_proposals(proposal_id,user_email,kind,dedupe_key,payload,evidence,reason)
                         VALUES ('sample',%s,'task','sample',
                         '{"statement":"fixture","assignee_kind":"identity","assignee_ref":"fixture-identity"}',
                         '[]','fixture')""", (OWNER,))
            conn.commit()
            # 0153 hides delegated work for this original account by default.
            assert not read_proposals("intelligence", intelligence.list_proposals, OWNER)
            conn.execute("UPDATE intelligence_state SET owner_tasks_only=false WHERE user_email=%s", (OWNER,))
            conn.commit()
            rows = read_proposals("intelligence", intelligence.list_proposals, OWNER)
            assert len(rows) == 1 and rows[0]["assignee_name"] == "Test assignee"
            from graph_projects import PENDING_PROPOSALS

            def lock_pending():
                return conn.execute(f"""SELECT v.payload,v.evidence FROM {PENDING_PROPOSALS}
                    WHERE v.user_email=%s AND v.proposal_id='sample' FOR UPDATE OF locked""", (OWNER,)).fetchone()

            def check_page():
                page = conn.execute("SELECT * FROM graph_review_proposals(ARRAY['sample'])").fetchall()
                assert page == conn.execute("SELECT * FROM graph_proposals WHERE proposal_id='sample'").fetchall()

            import project_brief_evidence

            trial_id = conn.execute("""INSERT INTO project_brief_trials(trial_id,owner_email,state)
                VALUES (gen_random_uuid(),%s,'{}') RETURNING trial_id""", (OWNER,)).fetchone()["trial_id"]
            conn.execute("""INSERT INTO project_brief_inputs(trial_id,node_id)
                SELECT %s,d.decision_node FROM graph_proposal_decisions d JOIN graph_node_origins o
                ON d.proposal_node=o.node_id WHERE o.relation='intelligence_proposals' AND o.row_key='["sample"]'""",
                (trial_id,))
            with conn.cursor() as cur:
                assert project_brief_evidence.inputs_readable(cur, trial_id)
            check_page()
            assert lock_pending()["payload"]["assignee_ref"] == "fixture-identity"
            # A revoked decision hides the whole proposal, even from the owner.
            conn.execute("""DELETE FROM graph_read_grants WHERE node_id IN (
                SELECT decision_node FROM graph_proposal_decisions d JOIN graph_node_origins o
                ON d.proposal_node=o.node_id WHERE o.relation='intelligence_proposals' AND o.row_key='["sample"]')""")
            check_page()
            with conn.cursor() as cur:
                assert not project_brief_evidence.inputs_readable(cur, trial_id)
            assert lock_pending() is None
            conn.rollback()

            # An invisible result on page one must be replaced by the next
            # visible result in order. Compare all fields to the canonical view.
            import intelligence_graph

            conn.execute("""INSERT INTO graph_proposals(proposal_id,user_email,kind,dedupe_key,payload,evidence,reason)
                SELECT 'page-'||i,%s,'task','page-'||i,'{"statement":"pagefixture"}','[]','fixture'
                FROM generate_series(1,61) i""", (OWNER,))
            denied = conn.execute("""SELECT proposal_id FROM graph_proposals
                WHERE payload->>'statement'='pagefixture' ORDER BY created_at DESC,proposal_id LIMIT 1""").fetchone()
            conn.execute("""DELETE FROM graph_read_grants WHERE node_id IN (
                SELECT decision_node FROM graph_proposal_decisions d JOIN graph_node_origins o
                ON d.proposal_node=o.node_id WHERE o.relation='intelligence_proposals'
                AND o.row_key=jsonb_build_array(%s::text))""", (denied["proposal_id"],))
            expected = conn.execute("""SELECT * FROM graph_proposals WHERE payload->>'statement'='pagefixture'
                ORDER BY created_at DESC,proposal_id""").fetchall()
            assert len(expected) == 60
            with conn.cursor() as cur:
                assert intelligence_graph.related_proposals(cur, OWNER, "pagefixture", []) == expected
            conn.rollback()
        # A vote and the subsequent answer belong only to the same personal account.
        import intelligence_work_feedback as feedback
        from intelligence_work_roles import Vote

        with as_viewer(OWNER), db.get_conn() as conn:
            trace = feedback.prediction(Vote("owner", 0.923), "owner_task", "agreement")
            trace["final_decision"] = "owner_task"
            feedback.record(conn.cursor(), OWNER, "sample", "initial", trace)
            conn.commit()
        with as_viewer(OWNER):
            intelligence.resolve_proposal(OWNER, "sample", accept=False, dismissal_reason="not_mine")
        aggregate = feedback.installation_report()
        assert aggregate["initial_suggestions"][0]["totals"]["choice_false_owner"] == 1
        assert OWNER not in json.dumps(aggregate)
        for viewer, expected_count in ((OTHER, 0), (OWNER, 1)):
            with as_viewer(viewer), db.get_conn() as conn:
                report = feedback.scorecard(conn.cursor(), viewer)
                assert len(report["initial_suggestions"]) == expected_count
                for relation in ("intelligence_work_predictions", "intelligence_work_answers"):
                    assert conn.execute(
                        f"SELECT count(*) n FROM {relation} WHERE proposal_id='sample'"
                    ).fetchone()["n"] == expected_count
        # Reproduce the scheduled project-link check with the real projection,
        # then verify that another mention retains the original proposal.
        with as_viewer(OWNER), db.get_conn() as conn, conn.cursor() as cur:
            project = cur.execute("""INSERT INTO intelligence_projects(project_id,user_email,title,description)
                VALUES ('link-trial',%s,'Link trial','fixture') RETURNING version""", (OWNER,)).fetchone()
            source = cur.execute("""SELECT source_id FROM intelligence_sources
                WHERE kind='event' AND entity_id='legacy-event' ORDER BY source_id DESC LIMIT 1""").fetchone()
            finding = {
                "kind": "project_link", "statement": "Fixture", "subject_ref": "self",
                "project_id": "link-trial", "project_version": project["version"],
                "record_kind": "event", "record_id": "legacy-event",
                "evidence": [{"source_id": source["source_id"], "part": 0, "quote": "Changed agenda"}],
            }
            assert intelligence._save_proposal(cur, OWNER, finding) == "proposals_created"
            assert intelligence._save_proposal(cur, OWNER, finding) == "proposals_suppressed"
            conn.rollback()
        with as_viewer(OTHER):
            assert read_proposals("intelligence", intelligence.list_proposals, OTHER) == []
        assert run_pending_migrations() == []
        with db.get_conn() as conn:
            check_part_projection(conn)
            assert conn.execute("SELECT count(*) AS n FROM graph_scopes WHERE owner_email IS NULL").fetchone()["n"] == 0
            assert {
                r["owner_email"] for r in conn.execute(
                    "SELECT owner_email FROM intelligence_sources WHERE entity_id IN ('legacy-contact','legacy-event','legacy-document')"
                )
            } == {OWNER}
            contact_node = conn.execute("""SELECT node_id FROM graph_node_origins
                WHERE relation='contacts' AND row_key='["legacy-contact"]'""").fetchone()["node_id"]
            task_node = conn.execute("""SELECT node_id FROM graph_node_origins
                WHERE relation='todos' AND row_key='["explicit-task"]'""").fetchone()["node_id"]

        with as_viewer(OWNER), db.get_conn() as conn:
            check_event_questions(conn)
            assert conn.execute("UPDATE documents SET title='Café' WHERE document_id='legacy-document'").rowcount == 1
            assert conn.execute("SELECT count(*) AS n FROM contacts").fetchone()["n"] == 1
            assert conn.execute("SELECT count(*) AS n FROM graph_event_records").fetchone()["n"] == 1
            assert conn.execute("SELECT count(*) AS n FROM graph_event_contacts").fetchone()["n"] == 1
            assert conn.execute("SELECT graph_can_read_nodes(ARRAY[%s]) AS allowed", (contact_node,)).fetchone()["allowed"]
            assert not conn.execute("SELECT graph_can_read_nodes(ARRAY[%s]) AS allowed", (task_node,)).fetchone()["allowed"]
            # The first candidate is private to OTHER. Fill the page from later rows.
            assert conn.execute("SELECT node_id FROM graph_readable_page(%s::bigint[],1)",
                                ([task_node, contact_node],)).fetchall() == [{"node_id": contact_node}]

        with as_viewer(OTHER), db.get_conn() as conn:
            for table in ("contacts", "events", "graph_event_records", "documents", "intelligence_sources", "intelligence_source_parts"):
                assert conn.execute(f"SELECT count(*) AS n FROM {table}").fetchone()["n"] == 0
            assert conn.execute("SELECT graph_can_read_nodes(ARRAY[%s]) AS allowed", (task_node,)).fetchone()["allowed"]
            assert not conn.execute("SELECT graph_can_read_nodes(ARRAY[%s]) AS allowed", (contact_node,)).fetchone()["allowed"]
            assert conn.execute("UPDATE events SET title='Wrong account' WHERE id='legacy-event'").rowcount == 0
            try:
                with conn.transaction():
                    conn.execute("INSERT INTO graph_required_inputs VALUES(%s,%s)", (task_node, contact_node))
            except InsufficientPrivilege:
                pass
            else:
                raise AssertionError("Created a cross-account dependency")

        provider_event = {
            "id": "same-event", "summary": "Same calendar occurrence", "status": "confirmed",
            "start": {"dateTime": "2026-12-12T10:00:00+00:00"},
            "end": {"dateTime": "2026-12-12T11:00:00+00:00"},
        }
        created = {}
        with patch.object(events, "_generate_event_embedding", return_value=None), patch.object(
            contacts, "_generate_contact_embedding", return_value=None
        ):
            for owner in (OWNER, OTHER):
                with as_viewer(owner):
                    contact = ContactIn(contact_id="same-contact", display_name="Same name", external_id="same-provider-contact")
                    contacts.ingest_contact(contact)
                    event_id = events.ingest_calendar_event("google", "shared-provider-calendar", provider_event)
                    assert event_id == events.ingest_calendar_event("google", "shared-provider-calendar", provider_event)
                    task = TodoIn(todo_id="same-task", description="Personal follow-up", event_ids=[event_id])
                    ingest_todo(task, user_email=owner)
                    place = PlaceIn(place_id="same-place", name="Same place")
                    ingest_place(place)
                    google_place_cache.link_canonical_place("same-provider-place", place.place_id)
                    created[owner] = (contact.contact_id, event_id, task.todo_id, place.place_id)

        assert all(left != right for left, right in zip(created[OWNER], created[OTHER], strict=True))
        for owner, foreign in ((OWNER, OTHER), (OTHER, OWNER)):
            with as_viewer(owner), db.get_conn() as conn:
                private_contact, private_event, private_task, private_place = created[owner]
                assert db.record_job_owner("events", private_event) == owner
                assert not db.record_job_owner("events", created[foreign][1])
                assert conn.execute("SELECT owner_email FROM contacts WHERE contact_id=%s", (private_contact,)).fetchone()["owner_email"] == owner
                assert conn.execute("SELECT owner_email FROM intelligence_sources WHERE entity_id=%s", (private_event,)).fetchone()["owner_email"] == owner
                assert conn.execute("SELECT owner_email FROM todos WHERE todo_id=%s", (private_task,)).fetchone()["owner_email"] == owner
                assert events.get_event_by_id(created[foreign][1]) is None
                assert google_place_cache.get_canonical_place_id("same-provider-place") == private_place

        with as_viewer(OWNER), db.get_conn() as conn:
            check_contact_ranking(conn)
        with as_viewer(OWNER):
            check_review_coverage()
            check_late_seed()

    print("Personal ownership migration, graph constraints, imports, and two-account isolation passed")


if __name__ == "__main__":
    run()
