"""Exercise the actual preflight and startup without writing to the original local database."""

import argparse
import contextlib
import logging
import os
import sys
import tempfile
from pathlib import Path

import psycopg
from graph_clean_install import install, rebuild
from graph_preflight import decision_rows, run_preflight
from graph_rehearsal_db import local_rehearsal
from psycopg.rows import dict_row

OWNER = "graph-deploy-fixture@example.invalid"


def run(populated, prior_output=None, startup=False):
    from graph_release_admin import start_graph_release

    from graph_cutover.deployment import ASSIGNMENTS, OMISSIONS, write_private_json

    with local_rehearsal(
        "graph_release_fixture_", (OWNER,), empty=not populated, graph_schema="brain_graph"
    ) as (params, target):
        info = {**params, "dbname": target}
        from db import verify_graph_release
        from db_migrations import _MIGRATIONS_DIR, _load_migration_files, run_pending_migrations

        release = next(m for m in _load_migration_files(_MIGRATIONS_DIR) if m.version == "0102")
        if populated:
            if startup:
                # The reviewed source contains test-only views over legacy
                # tables. Rebuild the native baseline just as the atomic
                # release rehearsal does, preserving the approved inputs.
                rebuild(params, target, convert_now=False)
            with psycopg.connect(**info, row_factory=dict_row) as conn:
                conn.read_only = True
                decisions = decision_rows(conn.cursor(), "graph_identity_rehearsal")
                expected_tasks = conn.execute('SELECT count(*) AS tasks FROM brain.todos').fetchone()['tasks']
            owners = {row['assignee_owner'] for row in decisions[ASSIGNMENTS]}
            owner = next(iter(owners)) if len(owners) == 1 else None
            approved, remaining = run_preflight(info, release, decisions, owner)
            if prior_output:
                write_private_json(prior_output, {"decisions": decisions})
            assert approved["ready"] and not remaining
            with psycopg.connect(**info) as conn:
                assert conn.execute("SELECT to_regnamespace('brain_graph') IS NULL").fetchone()[0]
            result = {"populated_preflight_reviews": len(remaining)}
            if startup:
                with tempfile.TemporaryDirectory(prefix="graph-populated-startup-") as directory:
                    os.environ["BRAIN_GRAPH_CUTOVER_DIR"] = directory
                    write_private_json(Path(directory) / "approved.json", approved)
                    assert run_pending_migrations(graph_startup=start_graph_release) == [
                        "0102_graph_authority.sql",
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
                    ]
                    verify_graph_release()
                    with psycopg.connect(**info) as conn:
                        assert (
                            conn.execute(
                                "SELECT count(*) FROM brain_graph.graph_binary_heads WHERE predicate='ASSIGNED_TO'"
                            ).fetchone()[0]
                            == expected_tasks
                        )
                    with psycopg.connect(**info) as conn:
                        rows = conn.execute("""SELECT
                         (SELECT count(*) FROM brain_graph.graph_search_documents WHERE kind='task')=(SELECT count(*) FROM brain.todos),
                         (SELECT count(*) FROM brain_graph.graph_search_documents WHERE kind='project')=(SELECT count(*) FROM brain.intelligence_projects)""").fetchone()
                        assert all(rows)
                    result["populated_search_backfill_checks"] = 2
                    result["populated_startup_checks"] = 2
            return result
        install(params, target, convert_now=False)
        with psycopg.connect(**info) as conn:
            conn.execute("SET LOCAL search_path=brain,public")
            conn.execute(
                "INSERT INTO conversation_threads(id,user_email) VALUES('deploy-review-thread',%s)",
                (OWNER,),
            )
            conn.execute("""INSERT INTO todos(todo_id,description,assignee_kind) VALUES
              ('deploy-old','synthetic prior decision','user'),('deploy-new','synthetic new decision','user')""")
            first = conn.execute(
                "SELECT created_at FROM todos WHERE todo_id='deploy-old'"
            ).fetchone()[0]
            conn.commit()
        decisions = {
            ASSIGNMENTS: [
                {"todo_id": "deploy-old", "created_at": first.isoformat(), "assignee_owner": OWNER}
            ],
            OMISSIONS: [],
        }
        held, remaining = run_preflight(info, release, decisions, None)
        assert (
            not held["ready"]
            and len(remaining) == 1
            and remaining[0]["action"] == "repair_source"
        )
        approved, remaining = run_preflight(info, release, decisions, OWNER)
        assert approved["ready"] and not remaining and len(approved["decisions"][ASSIGNMENTS]) == 2
        with tempfile.TemporaryDirectory(prefix="graph-startup-fixture-") as directory:
            result = Path(directory)
            os.environ["BRAIN_GRAPH_CUTOVER_DIR"] = directory
            write_private_json(result / "approved.json", approved)
            with psycopg.connect(**info) as writer:
                writer.execute("UPDATE brain.todos SET description=description WHERE todo_id='deploy-old'")
                try:
                    run_pending_migrations(graph_startup=start_graph_release)
                except psycopg.errors.LockNotAvailable:
                    assert not (result / "before-0102.dump").exists()
                else:
                    raise AssertionError("Startup accepted an active legacy writer")
                writer.rollback()
            with psycopg.connect(**info) as conn:
                assert conn.execute("SELECT to_regnamespace('brain_graph') IS NULL").fetchone()[0]
                conn.execute("SET LOCAL search_path=brain,public")
                conn.execute("""INSERT INTO todos(todo_id,description,assignee_kind) VALUES
                  ('deploy-late','synthetic unreviewed after preflight','user')""")
                conn.commit()
            try:
                run_pending_migrations(graph_startup=start_graph_release)
            except psycopg.Error as error:
                assert getattr(error, "sqlstate", None) == "P0001"
            else:
                raise AssertionError("Startup accepted an unreviewed change")
            with psycopg.connect(**info) as conn:
                assert conn.execute("SELECT to_regnamespace('brain_graph') IS NULL").fetchone()[0]
                conn.execute("SET LOCAL search_path=brain,public")
                conn.execute("DELETE FROM todos WHERE todo_id='deploy-late'")
                conn.commit()
            assert run_pending_migrations(graph_startup=start_graph_release) == [
                "0102_graph_authority.sql",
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
            ]
            verify_graph_release()
            backups = list(result.glob("before-0102.dump"))
            assert len(backups) == 1 and all(
                path.stat().st_mode & 0o777 == 0o600 for path in backups
            )
            assert run_pending_migrations(graph_startup=start_graph_release) == []
            assert list(result.glob("before-0102.dump")) == backups
            # Exercise the image's actual shell entrypoint with a stand-in
            # server so the rehearsal cannot start workers or call a model.
            import shlex
            import subprocess

            mock_bin = result / "bin"
            mock_bin.mkdir()
            python = mock_bin / "python"
            python.write_text("#!/bin/sh\nexec " + shlex.quote(sys.executable) + ' "$@"\n')
            python.chmod(0o700)
            server = mock_bin / "uvicorn"
            server.write_text(
                '#!/bin/sh\nset -eu\n[ "$*" = "app:api --host 0.0.0.0 --port 8000" ]\nprintf ready\n'
            )
            server.chmod(0o700)
            # Use the same entrypoint arguments. The script's workdir is /app
            # in the image and the orchestrator worktree in this rehearsal.
            env = {**os.environ, "PATH": str(mock_bin) + ":" + os.environ["PATH"]}
            launched = subprocess.run(
                ["sh", "scripts/start_orchestrator.sh"],
                env=env,
                text=True,
                capture_output=True,
                check=True,
            )
            assert launched.stdout == "ready"
        return {
            "missing_owner_reviews": 1,
            "automatic_task_assignments": 1,
            "carried_task_approvals": 1,
            "startup_drift_rollbacks": 1,
            "active_legacy_writer_rejections": 1,
            "startup_admission_checks": 2,
            "container_entrypoint_checks": 1,
            "private_local_backups": len(backups),
        }


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--populated", action="store_true")
    parser.add_argument("--prior-output", type=Path)
    parser.add_argument(
        "--startup", action="store_true", help="Apply 0102 to the disposable populated copy"
    )
    args = parser.parse_args()
    logging.disable(logging.CRITICAL)
    try:
        with (
            open(os.devnull, "w") as quiet,
            contextlib.redirect_stdout(quiet),
            contextlib.redirect_stderr(quiet),
        ):
            counts = run(args.populated, args.prior_output, args.startup)
    except Exception as exc:
        import traceback

        frames = traceback.extract_tb(exc.__traceback__)
        print(
            type(exc).__name__,
            getattr(exc, "sqlstate", None),
            getattr(exc, "graph_release_section", None),
            [(Path(f.filename).name, f.lineno) for f in frames[-5:]],
            file=sys.stderr,
        )
        raise SystemExit(1) from None
    import json

    print(json.dumps(counts, sort_keys=True))
