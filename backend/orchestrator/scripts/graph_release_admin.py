"""Manage graph admission from an offline operator session."""

import argparse
import logging
import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))


def start_graph_release(conn, migration):
    """Prepare a restore point only when 0102 is pending."""
    import json
    import os
    import tempfile

    from graph_preflight import settings, source_identity

    from graph_cutover.deployment import (
        ARTIFACT_DIR,
        dump_database,
        lock_legacy_writers,
        verify_dump,
    )

    directory = Path(os.environ.get("BRAIN_GRAPH_CUTOVER_DIR", str(ARTIFACT_DIR)))
    plan_file = directory / "approved.json"
    lock_legacy_writers(conn)
    target = source_identity(conn)
    decisions = None
    if plan_file.exists():
        plan = json.loads(plan_file.read_text())
        if (
            not plan["ready"]
            or plan["target"] != target
            or plan["migration_checksum"] != migration.checksum
        ):
            raise RuntimeError("Run the graph preflight for this database and migration")
        decisions = plan["decisions"]
    else:
        with conn.cursor() as cur:
            cur.execute("""SELECT EXISTS(SELECT FROM brain.todos) OR
                EXISTS(SELECT FROM brain.intelligence_sources) OR
                EXISTS(SELECT FROM brain.intelligence_projects) OR
                EXISTS(SELECT FROM brain.contacts) OR EXISTS(SELECT FROM brain.events) OR
                EXISTS(SELECT FROM brain.documents) OR EXISTS(SELECT FROM brain.conversation_threads)
                OR EXISTS(SELECT FROM brain.messaging_accounts) AS populated""")
            if cur.fetchone()["populated"]:
                raise RuntimeError("The populated database requires a ready graph preflight plan")

    directory.mkdir(mode=0o700, parents=True, exist_ok=True)
    with tempfile.NamedTemporaryFile(dir=directory, delete=False) as archive:
        temp = Path(archive.name)
        try:
            info = settings()
            dump_database(info, archive)
            archive.flush()
            os.fsync(archive.fileno())
            archive.seek(0)
            verify_dump(info, archive)
            temp.replace(directory / "before-0102.dump")
        finally:
            temp.unlink(missing_ok=True)
    print("graph_pre_cutover_backup_created", flush=True)
    return decisions


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument(
        "action",
        choices=(
            "convert",
            "startup",
            "fence",
            "open",
            "status",
            "erasure-holds",
            "review-erasure-hold",
            "erase-shared-contact",
        ),
    )
    parser.add_argument("--output", type=int)
    parser.add_argument("--erasure", type=int)
    parser.add_argument("--disposition", choices=("keep", "discard"))
    parser.add_argument("--contact-node", type=int)
    parser.add_argument("--brain-owner")
    args = parser.parse_args()
    if args.action == "erase-shared-contact" and not (args.contact_node and args.brain_owner):
        parser.error("Provide the authorized --contact-node and the single --brain-owner")
    if args.action == "review-erasure-hold" and None in (
        args.output,
        args.erasure,
        args.disposition,
    ):
        parser.error("Provide --output, --erasure and --disposition for the reviewed hold")
    from db import get_conn
    from db_migrations import run_pending_migrations

    if args.action == "startup":
        from db import GRAPH_TASK_SCHEMA, POSTGRES_SCHEMA, verify_graph_release

        if GRAPH_TASK_SCHEMA != "brain_graph" or POSTGRES_SCHEMA != "brain":
            raise RuntimeError(
                "Graph startup requires BRAIN_GRAPH_SCHEMA=brain_graph and POSTGRES_SCHEMA=brain"
            )
        applied = run_pending_migrations(graph_startup=start_graph_release)
        verify_graph_release()
        if "0102_graph_authority.sql" in applied:
            print("graph_cutover_complete", flush=True)
        return
    if args.action == "convert":
        applied = run_pending_migrations(offline_graph=True, graph_startup=start_graph_release)
        print(f"migrations_applied={len(applied)}")
        return
    with get_conn() as conn:
        with conn.cursor() as cur:
            if args.action == "erase-shared-contact":
                cur.execute(
                    "SELECT brain_graph.graph_operator_erase_shared_contact(%s,%s) AS result",
                    (args.contact_node, args.brain_owner),
                )
                result = cur.fetchone()["result"]
                conn.commit()
                print(result["status"])
                return
            if args.action == "erasure-holds":
                cur.execute("""SELECT n.kind,count(*) AS holds FROM brain_graph.graph_output_holds h
                    JOIN brain_graph.graph_nodes n ON n.node_id=h.output_id GROUP BY n.kind ORDER BY n.kind""")
                for row in cur.fetchall():
                    print(f"{row['kind']}={row['holds']}")
                return
            if args.action == "review-erasure-hold":
                cur.execute(
                    "SELECT brain_graph.graph_review_output_hold(%s,%s,%s) AS reviewed",
                    (args.output, args.erasure, args.disposition),
                )
                result = cur.fetchone()["reviewed"]
                conn.commit()
                print(f"holds_reviewed={int(result)}")
                return
            if args.action in ("open", "fence"):
                cur.execute(
                    """UPDATE brain_graph.graph_release_state
                   SET admission=%s,opened_at=CASE WHEN %s THEN clock_timestamp() ELSE opened_at END
                   WHERE singleton AND contract='brain-graph-v1'""",
                    ("open" if args.action == "open" else "fenced", args.action == "open"),
                )
                if cur.rowcount != 1:
                    raise RuntimeError("Unknown writer contract")
            cur.execute(
                "SELECT admission FROM brain_graph.graph_release_state WHERE singleton AND contract='brain-graph-v1'"
            )
            row = cur.fetchone()
            if not row:
                raise RuntimeError("Unknown writer contract")
        conn.commit()
        print("admission=" + row["admission"])


if __name__ == "__main__":
    logging.disable(logging.CRITICAL)
    try:
        main()
    except Exception as exc:
        if type(exc) is RuntimeError:
            print(str(exc), file=sys.stderr)
        else:
            print(
                type(exc).__name__,
                getattr(exc, "sqlstate", None),
                getattr(exc, "graph_release_section", None),
                file=sys.stderr,
            )
        raise SystemExit(1) from None
