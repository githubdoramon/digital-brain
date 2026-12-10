"""Logically restore a fenced disposable graph database inside the same local server."""

import re
import subprocess
from pathlib import Path
from time import monotonic
from uuid import uuid4

import psycopg
from psycopg import sql


def verify_restore(params, source, owner, *, graph_schema="graph_core_rehearsal"):
    if (
        not re.fullmatch("graph_release_fixture_[0-9a-f]{32}", source)
        or params["host"] != "127.0.0.1"
    ):
        raise ValueError("restore requires a disposable local release fixture")
    name = "graph_restored_fixture_" + uuid4().hex
    sock = Path.home() / ".docker/run/docker.sock"
    if not sock.is_socket():
        sock = Path("/var/run/docker.sock")
    docker = ["docker", "--host", "unix://" + str(sock), "exec", "-i", "memdb"]
    results = {}
    with psycopg.connect(**params, dbname="postgres", autocommit=True) as admin:
        admin.execute(sql.SQL("CREATE DATABASE {} TEMPLATE template0").format(sql.Identifier(name)))
        try:
            start = monotonic()
            # Both streams stay within the local Docker/PG host. The server
            # never sends database contents or database error details to stdout.
            with subprocess.Popen(
                [
                    *docker,
                    "pg_dump",
                    "--format=custom",
                    "--compress=1",
                    "--username",
                    params["user"],
                    source,
                ],
                stdout=subprocess.PIPE,
                stderr=subprocess.DEVNULL,
            ) as dump:
                restored = subprocess.run(
                    [
                        *docker,
                        "pg_restore",
                        "--exit-on-error",
                        "--single-transaction",
                        "--username",
                        params["user"],
                        "--dbname",
                        name,
                    ],
                    check=False,
                    stdin=dump.stdout,
                    stdout=subprocess.DEVNULL,
                    stderr=subprocess.DEVNULL,
                )
                dump.stdout.close()
                if restored.returncode or dump.wait():
                    raise RuntimeError("local logical restore failed")
            results["backup_and_restore_seconds"] = round(monotonic() - start)
            with (
                psycopg.connect(**params, dbname=source) as original,
                psycopg.connect(**params, dbname=name) as restored_db,
            ):
                for conn in (original, restored_db):
                    conn.execute("SET LOCAL brain.writer_contract='brain-graph-v1'")
                    conn.execute(
                        sql.SQL("SET LOCAL search_path={},brain,pg_catalog").format(
                            sql.Identifier(graph_schema)
                        )
                    )
                    conn.execute("SELECT set_config('brain.graph_viewer',%s,true)", (owner,))
                # Keep digests in local memory. Compare complete multisets,
                # including per-consumer acknowledgments and authorized pins.
                tables = original.execute(
                    """SELECT schemaname,tablename FROM pg_tables
                    WHERE schemaname IN ('brain',%s,%s) ORDER BY schemaname,tablename""",
                    (
                        graph_schema,
                        "brain_graph_conversion"
                        if graph_schema == "brain_graph"
                        else "graph_identity_rehearsal",
                    ),
                ).fetchall()
                for namespace, tab in tables:
                    # Order-independent fingerprints avoid large in-memory sorts.
                    query = sql.SQL("""SELECT count(*),sum(hashtextextended(to_jsonb(r)::text,0)::numeric),
                        sum(hashtextextended(to_jsonb(r)::text,1)::numeric) FROM {}.{} r""").format(
                        sql.Identifier(namespace), sql.Identifier(tab)
                    )
                    if original.execute(query).fetchone() != restored_db.execute(query).fetchone():
                        raise AssertionError("restore content mismatch")
                    results["restored_relations_checked"] = (
                        results.get("restored_relations_checked", 0) + 1
                    )
                item = ("release-project-task",)
                before = restored_db.execute(
                    "SELECT project_id,membership_id,membership_version FROM graph_project_memberships WHERE kind='task' AND record_id=%s ORDER BY project_id",
                    item,
                ).fetchall()
                if (
                    len(before) != 2
                    or before
                    != original.execute(
                        "SELECT project_id,membership_id,membership_version FROM graph_project_memberships WHERE kind='task' AND record_id=%s ORDER BY project_id",
                        item,
                    ).fetchall()
                ):
                    raise AssertionError("restored project pins")
                restored_db.execute(
                    "SELECT graph_project_link('release-project-first','task',%s,true,NULL,NULL,'rejoin')",
                    item,
                )
                if (
                    restored_db.execute("SELECT count(*) FROM graph_changes").fetchone()
                    != original.execute("SELECT count(*) FROM graph_changes").fetchone()
                ):
                    raise AssertionError("restored retry emitted another change")
                results["post_restore_command_checks"] = 2
        finally:
            admin.execute(sql.SQL("DROP DATABASE {} WITH (FORCE)").format(sql.Identifier(name)))
    return results
