"""Plan regression guard for graph keys projected through JSON under row security."""
import os
from pathlib import Path
from uuid import uuid4

import psycopg
import pytest
from psycopg import sql
from psycopg.rows import dict_row

import graph_saved_waits
import intelligence_reanalysis


class ArchiveProbe:
    def __init__(self, cur):
        self.cur = cur
        self.probed = set()

    def execute(self, query, params):
        for table in ("messaging_messages", "intelligence_sources"):
            if table in query:
                self.cur.execute("EXPLAIN (FORMAT JSON) " + query, params)
                nodes = [self.cur.fetchone()["QUERY PLAN"][0]["Plan"]]
                while nodes:
                    node = nodes.pop()
                    nodes.extend(node.get("Plans", []))
                    if node.get("Relation Name") == table:
                        assert node["Node Type"] != "Seq Scan", table
                        self.probed.add(table)
        return self.cur.execute(query, params)

    def __getattr__(self, key):
        return getattr(self.cur, key)


def test_archive_lookups_use_keys_under_row_security():
    dsn = os.getenv("MESSAGING_TEST_DSN")
    if not dsn:
        pytest.skip("Requires a disposable PostgreSQL instance")
    name = sql.Identifier("plan_" + uuid4().hex)
    with psycopg.connect(dsn, row_factory=dict_row) as conn, conn.cursor() as cur:
        if conn.execute("SHOW is_superuser").fetchone()["is_superuser"] != "on":
            pytest.skip("Disposable instance must support switching to a non-owner role")
        try:
            cur.execute(sql.SQL("CREATE ROLE {} NOLOGIN").format(name))
            cur.execute(sql.SQL("CREATE SCHEMA {}").format(name))
            cur.execute(sql.SQL("SET LOCAL search_path TO {}, pg_catalog").format(name))
            cur.execute((Path(__file__).parent / "fixtures/archive_plans.sql").read_text())
            cur.execute(sql.SQL("GRANT USAGE ON SCHEMA {} TO {}").format(name, name))
            cur.execute(sql.SQL("GRANT SELECT ON ALL TABLES IN SCHEMA {} TO {}").format(name, name))
            cur.execute(sql.SQL("SET LOCAL ROLE {}").format(name))
            cur.execute("SET LOCAL brain.request_owner='fixture'")
            probe = ArchiveProbe(cur)
            packet = graph_saved_waits.packet(probe, "fixture", "one")
            assert {int(m["message_id"]) for m in packet["messages"]} == set(range(1, 19)) - {3}
            assert intelligence_reanalysis._current_sources(probe, "fixture", "p") is None
            assert probe.probed == {"messaging_messages", "intelligence_sources"}
        finally:
            conn.rollback()
