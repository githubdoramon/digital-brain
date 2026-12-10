"""Replay acknowledged graph writes from a pre-write base backup on isolated PostgreSQL."""

import re
import subprocess
from pathlib import Path


def recover(params, database):
    if params["host"] != "127.0.0.1" or not re.fullmatch(
        r"graph_release_fixture_[a-f0-9]{32}", database
    ):
        raise ValueError("Expected disposable clean release fixture")
    sock = Path.home() / ".docker/run/docker.sock"
    if not sock.is_socket():
        sock = Path("/var/run/docker.sock")
    docker = ["docker", "--host", "unix://" + str(sock)]
    image = subprocess.check_output(
        [*docker, "inspect", "--format", "{{.Image}}", "memdb"], text=True
    ).strip()
    if not re.fullmatch(r"sha256:[a-f0-9]{64}", image):
        raise ValueError("Unknown local PostgreSQL image")
    # Only the clean-install caller supplies a dump. No connection leaves the
    # local Docker host. The recovery cluster has neither ports nor host mounts.
    shell = r"""
set -eu
mkdir -p /tmp/archive
initdb -D /tmp/primary -A trust >/dev/null
cat >> /tmp/primary/postgresql.conf <<'CONF'
listen_addresses=''
unix_socket_directories='/tmp'
archive_mode=on
archive_command='test -f /tmp/archive/%f || cp %p /tmp/archive/%f'
CONF
export PGHOST=/tmp
pg_ctl -D /tmp/primary -l /tmp/pglog -w start >/dev/null
createdb fixture
pg_restore --exit-on-error --no-owner --no-acl -d fixture
pg_basebackup -D /tmp/backup -X stream -c fast
psql -XqAt -v ON_ERROR_STOP=1 -d fixture <<'SQL'
SET search_path=brain_graph,brain,pg_catalog;
SET brain.writer_contract='brain-graph-v1';
SET brain.graph_viewer='project-fixture@example.invalid';
INSERT INTO intelligence_projects(project_id,user_email,title,description) VALUES('wal-project','project-fixture@example.invalid','synthetic','fixture');
SELECT graph_project_link('wal-project','task','release-project-task',true,NULL,NULL,'wal-add');
SELECT pg_create_restore_point('graph_acknowledged');
INSERT INTO intelligence_projects(project_id,user_email,title,description) VALUES('wal-after','project-fixture@example.invalid','synthetic','fixture');
SELECT pg_switch_wal();
SQL
pg_ctl -D /tmp/primary -m fast -w stop >/dev/null
cat >> /tmp/backup/postgresql.conf <<'CONF'
archive_mode=off
restore_command='cp /tmp/archive/%f %p'
recovery_target_name='graph_acknowledged'
recovery_target_action='promote'
CONF
touch /tmp/backup/recovery.signal
pg_ctl -D /tmp/backup -l /tmp/recoverylog -w start >/dev/null
for i in $(seq 1 60); do
  [ "$(psql -XAt -d fixture -c 'SELECT pg_is_in_recovery()')" = f ] && break
  sleep 1
done
psql -XqAt -v ON_ERROR_STOP=1 -d fixture <<'SQL'
SET search_path=brain_graph,brain,pg_catalog;
SET brain.writer_contract='brain-graph-v1';
SET brain.graph_viewer='project-fixture@example.invalid';
DO $$ DECLARE old_count bigint; BEGIN
 IF pg_is_in_recovery() OR EXISTS(SELECT FROM intelligence_projects WHERE project_id='wal-after')
 OR (SELECT count(*) FROM graph_project_memberships WHERE kind='task' AND record_id='release-project-task')<>3
 OR NOT EXISTS(SELECT FROM graph_write_receipts WHERE request_key='wal-add') THEN RAISE EXCEPTION 'Lost recovery boundary'; END IF;
 SELECT count(*) INTO old_count FROM graph_changes;
 PERFORM graph_project_link('wal-project','task','release-project-task',true,NULL,NULL,'wal-add');
 IF (SELECT count(*) FROM graph_changes)<>old_count THEN RAISE EXCEPTION 'Repeated effect'; END IF;
END $$;
SQL
"""
    with subprocess.Popen(
        [*docker, "exec", "memdb", "pg_dump", "-Fc", "--username", params["user"], database],
        stdout=subprocess.PIPE,
        stderr=subprocess.DEVNULL,
    ) as export:
        restore = subprocess.run(
            [
                *docker,
                "run",
                "--rm",
                "-i",
                "--network",
                "none",
                "--user",
                "postgres",
                "--entrypoint",
                "sh",
                image,
                "-c",
                shell,
            ],
            stdin=export.stdout,
            stdout=subprocess.DEVNULL,
            stderr=subprocess.DEVNULL,
            check=False,
        )
        export.stdout.close()
        if restore.returncode or export.wait():
            raise RuntimeError("Isolated point-in-time recovery failed")
    return {"wal_recovery_points_checked": 1, "wal_recovered_memberships": 3, "wal_retry_checks": 1}
