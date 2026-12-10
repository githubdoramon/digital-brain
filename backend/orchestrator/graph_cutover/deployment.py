"""Container cutover inputs and snapshot helpers. Never log database rows."""

import json
import os
import subprocess
import tempfile
from contextlib import contextmanager
from pathlib import Path
from uuid import uuid4

import psycopg
from psycopg import sql
from psycopg.types.json import Jsonb

ARTIFACT_DIR = Path("/app/storage/graph-cutover")
SEPARATOR = "\n-- graph release section --\n"
SCHEMA = "brain_graph_conversion"
ASSIGNMENTS = "reviewed_task_assignees"
OMISSIONS = "reviewed_missing_links"
DECISION_PATH = Path(__file__).with_name("reviewed_identity_decisions.sql")
OMIT_RELATIONS = (
    "intelligence_sources",
    "intelligence_proposals",
    "messaging_identity_links",
    "proposed_events",
    "intelligence_knowledge_revisions",
    "news_user_interactions",
)


def release_sections(content):
    return content.decode().split(SEPARATOR)


def is_identity_section(section):
    return "CREATE TEMP TABLE expected_ledger" in section


def write_private_json(path, data):
    path = Path(path)
    path.parent.mkdir(mode=0o700, parents=True, exist_ok=True)
    with tempfile.NamedTemporaryFile(mode="w", dir=path.parent, delete=False) as handle:
        temp = Path(handle.name)
        try:
            json.dump(data, handle, default=str, indent=2)
            handle.write("\n")
            handle.flush()
            os.fsync(handle.fileno())
            temp.replace(path)
        finally:
            temp.unlink(missing_ok=True)


def decision_rows(cur, schema):
    result = {}
    for table in (ASSIGNMENTS, OMISSIONS):
        query = sql.SQL("SELECT to_jsonb(d) AS decision FROM {}.{} d ORDER BY 1").format(
            sql.Identifier(schema), sql.Identifier(table)
        )
        cur.execute(query)
        result[table] = [row["decision"] for row in cur.fetchall()]
    return result


def install_decisions(cur, decisions):
    # The invariant and fingerprint checks still run against the live database.
    for table in (ASSIGNMENTS, OMISSIONS):
        qualified = sql.Identifier(SCHEMA, table)
        cur.execute(sql.SQL("DELETE FROM {}").format(qualified))
        cur.execute(
            sql.SQL("INSERT INTO {} SELECT * FROM jsonb_populate_recordset(NULL::{}, %s)").format(
                qualified, qualified
            ),
            (Jsonb(decisions[table]),),
        )

    cur.execute("""INSERT INTO brain_graph_conversion.targets(address)
        SELECT DISTINCT jsonb_build_array('principal',assignee_owner,'[]'::jsonb,'[]'::jsonb)
        FROM brain_graph_conversion.reviewed_task_assignees
        ON CONFLICT(address) DO NOTHING""")


def pg_environment(info):
    mapping = {"host": "PGHOST", "port": "PGPORT", "user": "PGUSER", "password": "PGPASSWORD"}
    env = os.environ.copy()
    for key, name in mapping.items():
        value = info.get(key)
        if value is not None:
            env[name] = str(value)
    return env


def dump_database(info, output):
    command = [
        "pg_dump",
        "--no-password",
        "--format=custom",
        "--compress=1",
        "--lock-wait-timeout=5s",
        "--dbname",
        info["dbname"],
    ]
    env = pg_environment(info)
    env["PGOPTIONS"] = "-c default_transaction_read_only=on"
    result = subprocess.run(command, env=env, stdout=output, stderr=subprocess.DEVNULL, check=False)
    if result.returncode:
        raise RuntimeError("Pre-cutover database dump failed")


def lock_legacy_writers(conn):
    # SHARE conflicts with legacy writes and allows the separate pg_dump reader.
    # Hold the locks on the conversion connection until it commits or rolls back.
    with conn.cursor() as cur:
        cur.execute("""SELECT tablename FROM pg_tables
            WHERE schemaname='brain' ORDER BY tablename""")
        tables = [sql.Identifier("brain", row["tablename"]) for row in cur.fetchall()]
        cur.execute(sql.SQL("LOCK TABLE {} IN SHARE MODE NOWAIT").format(
            sql.SQL(", ").join(tables)
        ))


@contextmanager
def restored_archive(info, archive, *, preserve_permissions=False):
    """Fully restore an archive into a database created for verification."""
    name = "brain_graph_restore_" + uuid4().hex
    scratch = {**info, "dbname": name}
    with psycopg.connect(**{**info, "dbname": "postgres"}, autocommit=True) as admin:
        admin.execute(sql.SQL("CREATE DATABASE {} TEMPLATE template0").format(sql.Identifier(name)))
        try:
            env = pg_environment(scratch)
            env.pop("PGOPTIONS", None)
            command = [
                "pg_restore", "--no-password", "--exit-on-error", "--clean",
                "--if-exists", "--single-transaction", "--dbname", name,
            ]
            if not preserve_permissions:
                command.extend(("--no-owner", "--no-acl"))
            result = subprocess.run(
                command, env=env, stdin=archive, stdout=subprocess.DEVNULL,
                stderr=subprocess.DEVNULL, check=False,
            )
            if result.returncode:
                raise RuntimeError("Could not restore isolated graph snapshot")
            yield scratch
        finally:
            admin.execute(sql.SQL("DROP DATABASE {} WITH (FORCE)").format(sql.Identifier(name)))


def verify_dump(info, archive):
    with restored_archive(info, archive, preserve_permissions=True):
        pass
