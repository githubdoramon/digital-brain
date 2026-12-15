"""Reciprocal contact relationship commands share the graph episode classifier."""

from psycopg.types.json import Jsonb

import db

RELATIONSHIPS = "graph_contact_relationships" if db.GRAPH_TASK_SCHEMA else "contact_relationships"


def enabled():
    return bool(db.GRAPH_TASK_SCHEMA)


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
