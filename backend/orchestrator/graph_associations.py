"""Domain commands and projections for ordinary, qualified pairs of native records."""

from psycopg.types.json import Jsonb

from graph_task_link_reads import GRAPH as ENABLED

PHOTOS = "graph_event_photos" if ENABLED else "event_photos"
PHOTO_CONTACTS = "graph_event_photo_contacts" if ENABLED else "event_photo_contacts"
EVENTS = "graph_event_records" if ENABLED else "events"
EVENT_CONTACTS = "graph_event_contacts" if ENABLED else "event_contacts"
DOCUMENT_CONTACTS = "graph_document_contacts" if ENABLED else "document_contacts"
CONTACT_PLACES = "graph_contact_places" if ENABLED else "contact_places"
GROUP_MEMBERS = "graph_contact_group_members" if ENABLED else "contact_group_members"


def readable_links(candidates: str) -> str:
    """Batch the graph_readable_binary checks over selected graph_binary_heads.

    Callers supply a static query for candidate keys, never user SQL. Only
    rows passing all three root checks and premise validation leave this CTE.
    """
    return f"""
        WITH heads AS MATERIALIZED ({candidates}),
        allowed AS MATERIALIZED (
            SELECT node_id FROM graph_readable_roots(ARRAY(
                SELECT assertion_id FROM heads UNION SELECT subject_id FROM heads
                UNION SELECT object_id FROM heads
            ))
        )
        SELECT h.* FROM heads h
        JOIN allowed a ON a.node_id=h.assertion_id
        JOIN allowed s ON s.node_id=h.subject_id
        JOIN allowed o ON o.node_id=h.object_id
        WHERE graph_premises_current(h.assertion_id,h.version)
    """


def change(cur, pred, left, right, add=True, attributes=None):
    cur.execute(
        "SELECT graph_change_association(%s,%s,%s,%s,%s) AS changed",
        (pred, left, right, add, Jsonb(attributes or {})),
    )
    changed = cur.fetchone()["changed"]
    if changed and pred == "EVENT_CONTACT":
        # A roster edit need not change the event text or produce a new
        # source revision. Invalidate admission on this event only.
        cur.execute(
            """UPDATE knowledge_waits w SET question_state='pending',
                       question_reason='participants_changed',admission_after=clock_timestamp(),
                       admission_attempts=0
               FROM intelligence_sources s JOIN knowledge_learning j USING(source_id)
               WHERE s.kind='event' AND s.entity_id=%s AND s.owner_email=graph_session_owner()
                 AND s.owner_email=j.user_email AND s.duplicate_of_source_id IS NULL
                 AND (w.user_email,w.source_id,w.part)=(j.user_email,j.source_id,j.part)
                 AND j.status='deferred' AND (j.lease_until IS NULL OR j.lease_until<=now())
                 AND w.answer_contact IS NULL AND w.reuse_key IS NULL AND NOT w.evidence_only
                 AND w.wake IS NULL AND w.review_until>now() AND knowledge_source_learnable(s.payload)
                 AND w.question_state IN ('pending','action','optional','quiet')
                 AND w.claim->>'reason' IN ('ambiguous_person','missing_identity','pending_contact')""",
            (left,),
        )
    return changed


def replace(cur, pred, subject, members, attributes=None, *, reverse=False):
    cur.execute("SELECT graph_task_actor()")
    origin = {
        "EVENT_CONTACT": "events",
        "DOCUMENT_CONTACT": "documents",
        "MEMBER_OF_GROUP": "contact_groups",
    }[pred]
    cur.execute(
        "SELECT n.node_id FROM graph_node_origins o JOIN graph_nodes n USING(node_id) WHERE relation=%s AND row_key=jsonb_build_array(%s::text) AND graph_can_read_nodes(ARRAY[n.node_id]) FOR UPDATE OF n",
        (origin, subject),
    )
    if not cur.fetchone():
        raise ValueError("unavailable association subject")
    key, member = ("right_key", "left_key") if reverse else ("left_key", "right_key")
    cur.execute(
        f"SELECT {member} AS id FROM graph_associations WHERE predicate=%s AND {key}=%s",
        (pred, subject),
    )
    prior = {r["id"] for r in cur.fetchall()}
    requested = set(members)
    for ident in sorted(prior - requested):
        left, right = (ident, subject) if reverse else (subject, ident)
        change(cur, pred, left, right, False)
    for ident in sorted(requested if attributes else requested - prior):
        left, right = (ident, subject) if reverse else (subject, ident)
        change(cur, pred, left, right, True, attributes)
