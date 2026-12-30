# ruff: noqa: F811
"""Recovery needs a completion for the same owner, part and operation."""

from pathlib import Path

import intelligence
import learning_progress
from tests.test_intelligence import OTHER, OWNER, database, setup_owner  # noqa: F401
from tests.test_learning_batches import queue

RECOVER = (
    (Path(__file__).resolve().parents[1] / "db_migrations/0149_reconcile_learning_receipts.sql")
    .read_text()
    .split(";", 1)[1]
)


def test_cleanup_respects_independent_receipts_and_manual_retry(database):
    setup_owner(database)
    setup_owner(database, OTHER)
    parts = queue(database, 7, kind="message")
    with database() as conn:
        conn.execute("ALTER TABLE intelligence_processed ADD COLUMN IF NOT EXISTS skip_reason text")
        for i, key in enumerate(parts):
            conn.execute(
                """INSERT INTO intelligence_failures
                   (user_email,source_id,part,review,knowledge_only,error_code,attempts,next_attempt_at)
                   VALUES (%s,%s,0,%s,%s,'invalid_evidence',3,CASE WHEN %s THEN now() END)""",
                (OWNER, key, i == 2, i in (1, 4), i == 6),
            )
        # Independent reviews, other owners, different parts and live retries survive.
        for i in (0, 2, 4, 5, 6):
            conn.execute(
                "INSERT INTO intelligence_processed(user_email,source_id,part) VALUES(%s,%s,%s)",
                (OWNER, parts[i], int(i == 5)),
            )
        conn.execute(
            "INSERT INTO intelligence_processed(user_email,source_id,part) VALUES(%s,%s,0)",
            (OTHER, parts[3]),
        )
        conn.execute(
            "UPDATE knowledge_learning SET status='done' WHERE source_id=ANY(%s)",
            ([parts[1], parts[3]],),
        )
        conn.execute(RECOVER)
        conn.execute(RECOVER)
        saved = conn.execute("SELECT source_id FROM intelligence_failures ORDER BY source_id")
        assert [r["source_id"] for r in saved] == parts[2:]
        coverage = learning_progress.capture_coverage(conn.cursor(), OWNER)
        assert coverage["work"]["paused"] == 3
        assert coverage["work"]["retrying"] == 0
    assert intelligence.retry_failures(OWNER) == 3
    with database() as conn:
        rows = conn.execute(
            "SELECT source_id FROM intelligence_failures WHERE attempts=0 ORDER BY source_id"
        )
        assert [r["source_id"] for r in rows] == [parts[2], parts[3], parts[5]]


def test_duplicate_cleanup_keeps_revisions_live_work_and_questions(database):
    setup_owner(database)
    with database() as conn:
        ids = []
        for i in range(8):
            key = conn.execute(
                """INSERT INTO intelligence_sources(kind,entity_id,owner_email,fingerprint,payload,duplicate_of_source_id)
                   VALUES ('contact_note','alex',%s,%s,'{}',%s) RETURNING source_id""",
                (OWNER, str(i), ids[0] if ids else None),
            ).fetchone()["source_id"]
            ids.append(key)
            conn.execute(
                """INSERT INTO knowledge_learning(user_email,source_id,status,lease_until,on_demand)
                   VALUES (%s,%s,%s,CASE WHEN %s THEN now()+interval '1 hour' ELSE now()-interval '1 hour' END,%s)""",
                (OWNER, key, "running" if i in (2, 3) else "pending", i == 3, i == 4),
            )
        conn.execute(
            """INSERT INTO knowledge_waits(user_email,source_id,part,claim_key,claim,contacts)
                     VALUES(%s,%s,0,'claim','{}','{}')""",
            (OWNER, ids[5]),
        )
        conn.execute(
            """INSERT INTO knowledge_review_answers
                     (user_email,source_id,part,claim_key,fingerprint,question,contact_id)
                     VALUES(%s,%s,0,'claim','version','{}','alex')""",
            (OWNER, ids[6]),
        )
        conn.execute(
            "UPDATE knowledge_learning SET last_success_at=now() WHERE source_id=%s", (ids[7],)
        )
        conn.execute("ALTER TABLE intelligence_processed ADD COLUMN IF NOT EXISTS skip_reason text")
        conn.execute(RECOVER)
        rows = conn.execute("SELECT source_id FROM knowledge_learning ORDER BY source_id")
        assert [r["source_id"] for r in rows] == [ids[0], *ids[3:]]
        assert (
            conn.execute(
                "SELECT count(*) n FROM intelligence_sources WHERE kind='contact_note'"
            ).fetchone()["n"]
            == 8
        )


def test_first_routed_review_only_rechecks_open_unanswered_choices(database):
    import knowledge_waits

    setup_owner(database)
    setup_owner(database, OTHER)
    parts = queue(database, 10)
    foreign = queue(database, 1, owner=OTHER)[0]
    with database() as conn, conn.cursor() as cur:
        cur.execute("ALTER TABLE intelligence_processed ADD COLUMN IF NOT EXISTS skip_reason text")
        cur.execute(RECOVER)
        cur.execute(
            "INSERT INTO knowledge_backfills(user_email) VALUES (%s),(%s) ON CONFLICT DO NOTHING",
            (OWNER, OTHER),
        )
        cur.execute("UPDATE knowledge_learning SET status='deferred'")
        cur.execute(
            "UPDATE knowledge_backfills SET identity_routing_started_at='2026-01-01' WHERE user_email=%s",
            (OWNER,),
        )
        for i, key in enumerate([*parts, foreign]):
            cur.execute(
                """INSERT INTO knowledge_waits(user_email,source_id,part,claim_key,claim,contacts,
                   question_state,review_until,answer_contact,evidence_only,wake)
                   VALUES(%s,%s,0,'key','{"reason":"ambiguous_person"}','{}',%s,
                   now()+%s*interval '1 day',%s,%s,CASE WHEN %s THEN '{"contact":"change"}'::jsonb END)""",
                (
                    OTHER if key == foreign else OWNER,
                    key,
                    {0: "action", 1: "optional", 2: "quiet", 3: "ignored", 4: "restored"}.get(
                        i, "optional"
                    ),
                    -1 if i == 5 else 1,
                    "alex" if i == 6 else None,
                    i == 7,
                    i == 8,
                ),
            )
        cur.execute(
            "UPDATE knowledge_learning SET lease_until=now()+interval '1 hour' WHERE source_id=%s",
            (parts[9],),
        )
        assert knowledge_waits.start_routed_reviews(cur, OWNER) == 2
        cur.execute("""SELECT identity_routing_started_at='2026-01-01' AS original,
                              identity_feedback_started_at IS NOT NULL AS started
                       FROM knowledge_backfills WHERE user_email=%s""", (OWNER,))
        assert cur.fetchone() == {"original": True, "started": True}
        cur.execute(
            "SELECT source_id FROM knowledge_waits WHERE recheck_identity ORDER BY source_id"
        )
        assert [r["source_id"] for r in cur.fetchall()] == parts[:2]
        cur.execute("UPDATE knowledge_waits SET recheck_identity=false")
        assert knowledge_waits.start_routed_reviews(cur, OWNER) == 0
        assert knowledge_waits.start_routed_reviews(cur, OTHER) == 1
