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


def change(cur, pred, left, right, add=True, attributes=None):
    cur.execute(
        "SELECT graph_change_association(%s,%s,%s,%s,%s) AS changed",
        (pred, left, right, add, Jsonb(attributes or {})),
    )
    return cur.fetchone()["changed"]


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
