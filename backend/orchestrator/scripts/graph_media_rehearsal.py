"""Exercise messaging media on a blank disposable graph-release database."""

from __future__ import annotations

import contextlib
import json
import logging
import os
import sys
import traceback
from datetime import datetime, timezone
from pathlib import Path
from types import SimpleNamespace

from graph_clean_install import install
from graph_rehearsal_db import local_rehearsal

OWNER = "graph-media-fixture@example.invalid"
OTHER = "graph-media-outsider@example.invalid"


def run():
    with local_rehearsal("graph_release_fixture_", (OWNER, OTHER), empty=True, graph_schema="brain_graph") as (params, target):
        from db_migrations import run_pending_migrations
        install(params, target, convert_now=False)
        from personal_accounts import GOOGLE_ISSUER, resolve
        applied = run_pending_migrations(graph_startup=lambda _conn, _migration: None,
                                         account_binding=(OWNER, GOOGLE_ISSUER, "fixture-owner", OWNER, 1))
        owner, _ = resolve(GOOGLE_ISSUER, "fixture-owner", OWNER, 1)
        other, _ = resolve(GOOGLE_ISSUER, "fixture-other", OTHER, 1)
        assert "0107_messaging_media_evidence.sql" in applied
        import db
        import messaging_archive as archive
        import messaging_media_jobs as jobs
        from graph_request_context import as_viewer

        account = archive.set_connection(owner, True)
        now = datetime.now(timezone.utc).isoformat()
        record = {"kind": "message", "origin": "live", "chat": "123@s.whatsapp.net",
                  "sender": "123@s.whatsapp.net", "id": "example", "sent_at": now,
                  "effective_at": now, "outgoing": False, "name": "Person", "title": "",
                  "self_jid": "456@s.whatsapp.net", "body": "Caption", "reply_id": None,
                  "attachments": [{"type": "audio", "filename": "", "size": 10}]}
        assert archive.stage_records(account["account_id"], account["generation"], [record]) == 1
        archive.drain_once()
        with db.get_conn() as conn, conn.cursor() as cur:
            cur.execute("UPDATE messaging_media_jobs SET status='downloaded',detected_kind='audio'")
            conn.commit()
        job = jobs.claim_processing()
        assert job is not None
        result = SimpleNamespace(kind="transcript", text="rare graph media transcript", model="fixture", inspection_status="not_checked")
        assert jobs.complete(job, result)
        with as_viewer(owner):
            hits = archive.search(owner, "rare graph media transcript")
            assert len(hits) == 1 and "[Audio transcript]" in hits[0]["body"]
            assert "rare graph media transcript" in archive.message_context(owner, hits[0]["message_id"])["messages"][0]["body"]
        with as_viewer(other):
            assert not archive.search(other, "rare graph media transcript")
        with db.get_conn() as conn, conn.cursor() as cur:
            cur.execute("""SELECT s.fingerprint=md5(intelligence_message_payload(m)::text) AS current
                FROM intelligence_sources s JOIN messaging_messages m ON m.message_id=s.entity_id
                WHERE s.kind='message' AND s.entity_id=%s ORDER BY s.source_id DESC LIMIT 1""", (job["message_id"],))
            assert cur.fetchone()["current"]
        with as_viewer(owner), db.get_conn() as conn, conn.cursor() as cur:
            cur.execute("""SELECT graph_explicit_erase(o.node_id) AS receipt FROM intelligence_sources s
                JOIN graph_node_origins o ON o.relation='intelligence_sources'
                  AND o.row_key=jsonb_build_array(s.source_id::text)
                WHERE s.kind='message' AND s.entity_id=%s ORDER BY s.source_id DESC LIMIT 1""",
                (job["message_id"],))
            assert cur.fetchone()["receipt"]["status"] in {"erased", "held_for_review"}
            conn.commit()
        with as_viewer(owner):
            assert not archive.search(owner, "rare graph media transcript")
        with db.get_conn() as conn, conn.cursor() as cur:
            cur.execute("SELECT count(*) AS n FROM messaging_media_jobs WHERE message_id=%s", (job["message_id"],))
            assert cur.fetchone()["n"] == 0
            cur.execute("UPDATE messaging_messages SET attachments=attachments WHERE message_id=%s", (job["message_id"],))
            cur.execute("SELECT count(*) AS n FROM messaging_media_jobs WHERE message_id=%s", (job["message_id"],))
            assert cur.fetchone()["n"] == 0
            conn.commit()
        with as_viewer(owner), db.get_conn() as conn, conn.cursor() as cur:
            cur.execute("""SELECT graph_explicit_erase(node_id) AS receipt FROM graph_node_origins
                WHERE relation='messaging_messages' AND row_key=jsonb_build_array(%s::text)""", (job["message_id"],))
            assert cur.fetchone()["receipt"]["status"] in {"erased", "held_for_review"}
            conn.commit()
        with db.get_conn() as conn, conn.cursor() as cur:
            cur.execute("SELECT count(*) AS n FROM messaging_media_jobs WHERE message_id=%s", (job["message_id"],))
            assert cur.fetchone()["n"] == 0
            cur.execute("SELECT count(*) AS n FROM messaging_media_cleanup WHERE job_id=%s", (job["job_id"],))
            assert cur.fetchone()["n"] == 1
        return {"migration": True, "graph_search": True, "owner_scope": True,
                "current_evidence": True, "explicit_erasure": True}


if __name__ == "__main__":
    logging.disable(logging.CRITICAL)
    try:
        with open(os.devnull, "w") as quiet, contextlib.redirect_stdout(quiet), contextlib.redirect_stderr(quiet):
            outcome = run()
    except Exception as exc:
        frames = traceback.extract_tb(exc.__traceback__)
        print(type(exc).__name__, getattr(exc, "sqlstate", None),
              [(Path(f.filename).name, f.lineno) for f in frames[-6:]], file=sys.stderr)
        raise SystemExit(1) from None
    print(json.dumps(outcome, sort_keys=True))
