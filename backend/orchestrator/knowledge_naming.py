"""Owner naming context for a single source. A default is never evidence for a fact."""

import string
from collections import defaultdict

import graph_associations
import graph_knowledge
from knowledge_references import contact_ref
from observability import learning_activity
from search_normalization import normalize_search_text as normalized


def _words(text):
    return {word.strip(string.punctuation + "“”‘’") for word in normalized(text).split()}


def _personal_source(cur, row, owner):
    if row["kind"] == "chat":
        return True  # Only user messages enter the chat evidence archive.
    if row["kind"] == "message":
        data = row["payload"]
        return data.get("outgoing") is True and data.get("forwarded") is False
    if row["kind"] != "event":
        return False
    # Calendar imports, transcripts and accepted invitations are not owner speech.
    # Check the underlying record because a source revision omits origin metadata.
    cur.execute(
        """SELECT 1 FROM events e WHERE e.id=%s AND NOT e.is_cancelled
           AND coalesce(to_jsonb(e)->>'owner_email', %s)=%s
           AND nullif(to_jsonb(e)->>'external_id','') IS NULL
           AND NOT (coalesce(to_jsonb(e)->'raw','{}'::jsonb) ?| ARRAY['calendarProvider','attendees'])
           AND (to_jsonb(e)->'raw'='{}'::jsonb OR
                to_jsonb(e)->'raw'->>'source' IN ('event_command','mobile_event_editor'))""",
        (row["entity_id"], owner, owner),
    )
    return bool(cur.fetchone())


def _names(contact):
    parts = normalized(contact["display_name"]).split()
    if len(parts) < 2:
        return set()
    return {" ".join(parts), parts[0] + " " + parts[-1]} | {
        normalized(a) for a in contact.get("aliases") or [] if len(normalized(a).split()) >= 2
    }


def _event_matches(cur, owner, row, shared, contacts):
    """Use the current event's visible people, never suggestions or raw attendee names."""
    if graph_associations.ENABLED:
        heads = graph_associations.readable_links("""
            SELECT h.assertion_id,h.version,h.subject_id,h.object_id
            FROM graph_node_origins o JOIN graph_binary_heads h ON h.subject_id=o.node_id
            WHERE o.relation='events' AND o.row_key=jsonb_build_array(%s::text)
              AND h.predicate='EVENT_CONTACT'
        """)
        links = f"""SELECT co.row_key->>0 AS contact_id FROM ({heads}) v
                    JOIN graph_node_origins co ON co.node_id=v.object_id AND co.relation='contacts'"""
    else:
        links = "SELECT contact_id FROM event_contacts WHERE event_id=%s"
    learning_activity.execute(
        cur,
        "context_event_participants",
        f"""SELECT DISTINCT c.contact_id,c.display_name FROM ({links}) l
            JOIN contacts c USING(contact_id) JOIN events e ON e.id=%s
            WHERE NOT e.is_cancelled AND coalesce(to_jsonb(e)->>'owner_email',%s)=%s
            AND nullif(to_jsonb(e)->>'external_id','') IS NULL
            AND NOT (coalesce(to_jsonb(e)->'raw','{{}}'::jsonb) ?| ARRAY['calendarProvider','attendees'])
            AND (to_jsonb(e)->'raw'='{{}}'::jsonb OR
                 to_jsonb(e)->'raw'->>'source' IN ('event_command','mobile_event_editor','proposed_events'))
            LIMIT 101""",
        (row["entity_id"], row["entity_id"], owner, owner),
    )
    people = cur.fetchall()
    if len(people) > 100:
        return {}
    visible = {c["contact_id"] for c in contacts}
    matches = {}
    for name in sorted(shared):
        linked = [
            c["contact_id"] for c in people if normalized(c["display_name"]).split()[:1] == [name]
        ]
        if linked:
            matches[name] = (
                contact_ref(linked[0]) if len(linked) == 1 and linked[0] in visible else None
            )
    return matches


def choices(cur, owner, row, contacts):
    """Match stored names to visible contacts, never parse an instruction from evidence."""
    if row.get("confirmed_wait_ref") or row.get("supporting"):
        return []
    groups = defaultdict(list)
    for c in contacts:
        parts = normalized(c.get("display_name")).split()
        if parts:
            groups[parts[0]].append(c)
    words = _words(row["text"])
    shared = {name for name, group in groups.items() if len(group) > 1 and name in words}
    if not shared:
        return []
    links = _event_matches(cur, owner, row, shared, contacts) if row["kind"] == "event" else {}
    defaults = _defaults(cur, owner, shared, contacts) if _personal_source(cur, row, owner) else []
    by_name = {item["name"]: item for item in defaults}
    for name, ref in links.items():
        default = by_name.get(name)
        if not ref or (default and default["contact_ref"] != ref):
            by_name.pop(name, None)
        elif default:
            default["event_participant"] = True
        else:
            by_name[name] = {"name": name, "contact_ref": ref, "origin": "event_participant"}
    return list(by_name.values())[:8]


def _defaults(cur, owner, shared, contacts):
    # Check uniqueness against the owner's address book, not a truncated candidate window.
    learning_activity.execute(
        cur,
        "context_naming_contacts",
        """SELECT contact_id,display_name,aliases FROM contacts
           WHERE lower(split_part(btrim(display_name),' ',1))=ANY(%s) LIMIT 101""",
        (list(shared),),
    )
    cohort = cur.fetchall()
    if len(cohort) > 100:
        return []
    visible = {c["contact_id"] for c in contacts}
    from user_rules import RULES

    rules = defaultdict(set)
    cur.execute(
        f"""SELECT rule_payload->>'alias_text' AS alias, rule_payload->>'target_text' AS target
           FROM {RULES} WHERE user_email=%s AND fact_mode='hard_rule' AND rule_type='entity_alias'
           AND (coalesce(cardinality(rule_scope),0)=0 OR rule_scope && ARRAY['agent_global','contact_resolution'])""",
        (owner,),
    )
    for rule in cur.fetchall():
        rules[normalized(rule["alias"])].add(normalized(rule["target"]))
    result = []
    for name in sorted(shared):
        if name not in rules or len(rules[name]) != 1:
            continue
        (target,) = rules[name]
        matches = [c for c in cohort if target in _names(c)]
        if len(matches) == 1 and matches[0]["contact_id"] in visible:
            result.append(
                {
                    "name": name,
                    "contact_ref": contact_ref(matches[0]["contact_id"]),
                    "origin": "explicit_alias",
                }
            )
    # Soft preferences can supply context when a hard rule is absent. Both model
    # phases must independently identify the same explicit naming convention.
    remaining = shared - rules.keys()
    if not remaining:
        return result[:8]
    soft = "AND NOT EXISTS (SELECT FROM graph_instructions i WHERE i.knowledge_id=k.knowledge_id)" if graph_knowledge.db.GRAPH_TASK_SCHEMA else ""
    table = "graph_claim_rows" if graph_knowledge.db.GRAPH_TASK_SCHEMA else graph_knowledge.ITEMS
    learning_activity.execute(
        cur,
        "context_naming_preferences",
        f"""SELECT visible.statement FROM (
              SELECT knowledge_id FROM {table} k WHERE user_email=%s {soft} AND subject_ref='self'
              AND category='preference' AND status='current' AND NOT inferred AND deleted_at IS NULL
              AND (valid_from IS NULL OR valid_from<=now()) AND (valid_until IS NULL OR valid_until>now())
              AND EXISTS (SELECT FROM unnest(%s::text[]) name WHERE to_tsvector('simple',statement) @@ plainto_tsquery('simple',name))
              ORDER BY updated_at DESC LIMIT 12
            ) p CROSS JOIN LATERAL (
              SELECT statement FROM {graph_knowledge.ITEMS} WHERE knowledge_id=p.knowledge_id AND user_email=%s OFFSET 0
            ) visible""",
        (owner, sorted(remaining), owner),
    )
    preferences = [r["statement"] for r in cur.fetchall() if len(r["statement"]) <= 500]
    for name in sorted(remaining):
        possible = []
        for statement in preferences:
            terms = _words(statement)
            matches = [
                c
                for c in cohort
                if any(set(n.split()) <= terms and n.split()[0] == name for n in _names(c))
            ]
            if matches:
                possible.extend((c["contact_id"], statement) for c in matches)
        if len({ident for ident, _ in possible}) == 1 and possible[0][0] in visible:
            ident, statement = possible[0]
            result.append(
                {
                    "name": name,
                    "contact_ref": contact_ref(ident),
                    "origin": "preference",
                    "statement": statement,
                }
            )
    return result[:8]


def applies(binding, ref, first, evidence, people):
    if not binding or binding["contact_ref"] != ref or binding["name"] != normalized(first):
        return False
    quotes = [
        e["quote"]
        for e in evidence
        if f"{e.get('source_id')}:{e.get('part')}" == binding["source_ref"]
    ]
    if not quotes:
        return False
    words = _words(" ".join(quotes))
    # A specific competing name in the citation defeats a bare-name default.
    return binding["name"] in words and not any(
        contact_ref(c["contact_id"]) != ref
        and any(n.split()[0] == binding["name"] and set(n.split()) <= words for n in _names(c))
        for c in people
    )


def verified(owner, binding, rows, contacts, proposed, reconciled):
    """The same person and primary evidence must survive both independent calls."""
    import intelligence

    for findings in (proposed, reconciled):
        if len(findings) != 1:
            return False
        finding = findings[0]
        if finding.get("kind") != "knowledge" or binding["contact_ref"] not in (
            finding.get("subject_ref"),
            *finding.get("related_subjects", []),
        ):
            return False
        if not any(item["ref"] == binding["source_ref"] for item in finding["evidence"]):
            return False
    source = next((r for r in rows if r["ref"] == binding["source_ref"]), None)
    if not source:
        return False
    with intelligence.get_conn() as conn, conn.cursor() as cur:
        graph_knowledge.bind(cur, owner)
        return any(
            {**option, "source_ref": source["ref"]} == binding
            for option in choices(cur, owner, source, contacts)
        )
