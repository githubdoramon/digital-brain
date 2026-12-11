"""Queue every recoverable archived attachment; safe to rerun after interruption.

Run inside the orchestrator container. --dry-run reports eligible rows without
changing state. This queues work; provider sessions and the worker do the rest.
"""

from __future__ import annotations

import argparse
import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
from db import get_conn

BATCH_SIZE = 500
ELIGIBLE = """
    FROM messaging_messages m JOIN messaging_accounts a USING(account_id)
    JOIN messaging_conversations c USING(conversation_id)
    CROSS JOIN LATERAL jsonb_array_elements(m.attachments) WITH ORDINALITY AS item(value,n)
    WHERE NOT m.deleted AND item.n<=5 AND item.value->>'type' IN ('audio','image','document','attachment','sticker')
      AND (%s::text IS NULL OR a.user_email=%s)
      AND (a.provider<>'teams' OR EXISTS (SELECT 1 FROM messaging_sources s
        WHERE s.account_id=a.account_id AND s.archive_chat=c.external_id AND s.selected AND s.available))
      AND NOT EXISTS (SELECT 1 FROM messaging_media_jobs j WHERE j.message_id=m.message_id
        AND j.attachment_index=item.n-1 AND j.source_fingerprint=messaging_media_fingerprint(m))
      AND NOT EXISTS (SELECT 1 FROM messaging_media_erased e WHERE e.message_id=m.message_id
        AND e.attachment_index=item.n-1)
"""


def enqueue(owner=None, *, dry_run=False):
    with get_conn() as conn, conn.cursor() as cur:
        if dry_run:
            cur.execute("SELECT count(*) AS count " + ELIGIBLE, (owner, owner))
            count = cur.fetchone()["count"]
            cur.execute("""SELECT count(*) AS count FROM messaging_messages m
                JOIN messaging_accounts a USING(account_id) JOIN messaging_conversations c USING(conversation_id)
                JOIN messaging_sources s ON s.account_id=a.account_id AND s.archive_chat=c.external_id
                WHERE a.provider='teams' AND s.selected AND s.available AND NOT m.deleted
                  AND (%s::text IS NULL OR a.user_email=%s)
                  AND NOT EXISTS (SELECT 1 FROM messaging_media_jobs j WHERE j.message_id=m.message_id
                    AND j.attachment_index=-1 AND j.source_fingerprint=messaging_media_fingerprint(m))""",
                (owner, owner))
            return count + cur.fetchone()["count"]
        total = 0
        while True:
            cur.execute(
                """INSERT INTO messaging_media_jobs
                (account_id,message_id,attachment_index,source_fingerprint,declared_kind,historical)
                SELECT m.account_id,m.message_id,(item.n-1)::integer,messaging_media_fingerprint(m),
                       item.value->>'type',TRUE """ + ELIGIBLE + """
                ORDER BY m.sent_at,m.message_id,item.n LIMIT %s
                ON CONFLICT(message_id,attachment_index,source_fingerprint) DO NOTHING""",
                (owner, owner, BATCH_SIZE),
            )
            count = cur.rowcount
            conn.commit()
            total += count
            if count < BATCH_SIZE:
                break
        # Archived Teams text can have hosted images even when its sanitized
        # attachment list is empty; probe each selected archived message once.
        while True:
            cur.execute("""INSERT INTO messaging_media_jobs
                (account_id,message_id,attachment_index,source_fingerprint,declared_kind,historical)
                SELECT m.account_id,m.message_id,-1,messaging_media_fingerprint(m),'discover',TRUE
                FROM messaging_messages m JOIN messaging_accounts a USING(account_id)
                JOIN messaging_conversations c USING(conversation_id)
                JOIN messaging_sources s ON s.account_id=a.account_id AND s.archive_chat=c.external_id
                WHERE a.provider='teams' AND s.selected AND s.available AND NOT m.deleted
                  AND (%s::text IS NULL OR a.user_email=%s)
                  AND NOT EXISTS (SELECT 1 FROM messaging_media_jobs j WHERE j.message_id=m.message_id
                    AND j.attachment_index=-1 AND j.source_fingerprint=messaging_media_fingerprint(m))
                ORDER BY m.sent_at,m.message_id LIMIT %s
                ON CONFLICT(message_id,attachment_index,source_fingerprint) DO NOTHING""",
                (owner, owner, BATCH_SIZE))
            count = cur.rowcount
            conn.commit()
            total += count
            if count < BATCH_SIZE:
                return total


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--owner", help="Limit to one Brain account; defaults to all owners")
    parser.add_argument("--dry-run", action="store_true", help="Count without queueing")
    parser.add_argument("--status", action="store_true", help="Show aggregate outcomes and exit")
    parser.add_argument("--retry-failed", action="store_true", help="Retry failed or unavailable current media")
    args = parser.parse_args()
    if args.status:
        with get_conn() as conn, conn.cursor() as cur:
            cur.execute("""SELECT a.provider,j.status,count(*) AS total,
                count(*) FILTER (WHERE j.cleaned_at IS NOT NULL) AS cleaned
                FROM messaging_media_jobs j JOIN messaging_accounts a USING(account_id)
                WHERE (%s::text IS NULL OR a.user_email=%s)
                GROUP BY a.provider,j.status ORDER BY a.provider,j.status""", (args.owner, args.owner))
            for row in cur.fetchall():
                print(f"{row['provider']} {row['status']}: {row['total']} (cleaned: {row['cleaned']})")
        return
    if args.retry_failed and not args.dry_run:
        with get_conn() as conn, conn.cursor() as cur:
            cur.execute("""UPDATE messaging_media_jobs j SET
                status=CASE WHEN j.downloaded_at IS NOT NULL THEN 'downloaded' ELSE 'pending' END,
                attempts=0,next_attempt_at=NOW(),lease_token=NULL,lease_until=NULL,error_code=NULL
                FROM messaging_messages m JOIN messaging_accounts a USING(account_id)
                WHERE j.message_id=m.message_id AND j.account_id=a.account_id
                  AND j.status IN ('failed','unavailable') AND NOT m.deleted
                  AND j.source_fingerprint=messaging_media_fingerprint(m)
                  AND (%s::text IS NULL OR a.user_email=%s)""", (args.owner, args.owner))
            print(f"Retrying jobs: {cur.rowcount}")
            conn.commit()
    count = enqueue(args.owner, dry_run=args.dry_run)
    print(f"{'Eligible' if args.dry_run else 'Queued'} attachments and discovery jobs: {count}")


if __name__ == "__main__":
    main()
