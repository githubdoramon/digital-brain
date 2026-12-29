"""Owner naming context for a single source. A default is never evidence for a fact."""

import string
from collections import defaultdict

import contact_names
import graph_associations
import graph_knowledge
import knowledge_review_people
from knowledge_references import contact_ref
from observability import learning_activity
from search_normalization import normalize_search_text as normalized


def _tokens(text):
    return [word.strip(string.punctuation + "“”‘’") for word in normalized(text).split()]


def _words(text):
    return set(_tokens(text))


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


def event_people(cur, owner, row):
    """Use only the current event's visible participants."""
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
        f"""SELECT DISTINCT c.contact_id,c.display_name,c.aliases FROM ({links}) l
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
    return people if len(people) <= 100 else []


def _event_matches(cur, owner, row, shared, contacts):
    people = event_people(cur, owner, row)
    visible = {c["contact_id"] for c in contacts}
    matches = {}
    for name in sorted(shared):
        linked = [
            c["contact_id"] for c in people
            if normalized(c["display_name"]).split()[:1] == [name]
            or any(normalized(alias) == name for alias in c.get("aliases") or [] if alias)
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
    event_aliases = set()
    for c in contacts:
        names = set(normalized(c.get("display_name")).split()[:1])
        if row["kind"] == "event":
            for alias in c.get("aliases") or []:
                if len(parts := normalized(alias).split()) == 1:
                    names.add(parts[0])
                    event_aliases.add(parts[0])
        for name in names:
            groups[name].append(c)
    words = _words(row["text"])
    shared = {
        name
        for name in groups
        if name in words and (
            len(groups[name]) > 1 or row.get("pending_claim") or name in event_aliases
        )
    }
    if not shared:
        return []
    links = _event_matches(cur, owner, row, shared, contacts) if row["kind"] == "event" else {}
    personal = _personal_source(cur, row, owner)
    # An accepted proposal can corroborate an instruction through a live link,
    # but a proposed event alone is never treated as owner speech.
    blocked = set()
    defaults = (
        _defaults(
            cur,
            owner,
            shared if personal else set(links),
            contacts,
            personal=personal,
            blocked=blocked,
        )
        if personal or links
        else []
    )
    by_name = {item["name"]: item for item in defaults}
    for name, ref in links.items():
        default = by_name.get(name)
        if name in blocked or not ref or (default and default["contact_ref"] != ref):
            by_name.pop(name, None)
        elif default:
            default["event_participant"] = True
        else:
            by_name[name] = {"name": name, "contact_ref": ref, "origin": "event_participant"}
    # Explicit name parts in a citation are independent of speaker defaults.
    named = contact_names.mentions(contacts, row["text"], shared)
    cohort = contacts
    if named and graph_knowledge.db.GRAPH_TASK_SCHEMA:
        cohort = contact_names.cohort(cur, owner, set(named))
        # A longer name or another match can be outside the model window.
        for name in named:
            by_name.pop(name, None)
        named = contact_names.mentions(cohort, row["text"], set(named))
    for name, spellings in sorted(named.items()):
        if not spellings:
            continue
        by_name.pop(name, None)
        if len(spellings) != 1:
            continue
        (spelling,) = spellings
        match = contact_names.unique_target(cohort, spelling)
        if match and any(c["contact_id"] == match["contact_id"] for c in groups[name]):
            by_name[name] = {
                "name": name,
                "contact_ref": contact_ref(match["contact_id"]),
                "origin": "source_name",
                "spelling": spelling,
            }
    return list(by_name.values())[:8]


def _defaults(cur, owner, shared, contacts, *, personal=True, blocked=None):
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
    first_names = shared | {
        target.split()[0] for name in shared for target in rules.get(name, ()) if target
    }
    # Check uniqueness against the owner's address book, not a truncated candidate window.
    if graph_knowledge.db.GRAPH_TASK_SCHEMA:
        cohort = contact_names.cohort(cur, owner, first_names)
    else:
        cur.execute(
            """SELECT contact_id,display_name,aliases FROM contacts
            WHERE lower(split_part(btrim(display_name),' ',1))=ANY(%s)""",
            (list(first_names),),
        )
        cohort = cur.fetchall()
    result = []
    for name in sorted(shared):
        if blocked is not None and name in rules:
            blocked.add(name)
        if name not in rules or len(rules[name]) != 1:
            continue
        (target,) = rules[name]
        match = contact_names.unique_target(cohort, target) if len(target.split()) >= 2 else None
        if match and match["contact_id"] in visible:
            if blocked is not None:
                blocked.discard(name)
            result.append(
                {
                    "name": name,
                    "contact_ref": contact_ref(match["contact_id"]),
                    "origin": "explicit_alias",
                }
            )
    # Soft preferences can supply context when a hard rule is absent. Both model
    # phases must independently identify the same explicit naming convention.
    remaining = shared - rules.keys()
    if not personal or not remaining:
        return result[:8]
    if graph_knowledge.db.GRAPH_TASK_SCHEMA:
        # Keep the candidate projection narrow. Recheck access and premises on
        # exact keys in the same statement before exposing any text.
        sql = """WITH candidates AS MATERIALIZED (
            SELECT k.knowledge_id FROM graph_assertion_versions v
            JOIN graph_claim_keys k USING(assertion_id) JOIN graph_scopes s USING(scope_id)
            WHERE s.owner_email=%s AND v.replaced_at IS NULL AND NOT v.archived_snapshot
              AND v.qualifiers->>'subject_ref'='self' AND v.qualifiers->>'category'='preference'
              AND v.qualifiers->>'status'='current' AND v.qualifiers->>'deleted_at' IS NULL
              AND NOT coalesce((v.qualifiers->>'inferred')::boolean,false)
              AND coalesce((v.qualifiers->>'valid_from')::timestamptz<=now(),true)
              AND coalesce((v.qualifiers->>'valid_until')::timestamptz>now(),true)
              AND NOT EXISTS (SELECT FROM graph_instructions i WHERE i.knowledge_id=k.knowledge_id)
              AND EXISTS (SELECT FROM unnest(%s::text[]) name
                WHERE to_tsvector('simple',unaccent(v.qualifiers->>'statement')) @@ plainto_tsquery('simple',name))
            ORDER BY (v.qualifiers->>'updated_at')::timestamptz DESC,k.knowledge_id LIMIT 12
        ) SELECT visible.statement FROM candidates c CROSS JOIN LATERAL (
            SELECT statement FROM graph_knowledge_items WHERE knowledge_id=c.knowledge_id AND user_email=%s OFFSET 0
        ) visible"""
        args = (owner, sorted(remaining), owner)
    else:
        sql = f"""SELECT statement FROM {graph_knowledge.ITEMS}
            WHERE user_email=%s AND subject_ref='self' AND category='preference'
              AND status='current' AND NOT inferred AND deleted_at IS NULL
              AND (valid_from IS NULL OR valid_from<=now()) AND (valid_until IS NULL OR valid_until>now())
              AND EXISTS (SELECT FROM unnest(%s::text[]) name
                  WHERE to_tsvector('simple',statement) @@ plainto_tsquery('simple',name))
            ORDER BY updated_at DESC LIMIT 12"""
        args = (owner, sorted(remaining))
    learning_activity.execute(cur, "context_naming_preferences", sql, args)
    preferences = [r["statement"] for r in cur.fetchall() if len(r["statement"]) <= 500]
    candidates = defaultdict(list)
    for statement in preferences:
        for name, spellings in contact_names.mentions(cohort, statement, remaining).items():
            for spelling in spellings:
                match = contact_names.unique_target(cohort, spelling)
                # Retain ambiguity so another statement cannot silently break a tie.
                candidates[name].append((match["contact_id"] if match else None, statement))
    for name, possible in sorted(candidates.items()):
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
    name = binding["name"]
    spellings = {
        spelling
        for quote in quotes
        for spelling in contact_names.mentions(people, quote, {name}).get(name, ())
    }
    if binding.get("origin") == "source_name" and binding["spelling"] not in spellings:
        return False
    # A specific competing or ambiguous name defeats a bare-name default.
    for spelling in spellings:
        match = contact_names.unique_target(people, spelling)
        if not match or contact_ref(match["contact_id"]) != ref:
            return False
    return name in _words(" ".join(quotes))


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


def review_contacts(cur, owner, row):
    """Discover suggestions without treating the saved question as evidence."""
    claim = row.get("pending_claim")
    if (
        not claim
        or claim.get("reason") not in {"ambiguous_person", "missing_identity", "pending_contact"}
        or row.get("supporting")
    ):
        return []
    if row.get("confirmed_wait_ref"):
        return []
    return source_contacts(cur, owner, row, claim_words=_words(claim.get("statement", "")))


def source_contacts(cur, owner, row, *, claim_words=frozenset()):
    """Same graph endpoints for initial extraction and review of one source."""
    links = []
    if row["kind"] == "event":
        links = [
            {**person, "role": "event_participant"} for person in event_people(cur, owner, row)
        ]
    elif row["kind"] == "message":
        links = knowledge_review_people.message_people(cur, owner, row)
    source_words = _words(row["text"])
    names = []
    if graph_knowledge.db.GRAPH_TASK_SCHEMA:
        names = contact_names.cohort(cur, owner, claim_words | source_words)
    return knowledge_review_people.ranked(links, names, source_words, claim_words)
