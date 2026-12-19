"""Reciprocal contact relationship commands share the graph episode classifier."""

from psycopg.types.json import Jsonb

import db

RELATIONSHIPS = "graph_contact_relationships" if db.GRAPH_TASK_SCHEMA else "contact_relationships"


def enabled():
    return bool(db.GRAPH_TASK_SCHEMA)


def labels(forward, reverse):
    # The contact UI uses the forward label in both directions when reverse is absent.
    return tuple("".join(label.casefold().replace("-", " ").split()) for label in (forward, reverse or forward))


def edge_key(source, target, forward, reverse):
    pair = labels(forward, reverse)
    return (source, target, *pair) if source < target else (target, source, *reversed(pair))


def lock_pair(cur, source, target):
    if enabled():
        # Match the endpoint locks in graph_contact_relationship.
        cur.execute(
            "SELECT contact_id FROM contacts WHERE contact_id=ANY(%s) ORDER BY contact_id FOR UPDATE",
            ([source, target],),
        )
    else:
        # Legacy full contact saves already hold NO KEY UPDATE on opposite endpoints.
        # A pair lock allows both transactions to check their foreign keys.
        cur.execute(
            "SELECT pg_advisory_xact_lock(hashtextextended(%s, 0))",
            ("contact-pair:" + repr(sorted((source, target))),),
        )


def duplicate(cur, ident, source, target, forward, reverse):
    lock_pair(cur, source, target)
    cur.execute(f"""SELECT relationship_id,from_contact_id,to_contact_id,relationship_type,reciprocal_type
                    FROM {RELATIONSHIPS}
                    WHERE (from_contact_id=%s AND to_contact_id=%s)
                       OR (from_contact_id=%s AND to_contact_id=%s)""", (source,target,target,source))
    key = edge_key(source,target,forward,reverse)
    return any(row["relationship_id"] != ident and edge_key(
        row["from_contact_id"], row["to_contact_id"], row["relationship_type"], row["reciprocal_type"]
    ) == key for row in cur.fetchall())


def write(cur, ident, source, target, forward, reverse, proof=()):
    ident = db.personal_record_key(cur, "contact_relationships", ident)
    cur.execute(
        "SELECT graph_contact_relationship(%s,%s,%s,%s,%s,true,%s)",
        (ident, source, target, forward, reverse, Jsonb(list(proof))),
    )


def remove(cur, ident, source):
    ident = db.personal_record_key(cur, "contact_relationships", ident)
    cur.execute(
        "SELECT graph_contact_relationship(%s,%s,NULL,NULL,NULL,false) AS removed", (ident, source)
    )
    return cur.fetchone()["removed"]


def merge_visible(cur, survivor, duplicate):
    cur.execute(
        """SELECT e.qualifiers->>'relationship_id' AS relationship_id,
                  e.qualifiers->>'from_contact_id' AS from_contact_id,
                  e.qualifiers->>'to_contact_id' AS to_contact_id,
                  e.qualifiers->>'relationship_type' AS relationship_type,
                  e.qualifiers->>'reciprocal_type' AS reciprocal_type,
                  e.basis_id,e.basis_version
           FROM graph_node_origins contact
           CROSS JOIN LATERAL (
               SELECT qualifiers,basis_id,basis_version FROM graph_readable_binary
               WHERE (subject_id=contact.node_id OR object_id=contact.node_id)
                 AND subject_kind='contact' AND object_kind='contact'
                 AND qualifiers ? 'relationship_id'
               OFFSET 0
           ) e
           WHERE contact.relation='contacts' AND contact.row_key=jsonb_build_array(%s::text)
           ORDER BY relationship_id""",
        (duplicate,),
    )
    for row in cur.fetchall():
        source = survivor if row["from_contact_id"] == duplicate else row["from_contact_id"]
        target = survivor if row["to_contact_id"] == duplicate else row["to_contact_id"]
        if source == target:
            remove(cur, row["relationship_id"], duplicate)
        else:
            cur.execute(
                "SELECT passage FROM graph_citations WHERE assertion_id=%s AND version=%s ORDER BY ordinal",
                (row["basis_id"], row["basis_version"]),
            )
            proof = [r["passage"] for r in cur.fetchall()]
            write(
                cur,
                row["relationship_id"],
                source,
                target,
                row["relationship_type"],
                row["reciprocal_type"],
                proof,
            )


def incoming_links(cur, contact_id, predicate, relation):
    """Resolve the contact node before checking its incoming links for visibility."""
    cur.execute(
        """SELECT source.row_key->>0 AS record_id
           FROM graph_node_origins contact
           CROSS JOIN LATERAL (
               SELECT subject_id FROM graph_readable_binary
               WHERE object_id=contact.node_id AND predicate=%s OFFSET 0
           ) link
           JOIN graph_node_origins source ON source.node_id=link.subject_id AND source.relation=%s
           WHERE contact.relation='contacts' AND contact.row_key=jsonb_build_array(%s::text)
           ORDER BY record_id""",
        (predicate, relation, contact_id),
    )
    return [row["record_id"] for row in cur.fetchall()]
