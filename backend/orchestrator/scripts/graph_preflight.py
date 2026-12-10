"""Review graph cutover differences using a read-only source snapshot."""

import argparse
import hashlib
import json
import os
import sys
import tempfile
from contextlib import contextmanager
from pathlib import Path

import psycopg
from psycopg.rows import dict_row

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

from graph_cutover.deployment import (
    ARTIFACT_DIR,
    ASSIGNMENTS,
    OMISSIONS,
    OMIT_RELATIONS,
    SCHEMA,
    decision_rows,
    dump_database,
    install_decisions,
    is_identity_section,
    release_sections,
    restored_archive,
    write_private_json,
)


def settings():
    import db

    return {
        "host": db.POSTGRES_HOST,
        "port": db.POSTGRES_PORT,
        "user": db.POSTGRES_USER,
        "password": db.POSTGRES_PASSWORD,
        "dbname": db.POSTGRES_DB,
    }


def source_identity(conn):
    return conn.execute("""SELECT current_database() AS database, oid::text AS database_oid
        FROM pg_database WHERE datname=current_database()""").fetchone()


@contextmanager
def scratch_snapshot(info):
    # The only statements on the source database are pg_dump's read-only
    # snapshot. All writes below are confined to a randomly named database.
    with tempfile.TemporaryFile() as archive:
        dump_database(info, archive)
        archive.seek(0)
        with restored_archive(info, archive) as scratch:
            with psycopg.connect(**scratch, row_factory=dict_row) as conn:
                yield conn


def reviewed_decisions(path):
    if path is None:
        return {ASSIGNMENTS: [], OMISSIONS: []}
    document = json.loads(Path(path).read_text())
    return document["decisions"]


def review_token(decision):
    data = json.dumps(decision, default=str, sort_keys=True, separators=(",", ":"))
    return hashlib.sha256(data.encode()).hexdigest()[:20]


def valid_decisions(cur):
    # Prune superseded approvals. A repaired link or removed record needs no
    # second approval. An altered still-missing occurrence will appear below.
    cur.execute("""DELETE FROM brain_graph_conversion.reviewed_task_assignees d
       WHERE NOT EXISTS(SELECT FROM brain_graph_conversion.cutover_reference_map r
        WHERE r.relation='todos' AND r.path='assignee' AND r.row_key=jsonb_build_array(d.todo_id)
        AND r.cutover_outcome='assigned_by_owner')""")
    cur.execute("""DELETE FROM brain_graph_conversion.reviewed_missing_links d
       WHERE NOT EXISTS(SELECT FROM brain_graph_conversion.cutover_reference_map r
        WHERE (r.relation,r.row_key,r.path,r.occurrence)=(d.relation,d.row_key,d.path,d.occurrence)
        AND r.cutover_outcome='omit_missing_link')""")
    return decision_rows(cur, SCHEMA)


def open_items(cur, owner):
    cur.execute("""SELECT r.relation,r.row_key,r.path,r.occurrence,r.requested_kind,r.lookup_key,
           m.owner_email AS source_owner, t.created_at, t.description, r.outcome
      FROM brain_graph_conversion.cutover_reference_map r
      JOIN brain_graph_conversion.legacy_map m USING(relation,row_key)
      LEFT JOIN brain.todos t ON r.relation='todos' AND r.row_key=jsonb_build_array(t.todo_id)
      WHERE (r.cutover_outcome='missing' AND r.path<>'reply_id')
         OR (r.path='assignee' AND r.cutover_target_id IS NULL)
      ORDER BY r.relation,r.row_key,r.path,r.occurrence""")
    for row in cur.fetchall():
        decision = {
            key: row[key]
            for key in (
                "relation",
                "row_key",
                "path",
                "occurrence",
                "requested_kind",
                "lookup_key",
                "source_owner",
            )
        }
        action = "repair_source"
        approval = decision
        if (
            row["relation"] == "todos"
            and row["path"] == "assignee"
            and row["outcome"] == "missing"
            and row["requested_kind"] == "principal"
            and row["lookup_key"] == []
            and row["source_owner"] is None
            and row["created_at"] is not None
            and owner
        ):
            action = "assign_to_owner"
            approval = {
                "todo_id": row["row_key"][0],
                "created_at": row["created_at"].isoformat(),
                "assignee_owner": owner,
            }
        elif row["outcome"] == "missing" and row["relation"] in OMIT_RELATIONS:
            action = "omit_link"
        item = {
            "review_id": review_token({"action": action, **approval}),
            "action": action,
            **decision,
        }
        if row["description"] is not None:
            item["task"] = row["description"]
        yield item, approval


def run_preflight(info, migration, decisions, owner):
    content = migration.path.read_bytes()
    if hashlib.sha256(content).hexdigest() != migration.checksum:
        raise RuntimeError("Migration changed during preflight")
    identity_sql = next(
        section for section in release_sections(content) if is_identity_section(section)
    )
    with psycopg.connect(**info, row_factory=dict_row) as source:
        source.read_only = True
        target = source_identity(source)
        if source.execute(
            "SELECT to_regnamespace('brain_graph') IS NOT NULL AS installed"
        ).fetchone()["installed"]:
            return None, []
    with scratch_snapshot(info) as conn, conn.cursor() as cur:
        cur.execute("SET LOCAL max_parallel_workers_per_gather=0")
        cur.execute("SET LOCAL max_parallel_maintenance_workers=0")
        cur.execute(identity_sql)
        install_decisions(cur, decisions)
        carried = valid_decisions(cur)
        items = list(open_items(cur, owner))
        for item, decision in items:
            if item["action"] == "assign_to_owner":
                carried[ASSIGNMENTS].append(decision)
            elif item["action"] == "omit_link":
                carried[OMISSIONS].append(decision)
        if any(item["action"] != "repair_source" for item, _ in items):
            install_decisions(cur, carried)
        remaining = [item for item, _ in open_items(cur, owner)]
        return {
            "ready": not remaining,
            "migration_checksum": migration.checksum,
            "target": target,
            "decisions": valid_decisions(cur),
        }, remaining


def main():
    directory = Path(os.environ.get("BRAIN_GRAPH_CUTOVER_DIR", str(ARTIFACT_DIR)))
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument(
        "--prior", type=Path, help="Local file containing previously approved decisions"
    )
    parser.add_argument(
        "--owner", help="Single owner to assign eligible legacy tasks without an assignee"
    )
    parser.add_argument("--output", type=Path, default=directory / "approved.json")
    parser.add_argument("--review", type=Path, default=directory / "review.json")
    parser.add_argument(
        "--export-reviewed",
        type=Path,
        help="Export existing private decisions from the reviewed copy",
    )
    args = parser.parse_args()
    info = settings()
    if args.export_reviewed:
        with psycopg.connect(**info, row_factory=dict_row) as conn:
            conn.read_only = True
            with conn.cursor() as cur:
                cur.execute("""SELECT CASE WHEN to_regclass('brain_graph_conversion.reviewed_task_assignees') IS NOT NULL
                    THEN 'brain_graph_conversion' ELSE 'graph_identity_rehearsal' END AS schema_name""")
                choices = decision_rows(cur, cur.fetchone()["schema_name"])
        write_private_json(args.export_reviewed, {"decisions": choices})
        return
    if args.review.resolve() == args.output.resolve():
        parser.error("Use separate paths for the private plan and the review report")
    from db_migrations import _MIGRATIONS_DIR, _load_migration_files

    migration = next(
        item for item in _load_migration_files(_MIGRATIONS_DIR) if item.version == "0102"
    )
    plan, remaining = run_preflight(
        info, migration, reviewed_decisions(args.prior), args.owner
    )
    if plan is None:
        print("graph_already_installed")
        return
    write_private_json(args.output, plan)
    write_private_json(args.review, remaining)
    if remaining:
        print(f"review_required={len(remaining)}. Review the local file {args.review}.")
        raise SystemExit(2)
    print("review_required=0")


if __name__ == "__main__":
    try:
        main()
    except Exception as exc:
        # Database exceptions can include private rows. Report only fixed
        # application errors or SQLSTATE for diagnosis.
        if type(exc) is RuntimeError:
            print(str(exc), file=sys.stderr)
        else:
            print(type(exc).__name__, getattr(exc, "sqlstate", None), file=sys.stderr)
        raise SystemExit(1) from None
