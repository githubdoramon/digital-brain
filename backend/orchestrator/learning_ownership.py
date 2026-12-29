"""Canonical historical source classification shared by seeding and coverage."""

SOURCE_TIME = "(s.payload->>'sent_at')"


def seed_scope_sql(stamp=SOURCE_TIME):
    return f"""(s.observed_at<=b.seeded_at OR s.kind IN ('chat','contact_note')
        OR (s.kind IN ('message','event','document') AND (s.historical OR s.observed_at<st.started_at
            OR COALESCE({stamp}::timestamptz<st.started_at,FALSE))))"""


ELIGIBLE_SOURCE_SQL = f"knowledge_source_learnable(s.payload) AND {seed_scope_sql()}"


def history_months():
    import os

    return max(1, min(1200, int(os.getenv("KNOWLEDGE_HISTORY_MONTHS", "6"))))


def automatic_source_sql(stamp=SOURCE_TIME):
    # Source dates, never import dates, determine archive age when known. Undated
    # manual knowledge/contact notes remain eligible; evidence is never deleted.
    return f"""(s.kind NOT IN ('chat','message','event','document') OR
        COALESCE(NULLIF({stamp},'')::timestamptz,s.observed_at)
            >= NOW()-make_interval(months => {history_months()}))"""


# Anchor repeat work to the last publication. New writes cannot extend the delay.
SUMMARY_REPEAT_DELAY_SQL = """(NOT history_dirty AND error_code IS NULL
    AND last_success_at IS NOT NULL AND last_success_at>NOW()-INTERVAL '5 minutes')"""
