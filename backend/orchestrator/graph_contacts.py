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
        "SELECT * FROM graph_contact_relationships WHERE %s IN(from_contact_id,to_contact_id) ORDER BY relationship_id",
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
