"""Preview or apply one account's recovery after the Glimmer rollout."""
import argparse
import json
import os
from datetime import datetime

import db

# An extraction receipt never resolves an independent review failure.
CANDIDATES = """
SELECT f.user_email,f.source_id,f.part,f.review,
    CASE
      WHEN f.next_attempt_at IS NOT NULL THEN 'already_scheduled'
      WHEN NOT f.review AND d.source_id IS NOT NULL AND d.skip_reason IS NULL THEN 'obsolete'
      WHEN f.error_code='output_exhausted' AND f.attempts>=3
        AND d.skip_reason IS NULL AND (f.review OR p.processed_at IS NULL)
        AND p.learnable AND p.kind IN ('message','event','document') AND NOT p.historical
        AND p.observed_at>=st.started_at AND coalesce(p.sent_at::timestamptz>=st.started_at,true)
      THEN CASE WHEN f.review THEN 'retry_review' ELSE 'retry_extraction' END
      ELSE 'excluded'
    END AS action
FROM intelligence_failures f
JOIN intelligence_state st ON st.user_email=f.user_email
LEFT JOIN intelligence_processed d ON (d.user_email,d.source_id,d.part)=(f.user_email,f.source_id,f.part)
LEFT JOIN intelligence_source_parts p ON (p.owner_email,p.source_id,p.part)=(f.user_email,f.source_id,f.part)
WHERE f.user_email=%s AND NOT f.knowledge_only AND f.failed_at < %s
  AND f.error_code IN ('output_exhausted','invalid_request')
"""
APPLY = """
, removed AS (
    DELETE FROM intelligence_failures f USING candidates c
    WHERE c.action='obsolete' AND (f.user_email,f.source_id,f.part,f.review) =
        (c.user_email,c.source_id,c.part,c.review)
    RETURNING c.action
), queued AS (
    UPDATE intelligence_failures f SET attempts=2,batch_limit=1,next_attempt_at=now()
    FROM candidates c WHERE c.action IN ('retry_review','retry_extraction')
      AND (f.user_email,f.source_id,f.part,f.review)=(c.user_email,c.source_id,c.part,c.review)
    RETURNING c.action
)
SELECT action,count(*) AS n FROM (
    SELECT action FROM removed UNION ALL SELECT action FROM queued
    UNION ALL SELECT action FROM candidates WHERE action IN ('already_scheduled','excluded')
) changes GROUP BY action
"""


def recover(cur, owner, before, *, apply=False):
    if before.tzinfo is None:
        raise ValueError("Include the UTC offset in --before")
    cur.execute("SELECT %s <= now() AS valid", (before,))
    if not cur.fetchone()["valid"]:
        raise ValueError("Recovery cutoff must be in the past")
    lock = " FOR UPDATE OF f" if apply else ""
    summary = APPLY if apply else "SELECT action,count(*) AS n FROM candidates GROUP BY action"
    cur.execute(f"WITH candidates AS MATERIALIZED ({CANDIDATES}{lock}) {summary}", (owner, before))
    return {row["action"]: row["n"] for row in cur.fetchall()}


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--before", required=True, type=datetime.fromisoformat)
    parser.add_argument("--apply", action="store_true")
    args = parser.parse_args()
    options = "-c statement_timeout=15000 -c lock_timeout=1500 -c jit=off"
    if not args.apply:
        options += " -c default_transaction_read_only=on"
    with db.get_conn(connect_timeout=5, options=options) as conn, conn.cursor() as cur:
        owner = os.getenv("REPORT_OWNER")
        if not owner:
            cur.execute("SELECT user_email FROM intelligence_state LIMIT 2")
            owners = cur.fetchall()
            if len(owners) != 1:
                parser.error("Set REPORT_OWNER for a single account")
            owner = owners[0]["user_email"]
        db.bind_graph_owner(cur, owner)
        cur.execute("SELECT set_config('brain.request_owner',%s,true)", (owner,))
        counts = recover(cur, owner, args.before, apply=args.apply)
        conn.commit()
        print(json.dumps({"applied": args.apply, "before": args.before.isoformat(), "counts": counts}))


if __name__ == "__main__":
    main()
