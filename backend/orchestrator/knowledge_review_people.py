"""Small, owner-visible contact neighborhoods for a saved identity question."""

from collections import defaultdict

import contact_names
import db
import graph_archive_links
from knowledge_references import contact_ref
from observability import learning_activity
from search_normalization import normalize_search_text as normalize


def message_people(cur, owner, row):
    """Follow visible message endpoints and the exact peer of a direct exchange."""
    if not graph_archive_links.ENABLED:
        return []
    # Resolve exact graph endpoints. Keep both sides of the time index bounded
    # before doing any visibility checks or following identity links.
    neighbors = " UNION ALL ".join(
        f"""SELECT nearby.entity_id FROM original o CROSS JOIN LATERAL (
          SELECT s.entity_id FROM intelligence_sources s
          WHERE s.owner_email=o.owner_email AND s.kind='message'
            AND s.learning_context_id=o.learning_context_id
            AND (s.learning_at,s.source_id) {op} (o.learning_at,o.source_id)
            AND s.learning_at BETWEEN o.learning_at-interval '2 days' AND o.learning_at+interval '2 days'
            AND s.duplicate_of_source_id IS NULL AND knowledge_source_learnable(s.payload)
          ORDER BY s.learning_at {order},s.source_id {order} LIMIT 3
        ) nearby"""
        for op, order in (("<", "DESC"), (">", "ASC"))
    )
    learning_activity.execute(
        cur,
        "review_message_people",
        f"""
        WITH original AS MATERIALIZED (
          SELECT s.source_id,s.owner_email,s.learning_context_id,s.learning_at,
                 m.account_id,m.conversation_id,m.message_id,m.resolved_reply,m.resolved_parent,
                 m.outgoing,m.forwarded,a.provider
          FROM intelligence_sources s CROSS JOIN LATERAL (
            SELECT account_id,conversation_id,message_id,resolved_reply,resolved_parent,outgoing,forwarded
            FROM graph_context_messages WHERE message_id=s.entity_id OFFSET 0
          ) m
          JOIN messaging_accounts a ON a.account_id=m.account_id AND a.user_email=s.owner_email
          WHERE s.owner_email=%s AND s.source_id=%s AND s.kind='message'
            AND s.duplicate_of_source_id IS NULL AND knowledge_source_learnable(s.payload)
        ), peer_keys AS MATERIALIZED (
          SELECT DISTINCT o.account_id,
            CASE WHEN o.provider='slack' THEN
                split_part(src.source_key,'/',1)||'/'||nullif(src.source_metadata->>'peer','')||'@slack.user'
            ELSE c.external_id END AS external_id
          FROM original o JOIN messaging_conversations c USING(account_id,conversation_id)
          LEFT JOIN messaging_sources src ON o.provider='slack' AND src.account_id=o.account_id
            AND src.archive_chat=c.external_id AND src.selected AND src.available
          WHERE c.kind='direct' AND o.outgoing IS TRUE AND o.forwarded IS FALSE
        ), neighbors AS MATERIALIZED ({neighbors}), endpoints AS (
          SELECT message_id,'sender' AS role FROM original
          UNION ALL SELECT resolved_reply,'reply_author' FROM original
          UNION ALL SELECT resolved_parent,'thread_author' FROM original
          UNION ALL SELECT entity_id,'nearby_speaker' FROM neighbors
        ), senders AS MATERIALIZED (
          SELECT DISTINCT m.sender_identity_id,m.account_id,e.role
          FROM original o CROSS JOIN endpoints e CROSS JOIN LATERAL (
            SELECT sender_identity_id,account_id FROM graph_reader_messages
            WHERE message_id=e.message_id AND account_id=o.account_id AND conversation_id=o.conversation_id
              AND outgoing IS FALSE AND forwarded IS FALSE OFFSET 0
          ) m WHERE e.message_id IS NOT NULL
          UNION ALL
          SELECT i.identity_id,i.account_id,'direct_peer'
          FROM peer_keys p JOIN messaging_identities i USING(account_id,external_id)
          WHERE (SELECT count(*) FROM peer_keys)=1 AND NOT i.is_self
            AND NOT EXISTS (SELECT FROM messaging_identity_mappings x
              WHERE x.account_id=i.account_id AND x.conflicted AND i.external_id IN (x.lid,x.phone))
        )
        SELECT DISTINCT c.contact_id,c.display_name,c.aliases,s.role
        FROM senders s CROSS JOIN LATERAL (
          SELECT contact_id FROM ({graph_archive_links.IDENTITY_LOOKUP}) i
          WHERE i.identity_id=s.sender_identity_id AND i.account_id=s.account_id AND NOT i.is_self OFFSET 0
        ) link JOIN contacts c ON c.contact_id=link.contact_id AND c.owner_email=%s
        ORDER BY c.contact_id,s.role
    """,
        (owner, row["source_id"], owner),
    )
    return cur.fetchall()


def ranked(links, names, source_words, claim_words):
    """Rank suggestions only. A link or claim is never evidence for a new fact."""
    reasons = defaultdict(set)
    people = {}
    for c in [*links, *names]:
        ident = c["contact_id"]
        people[ident] = c
        if c.get("role"):
            reasons[ident].add(c["role"])
        first = {
            parts[0]
            for n in [c.get("display_name"), *(c.get("aliases") or [])]
            if (parts := normalize(n).split())
        }
        if first & source_words:
            reasons[ident].add("source_name")
        if first & claim_words:
            reasons[ident].add("claim_name")

    def priority(ident):
        why = reasons[ident]
        return (
            "sender" not in why,
            "direct_peer" not in why,
            not ("source_name" in why and "claim_name" in why),
            not ("event_participant" in why and why & {"claim_name", "source_name"}),
            "reply_author" not in why,
            "thread_author" not in why,
            "claim_name" not in why,
            "source_name" not in why,
            "event_participant" not in why,
            ident,
        )

    return [
        {**people[i], "reasons": sorted(reasons[i])} for i in sorted(reasons, key=priority)[:20]
    ]


def parent_sources(cur, owner, row):
    """Fetch the evidence behind exact reply/thread edges, even outside the time neighborhood."""
    if not graph_archive_links.ENABLED or row["kind"] != "message":
        return []
    learning_activity.execute(
        cur,
        "review_parent_sources",
        """
        WITH origin AS MATERIALIZED (
          SELECT m.message_id,m.account_id,m.conversation_id,m.resolved_reply,m.resolved_parent
          FROM graph_context_messages m JOIN messaging_accounts a USING(account_id)
          WHERE m.message_id=%s AND a.user_email=%s
        )
        SELECT edge.role, source.* FROM origin o
        CROSS JOIN LATERAL (VALUES ('reply_to_ref',o.resolved_reply),
                                   ('thread_parent_ref',o.resolved_parent)) edge(role, target)
        CROSS JOIN LATERAL (
          SELECT message_id FROM graph_reader_messages
          WHERE message_id=edge.target AND account_id=o.account_id
            AND conversation_id=o.conversation_id AND message_id<>o.message_id OFFSET 0
        ) m
        CROSS JOIN LATERAL (
          SELECT s.* FROM intelligence_sources s WHERE s.kind='message' AND s.entity_id=m.message_id
            AND s.owner_email=%s ORDER BY s.source_id DESC LIMIT 1
        ) source
        WHERE edge.target IS NOT NULL AND source.duplicate_of_source_id IS NULL
          AND knowledge_source_learnable(source.payload)
        """,
        (row["entity_id"], owner, owner),
    )
    return cur.fetchall()


def link_refs(parents):
    return {p["role"]: f"{p['source_id']}:0" for p in parents}


def check_intake(cur, owner, batch, context):
    """Revalidate graph links used for fresh extraction before either worker commits."""
    import knowledge_naming
    import llm_admission

    roles = context.get("source_roles", [])
    if not roles:
        return
    rows = {r["ref"]: r for r in batch}
    for role in roles:
        source = rows[role["ref"]]
        if role["mentions"] and role["mentions"] != slack_links(cur, owner, source):
            raise llm_admission.BackgroundDeferred("identity_context_changed", 5)
        if source.get("review_links") and source["review_links"] != link_refs(
            parent_sources(cur, owner, source)
        ):
            raise llm_admission.BackgroundDeferred("identity_context_changed", 5)
        if role["actors"]:
            refreshed = knowledge_naming.source_contacts(cur, owner, source)
            if role["actors"] != [
                {"contact_ref": contact_ref(c["contact_id"]), "reasons": c["reasons"]}
                for c in refreshed
            ]:
                raise llm_admission.BackgroundDeferred("identity_context_changed", 5)


def context_current(cur, owner, primary, context):
    """A changed link, revoked participant or newly competing contact requires a new review."""
    import knowledge_naming

    if supporting := context.get("additional_support"):
        import knowledge_support

        if not knowledge_support.current(cur, owner, primary, supporting):
            return False
    if primary.get("reuse_key"):
        import knowledge_mentions

        if not knowledge_mentions.current(cur, owner, primary):
            return False
    elif answer := primary.get("confirmed_wait_ref"):
        cur.execute(
            """SELECT 1 FROM knowledge_review_answers a
               JOIN contacts c ON c.owner_email=a.user_email AND c.contact_id=a.contact_id
               WHERE (a.user_email,a.source_id,a.part,a.claim_key)=(%s,%s,%s,%s)
                 AND a.contact_id=%s AND a.fingerprint=%s AND a.question->>'statement'=%s
               FOR SHARE OF a,c""",
            (owner, primary["source_id"], primary["part"], primary["confirmed_claim_key"],
             answer.removeprefix("contact:"), primary["fingerprint"], primary["pending_claim"]["statement"]),
        )
        if not cur.fetchone():
            return False
    if binding := context.get("naming_binding"):
        options = knowledge_naming.choices(cur, owner, primary, context["contacts"])
        if not any({**o, "source_ref": primary["ref"]} == binding for o in options):
            return False
    if mentions := context.get("review_mentions"):
        if mentions != slack_links(cur, owner, primary):
            return False
    if turns := context.get("review_prior_turns"):
        import intelligence

        if not all(intelligence._current(cur, turn, owner) for turn in turns):
            return False
    if previous := context.get("review_background"):
        refs = {item["subject_ref"] for item in previous}
        fresh = candidate_history(cur, owner, refs)
        if search := context.get("review_history_search"):
            fresh += candidate_history(cur, owner, *search)
        versions = {(item["assertion_id"], item["graph_version"]) for item in fresh}
        if any((item["assertion_id"], item["graph_version"]) not in versions for item in previous):
            return False
    if added := context.get("additional_person"):
        spelling, expected = added
        if db.GRAPH_TASK_SCHEMA:
            match = contact_names.resolve_target(cur, owner, spelling)
        else:
            cur.execute("SELECT contact_id,display_name,aliases FROM contacts WHERE owner_email=%s", (owner,))
            match = contact_names.unique_target(cur.fetchall(), spelling)
        if not match or match["contact_id"] != expected:
            return False
    if context.get("review_name") and db.GRAPH_TASK_SCHEMA:
        spelling, expected = context["review_name"]
        match = contact_names.resolve_target(cur, owner, spelling)
        if not match or match["contact_id"] != expected:
            return False
    if primary.get("review_links"):
        if link_refs(parent_sources(cur, owner, primary)) != primary["review_links"]:
            return False
    if context.get("review_candidates"):
        candidates = knowledge_naming.review_contacts(cur, owner, primary)
        refreshed = {contact_ref(c["contact_id"]): c["reasons"] for c in candidates}
        proposed = {c["contact_ref"]: c["reasons"] for c in context["review_candidates"]}
        if refreshed != proposed:
            return False
    return True


def proposal_states(cur, owner, source_id):
    """A proposal citing the same source need not concern the same person."""
    learning_activity.execute(
        cur,
        "review_contact_proposals",
        """SELECT DISTINCT p.status FROM intelligence_sources s
        JOIN graph_node_origins src ON src.relation='intelligence_sources'
          AND src.row_key=jsonb_build_array(s.source_id::text)
        JOIN graph_record_citations c ON c.source_id=src.node_id
        JOIN graph_proposal_decisions d ON d.decision_node=c.record_id
          AND d.replaced_at IS NULL AND d.role='evidence'
        JOIN graph_node_origins o ON o.node_id=d.proposal_node AND o.relation='intelligence_proposals'
        JOIN intelligence_proposals p ON p.proposal_id=o.row_key->>0 AND p.user_email=s.owner_email
        WHERE s.source_id=%s AND s.owner_email=%s AND p.kind='contact_change'
          AND graph_can_read_nodes(ARRAY[src.node_id,d.decision_node,o.node_id])
        ORDER BY p.status""",
        (source_id, owner),
    )
    return [row["status"] for row in cur.fetchall()]


def candidate_history(cur, owner, refs, query=None):
    """Bound extraction by person, independently of recency of unrelated owner facts."""
    if not refs:
        return []
    # Keep the indexed subject restriction. Score only this cohort, never the owner's archive.
    rank = ""
    params = []
    if query:
        rank = "ts_rank(to_tsvector('simple',v.qualifiers->>'statement'),to_tsquery('simple',%s)) DESC NULLS LAST,"
        params.append(query)
    learning_activity.execute(
        cur,
        "review_history_search" if query else "review_candidate_history",
        f"""WITH ranked AS MATERIALIZED (
            SELECT k.knowledge_id,v.assertion_id,v.version,v.qualifiers->>'subject_ref' AS subject_ref,
              row_number() OVER (PARTITION BY v.qualifiers->>'subject_ref'
                ORDER BY {rank} (v.qualifiers->>'updated_at')::timestamptz DESC,v.assertion_id) AS rank
            FROM graph_assertion_versions v JOIN graph_claim_keys k USING(assertion_id)
            JOIN graph_scopes s USING(scope_id)
            WHERE s.owner_email=%s AND v.shape='claim' AND NOT v.archived_snapshot
              AND v.replaced_at IS NULL AND v.qualifiers->>'subject_ref'=ANY(%s::text[])
              AND v.qualifiers->>'status'='current' AND v.qualifiers->>'deleted_at' IS NULL
              AND NOT coalesce((v.qualifiers->>'inferred')::boolean,false)
              AND coalesce((v.qualifiers->>'valid_from')::timestamptz<=now(),true)
              AND coalesce((v.qualifiers->>'valid_until')::timestamptz>now(),true)
              AND NOT EXISTS(SELECT FROM graph_instructions i WHERE i.knowledge_id=k.knowledge_id)
        ), page AS MATERIALIZED (
            SELECT * FROM ranked WHERE rank<=4 ORDER BY rank,assertion_id LIMIT 80
        ), readable AS MATERIALIZED (
            SELECT p.* FROM page p
            JOIN graph_readable_roots(ARRAY(SELECT assertion_id FROM page)) v ON v.node_id=p.assertion_id
            WHERE graph_premises_current(p.assertion_id,p.version)
        )
        SELECT k.* FROM readable p CROSS JOIN LATERAL (
          SELECT assertion_id,graph_version,subject_ref,statement,status,inferred,deleted_at,valid_from,valid_until,evidence
          FROM graph_claim_rows WHERE knowledge_id=p.knowledge_id AND user_email=%s OFFSET 0
        ) k ORDER BY p.rank,p.assertion_id""",
        (*params, owner, sorted(refs), owner),
    )
    return cur.fetchall()


def slack_links(cur, owner, row):
    """Match literal Slack user tokens against this readable message's account only."""
    from slack_api import identifier

    if row["kind"] != "message" or row["payload"].get("forwarded") is not False:
        return []
    tokens = {}
    for chunk in row["text"].split("<@")[1:]:
        data, end, _ = chunk.partition(">")
        actor = identifier(data.partition("|")[0])
        if end and actor and actor.startswith(("U", "W")) and "<" not in data and len(data) <= 128:
            tokens["<@" + data + ">"] = actor
        if len(tokens) == 50:
            break
    if not tokens:
        return []
    messages = "graph_reader_messages" if graph_archive_links.ENABLED else "messaging_messages"
    identities = (
        f"({graph_archive_links.IDENTITY_LOOKUP})"
        if graph_archive_links.ENABLED
        else "messaging_identities"
    )
    learning_activity.execute(
        cur,
        "review_slack_mentions",
        f"""SELECT actor.id,link.contact_id,link.is_self
            FROM {messages} m JOIN messaging_accounts a USING(account_id)
            CROSS JOIN unnest(%s::text[]) actor(id)
            JOIN messaging_identities native ON native.account_id=m.account_id
                AND native.external_id=a.slack_workspace_id||'/'||actor.id||'@slack.user'
            CROSS JOIN LATERAL (
                SELECT contact_id,is_self FROM {identities} i
                WHERE i.identity_id=native.identity_id AND i.account_id=m.account_id OFFSET 0
            ) link
            WHERE a.provider='slack' AND a.user_email=%s AND m.message_id=%s
              AND m.conversation_id=%s AND m.forwarded IS FALSE
              AND (link.is_self OR EXISTS (SELECT FROM contacts c
                  WHERE c.contact_id=link.contact_id AND c.owner_email=%s))""",
        (
            sorted(set(tokens.values())),
            owner,
            row["entity_id"],
            row["payload"].get("conversation_id"),
            owner,
        ),
    )
    matches = defaultdict(set)
    for result in cur.fetchall():
        matches[result["id"]].add(
            "self" if result["is_self"] else contact_ref(result["contact_id"])
        )
    return [
        {"token": token, "subject_ref": next(iter(matches[actor]))}
        for token, actor in tokens.items()
        if len(matches[actor]) == 1
    ]
