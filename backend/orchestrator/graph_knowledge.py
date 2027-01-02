"""Owner-scoped concept labels share the same identity as graph assertion subjects."""

from collections import Counter
from time import perf_counter

from psycopg import Error
from psycopg.errors import LockNotAvailable

import db
from graph_projects import bind
from knowledge_references import contact_ref
from observability import learning_activity
from observability.logger import get_runtime_logger

ENTITIES = "graph_knowledge_entities" if db.GRAPH_TASK_SCHEMA else "knowledge_entities"
logger = get_runtime_logger(__name__)


def label(cur, owner, ref, kind, name, *, rename=False):
    if db.GRAPH_TASK_SCHEMA:
        bind(cur, owner)
        learning_activity.execute(cur, "claim_subject_label", "SELECT graph_subject_label(%s,%s,%s,%s)", (ref, kind, name, rename))
    elif rename:
        cur.execute(
            "UPDATE knowledge_entities SET label=%s WHERE user_email=%s AND entity_ref=%s",
            (name, owner, ref),
        )
    else:
        cur.execute(
            "INSERT INTO knowledge_entities VALUES(%s,%s,%s,%s) ON CONFLICT DO NOTHING",
            (owner, ref, kind, name),
        )


ITEMS = "graph_knowledge_items" if db.GRAPH_TASK_SCHEMA else "intelligence_knowledge"
SUBJECTS = "graph_knowledge_subjects" if db.GRAPH_TASK_SCHEMA else "knowledge_subjects"


def _write(cur, ident, version, fields, related, evidence, *, archive=False):
    from intelligence import json_value

    started = perf_counter()
    learning_activity.execute(
        cur, "store_claim", "SELECT graph_store_claim(%s,%s,%s,%s,%s,%s) AS version",
        (ident, version, json_value(fields), related, json_value(evidence), archive),
    )
    elapsed = perf_counter() - started
    if elapsed >= 1:
        logger.info(
            "[learning] slow_claim_write elapsed_s=%.2f update=%s archived=%s related=%d citations=%d",
            elapsed, version is not None, archive, len(related), len(evidence),
        )
    return cur.fetchone()["version"]


def _related(cur, ident):
    cur.execute(
        """SELECT subject_ref FROM graph_claim_subject_rows WHERE knowledge_id=%s AND role='about'
                   AND subject_ref IS NOT NULL ORDER BY subject_ref""",
        (ident,),
    )
    return [r["subject_ref"] for r in cur.fetchall()]


def save(cur, owner, finding):
    from datetime import datetime, timezone

    import intelligence
    from knowledge import permits_relearning

    bind(cur, owner)
    cur.execute("SELECT pg_advisory_xact_lock(hashtextextended(%s,0))", ("knowledge:" + owner,))
    existing = finding.get("existing_id")
    ref, predicate = finding["subject_ref"], finding["predicate"]
    if existing is not None:
        learning_activity.execute(cur, "claim_by_id",
            "SELECT * FROM graph_claim_rows WHERE user_email=%s AND knowledge_id=%s", (owner, existing))
    else:
        # Match the indexed head before decoding the claim and collecting citations.
        learning_activity.execute(cur, "claim_by_predicate", """
            WITH matched AS MATERIALIZED (
                SELECT k.knowledge_id FROM graph_assertion_versions v
                JOIN graph_claim_keys k USING(assertion_id) JOIN graph_scopes scope ON scope.scope_id=v.scope_id
                WHERE scope.owner_email=%s AND v.predicate='LEGACY_CLAIM' AND NOT v.archived_snapshot
                  AND v.replaced_at IS NULL AND v.qualifiers->>'subject_ref'=%s AND v.qualifiers->>'predicate'=%s
            )
            SELECT claim.* FROM matched m CROSS JOIN LATERAL (
                SELECT * FROM graph_claim_rows WHERE knowledge_id=m.knowledge_id OFFSET 0
            ) claim""", (owner, ref, predicate))
    old = cur.fetchone()
    cur.execute(
        """SELECT 1 FROM graph_claim_keys k JOIN graph_nodes n ON n.node_id=k.assertion_id
                JOIN graph_scopes s USING(scope_id) WHERE s.owner_email=%s AND n.erased_at IS NOT NULL AND k.knowledge_id=ANY(%s)""",
        (owner, [key for key in (existing, intelligence.key(owner, ref, predicate)) if key]),
    )
    if cur.fetchone():
        return "facts_protected"
    if old and is_instruction(cur,old["knowledge_id"]):
        return "facts_protected"
    confirmed = bool(finding.get("user_confirmed"))
    evidence = finding["evidence"]
    if not permits_relearning(old, evidence):
        return "facts_protected"
    if old and (
        (old["manual"] and not old.get("deleted_at") and not confirmed)
        or (old["subject_ref"] != ref and not old.get("legacy_fact_id"))
    ):
        return "facts_protected"
    if old and old["status"] == "current" and finding["status"] in {"historical", "uncertain"}:
        return save(
            cur,
            owner,
            {**finding, "existing_id": None, "predicate": predicate[:85] + "." + finding["status"]},
        )
    for entity in finding.get("entity_records", []):
        label(cur, owner, entity["entity_ref"], entity["kind"], entity["label"])
    ident = old["knowledge_id"] if old else existing or intelligence.key(owner, ref, predicate)
    now = datetime.now(timezone.utc)
    fields = {
        k: v
        for k, v in (old or {}).items()
        if k not in {"assertion_id", "graph_version", "search_text", "evidence", "embedding"}
    }
    fields.update(
        subject_ref=ref,
        predicate=predicate,
        statement=finding["statement"],
        status=finding["status"],
        applicable_at=finding.get("applicable_at"),
        valid_from=finding.get("valid_from"),
        valid_until=finding.get("valid_until"),
        updated_at=now,
        deleted_at=None,
        revision=(old["revision"] + 1 if old else 1),
        category=finding.get("category", "general"),
        inferred=bool(finding.get("inferred")),
        inference_reason=finding.get("inference_reason"),
        manual=confirmed or bool(old and old["manual"] and not old.get("deleted_at")),
    )
    fields.setdefault("created_at", now)
    fields.setdefault("importance", 5)
    fields.setdefault("context", finding.get("context", "unclassified"))
    related = list(dict.fromkeys(finding.get("related_subjects", [])))
    version = old["graph_version"] if old else None
    if old:

        def latest(items):
            return max(
                (datetime.fromisoformat(e["sent_at"]) for e in items if e.get("sent_at")),
                default=datetime.min.replace(tzinfo=timezone.utc),
            )

        if old.get("legacy_fact_id") and not confirmed and latest(evidence) <= old["updated_at"]:
            fields.update(statement=old["statement"], status=old["status"])
        combined = list(old["evidence"])
        combined.extend(e for e in evidence if e not in combined)
        if latest(evidence) < latest(old["evidence"]) and not confirmed:
            _write(
                cur,
                ident,
                version,
                {**fields, "status": "historical"},
                related,
                evidence,
                archive=True,
            )
            return "facts_supported"
        comparison = (
            "statement",
            "subject_ref",
            "predicate",
            "status",
            "applicable_at",
            "valid_from",
            "valid_until",
            "category",
            "manual",
            "deleted_at",
            "inferred",
            "inference_reason",
        )
        if (
            all(old[k] == fields[k] for k in comparison)
            and combined == old["evidence"]
            and set(related) == set(_related(cur, ident))
        ):
            return "facts_supported"
        evidence = combined[-64:]
    _write(cur, ident, version, fields, related, evidence)
    return "facts_updated" if old else "facts_created"


def is_instruction(cur,ident):
    cur.execute("SELECT 1 FROM graph_instructions WHERE knowledge_id=%s",(ident,))
    return bool(cur.fetchone())


def change(cur, owner, ident, *, statement=None, category=None, importance=None, delete=False, allow_instruction=False):
    from datetime import datetime, timezone

    bind(cur, owner)
    cur.execute("SELECT pg_advisory_xact_lock(hashtextextended(%s,0))", ("knowledge:" + owner,))
    if not allow_instruction and is_instruction(cur,ident):
        return None
    cur.execute(
        "SELECT * FROM graph_knowledge_items WHERE knowledge_id=%s AND deleted_at IS NULL", (ident,)
    )
    row = cur.fetchone()
    if not row:
        return None
    now = datetime.now(timezone.utc)
    fields = {
        **row,
        "manual": True,
        "updated_at": now,
        "deleted_at": now if delete else None,
        "revision": row["revision"] + 1,
    }
    if statement is not None:
        fields.update(statement=statement.strip(), inferred=False, inference_reason=None)
    if category is not None:
        fields["category"] = category
    if importance is not None:
        fields["importance"] = importance
    related = _related(cur, ident)
    _write(cur, ident, row["graph_version"], fields, related, row["evidence"])
    if not allow_instruction:
        import intelligence_followup

        intelligence_followup.signal(cur, owner, [row["subject_ref"], *related], knowledge_id=ident)
    cur.execute("SELECT * FROM graph_knowledge_items WHERE knowledge_id=%s", (ident,))
    return cur.fetchone()


def move_visible_contact_subject(cur, duplicate, primary):
    """Correct readable current claims. Keep old evidence and historical endpoints pinned."""
    before, after = contact_ref(duplicate), contact_ref(primary)
    cur.execute(
        """WITH affected AS MATERIALIZED (
            SELECT DISTINCT s.knowledge_id
            FROM graph_node_origins contact
            CROSS JOIN LATERAL (
                SELECT knowledge_id FROM graph_claim_subject_rows
                WHERE node_id=contact.node_id AND subject_ref=%s OFFSET 0
            ) s
            WHERE contact.relation='contacts' AND contact.row_key=jsonb_build_array(%s::text)
        )
        SELECT k.* FROM affected a CROSS JOIN LATERAL (
            SELECT * FROM graph_knowledge_items WHERE knowledge_id=a.knowledge_id OFFSET 0
        ) k ORDER BY k.knowledge_id""",
        (before, duplicate),
    )
    for row in cur.fetchall():
        fields = dict(row)
        related = [after if ref == before else ref for ref in _related(cur, row["knowledge_id"])]
        if row["subject_ref"] == before:
            cur.execute(
                "SELECT 1 FROM graph_claim_rows WHERE user_email=%s AND subject_ref=%s AND predicate=%s",
                (row["user_email"], after, row["predicate"]),
            )
            if cur.fetchone():
                fields["predicate"] = row["predicate"][:65] + ".merged." + row["knowledge_id"][:20]
            fields["subject_ref"] = after
        fields["revision"] += 1
        _write(cur, row["knowledge_id"], row["graph_version"], fields, related, row["evidence"])


def index_candidate(cur, owners):
    selected = None
    for owner in owners:
        bind(cur, owner)
        learning_activity.execute(
            cur, "index_candidate",
            # Sort just the owner's missing keys first. The protected view
            # still authorizes each candidate, in order, until one is usable.
            """SELECT visible.* FROM (
                SELECT knowledge_id,updated_at FROM graph_claim_rows
                WHERE user_email=%s AND deleted_at IS NULL AND embedding IS NULL
                ORDER BY updated_at DESC,knowledge_id OFFSET 0
            ) pending CROSS JOIN LATERAL (
                SELECT knowledge_id,statement,user_email,graph_version,updated_at
                FROM graph_knowledge_items WHERE knowledge_id=pending.knowledge_id AND user_email=%s
                AND deleted_at IS NULL AND embedding IS NULL OFFSET 0
            ) visible ORDER BY pending.updated_at DESC,pending.knowledge_id LIMIT 1""",
            (owner, owner),
        )
        candidate = cur.fetchone()
        if candidate and (not selected or candidate["updated_at"] > selected["updated_at"]):
            selected = candidate
    return selected


def index_result(cur, row, vector):
    bind(cur, row["user_email"])
    learning_activity.execute(
        cur, "index_result",
        """UPDATE graph_claim_keys k SET embedding=%s,embedding_version=v.graph_version
        FROM graph_knowledge_items v
        WHERE v.knowledge_id=%s AND v.user_email=%s AND v.assertion_id=k.assertion_id
          AND v.graph_version=%s AND v.deleted_at IS NULL AND v.embedding IS NULL""",
        (list(vector), row["knowledge_id"], row["user_email"], row["graph_version"]),
    )
    return cur.rowcount == 1


class SummaryBasisChanged(Exception):
    """The graph changed between reading the summary inputs and publication."""


def validate_summary_basis(cur, pins):
    """Take shared locks without queuing behind graph writers, then verify the exact proof."""
    from psycopg.types.json import Jsonb

    if not pins:
        return
    generations = {}
    roots = []
    for _, aid, _, manifest in pins:
        if not manifest:
            raise SummaryBasisChanged
        roots.append(aid)
        for node, generation in manifest:
            if generations.setdefault(node, generation) != generation:
                raise SummaryBasisChanged
    # Keep the canonical packet validator. Preclaim its exact lock set in the
    # same order. A skipped row must abort publication, never shrink the proof.
    locked = learning_activity.execute(
        cur, "summary_claim_basis",
        """WITH requested AS MATERIALIZED (
             SELECT n.node_id FROM graph_nodes n WHERE n.node_id=ANY(%s::bigint[])
           ), claimed AS MATERIALIZED (
             SELECT n.node_id FROM requested r JOIN graph_nodes n USING(node_id)
             ORDER BY n.node_id FOR SHARE OF n SKIP LOCKED
           ) SELECT (SELECT count(*) FROM requested) present, count(*) claimed FROM claimed""",
        (sorted(generations),),
    ).fetchone()
    if locked["present"] != len(generations):
        raise SummaryBasisChanged
    if locked["claimed"] != len(generations):
        logger.info(
            "[knowledge] summary_basis_busy requested=%d skipped=%d",
            len(generations), len(generations) - locked["claimed"],
        )
        raise LockNotAvailable
    valid = learning_activity.execute(
        cur, "summary_validate_basis",
        "SELECT graph_validate_packet(%s::bigint[],%s) AS valid",
        (roots, Jsonb(sorted(generations.items()))),
    ).fetchone()
    if not valid["valid"]:
        raise SummaryBasisChanged


def pin_summary(cur, row, pins):
    if not pins:
        return
    # Probe the same protected claim view by its indexed key for each input.
    learning_activity.execute(
        cur, "summary_pin_inputs",
        """INSERT INTO graph_summary_pins(user_email,subject_node,summary_version,assertion_id,version)
           SELECT %s,%s,%s,k.assertion_id,k.graph_version
           FROM unnest(%s::text[],%s::bigint[],%s::integer[]) p(ident,aid,ver)
           CROSS JOIN LATERAL (
              SELECT assertion_id,graph_version FROM graph_knowledge_items
              WHERE knowledge_id=p.ident AND user_email=%s AND assertion_id=p.aid
                AND graph_version=p.ver AND deleted_at IS NULL OFFSET 0
           ) k""",
        (row["user_email"], row["subject_node"], row["version"],
         [p[0] for p in pins], [p[1] for p in pins], [p[2] for p in pins], row["user_email"]),
    )
    if cur.rowcount != len(pins):
        raise SummaryBasisChanged


def dispatch_invalidation():
    if not db.GRAPH_TASK_SCHEMA:
        return False
    from uuid import uuid4

    token = uuid4()
    with db.bounded_graph_reads(), db.get_conn() as conn, conn.cursor() as cur:
        work = learning_activity.execute(
            cur, "claim_invalidation", """SELECT d.change_id,c.change_kind,
                extract(epoch FROM now()-c.changed_at) AS age_s
                FROM graph_claim_deliveries('summary_invalidation',10,%s,120) d
                LEFT JOIN graph_changes c USING(change_id)""", (token,),
        ).fetchall()
        conn.commit()
        applied = invalidated = 0
        deliveries, dirtied, delayed = Counter(), Counter(), Counter()
        results = None
        if len(work) > 1:
            try:
                rows = learning_activity.execute(
                    cur, "apply_invalidation_batch",
                    "SELECT delivery,affected FROM graph_apply_summary_batch(%s::bigint[],%s)",
                    ([row["change_id"] for row in work], token),
                ).fetchall()
                conn.commit()
                results = {r["delivery"]: r["affected"] for r in rows}
            except Error as exc:
                # A contended or expired lease must not stall unrelated deliveries.
                conn.rollback()
                logger.warning("[knowledge] invalidation_batch_retry sqlstate=%s", exc.sqlstate)
        for row in work:
            if results is not None:
                affected = results.get(row["change_id"])
            else:
                try:
                    affected = learning_activity.execute(
                        cur, "apply_invalidation", "SELECT graph_apply_summary_change(%s,%s) AS affected",
                        (row["change_id"], token),
                    ).fetchone()["affected"]
                except Error as exc:
                    conn.rollback()
                    cur.execute("SELECT graph_finish_delivery('summary_invalidation',%s,%s,false)", (row["change_id"], token))
                    logger.warning("[knowledge] summary_invalidation_deferred sqlstate=%s", exc.sqlstate)
                    affected = None
                conn.commit()
            if affected is None:
                continue
            applied += 1
            invalidated += affected
            kind = row["change_kind"]
            if kind not in {"claim_changed", "source_changed", "access_changed",
                            "node_retired", "message_access", "message_withheld"}:
                kind = "other"
            deliveries[kind] += 1
            dirtied[kind] += affected
            if (row["age_s"] or 0) > 60:
                delayed[kind] += affected
        for kind, count in deliveries.items():
            logger.info("[knowledge] invalidation_cause kind=%s deliveries=%d dirtied=%d dirtied_after_60s=%d",
                        kind, count, dirtied[kind], delayed[kind])
        if work:
            logger.info("[knowledge] summary_invalidation claimed=%d applied=%d summaries_dirtied=%d",
                        len(work), applied, invalidated)
        return bool(work)
