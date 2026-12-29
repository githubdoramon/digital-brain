"""Shared, owner-scoped knowledge. Sources and controller validation own truth boundaries."""

from __future__ import annotations

import math
import re
import time
from datetime import datetime
from functools import lru_cache

import contact_names
import graph_archive_links as graph_archive
import graph_knowledge
from db import CHAT_MESSAGES, get_conn
from knowledge_references import contact_ref, normalize_finding
from learning_validation import reject
from observability import learning_activity
from observability.chat_timing import chat_stage
from observability.logger import get_runtime_logger
from search_normalization import normalize_search_text

KINDS = {
    "person",
    "organization",
    "product",
    "device",
    "software",
    "game",
    "topic",
    "place",
    "project",
    "event",
    "document",
}
CATEGORIES = {
    "preference",
    "biographical",
    "behavioral",
    "goal",
    "opinion",
    "constraint",
    "general",
    "experience",
    "observation",
    "compatibility",
    "decision",
}


def validate_entities(finding, context, evidence):
    """New non-person entities require a literal source label; people require resolved IDs."""
    import intelligence

    finding = normalize_finding(finding, context)
    known = {"self", "general"}
    known.update(contact_ref(c["contact_id"]) for c in context.get("contacts", []))
    known.update("identity:" + p["identity_id"] for p in context.get("people", []))
    known.update(e["entity_ref"] for e in context.get("entities", []))
    mapping = {}
    entities = []
    quotes = "\n".join(e["quote"] for e in evidence).casefold()
    subjects = [finding["subject_ref"], *finding.get("related_subjects", [])]
    for entity in finding.get("entities", []):
        ref, kind, label = (
            entity.get("ref", ""),
            entity.get("kind"),
            entity.get("label", "").strip(),
        )
        # Only entities linked by this finding can be persisted. Extra definitions
        # from other candidates do not invalidate an otherwise supported fact.
        if ref not in subjects:
            continue
        if not re.fullmatch(r"new:[a-z0-9_.-]{1,80}", ref) or kind not in KINDS - {"person"}:
            reject("invalid_subject", "invalid_entity_definition", entity=entity, finding=finding)
        if not 2 <= len(label) <= 200 or label.casefold() not in quotes:
            reject(
                "invalid_subject",
                "entity_label_not_in_cited_evidence",
                entity=entity,
                finding=finding,
                evidence=evidence,
            )
        canonical = "entity:" + intelligence.key(kind, label.casefold())[:32]
        if ref in mapping:
            reject("invalid_subject", "duplicate_entity_ref", entity=entity, finding=finding)
        mapping[ref] = canonical
        entities.append({"entity_ref": canonical, "kind": kind, "label": label})
    if len(subjects) > 12 or any(s not in known and s not in mapping for s in subjects):
        reject(
            "invalid_subject",
            "unknown_subject_ref",
            finding=finding,
            rejected_refs=[s for s in subjects if s not in known and s not in mapping],
            allowed_refs=sorted(known),
            declared_entity_refs=list(mapping),
        )
    canonical_subjects = [mapping.get(s, s) for s in subjects]
    entities.extend(e for e in context.get("entities", []) if e["entity_ref"] in canonical_subjects)
    entities.extend(
        {"entity_ref": contact_ref(c["contact_id"]), "kind": "person", "label": c["display_name"]}
        for c in context.get("contacts", [])
        if contact_ref(c["contact_id"]) in canonical_subjects
    )
    return {
        "subject_ref": mapping.get(subjects[0], subjects[0]),
        "related_subjects": list(dict.fromkeys(mapping.get(s, s) for s in subjects[1:])),
        "entity_records": entities,
    }


def decorate(cur, owner, finding, outcome):
    if outcome not in {"facts_created", "facts_updated"}:
        return
    cur.execute(
        "SELECT knowledge_id FROM intelligence_knowledge WHERE user_email=%s AND (knowledge_id=%s OR (subject_ref=%s AND predicate=%s)) ORDER BY (knowledge_id=%s) DESC LIMIT 1",
        (
            owner,
            finding.get("existing_id"),
            finding["subject_ref"],
            finding["predicate"],
            finding.get("existing_id"),
        ),
    )
    row = cur.fetchone()
    if not row:
        return
    ident = row["knowledge_id"]
    for entity in finding.get("entity_records", []):
        graph_knowledge.label(cur, owner, entity["entity_ref"], entity["kind"], entity["label"])
    cur.execute(
        """UPDATE intelligence_knowledge SET category=%s,inferred=%s,inference_reason=%s,
        revision=revision+1,deleted_at=NULL WHERE knowledge_id=%s""",
        (
            finding.get("category", "general"),
            finding.get("inferred", False),
            finding.get("inference_reason"),
            ident,
        ),
    )
    refs = list(dict.fromkeys([finding["subject_ref"], *finding.get("related_subjects", [])]))
    cur.execute(
        "DELETE FROM knowledge_subjects WHERE knowledge_id=%s AND NOT(subject_ref=ANY(%s))",
        (ident, refs),
    )
    for ref in refs:
        cur.execute(
            "INSERT INTO knowledge_subjects VALUES(%s,%s) ON CONFLICT DO NOTHING", (ident, ref)
        )


def permits_relearning(old, evidence):
    if not old or not old.get("deleted_at"):
        return True
    # New ingestion IDs for historical imports are not new events. Require material evidence
    # that actually occurred after deletion (or an explicitly revised source after deletion).
    boundary = old["deleted_at"]
    for e in evidence:
        for date in (e.get("effective_at"), e.get("sent_at")):
            try:
                if date and datetime.fromisoformat(str(date)) > boundary:
                    return True
            except (ValueError, TypeError):
                pass
    return False


def change(owner, ident, *, statement=None, category=None, importance=None, delete=False):
    if category is not None and category not in CATEGORIES:
        raise ValueError("invalid_category")
    if statement is not None and not 3 <= len(statement.strip()) <= 2000:
        raise ValueError("invalid_statement")
    import intelligence

    with get_conn() as conn, conn.cursor() as cur:
        if graph_knowledge.db.GRAPH_TASK_SCHEMA:
            result = graph_knowledge.change(cur, owner, ident, statement=statement, category=category, importance=importance, delete=delete)
            conn.commit()
            return result
        cur.execute("SELECT pg_advisory_xact_lock(hashtextextended(%s,0))", ("knowledge:" + owner,))
        cur.execute(
            "SELECT * FROM intelligence_knowledge WHERE user_email=%s AND knowledge_id=%s AND deleted_at IS NULL FOR UPDATE",
            (owner, ident),
        )
        old = cur.fetchone()
        if not old:
            return None
        cur.execute(
            "INSERT INTO intelligence_knowledge_revisions(knowledge_id,snapshot) VALUES(%s,%s)",
            (ident, intelligence.json_value(dict(old))),
        )
        cur.execute(
            """UPDATE intelligence_knowledge SET statement=COALESCE(%s,statement),
            category=COALESCE(%s,category),importance=COALESCE(%s,importance),manual=TRUE,
            inferred=CASE WHEN %s::text IS NULL THEN inferred ELSE FALSE END,
            inference_reason=CASE WHEN %s::text IS NULL THEN inference_reason ELSE NULL END,
            revision=revision+1,embedding=NULL,deleted_at=CASE WHEN %s THEN NOW() ELSE NULL END,
            updated_at=NOW() WHERE knowledge_id=%s RETURNING *""",
            (statement, category, importance, statement, statement, delete, ident),
        )
        updated = dict(cur.fetchone())
        conn.commit()
        return updated


@lru_cache(maxsize=128)
def _vector_for(text):
    from embeddings import embed_text

    result = embed_text(text, log_response_body=False, request_timeout=(1, 3))
    if not result or not all(math.isfinite(v) for v in result) or not any(result):
        raise ValueError("embedding_unavailable")
    return tuple(result)


def vector_for(text):
    try:
        return _vector_for(text)
    except Exception:
        return None


def list_items(
    owner, *, query=None, subject=None, limit=40, offset=0, include_deleted=False, profile=False, include_manifest=False,
    contact_only=False, include_evidence=True, sort_order="relevance", conflicts_only=False,
):
    """One lexical/entity search with semantic fallback; all paths retain owner boundaries."""
    import intelligence

    words = intelligence._query(query or "")
    with chat_stage("knowledge_embedding"):
        vector = list(vector_for(query) or []) if query else []
    with chat_stage("knowledge_database_read"), get_conn() as conn, conn.cursor() as cur:
        graph_knowledge.bind(cur, owner)
        graph = bool(graph_knowledge.db.GRAPH_TASK_SCHEMA)
        if graph:
            cur.execute("SET LOCAL jit=off")
        manifest = ",graph_packet_manifest(ARRAY[k.assertion_id]) AS graph_manifest" if include_manifest and graph else ""
        candidates = "graph_claim_rows" if graph else graph_knowledge.ITEMS
        # A readable claim already requires every participant to be readable.
        # Match participant refs before authorizing candidate claims and hydrate
        # the visible evidence and subjects only for the selected page.
        candidate_subjects = "graph_claim_subject_rows" if graph else graph_knowledge.SUBJECTS
        graph_fields = ",k.assertion_id,k.graph_version" if graph else ""
        # A label match is a join input. An IN subquery inside the ranking OR
        # can rescan claim subjects for every scored claim when it can't hash.
        # For graph labels, match the text before checking source access.
        alias_matches = f"""
            matching_aliases AS MATERIALIZED (
                SELECT a.entity_ref,a.node_id
                FROM graph_subject_aliases a JOIN graph_scopes s USING(scope_id)
                WHERE s.owner_email=%(owner)s AND %(query)s::text IS NOT NULL
                  AND to_tsvector('simple',a.label) @@ to_tsquery('simple',%(words)s)
            ), labeled_claims AS MATERIALIZED (
                SELECT DISTINCT s.knowledge_id
                FROM {candidate_subjects} s JOIN matching_aliases a ON a.entity_ref=s.subject_ref
                WHERE graph_can_read_nodes(ARRAY[a.node_id])
            ),
        """ if graph else f"""
            labeled_claims AS MATERIALIZED (
                SELECT DISTINCT s.knowledge_id
                FROM {candidate_subjects} s JOIN {graph_knowledge.ENTITIES} e
                  ON e.entity_ref=s.subject_ref
                WHERE e.user_email=%(owner)s AND %(query)s::text IS NOT NULL
                  AND to_tsvector('simple',e.label) @@ to_tsquery('simple',%(words)s)
            ),
        """
        if graph and 0 < len(vector) <= 16000 and max(map(abs, vector)) <= 3.402823466e38:
            # The indexer stores finite embeddings. Keep array cosine for older
            # irregular arrays and use pgvector for the common dense shape.
            cosine = """
                CASE WHEN array_ndims(k.embedding)=1
                          AND array_position(CASE WHEN array_ndims(k.embedding)=1 THEN k.embedding END,NULL) IS NULL
                          AND NOT k.embedding && ARRAY['NaN','Infinity','-Infinity']::float8[]
                     THEN NULLIF(1 - (k.embedding::vector <=> %(vector)s::vector),'NaN'::float8)
                     ELSE knowledge_cosine(k.embedding,%(vector)s::float8[]) END
            """
        else:
            cosine = "knowledge_cosine(k.embedding,%(vector)s::float8[])"
        contact_subject = """
            SELECT FROM graph_participants p JOIN graph_nodes n USING(node_id)
            WHERE p.assertion_id=k.assertion_id AND p.version=k.graph_version
              AND n.kind IN ('contact','identity')
        """ if graph else f"""
            SELECT FROM {candidate_subjects} s WHERE s.knowledge_id=k.knowledge_id
              AND (s.subject_ref LIKE 'contact:%%' OR s.subject_ref LIKE 'identity:%%')
        """
        soft_only = "AND NOT EXISTS (SELECT FROM graph_instructions i WHERE i.knowledge_id=k.knowledge_id)" if graph else ""
        contact_scope = f"""
            AND k.status='current' AND (k.valid_until IS NULL OR k.valid_until >= NOW())
            AND EXISTS ({contact_subject})
        """ if contact_only else ""
        visibility = """
            WHERE graph_can_read_nodes(ARRAY[assertion_id])
              AND graph_premises_current(assertion_id,graph_version)
        """ if graph else ""
        # Prompt context and fact listings need readable statements and attribution.
        # Avoid materializing the citation passages and embedding for those reads.
        columns = "*" if include_evidence else (
            "knowledge_id,statement,subject_ref,predicate,status,applicable_at,valid_from,"
            "valid_until,inferred,inference_reason,category,context,revision,updated_at"
        )
        if manifest and not include_evidence:
            columns += ",assertion_id,graph_version"
        rank_fields = {
            "oldest": ("updated_at ASC", "knowledge_id"),
            "newest": ("updated_at DESC", "knowledge_id"),
        }.get(sort_order, ("score DESC", "manual DESC", "importance DESC", "updated_at DESC", "knowledge_id"))
        order = ", ".join(rank_fields)
        page_order = ", ".join(f"p.{field}" for field in rank_fields)
        subject_scope = f"""
                AND (%(subject)s::text IS NULL OR k.knowledge_id IN (
                    SELECT s.knowledge_id FROM {candidate_subjects} s
                    WHERE s.subject_ref=%(subject)s OR s.subject_ref IN (SELECT 'identity:'||i.identity_id
                        FROM {graph_archive.IDENTITIES} i JOIN messaging_accounts a USING(account_id)
                        WHERE %(subject)s LIKE 'contact:%%' AND a.user_email=%(owner)s
                          AND i.contact_id=substr(%(subject)s,9))
                    OR (s.subject_ref='self' AND EXISTS(SELECT FROM contacts c,unnest(c.emails) address
                        WHERE %(subject)s LIKE 'contact:%%' AND c.contact_id=substr(%(subject)s,9)
                          AND lower(address)=lower(%(owner)s)))))
        """
        if graph and subject == "self":
            # Both primary and related self references point at the owner's principal.
            subject_scope = """AND EXISTS (
                SELECT FROM graph_nodes n JOIN graph_scopes sc USING(scope_id)
                JOIN graph_participants p ON p.node_id=n.node_id
                WHERE sc.owner_email=%(owner)s AND n.kind='principal'
                AND (p.assertion_id,p.version)=(k.assertion_id,k.graph_version))"""
        score_sql = """0::real AS score""" if query is None else """
            greatest(coalesce(similarity.score,0),
                     ts_rank(k.search_text,to_tsquery('simple',%(words)s))) AS score"""
        scoring = f"""
            LEFT JOIN labeled_claims labels USING(knowledge_id)
            CROSS JOIN LATERAL (
                SELECT CASE WHEN cardinality(k.embedding)=cardinality(%(vector)s::float8[])
                    AND cardinality(%(vector)s::float8[])>0 THEN {cosine} END AS score OFFSET 0
            ) similarity
            WHERE k.search_text @@ to_tsquery('simple',%(words)s)
               OR similarity.score >= 0.65 OR labels.knowledge_id IS NOT NULL
        """ if query is not None else ""
        search_columns = ",k.embedding,k.search_text" if query is not None else ""
        cur.execute(
            f"""
            WITH {alias_matches} eligible AS (
                SELECT k.knowledge_id,k.manual,k.importance,k.updated_at{search_columns}{graph_fields}
                FROM {candidates} k
                WHERE k.user_email=%(owner)s AND (%(include_deleted)s OR k.deleted_at IS NULL)
                {soft_only}
                {contact_scope}
                AND (NOT %(conflicts_only)s OR k.status='conflicted')
                AND (NOT %(profile)s OR %(conflicts_only)s OR k.category NOT IN ('experience','observation','compatibility','decision'))
                {subject_scope}
                OFFSET 0
            ), matched AS MATERIALIZED (
                SELECT k.knowledge_id,k.manual,k.importance,k.updated_at{graph_fields},
                    {score_sql}
                FROM eligible k {scoring}
            ), page AS MATERIALIZED (
                SELECT * FROM (
                    SELECT * FROM matched
                    ORDER BY {order}
                    OFFSET 0
                ) ranked {visibility}
                ORDER BY {order}
                LIMIT %(limit)s OFFSET %(offset)s
            )
            SELECT k.*, CASE WHEN k.status='current' AND k.valid_until < NOW()
            THEN 'historical' ELSE k.status END AS status,
            ARRAY(SELECT subject_ref FROM {candidate_subjects}
                  WHERE knowledge_id=k.knowledge_id AND subject_ref IS NOT NULL) AS subjects{manifest}
            FROM page p CROSS JOIN LATERAL (
                SELECT {columns} FROM {candidates} WHERE knowledge_id=p.knowledge_id AND user_email=%(owner)s OFFSET 0
            ) k
            ORDER BY {page_order}
            """,
            {
                "owner": owner,
                "include_deleted": include_deleted,
                "profile": profile,
                "conflicts_only": conflicts_only,
                "subject": subject,
                "query": query,
                "words": words,
                "vector": vector,
                "limit": limit,
                "offset": offset,
            },
        )
        rows = [dict(r) for r in cur.fetchall()]
        for row in rows:
            row.pop("embedding", None)
            row.pop("search_text", None)
        return rows


def entities_for(owner, query=None, limit=100):
    import intelligence

    with get_conn() as conn, conn.cursor() as cur:
        graph_knowledge.bind(cur, owner)
        graph = bool(graph_knowledge.db.GRAPH_TASK_SCHEMA)
        identities = f"({graph_archive.IDENTITY_LOOKUP})" if graph else graph_archive.IDENTITIES
        # Resolve subject references without expanding every claim's JSON or
        # checking every alias. The final visible label and claim still have
        # to pass the normal graph projections.
        owned = """SELECT s.subject_ref,v.assertion_id,v.version AS graph_version
            FROM graph_claim_subject_rows s JOIN graph_claim_keys k USING(knowledge_id)
            JOIN graph_assertion_versions v ON v.assertion_id=k.assertion_id AND v.version=s.version
            JOIN graph_scopes scope ON scope.scope_id=v.scope_id
            WHERE scope.owner_email=%(owner)s AND v.qualifiers->>'deleted_at' IS NULL
              AND s.subject_ref IS NOT NULL""" if graph else f"""
            SELECT s.subject_ref FROM {graph_knowledge.SUBJECTS} s JOIN {graph_knowledge.ITEMS} k USING(knowledge_id)
            WHERE k.user_email=%(owner)s AND k.deleted_at IS NULL AND s.subject_ref IS NOT NULL"""
        # Shortlist native names before resolving identities. A matching linked
        # contact must also nominate its identities. Only the authenticated
        # projection below can supply the actual label and admit the claim.
        candidate_labels = """names(subject_ref) AS MATERIALIZED (
            WITH contacts_named AS MATERIALIZED (
                SELECT contact_id FROM contacts
                WHERE owner_email=%(owner)s AND to_tsvector('simple',display_name) @@ to_tsquery('simple',%(words)s)
            )
            SELECT 'contact:'||contact_id FROM contacts_named
            UNION ALL
            SELECT 'identity:'||i.identity_id FROM messaging_identities i JOIN messaging_accounts a USING(account_id)
            WHERE a.user_email=%(owner)s AND to_tsvector('simple',i.display_name) @@ to_tsquery('simple',%(words)s)
            UNION ALL
            SELECT 'identity:'||(src.row_key->>0) FROM contacts_named c
            JOIN graph_node_origins dest ON dest.relation='contacts' AND dest.row_key=jsonb_build_array(c.contact_id)
            JOIN graph_binary_heads h ON h.predicate='RESOLVES_TO' AND h.object_id=dest.node_id
            JOIN graph_node_origins src ON src.node_id=h.subject_id AND src.relation='messaging_identities'
            UNION ALL
            SELECT a.entity_ref FROM graph_subject_aliases a JOIN graph_scopes scope USING(scope_id)
            WHERE scope.owner_email=%(owner)s AND to_tsvector('simple',a.label) @@ to_tsquery('simple',%(words)s)
        ),"""
        shortlist = graph and query is not None
        # Resolve matching names to candidate assertion keys before projecting
        # subjects. The canonical view still verifies the exact ref and head.
        if shortlist:
            owned = """
                SELECT s.subject_ref,c.assertion_id,v.version AS graph_version
                FROM candidates c JOIN graph_claim_keys k USING(assertion_id)
                CROSS JOIN LATERAL (
                    SELECT scope_id,version FROM graph_assertion_versions
                    WHERE assertion_id=c.assertion_id AND NOT archived_snapshot AND replaced_at IS NULL
                      AND qualifiers->>'deleted_at' IS NULL OFFSET 0
                ) v
                JOIN graph_scopes scope ON scope.scope_id=v.scope_id
                CROSS JOIN LATERAL (
                    SELECT subject_ref,version FROM graph_claim_subject_rows
                    WHERE knowledge_id=k.knowledge_id AND version=v.version OFFSET 0
                ) s
                WHERE scope.owner_email=%(owner)s"""
            candidate_labels += """
            nodes AS MATERIALIZED (
                SELECT o.node_id FROM names n JOIN graph_node_origins o
                  ON o.relation=CASE split_part(n.subject_ref,':',1)
                      WHEN 'contact' THEN 'contacts' WHEN 'identity' THEN 'messaging_identities'
                      WHEN 'project' THEN 'intelligence_projects' WHEN 'document' THEN 'documents'
                      WHEN 'event' THEN 'events' WHEN 'place' THEN 'places' END
                 AND o.row_key=jsonb_build_array(substr(n.subject_ref,strpos(n.subject_ref,':')+1))
                UNION SELECT a.node_id FROM names n JOIN graph_subject_aliases a ON a.entity_ref=n.subject_ref
                  JOIN graph_scopes scope USING(scope_id) WHERE scope.owner_email=%(owner)s
                UNION SELECT node_id FROM graph_nodes n JOIN graph_scopes scope USING(scope_id)
                  WHERE scope.owner_email=%(owner)s AND n.kind IN ('principal','general')
                    AND EXISTS (SELECT FROM names WHERE subject_ref=CASE n.kind WHEN 'principal' THEN 'self' ELSE 'general' END)
            ), candidates AS MATERIALIZED (
                SELECT assertion_id FROM graph_assertion_versions
                WHERE shape='claim' AND NOT archived_snapshot AND replaced_at IS NULL
                  AND qualifiers->>'subject_ref'=ANY(ARRAY(SELECT subject_ref FROM names))
                UNION SELECT p.assertion_id FROM nodes n JOIN graph_participants p USING(node_id)
                  WHERE p.role<>'primary'
            ),"""
        readable = """
            WHERE EXISTS (
                SELECT FROM (SELECT assertion_id,graph_version FROM owned
                             WHERE subject_ref=l.subject_ref OFFSET 0) o
                WHERE graph_can_read_nodes(ARRAY[o.assertion_id])
                  AND graph_premises_current(o.assertion_id,o.graph_version)
                OFFSET 0
            )
        """ if graph else ""
        learning_activity.execute(
            cur, "context_entity_labels",
            f"""WITH {candidate_labels if shortlist else ""}
            owned AS MATERIALIZED (
                {owned}
            ),
            refs AS MATERIALIZED (
                SELECT DISTINCT subject_ref FROM owned {"JOIN names USING(subject_ref)" if shortlist else ""}
            ), labels AS MATERIALIZED (
                SELECT s.subject_ref,
                    CASE WHEN i.contact_id IS NOT NULL THEN 'contact:'||i.contact_id ELSE s.subject_ref END AS entity_ref,
                    CASE WHEN s.subject_ref='self' THEN 'Me'
                      ELSE coalesce(c.display_name,linked.display_name,i.display_name,e.label,'Topic') END AS label,
                    coalesce(e.kind,CASE WHEN s.subject_ref LIKE 'contact:%%' OR s.subject_ref LIKE 'identity:%%'
                      OR s.subject_ref='self' THEN 'person' ELSE 'topic' END) AS kind
                FROM refs s
                LEFT JOIN LATERAL (
                    SELECT label,kind FROM {graph_knowledge.ENTITIES}
                    WHERE user_email=%(owner)s AND entity_ref=s.subject_ref OFFSET 0
                ) e ON true
                LEFT JOIN contacts c ON c.contact_id=CASE WHEN s.subject_ref LIKE 'contact:%%' THEN substr(s.subject_ref,9) END
                LEFT JOIN LATERAL (
                    SELECT i.contact_id,i.display_name FROM {identities} i
                    JOIN messaging_accounts a USING(account_id)
                    WHERE i.identity_id=CASE WHEN s.subject_ref LIKE 'identity:%%' THEN substr(s.subject_ref,10) END
                      AND a.user_email=%(owner)s OFFSET 0
                ) i ON true
                LEFT JOIN contacts linked ON linked.contact_id=i.contact_id
                WHERE (%(query)s::text IS NULL OR to_tsvector('simple',
                    coalesce(c.display_name,linked.display_name,i.display_name,e.label,'Me'))
                        @@ to_tsquery('simple',%(words)s))
            )
            SELECT DISTINCT l.entity_ref,l.label,l.kind FROM labels l {readable}
            ORDER BY l.label LIMIT %(limit)s""",
            {"owner": owner, "query": query, "words": intelligence._query(query or ""), "limit": limit},
        )
        return [dict(r) for r in cur.fetchall()]


def summary_for(owner, subject):
    with get_conn() as conn, conn.cursor() as cur:
        graph_knowledge.bind(cur, owner)
        summary_rows = "graph_visible_summaries" if graph_knowledge.db.GRAPH_TASK_SCHEMA else "knowledge_summaries"
        cur.execute(
            f"""SELECT summary,version,rendered_version FROM {summary_rows}
            WHERE user_email=%s AND subject_ref=%s""",
            (owner, subject),
        )
        row = cur.fetchone()
        return dict(row) if row else {"summary": None, "version": 0, "rendered_version": 0}


def source_is_current(cur, row, owner, *, lock=True):
    """Return None for existing archive kinds, otherwise validate the new source revision."""
    if row.get("payload", {}).get("learning_owner") or row.get("payload", {}).get("origin") == "confirmed_contact_command":
        return False
    kind = row["kind"]
    if kind not in {"chat", "contact_note", "legacy_fact", "manual_fact"}:
        return None
    if kind == "chat":
        cur.execute(
            f"""SELECT m.content AS text FROM {CHAT_MESSAGES} m JOIN conversation_threads t
            ON t.id=m.thread_id WHERE m.message_id::text=%s AND t.user_email=%s AND m.role='user'"""
            + (" FOR SHARE OF m" if lock else ""),
            (row["entity_id"], owner),
        )
    elif kind == "contact_note":
        cur.execute(
            "SELECT comments AS text FROM contacts WHERE contact_id=%s" + (" FOR SHARE" if lock else ""),
            (row["entity_id"],),
        )
    else:
        return row["owner_email"] == owner
    current = cur.fetchone()
    return bool(current and current["text"] == row["payload"].get("text"))


def ambiguous_contact(finding, context, evidence):
    return bool(ambiguous_candidates(finding, context, evidence))


def ambiguous_candidates(finding, context, evidence):
    """A shared first name is insufficient to attach a fact to one of several contacts."""
    finding = normalize_finding(finding, context)
    refs = [finding.get("subject_ref", ""), *finding.get("related_subjects", [])]
    text = normalize_search_text(" ".join(e["quote"] for e in evidence))
    people = context.get("contacts", [])
    for ref in refs:
        if not ref.startswith("contact:"):
            continue
        target = next((c for c in people if contact_ref(c["contact_id"]) == ref), None)
        if not target:
            continue
        if any(
            not r.get("supporting") and r.get("payload", {}).get("contact_id") == target["contact_id"]
            for r in context.get("source_context", [])
        ):
            continue
        # Owner confirmation is local to this question and its cited primary
        # revision. A speaker link alone never disambiguates a third party.
        if any(
            row.get("pending_claim") and row.get("confirmed_wait_ref") == ref
            and not row.get("supporting")
            and any((e.get("source_id"), e.get("part")) == (row["source_id"], row["part"]) for e in evidence)
            for row in context.get("source_context", [])
        ):
            continue
        full = normalize_search_text(target["display_name"])
        first = full.split()[0] if full else ""
        if not first or not re.search(r"\b" + re.escape(first) + r"\b", text):
            continue
        peers = [
            c for c in people if normalize_search_text(c["display_name"]).split()[:1] == [first]
        ]
        if len(peers) < 2:
            continue
        # A short display name can also abbreviate another contact. Never
        # accept a substring or a shared spelling as a unique full name.
        if (
            full in text
            and any(
                full in contact_names.mentions(people, e["quote"], {first}).get(first, ())
                for e in evidence
            )
            and contact_names.unique_target(people, full) == target
        ):
            continue
        import knowledge_naming

        if knowledge_naming.applies(context.get("naming_binding"), ref, first, evidence, people):
            continue
        return [contact_ref(c["contact_id"]) for c in peers]
    return []


def contact_matches(owner, query, limit=40):
    """Owner-private role/company knowledge augments, never replaces, identity matching."""
    rows = list_items(owner, query=query, limit=limit, contact_only=True, include_evidence=False)
    identities = {
        ref.removeprefix("identity:") for row in rows for ref in row["subjects"]
        if ref.startswith("identity:")
    }
    linked = {}
    if identities:
        with get_conn() as conn, conn.cursor() as cur:
            graph_knowledge.bind(cur, owner)
            if graph_knowledge.db.GRAPH_TASK_SCHEMA:
                identity_source = f"""unnest(%s::text[]) requested(identity_id) CROSS JOIN LATERAL (
                    {graph_archive.IDENTITY_LOOKUP} WHERE i.identity_id=requested.identity_id OFFSET 0
                ) i"""
                filter_ids = ""
                params = (list(identities), owner)
            else:
                identity_source = f"{graph_archive.IDENTITIES} i"
                filter_ids = "AND i.identity_id=ANY(%s)"
                params = (owner, list(identities))
            cur.execute(
                f"""SELECT i.identity_id,i.contact_id FROM {identity_source}
                JOIN messaging_accounts a USING(account_id)
                WHERE a.user_email=%s AND i.contact_id IS NOT NULL {filter_ids}""",
                params,
            )
            linked = {row["identity_id"]: row["contact_id"] for row in cur.fetchall()}
    result = {}
    for row in rows:
        for ref in row["subjects"]:
            if ref.startswith("contact:"):
                result[ref.removeprefix("contact:")] = row
            elif ref.startswith("identity:"):
                contact_id = linked.get(ref.removeprefix("identity:"))
                if contact_id:
                    result[contact_id] = row
    return result


def accept_profession(cur, owner, proposal):
    import intelligence

    text = "Profession: " + proposal["suggested_value"]
    source_ref = proposal["proposal_id"]
    cur.execute(
        "SELECT intelligence_store_source('manual_fact',%s,%s,%s)",
        (
            source_ref,
            owner,
            intelligence.json_value(
                {
                    "text": text,
                    "contact_id": proposal["contact_id"],
                    "sent_at": intelligence.utcnow().isoformat(),
                }
            ),
        ),
    )
    cur.execute(
        "SELECT * FROM intelligence_sources WHERE kind='manual_fact' AND entity_id=%s AND owner_email=%s ORDER BY source_id DESC LIMIT 1",
        (source_ref, owner),
    )
    source = cur.fetchone()
    f = {
        "subject_ref": contact_ref(proposal["contact_id"]),
        "predicate": "profession",
        "statement": proposal["suggested_value"],
        "status": "current",
        "category": "biographical",
        "context": "unclassified",
        "existing_id": None,
        "evidence": [
            {
                "source_id": source["source_id"],
                "part": 0,
                "quote": text,
                "kind": "manual_fact",
                "entity_id": source_ref,
                "sent_at": source["payload"]["sent_at"],
            }
        ],
    }
    intelligence._save_knowledge(cur, owner, f)


def relink_contacts(cur, primary, duplicate):
    """Carry canonical subjects and provider links through a confirmed contact merge."""
    import intelligence

    if graph_archive.ENABLED:
        import graph_contacts

        graph_knowledge.move_visible_contact_subject(cur, duplicate, primary)
        for identity_id in graph_contacts.incoming_links(cur, duplicate, "RESOLVES_TO", "messaging_identities"):
            cur.execute("SELECT graph_link_identity(%s,%s,'manual')", (identity_id, primary))
        return
    old_ref, new_ref = contact_ref(duplicate), contact_ref(primary)
    cur.execute(
        "SELECT DISTINCT k.user_email FROM intelligence_knowledge k JOIN knowledge_subjects s USING(knowledge_id) WHERE s.subject_ref=%s",
        (old_ref,),
    )
    owners = [r["user_email"] for r in cur.fetchall()]
    for owner in sorted(owners):
        cur.execute("SELECT pg_advisory_xact_lock(hashtextextended(%s,0))", ("knowledge:" + owner,))
        cur.execute(
            "SELECT k.* FROM intelligence_knowledge k JOIN knowledge_subjects s USING(knowledge_id) WHERE k.user_email=%s AND s.subject_ref=%s FOR UPDATE OF k",
            (owner, old_ref),
        )
        for row in cur.fetchall():
            cur.execute(
                "INSERT INTO intelligence_knowledge_revisions(knowledge_id,snapshot) VALUES(%s,%s)",
                (row["knowledge_id"], intelligence.json_value(dict(row))),
            )
            if row["subject_ref"] == old_ref:
                cur.execute(
                    "SELECT 1 FROM intelligence_knowledge WHERE user_email=%s AND subject_ref=%s AND predicate=%s",
                    (owner, new_ref, row["predicate"]),
                )
                predicate = (
                    row["predicate"]
                    if not cur.fetchone()
                    else row["predicate"][:65] + ".merged." + row["knowledge_id"][:20]
                )
                cur.execute(
                    "UPDATE intelligence_knowledge SET subject_ref=%s,predicate=%s,revision=revision+1 WHERE knowledge_id=%s",
                    (new_ref, predicate, row["knowledge_id"]),
                )
            cur.execute(
                "INSERT INTO knowledge_subjects VALUES(%s,%s) ON CONFLICT DO NOTHING",
                (row["knowledge_id"], new_ref),
            )
            cur.execute(
                "DELETE FROM knowledge_subjects WHERE knowledge_id=%s AND subject_ref=%s",
                (row["knowledge_id"], old_ref),
            )
    cur.execute(
        "UPDATE messaging_identities SET contact_id=%s WHERE contact_id=%s", (primary, duplicate)
    )


def personal_matches(owner, query, *, limit=6):
    """Rank current personal claims before the expensive visibility and premise checks."""
    import intelligence

    if not query.strip():
        return []
    started = time.perf_counter()
    before = started
    elapsed = {}
    stage = "embedding"
    rows = []
    vector = None

    def advance(next_stage):
        nonlocal before, stage
        now = time.perf_counter()
        elapsed[stage] = (now - before) * 1000
        before, stage = now, next_stage

    status = "failed"
    sqlstate = None
    try:
        vector = list(vector_for(query[:1500]) or []) or None
        advance("connect")
        with (
            get_conn(
                connect_timeout=2, options="-c statement_timeout=750 -c lock_timeout=150 -c jit=off"
            ) as conn,
            conn.cursor() as cur,
        ):
            advance("bind")
            graph_knowledge.bind(cur, owner)
            advance("query")
            cur.execute(
                """
                WITH input AS MATERIALIZED (
                    SELECT graph_profile_vector(%(vec)s::float8[]) AS vec,
                           to_tsquery('english',%(words)s) AS terms
                ), ranked AS MATERIALIZED (
                    SELECT p.assertion_id,p.version,p.importance,
                           greatest(score.similarity,ts_rank(p.words,q.terms)) AS score
                    FROM graph_profile_search p CROSS JOIN input q
                    CROSS JOIN LATERAL (
                        SELECT CASE WHEN vector_dims(p.embedding)=vector_dims(q.vec)
                          THEN nullif(1-(p.embedding <=> q.vec),'NaN'::float8) END AS similarity OFFSET 0
                    ) score
                    WHERE p.user_email=%(owner)s AND (p.valid_from IS NULL OR p.valid_from<=now())
                      AND (p.valid_until IS NULL OR p.valid_until>now())
                      AND (score.similarity>=0.65 OR p.words @@ q.terms)
                      AND NOT EXISTS (SELECT FROM graph_instructions i JOIN graph_claim_keys k USING(knowledge_id)
                                      WHERE k.assertion_id=p.assertion_id)
                    ORDER BY score DESC,p.importance DESC NULLS LAST,p.assertion_id LIMIT 24
                )
                SELECT k.knowledge_id,v.qualifiers FROM ranked r
                JOIN graph_readable_roots(ARRAY(SELECT assertion_id FROM ranked)) a ON a.node_id=r.assertion_id
                JOIN graph_claim_keys k ON k.assertion_id=r.assertion_id
                JOIN graph_assertion_versions v ON (v.assertion_id,v.version)=(r.assertion_id,r.version)
                JOIN graph_scopes s ON s.scope_id=v.scope_id
                WHERE s.owner_email=%(owner)s AND v.replaced_at IS NULL AND NOT v.archived_snapshot
                  AND v.qualifiers->>'subject_ref'='self' AND v.qualifiers->>'status'='current'
                  AND v.qualifiers->>'deleted_at' IS NULL AND graph_premises_current(r.assertion_id,r.version)
                ORDER BY r.score DESC,r.importance DESC NULLS LAST,r.assertion_id LIMIT %(limit)s
            """,
                {
                    "owner": owner,
                    "words": intelligence._query(query),
                    "vec": vector,
                    "limit": limit,
                },
            )
            advance("fetch")
            rows = [{**r["qualifiers"], "knowledge_id": r["knowledge_id"]} for r in cur.fetchall()]
        status = "ok"
        return rows
    except Exception as exc:
        sqlstate = getattr(exc, "sqlstate", None)
        raise
    finally:
        last_stage = stage
        advance("done")
        total = (before - started) * 1000
        if status != "ok" or total >= 500 or total - elapsed["embedding"] >= 150:
            get_runtime_logger(__name__).info(
                "[knowledge] personal_lookup status=%s stage=%s sqlstate=%s total_ms=%.0f "
                "embedding_ms=%.0f connect_ms=%.0f bind_ms=%.0f query_ms=%.0f fetch_ms=%.0f "
                "rows=%d vector_dims=%d",
                status,
                last_stage,
                sqlstate,
                total,
                *(
                    elapsed.get(key, 0)
                    for key in ("embedding", "connect", "bind", "query", "fetch")
                ),
                len(rows),
                len(vector or []),
            )
