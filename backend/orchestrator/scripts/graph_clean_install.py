"""Build a blank disposable database through native bootstrap, the migration ledger and conversion."""

import re
import subprocess
from pathlib import Path

import psycopg
from graph_foundation import build as foundation
from graph_identity_map import build as identity_map


def install(params, target, *, convert_now=True):
    import db_migrations

    if params["host"] != "127.0.0.1" or not re.fullmatch(
        r"graph_release_fixture_[0-9a-f]{32}", target
    ):
        raise ValueError("expected local release fixture")
    backend = Path(__file__).resolve().parents[1]
    with psycopg.connect(**params, dbname=target) as conn:
        if conn.execute("SELECT to_regnamespace('brain') IS NOT NULL").fetchone()[0]:
            raise ValueError("expected a blank database")
        conn.execute((backend.parent / "db/init.sql").read_text())
    applied = db_migrations.run_pending_migrations(through="0101")
    if convert_now:
        convert(params, target, empty=True)
    return {"clean_migrations_applied": len(applied)}


def rebuild(params, target, *, convert_now=True):
    """Discard derived rehearsal state only on a disposable clone, retaining reviewed inputs."""
    if params["host"] != "127.0.0.1" or not re.fullmatch(
        r"graph_release_fixture_[0-9a-f]{32}", target
    ):
        raise ValueError("expected local release fixture")
    with psycopg.connect(**params, dbname=target) as conn:
        conn.execute("""DO $$ BEGIN
          IF current_database() !~ '^graph_release_fixture_[0-9a-f]{32}$'
           OR obj_description('graph_identity_rehearsal'::regnamespace,'pg_namespace') IS DISTINCT FROM
             'Digital Brain private typed identity rehearsal v1'
           OR obj_description('graph_core_rehearsal'::regnamespace,'pg_namespace') IS DISTINCT FROM
             'Digital Brain private graph foundation rehearsal v1' THEN RAISE EXCEPTION 'Unexpected baseline'; END IF;
        END $$""")
        conn.execute(
            "CREATE TEMP TABLE saved_assignments AS TABLE graph_identity_rehearsal.reviewed_task_assignees"
        )
        conn.execute(
            "CREATE TEMP TABLE saved_omissions AS TABLE graph_identity_rehearsal.reviewed_missing_links"
        )
        native = """SELECT classid,objid,objsubid FROM pg_depend
            WHERE refclassid='pg_namespace'::regclass AND refobjid='brain'::regnamespace"""
        conn.execute("CREATE TEMP TABLE native_catalog AS " + native)
        conn.execute("DROP SCHEMA graph_core_rehearsal,graph_identity_rehearsal CASCADE")
        if conn.execute("SELECT EXISTS(TABLE native_catalog EXCEPT " + native + ")").fetchone()[0]:
            raise RuntimeError("native objects unexpectedly removed")
        conn.execute("CREATE SCHEMA graph_identity_rehearsal")
        conn.execute(
            "COMMENT ON SCHEMA graph_identity_rehearsal IS 'Digital Brain private typed identity rehearsal v1'"
        )
        conn.execute("REVOKE ALL ON SCHEMA graph_identity_rehearsal FROM PUBLIC")
        reviewed = (
            Path(__file__).resolve().parents[1] / "graph_cutover/reviewed_identity_decisions.sql"
        )
        conn.execute(reviewed.read_text().split("CREATE OR REPLACE VIEW", 1)[0])
        conn.execute(
            "INSERT INTO graph_identity_rehearsal.reviewed_task_assignees TABLE saved_assignments"
        )
        conn.execute(
            "INSERT INTO graph_identity_rehearsal.reviewed_missing_links TABLE saved_omissions"
        )
    if convert_now:
        convert(params, target, empty=False)
    return {"native_baseline_rebuilds": 1}


def convert(params, target, *, empty):
    if params["host"] != "127.0.0.1" or not re.fullmatch(
        r"graph_release_fixture_[0-9a-f]{32}", target
    ):
        raise ValueError("expected local release fixture")
    sock = Path.home() / ".docker/run/docker.sock"
    if not sock.is_socket():
        sock = Path("/var/run/docker.sock")
    for ddl in (identity_map(), foundation(empty_install=empty)):
        run = subprocess.run(
            [
                "docker",
                "--host",
                "unix://" + str(sock),
                "exec",
                "-i",
                "memdb",
                "psql",
                "-X",
                "-qAt",
                "-v",
                "ON_ERROR_STOP=1",
                "-v",
                "VERBOSITY=sqlstate",
                "-U",
                params["user"],
                "-d",
                target,
                "-f",
                "-",
            ],
            input=ddl,
            text=True,
            capture_output=True,
            check=False,
        )
        if run.returncode:
            code = re.search(r"ERROR:\s+([0-9A-Z]{5})\b", run.stderr)
            line = re.search(r"psql:<stdin>:(\d+):", run.stderr)
            raise CleanInstallError(
                code[1] if code else None, int(line[1]) if line else 0
            ) from None


class CleanInstallError(Exception):
    def __init__(self, sqlstate, line):
        self.sqlstate = sqlstate
        self.line = line
