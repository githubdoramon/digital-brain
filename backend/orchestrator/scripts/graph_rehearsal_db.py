"""Disposable file-copy databases on the verified local memdb server."""

import json
import os
import subprocess
from contextlib import contextmanager
from pathlib import Path
from uuid import uuid4

import psycopg
from psycopg import sql


@contextmanager
def local_rehearsal(prefix, owners, *, empty=False, graph_schema="graph_core_rehearsal", container=None):
    # Keep credentials in process memory. No remote Docker contexts or DSNs.
    container = container or os.getenv("GRAPH_REHEARSAL_CONTAINER", "memdb")
    sock = Path.home() / ".docker/run/docker.sock"
    if not sock.is_socket():
        sock = Path("/var/run/docker.sock")
    command = ["docker", "--host", "unix://" + str(sock), "exec", container, "sh", "-c"]

    def local_value(script):
        return subprocess.check_output(
            [*command, script], text=True, stderr=subprocess.DEVNULL
        ).strip()

    port = (
        subprocess.check_output([*command[:3], "port", container, "5432/tcp"], text=True)
        .splitlines()[0]
        .rsplit(":", 1)[1]
    )
    user = local_value('printf %s "$POSTGRES_USER"')
    password = local_value('printf %s "$POSTGRES_PASSWORD"')
    source = local_value('printf %s "${POSTGRES_DB:-$POSTGRES_USER}"')
    if prefix not in (
        "graph_task_fixture_",
        "graph_messenger_fixture_",
        "graph_wait_fixture_",
        "graph_release_fixture_",
    ):
        raise ValueError("unrecognized_rehearsal")
    target = prefix + uuid4().hex
    params = {"host": "127.0.0.1", "port": port, "user": user, "password": password}
    with psycopg.connect(**params, dbname="postgres", autocommit=True) as admin:
        local_system = local_value(
            'psql -XAt -U "$POSTGRES_USER" -d postgres -c "select system_identifier from pg_control_system()"'
        )
        if (
            str(admin.execute("SELECT system_identifier FROM pg_control_system()").fetchone()[0])
            != local_system
        ):
            raise RuntimeError("local_target_mismatch")
        admin.execute(
            sql.SQL("CREATE DATABASE {} TEMPLATE {} STRATEGY FILE_COPY").format(
                sql.Identifier(target), sql.Identifier("template0" if empty else source)
            )
        )
        try:
            os.environ.update(
                POSTGRES_HOST="127.0.0.1",
                POSTGRES_PORT=port,
                POSTGRES_USER=user,
                POSTGRES_PASSWORD=password,
                POSTGRES_DB=target,
                POSTGRES_SCHEMA="brain",
                GRAPH_TASK_SCHEMA=graph_schema,
                BRAIN_GRAPH_SCHEMA=graph_schema,
                GOOGLE_CLIENT_IDS="synthetic-local-client",
                DEV_BYPASS_AUTH="false",
                ALLOWED_USERS=",".join(owners),
                CURRENT_USER_INFO=json.dumps({"email": owners[0]}),
            )
            yield params, target
        finally:
            admin.execute(sql.SQL("DROP DATABASE {} WITH (FORCE)").format(sql.Identifier(target)))
